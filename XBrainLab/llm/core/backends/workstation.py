"""Direct OpenAI-compatible model discovery and text streaming for Workstation."""

from __future__ import annotations

import json
import re
import socket
from collections.abc import Iterator
from contextlib import closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from io import BufferedReader, RawIOBase
from ipaddress import ip_address
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.chat_contract import (
    LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE,
    MAX_CHAT_MESSAGE_CONTENT_LENGTH,
    MAX_CHAT_MODEL_REQUEST_UTF8_BYTES,
)
from XBrainLab.llm.agent.context_encoding import decode_untrusted_context
from XBrainLab.llm.core.generation import ResolvedGenerationOptions

if TYPE_CHECKING:
    from XBrainLab.llm.core.config import LLMConfig

_INVALID_URL = "Use HTTPS or a loopback HTTP server with an optional /v1 path."
_INVALID_REPLY = "The Workstation returned an invalid or incomplete response."
_MAX_LINE = 65_536


def normalize_url(url: str) -> str:
    """Accept only an API origin, never userinfo, secrets or arbitrary routes."""
    if (
        type(url) is not str
        or len(url) > 320
        or not re.fullmatch(
            r"https?://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]{1,5})?(?:/v1)?/?",
            url,
        )
    ):
        raise ValueError(_INVALID_URL)
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError(_INVALID_URL) from None
    if not host or port == 0:
        raise ValueError(_INVALID_URL)
    if parts.scheme == "http" and host != "localhost":
        try:
            loopback = ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError(_INVALID_URL)
    return f"{parts.scheme}://{parts.netloc}/v1"


def validate_model_id(model_id: str) -> str:
    """Keep server identifiers safe for plain display and settings."""
    if type(model_id) is not str or not re.fullmatch(
        r"[a-zA-Z0-9_./:+@-]{1,256}", model_id
    ):
        raise ValueError("Invalid Workstation model ID.")
    return model_id


class _Reader(RawIOBase):
    """Poll the raw socket so cancellation also wakes a stalled Windows read.

    socket.makefile permanently rejects reads after a timeout. Buffer only above
    this adapter, leaving chunked transfer decoding and HTTP parsing to stdlib.
    """

    def __init__(self, sock: socket.socket, request: _Request):
        self.sock = sock
        self.request = request
        self.chunked = False

    def readable(self) -> bool:
        return True

    def makefile(self, mode: str) -> BufferedReader:
        return BufferedReader(self)

    def readinto(self, buffer: Any, /) -> int:
        while True:
            self.sock.settimeout(min(0.05, self.request.remaining()))
            try:
                count = self.sock.recv_into(buffer)
            except TimeoutError:
                continue
            # http.client otherwise accepts EOF in place of the final trailer.
            if not count and self.chunked:
                raise RuntimeError(_INVALID_REPLY)
            return count


class _Request:
    """One deadline and cancellation fence across a possible context retry."""

    def __init__(self, timeout: float, cancel_requested: Event | None = None):
        self.deadline = monotonic() + min(timeout, 3600)
        self.done = Event()
        # Stop can reach the monitor before this request becomes active.
        self.cancelled = cancel_requested or Event()

    def remaining(self) -> float:
        remaining = self.deadline - monotonic()
        if self.cancelled.is_set() or remaining <= 0:
            raise RuntimeError("Workstation request cancelled or timed out.")
        return remaining

    @contextmanager
    def open(
        self, url: str, api_key: str, body: bytes | None = None
    ) -> Iterator[HTTPResponse]:
        """No redirects, retries, ambient proxy or netrc credentials."""
        parts = urlsplit(normalize_url(url))
        headers = {"Accept": "text/event-stream" if body else "application/json"}
        if type(api_key) is not str or not re.fullmatch(r"[!-~]{0,4096}", api_key):
            raise ValueError("Invalid Workstation API key.")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if body:
            headers["Content-Type"] = "application/json"
        host = parts.hostname or ""
        if parts.scheme == "http" and host == "localhost":
            host = "127.0.0.1"
        transport = HTTPSConnection if parts.scheme == "https" else HTTPConnection
        path = parts.path + ("/chat/completions" if body else "/models")
        with closing(
            transport(
                host,
                parts.port or transport.default_port,
                timeout=min(5, self.remaining()),
            )
        ) as conn:
            try:
                conn.connect()
                if conn.sock is None:
                    raise RuntimeError("No Workstation connection.")
                conn.sock.settimeout(self.remaining())
                method = "POST" if body else "GET"
                conn.request(method, path, body, headers)
                # This one-shot connection stays open for the entire response,
                # including HTTP/1.0 servers which close after the message.
                reader = _Reader(conn.sock, self)
                with HTTPResponse(
                    cast(socket.socket, reader), method=method
                ) as response:
                    response.begin()
                    reader.chunked = response.chunked
                    yield response
                    self.remaining()
            except (OSError, HTTPException, ValueError, RecursionError):
                raise RuntimeError("Workstation request failed.") from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RuntimeError(_INVALID_REPLY)
    return result


