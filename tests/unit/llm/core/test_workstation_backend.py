"""Direct, loopback-only checks of the Workstation HTTP boundary."""

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing import Pipe
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.llm.agent.context_encoding import (
    UntrustedContextItem,
    UntrustedContextSource,
    decode_untrusted_context,
    encode_untrusted_context,
)
from XBrainLab.llm.core.backends import workstation
from XBrainLab.llm.core.backends.workstation import (
    WorkstationBackend,
    list_models,
    normalize_url,
    validate_model_id,
)
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.engine import LLMEngine
from XBrainLab.llm.core.generation import GenerationProfile, ResolvedGenerationOptions
from XBrainLab.llm.core.runtime_process import (
    LocalRuntimeProcessOwner,
    _run_generation_command,
    _RuntimeCommand,
)

_MODEL = "lab/granite:latest"
_OPTIONS = ResolvedGenerationOptions(512, False)
_SYSTEM = {"role": "system", "content": "policy"}
_USER = {
    "role": "user",
    "content": '{"application_state":{},"current_user":{"text":"你好"}}',
}
_OVERFLOW = b'{"error":{"code":"context_length_exceeded"}}'
_VLLM_OVERFLOW = (
    b'{"error":{"message":"This model\'s maximum context length is 8192 tokens. '
    b"However, your prompt contains at least 8193 input tokens, which exceeds this "
    b"limit even without any output tokens. Please reduce the length of the input prompt. "
    b'(parameter=input_tokens, value=8193)","type":"BadRequestError","param":"input_tokens","code":400}}'
)
_DONE = b"data: [DONE]\n\n"


def _event(reason=None, **delta):
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    return b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"


_TEXT = _event(content="答")
_STOP = _event("stop")
_COMPLETE = _TEXT + _STOP + _DONE


@pytest.fixture
def endpoint():
    state = SimpleNamespace(
        models=b'{"data":[{"id":"lab/granite:latest"},{"id":"other"}]}',
        calls=[],
        replies=[],
        release=Event(),
        waiting=Event(),
        status=200,
        chunked=False,
        chunk_end=b"0\r\n\r\n",
        content_length=None,
        stalled_body=_TEXT,
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state.calls.append((self.path, self.headers.get("Authorization"), None))
            self.send_response(state.status)
            if state.status == 307:
                self.send_header("Location", state.url + "/stolen")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(state.models)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.path, self.headers.get("Authorization"), request))
            status, data = state.replies.pop(0)
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "text/event-stream" if status == 200 else "application/json",
            )
            if state.chunked:
                self.send_header("Transfer-Encoding", "chunked")
            if state.content_length is not None:
                self.send_header("Content-Length", str(state.content_length))
            self.end_headers()
            if state.chunked:
                self.wfile.write(
                    b"".join(b"1\r\n" + bytes([byte]) + b"\r\n" for byte in data)
                    + state.chunk_end
                )
            elif data is None:
                self.wfile.write(state.stalled_body)
                state.waiting.set()
                state.release.wait(5)
            else:
                self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        state.url = f"http://127.0.0.1:{httpd.server_port}"
        thread = Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield state
        finally:
            state.release.set()
            httpd.shutdown()
            thread.join(2)


@pytest.fixture
def backend(endpoint):
    config = LLMConfig(device="cpu", timeout=3).for_workstation(
        endpoint.url, _MODEL, "session-key"
    )
    instance = WorkstationBackend(config)
    instance.load()
    return instance


@pytest.mark.parametrize(
    "url",
    [
        "http://lab",
        "http://localhost.evil",
        "http://127.0.0.1@evil",
        "https://a:b@host",
        "http://localhost?token=test",
        "https://host#path",
        "ftp://localhost",
        "https://a:0",
        "https://user\\@host",
        "https://host\r\n",
        "https://[::1]extra",
        "https://[bad",
    ],
)
def test_invalid_server(url):
    with pytest.raises(ValueError):
        normalize_url(url)


