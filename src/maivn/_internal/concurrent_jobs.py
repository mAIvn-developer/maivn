"""The run-start refusal the SDK waits out: too many runs in progress at once.

Unlike a plan limit (an allowance used up for the period), this one clears as
soon as one of the organization's runs ends. The refused start admitted
nothing, so sending the same request again cannot start a second run. The SDK
therefore waits the time the platform asks for and tries again, within one wait
budget, and raises `ConcurrentJobsLimitError` when the budget is spent.

Not a subclass of `PlanLimitExceededError`: every retry predicate asks
`is_plan_limit_error` to decide "never retry", and this refusal must stay
retryable.

3.10-compatible on purpose (SDK floor).
"""

from __future__ import annotations

from typing import Any, Final, cast

from maivn._internal.errors import MaivnHTTPError

__all__ = [
    'CONCURRENT_JOBS_ERROR_CODE',
    'DEFAULT_CONCURRENT_JOBS_WAIT_SECONDS',
    'MAX_CONCURRENT_JOBS_WAIT_SECONDS',
    'ConcurrentJobsLimitError',
    'concurrent_jobs_wait',
]

CONCURRENT_JOBS_ERROR_CODE: Final = 'concurrent_jobs_limit_reached'
DEFAULT_CONCURRENT_JOBS_WAIT_SECONDS: Final = 60.0
MAX_CONCURRENT_JOBS_WAIT_SECONDS: Final = 600.0

_DEFAULT_WAIT: Final = 5
_MIN_WAIT: Final = 1
_MAX_WAIT: Final = 30


class ConcurrentJobsLimitError(MaivnHTTPError):
    """Raised when a run start is refused because too many runs are in progress.

    The SDK has already waited and retried for up to the client's
    ``concurrent_jobs_wait_seconds`` before raising it. ``in_progress``,
    ``limit`` and ``plan`` come from the platform's answer and are ``None``
    when it did not say; ``retry_after`` is the wait it asked for.
    """

    def __init__(  # noqa: PLR0913 - one keyword per envelope member.
        self,
        *,
        status_code: int,
        reason: str,
        code: str | None = None,
        detail: Any | None = None,
        fields: list[dict[str, str]] | None = None,
        retry_after: int | None = None,
    ) -> None:
        """Create the refusal, reading the counts and plan out of the detail."""
        context: dict[str, object] = (
            cast('dict[str, object]', detail) if isinstance(detail, dict) else {}
        )
        self.in_progress = _count(context.get('in_progress'))
        self.limit = _count(context.get('limit'))
        plan = context.get('plan')
        self.plan = plan if isinstance(plan, str) and plan else None
        super().__init__(
            status_code=status_code,
            reason=reason,
            code=code,
            detail=cast('Any', detail),
            fields=fields,
            retry_after=retry_after,
        )


def concurrent_jobs_wait(error: ConcurrentJobsLimitError) -> int:
    """Return the seconds to wait before resending: the platform's ask, else 5, in 1..30."""
    wait = error.retry_after if error.retry_after is not None else _DEFAULT_WAIT
    return min(max(wait, _MIN_WAIT), _MAX_WAIT)


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
