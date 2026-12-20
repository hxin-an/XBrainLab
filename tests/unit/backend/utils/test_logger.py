import io
import logging
import os
import stat
import uuid
from collections.abc import Mapping
from pathlib import Path

import mne
import numpy as np
import pandas as pd
import pytest

from XBrainLab.backend.utils import logger as logger_module
from XBrainLab.backend.utils import secure_log_storage
from XBrainLab.backend.utils.logger import (
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    LOG_SANITIZER_INPUT_BYTES,
    DiagnosticRedactionFilter,
    SafeRotatingFileHandler,
    configure_mne_product_logging,
    setup_logger,
)
from XBrainLab.backend.utils.public_diagnostics import DiagnosticDisclosure


class _LogRecordCollector(logging.Handler):
    """Collect records without formatting or writing diagnostic output."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _small_log_handler(path: Path, *, backups: int = 1) -> SafeRotatingFileHandler:
    return SafeRotatingFileHandler(
        path, maxBytes=80, backupCount=backups, encoding="utf-8"
    )


def test_default_mne_product_logging_hides_routine_metadata_but_keeps_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup policy quiets actual MNE metadata records, not diagnostics."""
    mne_logger = logging.getLogger("mne")
    collector = _LogRecordCollector()
    old_level = mne_logger.level
    monkeypatch.setattr(mne, "get_config", lambda *_args, **_kwargs: None)
    mne_logger.addHandler(collector)

    try:
        configure_mne_product_logging()
        info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
        raw = mne.io.RawArray(np.zeros((1, 500)), info, verbose=False)
        epochs = mne.Epochs(
            raw,
            np.array([[100, 0, 1], [250, 0, 1]]),
            event_id={"event": 1},
            tmin=0.0,
            tmax=0.5,
            baseline=None,
            preload=True,
            verbose=False,
        )

        epochs.metadata = pd.DataFrame({"source_recording": ["a", "a"]})
        mne_logger.warning("MNE warning must remain visible")
        mne_logger.error("MNE error must remain visible")
    finally:
        mne_logger.setLevel(old_level)
        mne_logger.removeHandler(collector)
        collector.close()

    messages = [record.getMessage() for record in collector.records]
    assert not any(message.startswith("Adding metadata with ") for message in messages)
    assert "MNE warning must remain visible" in messages
    assert "MNE error must remain visible" in messages


@pytest.mark.parametrize("configured_level", ["INFO", "DEBUG"])
def test_mne_product_logging_preserves_explicit_user_verbosity(
    monkeypatch: pytest.MonkeyPatch,
    configured_level: str,
) -> None:
    mne_logger = logging.getLogger("mne")
    collector = _LogRecordCollector()
    old_level = mne_logger.level
    monkeypatch.setenv("MNE_LOGGING_LEVEL", configured_level)
    mne.set_log_level(configured_level)
    mne_logger.addHandler(collector)

    try:
        configure_mne_product_logging()
        assert mne_logger.level == getattr(logging, configured_level)
        mne_logger.log(
            logging.INFO if configured_level == "INFO" else logging.DEBUG,
            "Explicit MNE verbosity remains visible",
        )
    finally:
        mne_logger.setLevel(old_level)
        mne_logger.removeHandler(collector)
        collector.close()

    assert [record.getMessage() for record in collector.records] == [
        "Explicit MNE verbosity remains visible",
    ]


@pytest.fixture
def file_logger(tmp_path, request):
    yield from _logged_file(tmp_path, "Test", **getattr(request, "param", {}))


@pytest.fixture
def product_logger(tmp_path):
    yield from _logged_file(tmp_path, "XBrainLab.Test")


def _logged_file(tmp_path, namespace, **options):
    path = tmp_path / "test.log"
    logger = setup_logger(
        name=f"{namespace}.{uuid.uuid4()}", log_file=str(path), **options
    )
    try:
        yield logger, path
    finally:
        for handler in logger.handlers.copy():
            logger.removeHandler(handler)
            handler.close()


def _contents(logger, path):
    for handler in logger.handlers:
        handler.flush()
    return path.read_text(encoding="utf-8")


def test_setup_logger(tmp_path):
    path = tmp_path / "test.log"
    name = f"TestLogger_{uuid.uuid4()}"
    logger = setup_logger(name=name, log_file=str(path), level=logging.DEBUG)
    try:
        assert isinstance(logger, logging.Logger)
        assert logger.name == name
        assert logger.level == logging.DEBUG
        assert any(isinstance(h, logging.FileHandler) for h in logger.handlers)
        assert any(
            isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.FileHandler)
            for h in logger.handlers
        )
    finally:
        for handler in logger.handlers:
            handler.close()


