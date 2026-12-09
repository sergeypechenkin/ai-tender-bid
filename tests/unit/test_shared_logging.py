from __future__ import annotations

import io
import json
import logging
import traceback
from collections.abc import Iterator

import pytest

from src.shared.safe_logging import REDACTED, configure_logging, get_logger, sanitize_fields

SECRET = "CONFIDENTIAL clause text 42"


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    buf = io.StringIO()
    handler = configure_logging(logging.DEBUG, stream=buf)
    yield buf
    logging.getLogger().removeHandler(handler)


def test_content_fields_never_reach_output(stream: io.StringIO) -> None:
    log = get_logger("test")
    log.info(
        "step.done",
        job_id="job-1",
        count=3,
        value=SECRET,
        quote=SECRET,
        prompt=SECRET,
        completion=SECRET,
        error_type=SECRET,  # allowed key, but free text is redacted
    )
    log.error(f"failed: {SECRET}")  # free text in the event name
    logging.getLogger("third.party").warning("leak: %s", SECRET)
    try:
        raise ValueError(SECRET)
    except ValueError:
        logging.getLogger("third.party").exception("boom")

    out = stream.getvalue()
    assert "CONFIDENTIAL" not in out and SECRET not in out
    records = [json.loads(line) for line in out.splitlines()]
    first = records[0]
    assert first["job_id"] == "job-1" and first["count"] == 3
    assert first["dropped_fields"] == 4 and first["error_type"] == REDACTED
    assert records[1]["event"] == "invalid_event"
    assert all(r["event"] == "unstructured_log_suppressed" for r in records[2:])


def test_non_scalar_values_are_redacted() -> None:
    assert sanitize_fields({"step": ["a", "b"], "job_id": {"x": 1}}) == {
        "step": REDACTED,
        "job_id": REDACTED,
    }
    assert sanitize_fields({"duration_ms": 1.5, "attempt": 2}) == {"duration_ms": 1.5, "attempt": 2}


class RecordingHandler(logging.Handler):
    """Stands in for any raw sink: a pre-existing handler or the Azure Monitor log exporter."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        attrs = {k: v for k, v in record.__dict__.items() if k not in {"args"}}
        self.seen.append(
            record.getMessage()
            + repr(attrs)
            + "".join(traceback.format_exception(*record.exc_info) if record.exc_info else [])
            + str(record.exc_text)
            + str(record.stack_info)
        )


@pytest.fixture
def raw_sinks() -> Iterator[tuple[RecordingHandler, RecordingHandler]]:
    existing, exporter = RecordingHandler(), RecordingHandler()
    root, tra = logging.getLogger(), logging.getLogger("tra")
    root.addHandler(existing)  # added before configure_logging, like a pre-existing handler
    tra.addHandler(exporter)  # where the Azure Monitor handler attaches
    old_factory = logging.getLogRecordFactory()
    old_level = root.level
    configure_logging(logging.DEBUG, stream=io.StringIO())
    yield existing, exporter
    logging.setLogRecordFactory(old_factory)
    root.setLevel(old_level)
    root.removeHandler(existing)
    tra.removeHandler(exporter)
    for h in [h for h in root.handlers if getattr(h, "_tra_safe", False)]:
        root.removeHandler(h)


def test_raw_handlers_and_exporter_never_receive_content(
    raw_sinks: tuple[RecordingHandler, RecordingHandler],
) -> None:
    secret = "SYNTHETIC-SECRET-clause-77"
    tra_log = logging.getLogger("tra.unstructured")
    tra_log.info("raw message %s", secret)
    tra_log.error(f"f-string {secret}")
    tra_log.warning("with stack", stack_info=True)
    try:
        raise ValueError(secret)
    except ValueError:
        tra_log.exception("failed %s", secret)
        logging.getLogger("other.lib").exception("oops")
    logging.getLogger("other.lib").error("url https://x/?q=%s", secret)
    tra_log.info("with extra", extra={"document_text": secret, "safe_fields": {"job_id": secret}})
    get_logger("ok").info("step.done", job_id="job-9", value=secret)

    for sink in raw_sinks:
        joined = "\n".join(sink.seen)
        assert secret not in joined
        assert "ValueError" not in joined and "Traceback" not in joined
        assert "job-9" in joined  # allow-listed fields still flow
    assert "unstructured_log_suppressed" in raw_sinks[1].seen[0]