def _json(response: HTTPResponse, limit: int) -> dict[str, Any]:
    raw = response.read(limit + 1)
    if len(raw) > limit or response.length:
        raise RuntimeError(_INVALID_REPLY)
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if type(data) is not dict:
        raise RuntimeError(_INVALID_REPLY)
    return data


def list_models(url: str, api_key: str = "") -> list[str]:
    """Read the advertised model IDs without loading local model packages."""
    with _Request(8).open(url, api_key) as response:
        if response.status != 200:
            raise RuntimeError(f"Workstation returned HTTP {response.status}.")
        models = _json(response, 1_048_576).get("data")
        if type(models) is not list or not 1 <= len(models) <= 1024:
            raise RuntimeError(_INVALID_REPLY)
        names = []
        for model in models:
            if type(model) is not dict:
                raise RuntimeError(_INVALID_REPLY)
            name = validate_model_id(model.get("id", ""))
            if api_key and api_key in name:
                raise RuntimeError(_INVALID_REPLY)
            names.append(name)
        return list(dict.fromkeys(names))


def _without_examples(messages: list) -> list | None:
    """Only the assembler's middle user message may contain removable examples."""
    if [m["role"] for m in messages] != ["system", "user", "user"]:
        return None
    context = messages[1]["content"]
    items = decode_untrusted_context(context)
    if not items:
        return None
    payload = json.loads(context, object_pairs_hook=_unique_object)
    if len(items) != len(payload["items"]):
        return None
    keep = [item for item in payload["items"] if item["type"] != "rag_example"]
    if len(keep) == len(items):
        return None
    if not keep:
        return [messages[0], messages[-1]]
    payload.update(items=keep, truncated=True)
    reduced = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return [messages[0], {"role": "user", "content": reduced}, messages[-1]]


def _context_overflow(response: HTTPResponse) -> bool:
    if response.status not in (400, 413):
        return False
    payload = _json(response, _MAX_LINE)
    error = payload.get("error")
    if payload.keys() != {"error"} or type(error) is not dict:
        return False
    message = error.get("message")
    if error.get("code") == "context_length_exceeded":
        return True
    if type(message) is not str:
        return False
    prefix = r"This model's maximum context length is [0-9]+ tokens\. However, "
    if re.match(
        prefix + r"(?:you requested|your messages resulted in) [0-9]+ tokens", message
    ):
        return True
    return (
        response.status == error.get("code") == 400
        and error.get("type") == "BadRequestError"
        and error.get("param") == "input_tokens"
        and re.match(
            prefix + r"your prompt contains at least [0-9]+ input tokens, "
            r"which exceeds this limit even without any output tokens\.",
            message,
        )
        is not None
    )


def _events(response: HTTPResponse) -> Iterator[str]:
    if response.headers.get_content_type() != "text/event-stream":
        raise RuntimeError(_INVALID_REPLY)
    remaining = 4 * 1_048_576
    data = None
    while line := response.readline(_MAX_LINE + 1):
        remaining -= len(line)
        if len(line) > _MAX_LINE or remaining < 0:
            raise RuntimeError(_INVALID_REPLY)
        if line in (b"\n", b"\r\n"):
            if data is not None:
                yield data
                data = None
        elif line.startswith(b"data:") and data is None:
            data = line[5:].decode("utf-8").strip()
        elif not line.startswith(b":"):
            raise RuntimeError(_INVALID_REPLY)
    raise RuntimeError(_INVALID_REPLY)


