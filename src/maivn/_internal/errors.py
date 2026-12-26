"""SDK exception hierarchy."""

from __future__ import annotations

from typing import Any, cast


class MaivnSDKError(Exception):
    """Base class for SDK-owned failures.

    Terminal invocation failures retain public identifiers so callers can query
    the failed session's audit and usage without replaying the invocation.
    Failures before session creation leave both identifiers unset.
    """

    session_id: str | None = None
    root_event_id: str | None = None
    error_code: str | None = None
    correlation: dict[str, str | int] | None = None


class ConfigurationError(MaivnSDKError):
    """Raised when SDK configuration is incomplete or invalid."""


class MissingCredentialError(ConfigurationError):
    """No configured source supplies a credential; distinct from an unreadable source."""


class AsyncContextError(MaivnSDKError):
    """Raised when a sync facade is called from an active event loop."""


class ResourceRegistrationError(MaivnSDKError):
    """Raised when a declared scope resource cannot be registered or bound."""


class DurableBoundaryRefusedError(MaivnSDKError):
    """Raised when the platform's durable privacy boundary refused the run.

    Terminal by nature: the run ended because a payload on its way to the durable log
    still carried a private value in some form. `refused_path` names WHERE - a
    projection name and a field path, value-free by construction at the boundary that
    produced it - so a caller can act on it without the value ever travelling.

    A subclass of `MaivnSDKError` on purpose: every existing handler keeps working, and
    a surface that wants to say something better than the raw code (Studio does) can
    classify by TYPE instead of matching on message text.
    """

    def __init__(self, detail: str, *, refused_path: str | None = None) -> None:
        """Create the boundary refusal, carrying the structural path if one was sent."""
        self.refused_path = refused_path
        super().__init__(detail)


class ToolBlockedError(MaivnSDKError):
    """Raise from a ``before_execute`` hook to refuse one tool call.

    The tool does not run. The model receives a refusal for that call with the
    code ``tool_blocked_by_hook`` and this reason, and the run continues. The
    reason is plain text written for the model and kept with the run, so it must
    not contain private values. When the call could carry private data (run
    private data, a private-data dependency or a private workspace) it is
    replaced with fixed text, because the hook sees resolved values.

    Only a hook that runs around a single local tool call can block: per-tool
    hooks and scope hooks in ``hook_execution_mode='tool'``. Raised anywhere
    else (an ``after_execute`` hook, a ``'scope'`` or swarm ``'agent'`` mode
    hook, or the tool body itself) it is handled like any other exception.
    """

    def __init__(self, reason: str) -> None:
        """Create the refusal; ``reason`` must be non-blank plain text."""
        if not isinstance(reason, str):  # pyright: ignore[reportUnnecessaryIsInstance] - runtime guard.
            message = 'ToolBlockedError reason must be a string'
            raise TypeError(message)
        cleaned = reason.strip()
        if not cleaned:
            message = 'ToolBlockedError reason must not be blank'
            raise ValueError(message)
        self.reason = cleaned
        super().__init__(cleaned)


class RunRefusedError(MaivnSDKError):
    """Raise from a tool when the person it asked said no.

    The call fails with the code ``tool_refused_by_person``, and the run continues,
    so the model can answer. A model that calls the tool gets the code, not the
    reason; a swarm member whose input the tool provides does see the reason. The
    answer stays in the run's history and is not delivered, unless a later call to
    this tool succeeds or, when this is not a final tool, a later call to the
    agent's final tool does. A final tool the run is forced to call, or that the
    platform runs by itself, does not count. A tool that returns a result instead
    counts as successful.

    The reason is plain text for your own code, such as an ``after_execute`` hook,
    and must not contain private values. A ``before_execute`` hook refuses a call with
    :class:`ToolBlockedError` instead.
    """

    sdk_error_code = 'tool_refused_by_person'

    def __init__(self, reason: str) -> None:
        """Create the refusal; ``reason`` must be non-blank plain text."""
        if not isinstance(reason, str):  # pyright: ignore[reportUnnecessaryIsInstance] - runtime guard.
            message = 'RunRefusedError reason must be a string'
            raise TypeError(message)
        cleaned = reason.strip()
        if not cleaned:
            message = 'RunRefusedError reason must not be blank'
            raise ValueError(message)
        self.reason = cleaned
        super().__init__(cleaned)


class MaivnHTTPError(MaivnSDKError):
    """Raised for typed non-2xx mAIvn API responses.

    Every API error reply is one envelope: `detail` (the message, kept here as
    `reason`), `code`, and optionally `fields` (request fields that failed
    validation), `retry_after` (seconds) and `context` (code-specific data,
    kept here as `detail`).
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
        """Create an HTTP error."""
        self.status_code = status_code
        self.code = code
        self.error_code = code
        self.reason = reason
        self.detail = detail
        self.fields = list(fields or [])
        self.retry_after = retry_after
        message = f'mAIvn API returned {status_code}: {reason}'
        diagnostics = [_field_diagnostic(field) for field in self.fields]
        diagnostics = [diagnostic for diagnostic in diagnostics if diagnostic]
        if diagnostics:
            message += ' - ' + '; '.join(diagnostics)
        super().__init__(message)


HOSTED_JOB_LOCAL_TOOLS_ERROR_CODE = 'hosted_job_local_tools_unsupported'


class HostedJobLocalToolsError(MaivnHTTPError):
    """Raised when a hosted job was refused because it would need SDK-local tools.

    A hosted job runs entirely on the platform, after this process may have
    exited, so Python tools that run in this process cannot be part of it.
    ``tool_names`` lists the tools the platform named, when it named them.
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
        """Create the refusal, reading the tool names out of the detail."""
        context = cast('dict[str, object]', detail) if isinstance(detail, dict) else {}
        raw = context.get('tools', context.get('tool_names'))
        names = cast('list[object]', raw) if isinstance(raw, list) else []
        self.tool_names: tuple[str, ...] = tuple(name for name in names if isinstance(name, str))
        guidance = (
            'Hosted jobs run on the platform without this process, so SDK-local Python '
            'tools cannot run in them. Use a registered agent whose tools are hosted '
            '(MCP or platform tools), or run the agent with invoke() instead.'
        )
        super().__init__(
            status_code=status_code,
            reason=f'{reason} - {guidance}',
            code=code,
            detail=cast('object', detail),
            fields=fields,
            retry_after=retry_after,
        )


def _field_diagnostic(field: object) -> str:
    if not isinstance(field, dict):
        return ''
    entry = cast('dict[str, object]', field)
    text = entry.get('message')
    if not isinstance(text, str) or not text:
        return ''
    name = entry.get('field')
    return f'{name}: {text}' if isinstance(name, str) and name else text


__all__ = [
    'AsyncContextError',
    'ConfigurationError',
    'DurableBoundaryRefusedError',
    'HostedJobLocalToolsError',
    'MaivnHTTPError',
    'MaivnSDKError',
    'ResourceRegistrationError',
    'RunRefusedError',
    'ToolBlockedError',
]