@pytest.mark.parametrize("encoding", ["cp950", "ascii", "utf-8"])
@pytest.mark.parametrize("console_first", [False, True])
def test_console_encoding_preserves_private_metrics_and_utf8_file(
    tmp_path,
    monkeypatch,
    encoding,
    console_first,
) -> None:
    from XBrainLab.llm.agent import metrics

    log_file = tmp_path / "console-encoding.log"
    output = io.BytesIO()
    failures = []
    private_path = "/srv/private/subject-17/sub-P001_events.tsv"
    private_value = "hf_super_secret"
    with (
        io.TextIOWrapper(
            output, encoding=encoding, errors="strict", newline="", write_through=True
        ) as stream,
        monkeypatch.context() as patch,
    ):
        patch.setattr(logger_module.sys, "stdout", stream)
        patch.setattr(
            logging.Handler,
            "handleError",
            lambda _self, record: failures.append(record),
        )
        configured = setup_logger(
            name=f"XBrainLab.ConsoleEncoding.{uuid.uuid4()}", log_file=log_file
        )
        patch.setattr(metrics, "logger", configured)
        if console_first:
            configured.handlers.reverse()
        try:
            tracker = metrics.AgentMetricsTracker()
            turn = tracker.start_turn()
            turn.input_chars = 400
            turn.output_chars = 200
            turn.record_tool(
                "apply_filter",
                False,
                1.0,
                f"Unavailable ≈ {private_path} token={private_value}",
            )
            tracker.finish_turn()
            console_bytes = output.getvalue()
        finally:
            for handler in list(configured.handlers):
                configured.removeHandler(handler)
                handler.close()

    file_text = log_file.read_bytes().decode("utf-8")
    assert not failures
    assert "in_tok≈100 out_tok≈50" in file_text
    assert "Unavailable ≈" in file_text
    assert "[REDACTED_PATH]" in file_text
    assert private_path not in file_text
    assert "sub-P001" not in file_text
    assert private_value not in file_text
    assert file_text.count("\n") == 2
    assert console_bytes == file_text.encode(encoding, errors="backslashreplace")


def test_setup_logger_default_uses_per_user_state_directory(
    tmp_path,
    monkeypatch,
) -> None:
    expected_directory = tmp_path / "user-state" / "logs"
    monkeypatch.setenv("XBRAINLAB_LOG_DIR", str(expected_directory))
    configured = setup_logger(name=f"DefaultPathLogger_{uuid.uuid4()}")

    try:
        file_handlers = [
            handler
            for handler in configured.handlers
            if isinstance(handler, logging.FileHandler)
        ]
        assert len(file_handlers) == 1
        assert Path(file_handlers[0].baseFilename) == expected_directory / "app.log"
    finally:
        for handler in configured.handlers:
            handler.close()


def test_setup_logger_disables_file_sink_when_owner_only_access_cannot_be_verified(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        logger_module,
        "_prepare_secure_log_directory",
        lambda _directory: (_ for _ in ()).throw(
            OSError("owner-only access unavailable")
        ),
    )

    configured = setup_logger(
        name=f"UnavailableFileSinkLogger_{uuid.uuid4()}",
        log_file=os.path.join(tmp_path, "unavailable.log"),
    )

    try:
        assert not any(
            isinstance(handler, logging.FileHandler) for handler in configured.handlers
        )
        configured.warning("Console logging remains available")
    finally:
        for handler in configured.handlers:
            handler.close()


def test_logger_file_creation(file_logger):
    logger, path = file_logger
    message = "This is a test log message."
    logger.info(message)
    assert message in _contents(logger, path)


def test_logger_singleton_behavior(file_logger):
    logger, path = file_logger
    count = len(logger.handlers)
    assert setup_logger(name=logger.name, log_file=str(path)) is logger
    assert len(logger.handlers) == count


def test_default_logger_redacts_private_exception_path_subject_and_controls(
    product_logger,
):
    configured, log_file = product_logger
    child = logging.getLogger(f"{configured.name}.import")
    private_path = "/srv/private/subject-17/sub-P001_events.tsv"

    try:
        _raise_private_os_error(private_path)
    except OSError:
        child.exception("Data import failed for %s", private_path)

    content = _contents(configured, log_file)

    assert private_path not in content
    assert "/srv/private" not in content
    assert "subject-17" not in content
    assert "sub-P001" not in content
    assert "Alice" not in content
    assert "events.tsv" not in content
    assert ".tsv" in content
    assert "[REDACTED_PATH]" in content
    assert "[PATH_REF:" in content
    assert "[SUBJECT_REF:" in content
    assert "OSError" in content
    assert "FORGED" in content
    assert content.count("\n") == 1


