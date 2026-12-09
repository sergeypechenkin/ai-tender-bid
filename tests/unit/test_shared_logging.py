from __future__ import annotations

import io
import json
import logging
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