def test_base_and_model_validation():
    assert normalize_url("http://localhost:8000/") == "http://localhost:8000/v1"
    assert normalize_url("http://[::1]/v1/") == "http://[::1]/v1"
    assert normalize_url("https://lab.example/v1") == "https://lab.example/v1"
    for name in ("", "a\nb", "<b>bad</b>", "x" * 2048):
        with pytest.raises(ValueError):
            validate_model_id(name)


def test_ipv6_loopback_preserves_default_port(monkeypatch):
    destinations = []

    def connect(address, *args, **kwargs):
        destinations.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(RuntimeError):
        list_models("http://[::1]")
    assert destinations == [("::1", 80)]


def test_expired_connection_never_sends_discovery_headers(monkeypatch):
    now = 0
    with socket.create_server(("127.0.0.1", 0)) as listener:
        client = socket.create_connection(listener.getsockname(), timeout=1)
        server, _ = listener.accept()

    def late_connection(*args, **kwargs):
        nonlocal now
        # DNS and successive addresses can consume more than one socket timeout.
        now += 9
        return client

    monkeypatch.setattr(workstation, "monotonic", lambda: now)
    monkeypatch.setattr(socket, "create_connection", late_connection)
    with server, client:
        server.settimeout(1)
        with pytest.raises(RuntimeError, match="timed out"):
            list_models("http://localhost", "session-key")
        assert server.recv(8192) == b""


def test_discovery_no_redirect_proxy_or_key_disclosure(endpoint, monkeypatch, caplog):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    assert list_models(endpoint.url) == [_MODEL, "other"]
    endpoint.status = 307
    with pytest.raises(RuntimeError, match="307"):
        list_models(endpoint.url, "session-key")
    with pytest.raises(ValueError):
        list_models(endpoint.url, "session-key\r\nBad: header")
    assert endpoint.calls == [
        ("/v1/models", None, None),
        ("/v1/models", "Bearer session-key", None),
    ]
    assert "session-key" not in caplog.text


@pytest.mark.parametrize(
    "models",
    [
        b'{"data":[]}',
        b'{"data":[{"id":"hidden","id":"revealed"}]}',
        b'{"data":[{"id":"session-key"}]}',
        b"private server traceback",
        b'{"data":[{"id":"x"}]}' + b" " * 1_100_000,
    ],
    ids=["empty", "duplicate", "key", "malformed", "oversize"],
)
def test_reject_unusable_model_lists(endpoint, models):
    endpoint.models = models
    with pytest.raises((ValueError, RuntimeError)) as error:
        list_models(endpoint.url, "session-key")
    assert "session-key" not in str(error.value)
    assert "private" not in str(error.value)


def test_model_selection_and_decoding(endpoint, backend):
    endpoint.replies.extend(
        [
            (200, b": ping\r\n\r\n" + _event(role="assistant") + _COMPLETE),
            (200, _COMPLETE),
        ]
    )
    messages = [_SYSTEM, _USER]
    assert list(backend.generate_stream(messages, options=_OPTIONS)) == ["答"]
    assert endpoint.calls == [
        ("/v1/models", "Bearer session-key", None),
        (
            "/v1/chat/completions",
            "Bearer session-key",
            {
                "model": _MODEL,
                "stream": True,
                "messages": messages,
                "max_tokens": 512,
                "temperature": 0,
            },
        ),
    ]
    sampled = ResolvedGenerationOptions(32, True, 0.3, 0.8)
    assert list(backend.generate_stream(messages, options=sampled)) == ["答"]
    assert endpoint.calls[-1][2]["top_p"] == 0.8
    assert endpoint.calls[-1][2]["temperature"] == 0.3
    assert backend.unload()
    endpoint.models = b'{"data":[{"id":"other"}]}'
    with pytest.raises(RuntimeError):
        backend.load()
    assert not backend.is_loaded