def test_public_child_record_cannot_bypass_owned_handlers_via_root(product_logger):
    configured, _log_file = product_logger
    root = logging.getLogger()
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    root_handler.setLevel(logging.DEBUG)
    root.addHandler(root_handler)
    child_stream = io.StringIO()
    child_handler = logging.StreamHandler(child_stream)
    child_handler.setFormatter(
        logging.Formatter("%(pathname)s | %(name)s | %(message)s")
    )
    child_handler.setLevel(logging.DEBUG)
    child = logging.getLogger(f"{configured.name}.subject_id=Mary Example")
    child.setLevel(logging.DEBUG)
    child.addHandler(child_handler)
    private_path = "/srv/clinical/sub-P001/events.tsv"

    try:
        child.debug("Private debug path %s", private_path)
    finally:
        child.removeHandler(child_handler)
        child_handler.close()
        root.removeHandler(root_handler)
        root_handler.close()

    assert configured.propagate is False
    assert root_stream.getvalue() == ""
    assert private_path not in child_stream.getvalue()
    assert "sub-P001" not in child_stream.getvalue()
    assert str(Path(__file__).resolve()) not in child_stream.getvalue()
    assert "Mary Example" not in child_stream.getvalue()
    assert "[REDACTED_PATH]" in child_stream.getvalue()


def test_setup_logger_reinstalls_descendant_factory_guard(tmp_path) -> None:
    previous_factory = logging.getLogRecordFactory()
    log_file = os.path.join(tmp_path, "factory-guard.log")
    logger_name = f"XBrainLab.FactoryGuard.{uuid.uuid4()}"
    child_stream = io.StringIO()
    child_handler = logging.StreamHandler(child_stream)

    def wrapping_replacement(*args, **kwargs):
        return previous_factory(*args, **kwargs)

    logging.setLogRecordFactory(wrapping_replacement)

    try:
        configured = setup_logger(name=logger_name, log_file=log_file)
        child = logging.getLogger(f"{logger_name}.child")
        child.addHandler(child_handler)
        private_path = "/srv/clinical/sub-P001/events.tsv"

        child.error("Could not read %s", private_path)

        assert (
            logging.getLogRecordFactory() is logger_module._protected_log_record_factory
        )
        assert private_path not in child_stream.getvalue()
        assert "sub-P001" not in child_stream.getvalue()
        assert "[REDACTED_PATH]" in child_stream.getvalue()
    finally:
        child_handler.close()
        if "child" in locals():
            child.removeHandler(child_handler)
        if "configured" in locals():
            for handler in configured.handlers:
                handler.close()
        logging.setLogRecordFactory(previous_factory)


def test_descendant_extra_metadata_is_sanitized_before_custom_handler_formats_it(
    product_logger,
) -> None:
    configured, _log_file = product_logger
    child = logging.getLogger(f"{configured.name}.child")
    child.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(private_context)s | %(message)s"))
    child.addHandler(handler)
    private_path = "/srv/clinical/sub-P001/events.tsv"

    try:
        child.error(
            "Import failed",
            extra={"private_context": {"path": private_path}},
        )
    finally:
        child.removeHandler(handler)
        handler.close()
        child.propagate = True

    rendered = stream.getvalue()
    assert private_path not in rendered
    assert "sub-P001" not in rendered
    assert "[REDACTED_PATH]" in rendered or "[UNSUPPORTED_VALUE]" in rendered


def test_logger_does_not_execute_hostile_argument_protocols(product_logger) -> None:
    class HostileMapping(Mapping):
        def __iter__(self):
            raise AssertionError("hostile Mapping.__iter__ executed")

        def __len__(self):
            raise AssertionError("hostile Mapping.__len__ executed")

        def __getitem__(self, _key):
            raise AssertionError("hostile Mapping.__getitem__ executed")

        def items(self):
            raise AssertionError("hostile Mapping.items executed")

    class HostilePath:
        def __fspath__(self):
            raise AssertionError("hostile PathLike.__fspath__ executed")

    class HostileError(RuntimeError):
        @property
        def args(self):
            raise AssertionError("hostile exception args executed")

    configured, log_file = product_logger
    configured.error("mapping=%s", HostileMapping())
    configured.error("path=%s", HostilePath())
    configured.exception("error", exc_info=HostileError())
    content = _contents(configured, log_file)
    assert content.count("[UNSUPPORTED_VALUE]") >= 2


