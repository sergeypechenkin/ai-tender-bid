"""Content-filter rejections (ORC-05): one shared split-and-retry for every model-calling step.

A model request whose prompt trips the service content filter fails with HTTP 400 and error code
``content_filter`` (the OpenAI SDK raises ``BadRequestError`` with ``status_code=400`` and
``code="content_filter"``). The filter is working as intended and is never weakened or bypassed;
the pipeline only stops sending the passage that was rejected.

``call_excluding`` sends the passages together. On a rejection it first checks that the
instructions alone are accepted (otherwise there is nothing to exclude and the error propagates),
then halves the passages and retries each half, recursively, until a passage rejected on its own
is excluded. Excluded passages are returned as ``ExcludedPassage`` (document and location only,
never text) so callers can report them and never use them: no value may come from one.

Rejected text is never logged or stored; logs carry counts, ``error_code`` and ``http_status``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from src.shared.safe_logging import get_logger

CONTENT_FILTER_CODE = "content_filter"

log = get_logger("tra.shared.content_filter")


def http_status(exc: BaseException) -> int | None:
    """HTTP status of an SDK error (never its message, which may quote content)."""
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def error_code(exc: BaseException) -> str | None:
    """Service error code such as `content_filter` (OpenAI or Azure SDK); None if absent."""
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(getattr(exc, "error", None), "code", None)
    return code if isinstance(code, str) else None


def is_content_filter_error(exc: BaseException) -> bool:
    return http_status(exc) == 400 and error_code(exc) == CONTENT_FILTER_CODE


@dataclass(frozen=True)
class ExcludedPassage:
    """Where an excluded passage lives. Deliberately carries no text."""

    document: str
    page: int | None = None
    locator: str | None = None
    file_id: str | None = None
    catalog: bool = False  # a Manufacturer catalog passage, not part of the tender package

    @property
    def location(self) -> str:
        bits = ([f"page {self.page}"] if self.page is not None else []) + (
            [self.locator] if self.locator else []
        )
        return ", ".join(bits) or "location unknown"


@dataclass
class FilteredRun[P, R]:
    results: list[R]  # one per accepted request, in passage order
    excluded: list[P]  # rejected on their own, in passage order


async def call_excluding[P, R](
    passages: Sequence[P],
    call: Callable[[Sequence[P]], Awaitable[R]],
    *,
    max_calls: int,
) -> FilteredRun[P, R]:
    """Run ``call(passages)``; on a content-filter rejection split the passages to find the culprit.

    ``call`` must record its own token usage (the instruction-only check is a real model call
    whose result is discarded) and must accept an empty passage list. Any other error propagates
    unchanged. The error also propagates when the instructions alone are rejected, or when more
    than ``max_calls`` requests would be needed.
    """
    results: list[R] = []
    excluded: list[P] = []
    calls = 0
    checked_instructions = False
    last_rejection: Exception | None = None

    async def attempt(batch: Sequence[P]) -> None:
        nonlocal calls, checked_instructions, last_rejection
        if last_rejection is not None and calls >= max_calls:
            raise last_rejection  # the budget is a hard cap, siblings included
        calls += 1
        try:
            results.append(await call(batch))
            return
        except Exception as exc:
            if not is_content_filter_error(exc):
                raise
            rejection = last_rejection = exc
        log.warning(
            "content_filter.rejected",
            count=len(batch),
            http_status=http_status(rejection),
            error_code=error_code(rejection),
        )
        if not batch:
            raise rejection
        if not checked_instructions:
            if calls >= max_calls:
                raise rejection
            checked_instructions = True
            calls += 1
            await call([])  # raises when the instructions alone are rejected
        if len(batch) == 1:
            excluded.append(batch[0])
            return
        middle = len(batch) // 2
        await attempt(batch[:middle])
        await attempt(batch[middle:])

    await attempt(list(passages))
    if excluded:
        log.warning("content_filter.passages_excluded", count=len(excluded))
    return FilteredRun(results, excluded)