def test_transfer_chunks_can_split_sse_and_utf8(endpoint, backend):
    endpoint.chunked = True
    body = _COMPLETE.replace(b"\\u7b54", "答".encode())
    endpoint.replies.append((200, body))
    assert list(backend.generate_stream([_USER], options=_OPTIONS)) == ["答"]


@pytest.mark.parametrize(
    "overflow",
    [
        b'{"error":{"message":"This model\'s maximum context length is 1024 tokens. However, you requested 1234 tokens."}}',
        _VLLM_OVERFLOW,
    ],
    ids=["legacy", "vllm-0.36.0"],
)
def test_context_rejection_only_removes_real_examples(endpoint, backend, overflow):
    source = UntrustedContextSource("retrieval")
    context = encode_untrusted_context(
        [UntrustedContextItem("rag_example", source, "optional")]
    )
    messages = [_SYSTEM, {"role": "user", "content": context}, _USER]
    endpoint.replies.extend([(400, overflow), (200, _COMPLETE), (400, _OVERFLOW)])
    assert list(backend.generate_stream(messages, options=_OPTIONS)) == ["答"]
    assert endpoint.calls[-1][2]["messages"] == [_SYSTEM, _USER]
    with pytest.raises(PreconditionError):
        list(backend.generate_stream(messages[:-1], options=_OPTIONS))
    assert len(endpoint.calls) == 4


def test_non_text_metadata_never_reaches_the_server(endpoint, backend):
    with pytest.raises(ValueError):
        list(
            backend.generate_stream(
                [{**_USER, "file": "subject.edf"}], options=_OPTIONS
            )
        )
    assert len(endpoint.calls) == 1


def _with_examples():
    source = UntrustedContextSource("retrieval")
    context = encode_untrusted_context(
        [
            UntrustedContextItem("rag_example", source, "optional"),
            UntrustedContextItem("note", source, "keep"),
        ]
    )
    return [_SYSTEM, {"role": "user", "content": context}, _USER]


@pytest.mark.parametrize("second_overflow", [True, False])
def test_retry_at_most_once_preserving_state_notes_and_request(
    endpoint, backend, second_overflow
):
    messages = _with_examples()
    endpoint.replies.extend(
        [(400, _OVERFLOW), (400, _OVERFLOW) if second_overflow else (200, _COMPLETE)]
    )
    stream = backend.generate_stream(messages, options=_OPTIONS)
    if second_overflow:
        with pytest.raises(PreconditionError):
            list(stream)
    else:
        assert list(stream) == ["答"]
    assert len(endpoint.calls) == 3
    assert endpoint.calls[1][2]["messages"] == messages == _with_examples()
    first, context, last = endpoint.calls[2][2]["messages"]
    assert [first, last] == [_SYSTEM, _USER]
    assert [item.data for item in decode_untrusted_context(context["content"])] == [
        "keep"
    ]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, b'{"error":{"message":"private server traceback"}}'),
        (400, b'{"error":{"code":"context_length_exceeded"},"choices":[{}]}'),
        (
            400,
            b'{"error":{"message":"This model\'s maximum context length is unknown."}}',
        ),
        (400, b'{"error":{"code":"auth","code":"context_length_exceeded"}}'),
        (
            200,
            _COMPLETE.replace(
                b'"finish_reason": "stop"',
                b'"finish_reason":"length","finish_reason":"stop"',
            ),
        ),
        (200, _COMPLETE + _event(content="late")),
        (200, _COMPLETE + _DONE),
        (400, _VLLM_OVERFLOW.replace(b"input_tokens", b"other")),
        (401, _OVERFLOW),
        (500, _OVERFLOW),
        (200, _TEXT + _STOP),
        (200, _TEXT + _DONE),
        (200, _STOP + _DONE),
        (200, _TEXT + _event("length") + _DONE),
        (200, _TEXT + _event(tool_calls=[{}]) + _STOP + _DONE),
        (200, _TEXT + b"data: " + _OVERFLOW + b"\n\n" + _STOP + _DONE),
        (200, _TEXT + _STOP + _TEXT + _DONE),
        (200, _TEXT + _STOP + b"data: [DONE]"),
        (200, b"data: " + b" " * 100_000 + _COMPLETE[6:]),
    ],
    ids=[
        "other",
        "mixed_error",
        "unrelated_error",
        "duplicate_error_key",
        "duplicate_finish_key",
        "after_done",
        "double_done",
        "different_parameter",
        "auth",
        "server",
        "no_done",
        "no_finish",
        "empty",
        "length",
        "tool",
        "late_error",
        "late_text",
        "partial_done",
        "oversize",
    ],
)
def test_partial_invalid_or_unexpected_reply_never_retries(
    endpoint, backend, status, body
):
    endpoint.replies.append((status, body))
    with pytest.raises(RuntimeError) as error:
        list(backend.generate_stream(_with_examples(), options=_OPTIONS))
    assert "private" not in str(error.value)
    assert len(endpoint.calls) == 2