def test_logger_does_not_execute_hostile_exception_metaclass(product_logger) -> None:
    class HostileMeta(type):
        def __getattribute__(cls, name: str) -> object:
            if name == "__name__":
                raise AssertionError("hostile exception metaclass name access executed")
            return super().__getattribute__(name)

    class HostileError(Exception, metaclass=HostileMeta):
        def __str__(self) -> str:
            raise AssertionError("hostile exception string protocol executed")

    configured, log_file = product_logger
    configured.error(
        "Unexpected boundary failure: %s",
        HostileError("/srv/Clinical Records/Mary Example"),
    )
    content = _contents(configured, log_file)
    assert "Mary Example" not in content
    assert "Exception" in content


def test_descendant_factory_failure_clears_message_and_metadata(
    product_logger,
    monkeypatch,
) -> None:
    configured, _log_file = product_logger
    child = logging.getLogger(f"{configured.name}.subject_id=Mary Example")
    child.propagate = False
    child_stream = io.StringIO()
    child_handler = logging.StreamHandler(child_stream)
    child_handler.setFormatter(
        logging.Formatter("%(pathname)s | %(name)s | %(message)s")
    )
    child.addHandler(child_handler)
    private_path = "/srv/clinical/sub-P001/events.tsv"
    monkeypatch.setattr(
        logger_module,
        "public_diagnostic_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("sanitizer unavailable")
        ),
    )

    try:
        child.error("Could not read %s", private_path)
    finally:
        child.removeHandler(child_handler)
        child_handler.close()
        child.propagate = True

    rendered = child_stream.getvalue()
    assert private_path not in rendered
    assert "Mary Example" not in rendered
    assert str(Path(__file__).resolve()) not in rendered
    assert "[DIAGNOSTIC_REDACTION_FAILED]" in rendered


@pytest.mark.parametrize(
    "file_logger", [{"disclosure": DiagnosticDisclosure.DETAILED}], indirect=True
)
def test_detailed_logger_requires_explicit_disclosure_and_strips_controls(
    file_logger,
):
    configured, log_file = file_logger
    private_path = "/srv/private/sub-P001/session.edf"

    assert configured.propagate is False
    configured.error(
        "Detailed failure for %s subject_id=Alice\r\nFORGED",
        private_path,
    )
    content = _contents(configured, log_file)

    assert private_path in content
    assert "subject_id=Alice" in content
    assert "FORGED" in content
    assert content.count("\n") == 1


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not Windows ACLs")
def test_logger_files_are_owner_only_by_default(file_logger):
    _configured, log_file = file_logger

    mode = stat.S_IMODE(os.stat(log_file).st_mode)

    assert mode == 0o600


def test_default_log_retention_is_bounded():
    assert LOG_MAX_BYTES == 5 * 1024 * 1024
    assert LOG_BACKUP_COUNT == 5
    assert LOG_SANITIZER_INPUT_BYTES <= 128 * 1024


def test_logger_prebounds_record_before_public_sanitizer(monkeypatch) -> None:
    sanitized_inputs: list[str] = []

    def capture_input(value, **_kwargs):
        sanitized_inputs.append(value)
        return value

    monkeypatch.setattr(logger_module, "public_diagnostic_text", capture_input)
    diagnostic_filter = DiagnosticRedactionFilter(DiagnosticDisclosure.PUBLIC)
    record = logging.LogRecord(
        name="PreboundLogger",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="subject_id=%s",
        args=("A" * (1024 * 1024),),
        exc_info=None,
    )

    assert diagnostic_filter.filter(record) is True
    assert sanitized_inputs
    assert any(value.startswith("subject_id=") for value in sanitized_inputs)
    assert all(
        len(value.encode("utf-8", errors="replace")) <= LOG_SANITIZER_INPUT_BYTES
        for value in sanitized_inputs
    )


def test_logger_postbounds_redaction_marker_expansion() -> None:
    private_path = '"/"'
    record = logging.LogRecord(
        name="ExpansionLogger",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=" ".join(private_path for _ in range(3_000)),
        args=(),
        exc_info=None,
    )

    assert DiagnosticRedactionFilter(DiagnosticDisclosure.PUBLIC).filter(record)
    assert private_path not in str(record.msg)
    assert len(str(record.msg).encode("utf-8")) <= LOG_SANITIZER_INPUT_BYTES
    assert "[TRUNCATED]" in str(record.msg)