def _stream(response: HTTPResponse) -> Iterator[str]:
    stopped = False
    size = 0
    for data in _events(response):
        if data == "[DONE]" and stopped and size:
            # Require the HTTP body itself to finish before publishing success.
            if response.read(1) or response.length:
                raise RuntimeError(_INVALID_REPLY)
            return
        event = json.loads(data, object_pairs_hook=_unique_object)
        if type(event) is not dict or "error" in event or stopped:
            raise RuntimeError(_INVALID_REPLY)
        choices = event.get("choices")
        if (
            type(choices) is not list
            or len(choices) != 1
            or type(choices[0]) is not dict
        ):
            raise RuntimeError(_INVALID_REPLY)
        choice = choices[0]
        delta = choice.get("delta")
        reason = choice.get("finish_reason")
        if (
            type(delta) is not dict
            or type(choice.get("index")) is not int
            or choice["index"] != 0
            or reason not in (None, "stop")
            or delta.get("role") not in (None, "assistant")
            or delta.get("tool_calls") not in (None, [])
            or delta.get("function_call") is not None
            or delta.get("refusal") is not None
        ):
            raise RuntimeError(_INVALID_REPLY)
        stopped = reason == "stop"
        text = delta.get("content")
        if text is not None:
            if type(text) is not str:
                raise RuntimeError(_INVALID_REPLY)
            size += len(text)
            if size > MAX_CHAT_MESSAGE_CONTENT_LENGTH:
                raise RuntimeError(_INVALID_REPLY)
            if text:
                text.encode("utf-8")
                yield text


class WorkstationBackend:
    """Use the selected model on the user's server within the runtime process."""

    def __init__(self, config: LLMConfig):
        self.config = config
        self._url = normalize_url(config.workstation_url)
        self._key = config.workstation_api_key
        self._model = validate_model_id(config.model_name)
        self.is_loaded = False
        self._lock = Lock()
        self._active: _Request | None = None

    def load(self) -> None:
        if not self.is_loaded:
            if self._model not in list_models(self._url, self._key):
                raise RuntimeError("Selected Workstation model is unavailable.")
            self.is_loaded = True

    def generate_stream(
        self,
        messages: list,
        *,
        options: ResolvedGenerationOptions,
        cancel_requested: Event | None = None,
    ) -> Iterator[str]:
        if type(options) is not ResolvedGenerationOptions:
            raise TypeError("options must be ResolvedGenerationOptions")
        options.validate()
        if not messages or any(
            type(message) is not dict
            or message.keys() != {"role", "content"}
            or message["role"] not in ("user", "system")
            or type(message["content"]) is not str
            for message in messages
        ):
            raise ValueError("Workstation requests require text-only messages.")
        messages = [message.copy() for message in messages]
        request = _Request(self.config.timeout, cancel_requested)
        with self._lock:
            if not self.is_loaded or self._active is not None:
                raise RuntimeError("Workstation backend is not ready.")
            self._active = request
        try:
            yield from self._generate(request, messages, options)
        except RuntimeError:
            if not request.cancelled.is_set():
                raise
        finally:
            with self._lock:
                self._active = None
                request.done.set()

    def _generate(
        self, request: _Request, messages: list, options: ResolvedGenerationOptions
    ) -> Iterator[str]:
        params: dict[str, Any] = {
            "model": self._model,
            "stream": True,
            "max_tokens": options.max_new_tokens,
            "temperature": options.temperature if options.do_sample else 0,
        }
        if options.do_sample:
            params["top_p"] = options.top_p
        for attempt in range(2):
            body = json.dumps(
                {**params, "messages": messages},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(body) > MAX_CHAT_MODEL_REQUEST_UTF8_BYTES + 1024:
                raise PreconditionError(LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE)
            with request.open(self._url, self._key, body) as response:
                if response.status == 200:
                    for text in _stream(response):
                        request.remaining()
                        yield text
                    return
                if not _context_overflow(response):
                    raise RuntimeError(f"Workstation returned HTTP {response.status}.")
            reduced = None if attempt else _without_examples(messages)
            if reduced is None:
                raise PreconditionError(LOCAL_MODEL_INPUT_TOO_LONG_MESSAGE)
            messages = reduced

    def cancel_generation(self, wait_timeout: float = 0.25) -> bool:
        with self._lock:
            request = self._active
            if request is None:
                return True
            request.cancelled.set()
        return request.done.wait(max(0, wait_timeout))

    def unload(self) -> bool:
        with self._lock:
            self.is_loaded = False
        return self.cancel_generation()