@pytest.mark.parametrize("chunk_end", [b"", b"0\r\n", None])
def test_http_truncation_fails_even_after_done(endpoint, backend, chunk_end):
    if chunk_end is None:
        endpoint.content_length = len(_COMPLETE) + 1
    else:
        endpoint.chunked = True
        endpoint.chunk_end = chunk_end
    endpoint.replies.append((200, _COMPLETE))
    with pytest.raises(RuntimeError):
        list(backend.generate_stream([_USER], options=_OPTIONS))
    assert len(endpoint.calls) == 2


def test_exact_content_length_succeeds(endpoint, backend):
    endpoint.content_length = len(_COMPLETE)
    endpoint.replies.append((200, _COMPLETE))
    assert list(backend.generate_stream([_USER], options=_OPTIONS)) == ["答"]


@pytest.mark.parametrize("stalled_body", [_TEXT, _COMPLETE], ids=["middle", "eof"])
def test_stop_interrupts_idle_socket_and_releases_only_same_turn(
    endpoint, backend, stalled_body
):
    endpoint.stalled_body = stalled_body
    endpoint.replies.extend([(200, None), (200, _COMPLETE)])
    stream = backend.generate_stream([_USER], options=_OPTIONS)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert next(stream) == "答"
        future = pool.submit(list, stream)
        assert endpoint.waiting.wait(2)
        with pytest.raises(TimeoutError):
            future.result(timeout=0.1)
        with pytest.raises(RuntimeError):
            list(backend.generate_stream([_USER], options=_OPTIONS))
        assert backend.cancel_generation(wait_timeout=1)
        assert future.result(1) == []
    assert list(backend.generate_stream([_USER], options=_OPTIONS)) == ["答"]
    assert backend.unload()


@pytest.mark.parametrize("stalled_body", [_TEXT, _COMPLETE], ids=["middle", "eof"])
def test_deadline_rejects_stalled_partial_reply(endpoint, backend, stalled_body):
    endpoint.stalled_body = stalled_body
    backend.config.timeout = 0.2
    endpoint.replies.append((200, None))
    with pytest.raises(RuntimeError):
        list(backend.generate_stream([_USER], options=_OPTIONS))
    assert endpoint.waiting.is_set()
    assert backend.unload()


def test_queued_stop_prevents_post_and_does_not_cancel_next_turn(endpoint):
    config = LLMConfig(device="cpu").for_workstation(endpoint.url, _MODEL)
    endpoint.replies.extend([(200, _COMPLETE), (200, _COMPLETE)])
    engine = LLMEngine(config)
    with ExitStack() as stack:
        events, publish = Pipe(duplex=False)
        stops, stop = Pipe(duplex=False)
        for connection in (events, publish, stops, stop):
            stack.enter_context(connection)
        stack.callback(engine.close)
        engine.load_model()

        def generate(turn):
            command = _RuntimeCommand(
                "generate",
                turn,
                (_SYSTEM, _USER),
                GenerationProfile.STRUCTURED_DECISION,
            )
            _run_generation_command(engine, command, publish, stops)
            result = []
            while events.poll():
                event = events.recv()
                result.append((event.kind, event.generation_id))
            return result

        stop.send(1)
        assert generate(1) == [("cancelled", 1)]
        assert not any(body for _, _, body in endpoint.calls)
        stop.send(1)
        assert generate(2) == [("chunk", 2), ("finished", 2)]
        assert sum(body is not None for _, _, body in endpoint.calls) == 1