def test_logger_does_not_materialize_untrusted_record_objects() -> None:
    class UntrustedValue:
        def __str__(self) -> str:
            raise AssertionError("Untrusted log values must not be stringified.")

        def __repr__(self) -> str:
            raise AssertionError("Untrusted log values must not be repr-rendered.")

    class UntrustedInt(int):
        def __str__(self) -> str:
            raise AssertionError("Primitive subclasses must not be stringified.")

        def __repr__(self) -> str:
            raise AssertionError("Primitive subclasses must not be repr-rendered.")

    diagnostic_filter = DiagnosticRedactionFilter(DiagnosticDisclosure.PUBLIC)
    for value in (UntrustedValue(), UntrustedInt(7)):
        record = logging.LogRecord(
            name="BoundedObjectLogger",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Unexpected value: %s",
            args=(value,),
            exc_info=None,
        )
        record.getMessage = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            AssertionError("Diagnostic filter must not call LogRecord.getMessage().")
        )

        assert diagnostic_filter.filter(record) is True
        assert "[UNSUPPORTED_VALUE]" in str(record.msg)


def _write_bounded_log(directory, *messages, formatter=None):
    path = Path(directory) / "bounded.log"
    handler = _small_log_handler(path)
    handler.setFormatter(formatter or logging.Formatter("%(message)s"))
    logger = logging.Logger("BoundedLogger", logging.INFO)
    logger.addHandler(handler)
    try:
        for message in messages:
            logger.info(message)
        handler.flush()
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert path.stat().st_size <= 80
    backup = path.with_suffix(".log.1")
    if backup.exists():
        assert backup.stat().st_size <= 80
    return backup


def test_single_oversized_record_cannot_exceed_handler_file_bound(tmp_path):
    _write_bounded_log(tmp_path, "x" * 1000)


@pytest.mark.parametrize(
    "formatter,message",
    [
        (logging.Formatter("%(message)s | %(message)s"), "é" * 100),
        (logging.Formatter("[%(levelname)s] %(message)s"), "🧠" * 100),
    ],
)
def test_bounded_handler_honors_utf8_limit_with_real_formatter(
    tmp_path,
    formatter,
    message,
):
    _write_bounded_log(tmp_path, message, formatter=formatter)


def test_bounded_handler_uses_encoded_size_across_multiple_records(tmp_path):
    backup = _write_bounded_log(tmp_path, "a" * 68, "🧠" * 3)
    assert backup.exists()


def test_setup_logger_replaces_a_handler_with_the_wrong_disclosure(tmp_path):
    log_file = os.path.join(tmp_path, "reconfigured.log")
    logger_name = f"ReconfiguredLogger_{uuid.uuid4()}"
    configured = setup_logger(
        name=logger_name,
        log_file=log_file,
        disclosure=DiagnosticDisclosure.DETAILED,
    )

    reconfigured = setup_logger(
        name=logger_name,
        log_file=log_file,
        disclosure=DiagnosticDisclosure.PUBLIC,
    )
    private_path = "/srv/private/sub-P001/session.edf"
    reconfigured.error("Could not read %s", private_path)
    for handler in reconfigured.handlers:
        handler.flush()

    content = Path(log_file).read_text(encoding="utf-8")
    matching_handlers = [
        handler
        for handler in reconfigured.handlers
        if isinstance(handler, SafeRotatingFileHandler)
        and handler.baseFilename == os.path.abspath(log_file)
    ]

    assert reconfigured is configured
    assert len(matching_handlers) == 1
    filters = [
        item
        for item in matching_handlers[0].filters
        if isinstance(item, DiagnosticRedactionFilter)
    ]
    assert len(filters) == 1
    assert filters[0].disclosure is DiagnosticDisclosure.PUBLIC
    assert private_path not in content
    assert "[REDACTED_PATH]" in content

    for handler in reconfigured.handlers:
        handler.close()


def test_setup_logger_removes_uncontrolled_handler_before_private_record(
    tmp_path,
):
    protected_log = os.path.join(tmp_path, "protected.log")
    uncontrolled_log = os.path.join(tmp_path, "uncontrolled.log")
    logger_name = f"UncontrolledHandlerLogger_{uuid.uuid4()}"
    configured = logging.getLogger(logger_name)
    uncontrolled_handler = logging.FileHandler(uncontrolled_log, encoding="utf-8")
    configured.addHandler(uncontrolled_handler)

    secured = setup_logger(name=logger_name, log_file=protected_log)
    private_path = "/srv/clinical/sub-P001/session.edf"
    secured.error("Could not read %s", private_path)
    for handler in secured.handlers:
        handler.flush()

    assert uncontrolled_handler not in secured.handlers
    assert Path(uncontrolled_log).read_text(encoding="utf-8") == ""
    protected = Path(protected_log).read_text(encoding="utf-8")
    assert private_path not in protected
    assert "[REDACTED_PATH]" in protected

    for handler in secured.handlers:
        handler.close()


@pytest.fixture
def small_file_logger(tmp_path):
    log_file = tmp_path / "rollover-failure.log"
    handler = _small_log_handler(log_file)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger(f"RolloverFailureLogger_{uuid.uuid4()}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield logger, handler, log_file
    finally:
        handler.close()
        logger.removeHandler(handler)


@pytest.mark.parametrize("failure", ["rotate", "permissions"])
def test_rollover_failure_disables_file_logging_instead_of_growing_unbounded(
    small_file_logger, monkeypatch, failure
):
    logger, handler, log_file = small_file_logger

    def denied(*_args):
        raise PermissionError(
            "rotation denied" if failure == "rotate" else "chmod denied"
        )

    if failure == "rotate":
        monkeypatch.setattr(handler, "rotate", denied)
    else:
        monkeypatch.setattr(logger_module, "_secure_log_family", denied)
    logger.info("x" * 100)
    size_after_failure = os.path.getsize(log_file)
    logger.info("y" * 100)

    assert handler.disabled_after_rollover_failure is True
    assert os.path.getsize(log_file) == size_after_failure


def test_log_size_probe_failure_disables_file_logging(
    small_file_logger,
    monkeypatch,
) -> None:
    configured, handler, log_file = small_file_logger

    monkeypatch.setattr(
        os.path,
        "getsize",
        lambda _path: (_ for _ in ()).throw(PermissionError("stat denied")),
    )
    for _ in range(10):
        configured.info("x" * 30)
    handler.flush()

    assert handler.disabled_after_rollover_failure is True
    assert log_file.stat().st_size <= 80


def test_existing_log_family_is_bounded_when_handler_opens(tmp_path) -> None:
    log_file = tmp_path / "legacy.log"
    log_file.write_bytes(b"a" * 200)
    Path(f"{log_file}.1").write_bytes(b"b" * 250)
    Path(f"{log_file}.2").write_bytes(b"c" * 300)
    Path(f"{log_file}.3").write_bytes(b"d" * 350)
    Path(f"{log_file}.99").write_bytes(b"e" * 400)

    handler = _small_log_handler(log_file, backups=2)
    handler.setFormatter(logging.Formatter("%(message)s"))

    assert log_file.stat().st_size <= 80
    assert Path(f"{log_file}.1").stat().st_size <= 80
    assert Path(f"{log_file}.2").stat().st_size <= 80
    assert not Path(f"{log_file}.3").exists()
    assert not Path(f"{log_file}.99").exists()
    if os.name != "nt":
        assert all(
            stat.S_IMODE(path.stat().st_mode) == 0o600
            for path in (log_file, Path(f"{log_file}.1"), Path(f"{log_file}.2"))
        )

    handler.close()


def test_idempotent_setup_rebounds_externally_oversized_active_and_backup(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(logger_module, "LOG_MAX_BYTES", 128)
    monkeypatch.setattr(logger_module, "LOG_BACKUP_COUNT", 2)
    log_file = tmp_path / "rebound.log"
    backup = Path(f"{log_file}.1")
    logger_name = f"ReboundLogger_{uuid.uuid4()}"
    configured = setup_logger(name=logger_name, log_file=str(log_file))

    log_file.write_bytes(b"a" * 300)
    backup.write_bytes(b"b" * 300)

    same = setup_logger(name=logger_name, log_file=str(log_file))

    assert same is configured
    assert log_file.stat().st_size <= 128
    assert backup.stat().st_size <= 128

    log_file.write_bytes(b"c" * 300)
    same.info("trigger bounded rollover")
    for handler in same.handlers:
        handler.flush()

    assert log_file.stat().st_size <= 128
    assert Path(f"{log_file}.1").stat().st_size <= 128
    for handler in same.handlers:
        handler.close()


def test_existing_legacy_log_family_is_purged_before_new_public_records(
    tmp_path,
) -> None:
    log_file = tmp_path / "legacy-private.log"
    backup = Path(f"{log_file}.1")
    private_values = (
        "/srv/clinical/sub-P001/events.tsv",
        "subject_id=Mary Example",
    )
    log_file.write_text(private_values[0], encoding="utf-8")
    backup.write_text(private_values[1], encoding="utf-8")

    configured = setup_logger(
        name=f"LegacyPrivacyMigrationLogger_{uuid.uuid4()}",
        log_file=str(log_file),
    )
    configured.info("Current import failed for %s", private_values[0])
    for handler in configured.handlers:
        handler.flush()

    family_content = "\n".join(
        path.read_text(encoding="utf-8") for path in (log_file, backup) if path.exists()
    )
    assert all(private_value not in family_content for private_value in private_values)
    assert "[REDACTED_PATH]" in family_content

    for handler in configured.handlers:
        handler.close()


@pytest.mark.parametrize(
    "marker_content", [b"forged" * 100, b"xbrainlab-public-diagnostics-v1\n"]
)
def test_privacy_marker_cannot_preserve_unsanitized_legacy_logs(
    tmp_path, marker_content
):
    path = tmp_path / "legacy.log"
    marker = path.with_name(f".{path.name}.privacy-v1")
    private_path = "/srv/clinical/sub-P001/events.tsv"
    path.write_text(private_path, encoding="utf-8")
    marker.write_bytes(marker_content)
    configured = setup_logger(name=f"MarkerLogger_{uuid.uuid4()}", log_file=str(path))
    try:
        content = _contents(configured, path)
        assert private_path not in content
        assert "sub-P001" not in content
        assert marker.read_bytes() == b"xbrainlab-public-diagnostics-v1\n"
        if marker_content == marker.read_bytes():
            assert "[REDACTED_PATH]" in content
    finally:
        for handler in configured.handlers:
            handler.close()


def test_existing_log_family_removes_noncanonical_and_excess_numeric_backups(
    tmp_path,
) -> None:
    log_file = tmp_path / "legacy-numeric.log"
    log_file.write_bytes(b"a" * 200)
    Path(f"{log_file}.1").write_bytes(b"b" * 200)
    Path(f"{log_file}.01").write_bytes(b"c" * 200)
    Path(f"{log_file}.0002").write_bytes(b"d" * 200)
    Path(f"{log_file}.3").write_bytes(b"e" * 200)
    # Exceed a machine-sized index while keeping the fixture within Windows MAX_PATH.
    huge_backup = Path(f"{log_file}.{2**128}")
    huge_backup.write_bytes(b"f" * 200)

    handler = _small_log_handler(log_file, backups=2)

    retained = [log_file, Path(f"{log_file}.1"), Path(f"{log_file}.2")]
    assert not Path(f"{log_file}.01").exists()
    assert not Path(f"{log_file}.0002").exists()
    assert not Path(f"{log_file}.3").exists()
    assert not huge_backup.exists()
    assert sum(path.stat().st_size for path in retained if path.exists()) <= 240

    handler.close()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX no-follow semantics")
def test_active_log_symlink_fails_closed_without_touching_target(tmp_path) -> None:
    target = tmp_path / "outside.log"
    target.write_bytes(b"private" * 50)
    original = target.read_bytes()
    log_file = tmp_path / "active.log"
    log_file.symlink_to(target)

    with pytest.raises(OSError):
        _small_log_handler(log_file)

    assert log_file.is_symlink()
    assert target.read_bytes() == original


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX hard-link semantics")
def test_active_log_hard_link_fails_closed_without_touching_target(
    tmp_path,
) -> None:
    target = tmp_path / "outside-hard-link.log"
    target.write_bytes(b"private" * 50)
    target.chmod(0o640)
    original = target.read_bytes()
    original_mode = target.stat().st_mode
    log_file = tmp_path / "active-hard-link.log"
    os.link(target, log_file)

    with pytest.raises(OSError, match=r"regular file without links"):
        _small_log_handler(log_file)

    assert target.read_bytes() == original
    assert target.stat().st_mode == original_mode
    assert target.stat().st_nlink == 2


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX no-follow semantics")
def test_symlinked_parent_log_directory_fails_closed(tmp_path) -> None:
    target = tmp_path / "real-directory"
    target.mkdir()
    linked_directory = tmp_path / "linked-directory"
    linked_directory.symlink_to(target, target_is_directory=True)

    with pytest.raises(OSError, match=r"directory.*links|symlink"):
        _small_log_handler(linked_directory / "app.log")

    assert not (target / "app.log").exists()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not Windows ACLs")
def test_log_descriptor_rejects_ineffective_owner_only_mode(
    tmp_path,
    monkeypatch,
) -> None:
    log_file = tmp_path / "mode-not-enforced.log"
    log_file.write_text("", encoding="utf-8")
    log_file.chmod(0o666)
    monkeypatch.setattr(secure_log_storage.os, "fchmod", lambda *_args: None)

    with pytest.raises(OSError, match="owner-only"):
        logger_module._open_regular_log_descriptor(
            str(log_file),
            os.O_APPEND | os.O_WRONLY,
        )


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX no-follow semantics")
def test_backup_log_symlink_disables_handler_without_touching_target(
    tmp_path,
) -> None:
    target = tmp_path / "outside-backup.log"
    target.write_bytes(b"private" * 50)
    original = target.read_bytes()
    log_file = tmp_path / "active-backup.log"
    log_file.write_bytes(b"active")
    Path(f"{log_file}.1").symlink_to(target)

    handler = _small_log_handler(log_file)

    assert handler.disabled_after_rollover_failure is True
    assert Path(f"{log_file}.1").is_symlink()
    assert target.read_bytes() == original
    handler.close()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="requires POSIX hard-link semantics")
def test_backup_log_hard_link_fails_closed_without_touching_target(
    tmp_path,
) -> None:
    target = tmp_path / "outside-backup-hard-link.log"
    target.write_bytes(b"private" * 50)
    target.chmod(0o640)
    original = target.read_bytes()
    original_mode = target.stat().st_mode
    log_file = tmp_path / "active-backup-hard-link.log"
    log_file.write_bytes(b"active")
    os.link(target, Path(f"{log_file}.1"))

    with pytest.raises(OSError, match=r"regular file without links"):
        _small_log_handler(log_file)

    assert target.read_bytes() == original
    assert target.stat().st_mode == original_mode
    assert target.stat().st_nlink == 2


@pytest.mark.parametrize(
    "file_logger", [{"disclosure": d} for d in DiagnosticDisclosure], indirect=True
)
@pytest.mark.parametrize(
    ("message", "secrets"),
    [
        ("pass\x1b[31mword=topsecret; retry.", ("topsecret",)),
        (
            "pass\x00word=nul-secret; pass\tword=tab-secret; "
            'Dige\x00st username="alice", response="deadbeef". Retry.',
            ("nul-secret", "tab-secret", "alice", "deadbeef"),
        ),
    ],
)
def test_logger_redacts_obfuscated_secrets_in_all_modes(file_logger, message, secrets):
    logger, path = file_logger
    logger.error(message)
    content = _contents(logger, path)
    for secret in secrets:
        assert secret not in content
    assert "[REDACTED_SECRET]" in content


def test_forged_log_record_disclosure_marker_cannot_skip_redaction(
    file_logger,
) -> None:
    configured, log_file = file_logger
    private_path = "/srv/private/sub-P001/events.tsv"

    configured.error(
        "password=forged-secret; subject_id=Forged Subject; %s",
        private_path,
        extra={"_xbrainlab_diagnostic_disclosure": "public"},
    )
    content = _contents(configured, log_file)

    for private_value in ("forged-secret", "Forged Subject", private_path, "sub-P001"):
        assert private_value not in content
    assert "[REDACTED_SECRET]" in content
    assert "[REDACTED_PATH]" in content
    assert "[SUBJECT_REF:" in content


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not Windows ACLs")
def test_rotated_log_files_are_owner_only(tmp_path):
    log_file = os.path.join(tmp_path, "rotated-mode.log")
    handler = SafeRotatingFileHandler(
        log_file,
        maxBytes=40,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger(f"RotatedModeLogger_{uuid.uuid4()}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)

    logger.info("a" * 30)
    logger.info("b" * 30)
    logger.info("c" * 30)
    handler.flush()

    paths = [Path(log_file), Path(f"{log_file}.1"), Path(f"{log_file}.2")]
    assert all(path.exists() for path in paths)
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)

    handler.close()
    logger.removeHandler(handler)


def _raise_private_os_error(private_path: str) -> None:
    raise OSError(f"Could not open {private_path}\r\nFORGED subject_id=Alice")