@pytest.mark.parametrize("boundary", ["registration", "connect"])
def test_stop_before_transmission_never_sends_prompt(endpoint, monkeypatch, boundary):
    endpoint.replies.append((200, _COMPLETE))
    engine = LLMEngine(LLMConfig(device="cpu").for_workstation(endpoint.url, _MODEL))
    engine.load_model()
    with ExitStack() as stack:
        stack.callback(engine.close)
        events, publish = Pipe(duplex=False)
        stops, stop = Pipe(duplex=False)
        for connection in (events, publish, stops, stop):
            stack.enter_context(connection)

        def stop_and_wait():
            stop.send(1)
            # The child monitor must observe Stop before setup resumes.
            assert cancel_seen.wait(2)

        cancel_seen = Event()
        cancel = engine.cancel_generation

        def cancel_and_release(*, wait_timeout):
            cancel(wait_timeout=0)
            cancel_seen.set()

        if boundary == "registration":
            stream = engine.active_backend.generate_stream

            def stopped_stream(*args, **kwargs):
                stop_and_wait()
                yield from stream(*args, **kwargs)

            monkeypatch.setattr(
                engine.active_backend, "generate_stream", stopped_stream
            )
        else:
            connect = workstation.HTTPConnection.connect

            def stop_before_headers(connection):
                connect(connection)
                stop_and_wait()

            monkeypatch.setattr(
                workstation.HTTPConnection, "connect", stop_before_headers
            )
        monkeypatch.setattr(engine, "cancel_generation", cancel_and_release)
        command = _RuntimeCommand(
            "generate", 1, (_SYSTEM, _USER), GenerationProfile.STRUCTURED_DECISION
        )
        _run_generation_command(engine, command, publish, stops)
        assert events.poll() and events.recv().kind == "cancelled"
        assert not events.poll()
        assert not any(body for _, _, body in endpoint.calls)


def test_process_propagates_partial_failure_then_stops_and_recovers(endpoint):
    config = LLMConfig(device="cpu", timeout=10).for_workstation(
        endpoint.url, _MODEL, "session-key"
    )
    owner = LocalRuntimeProcessOwner(config, startup_timeout=60)
    profile = GenerationProfile.STRUCTURED_DECISION
    endpoint.replies.extend([(200, _TEXT + _STOP), (200, None), (200, _COMPLETE)])
    try:
        owner.load_model()
        pid = owner.pid
        cancelled = owner.generate_stream(
            [_SYSTEM, _USER], profile=profile, is_cancelled=lambda: True
        )
        assert list(cancelled) == []
        assert len(endpoint.calls) == 1
        partial = owner.generate_stream([_SYSTEM, _USER], profile=profile)
        assert next(partial) == "答"
        with pytest.raises(RuntimeError):
            next(partial)

        stream = owner.generate_stream([_SYSTEM, _USER], profile=profile)
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert next(stream) == "答"
            pending = pool.submit(list, stream)
            assert owner.cancel_generation(wait_timeout=2)
            assert pending.result(timeout=2) == []
        assert not owner.restart_required
        assert list(owner.generate_stream([_SYSTEM, _USER], profile=profile)) == ["答"]
        assert owner.pid == pid
        assert len(endpoint.calls) == 4
        for _, key, body in endpoint.calls[1:]:
            assert key == "Bearer session-key"
            assert body["temperature"] == 0 and "top_p" not in body
            assert body["messages"] == [_SYSTEM, _USER]
    finally:
        owner.close()
    assert not owner.is_alive
