# ruff: noqa: PLR0913 - the wide signatures here are public SDK entry points; collapsing them into a config object would break callers.
"""V1-compatible invocation helpers shared by Agent and Swarm."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Literal, TypeAlias, cast, get_type_hints

from pydantic import BaseModel, ValidationError

from maivn._internal.api.async_stream import close_async_iterator
from maivn._internal.concurrency import ordered_map, threaded_map
from maivn._internal.models import InvokeResponse, StreamEvent, ToolMetadata
from maivn._internal.removed_settings import REMOVED_CALL_SETTINGS, refuse_removed_keywords
from maivn._internal.stream_response import (
    StreamResponse,
    mapping_value,
    raise_for_terminal_error,
    response_from_async_events,
)

if TYPE_CHECKING:
    from maivn._internal.compat.options import (
        ModelConfig,
        SystemToolsConfig,
    )
    from maivn._internal.decisions.flow import DecisionInvocationBuilder
    from maivn._internal.decisions.flow_models import DecisionQuestion
    from maivn._internal.decisions.gates import DecisionRequirement
    from maivn._internal.decisions.runtime import DecisionClient
    from maivn._internal.models import RunOptions

EventPayloadSink: TypeAlias = Callable[[dict[str, object]], None]

# Keep the historical helper available to SDK diagnostic consumers.
_raise_for_terminal_error = raise_for_terminal_error

# Shared default bound for ``batch()`` and ``abatch()`` when ``max_concurrency``
# is None: the ThreadPoolExecutor default, capped at the input count per call.
DEFAULT_BATCH_CONCURRENCY = min(32, (os.cpu_count() or 1) + 4)


class StructuredOutputInvocationBuilder:
    """Bound invocable that validates the final response against a Pydantic model."""

    def __init__(self, scope: object, model: type[BaseModel]) -> None:
        """Create a structured-output invocable bound to one scope."""
        self._scope = scope
        self._model = model

    def decide(
        self,
        name: str,
        *,
        client: DecisionClient,
        questions: Mapping[str, DecisionQuestion],
        at: Literal['before', 'after'] = 'before',
        require: DecisionRequirement | None = None,
        max_concurrency: int = 4,
        native_batch: bool = False,
    ) -> DecisionInvocationBuilder:
        """Declare optional decisions around an invocation without executing them."""
        from maivn._internal.decisions.flow import (  # noqa: PLC0415 - avoid initialization cycles.
            DecisionInvocationBuilder,
        )

        return DecisionInvocationBuilder(self, client, _output_model=self._model).decide(
            name,
            questions=questions,
            at=at,
            require=require,
            max_concurrency=max_concurrency,
            native_batch=native_batch,
        )

    def allow_followup_questions(self, **kwargs: object) -> StructuredOutputInvocationBuilder:
        """Retain output validation while configuring the underlying follow-up policy."""
        configure = _scope_method(self._scope, 'allow_followup_questions')
        scope = configure(**kwargs)
        return StructuredOutputInvocationBuilder(scope, self._model)

    @refuse_removed_keywords('structured_output(...).invoke()', REMOVED_CALL_SETTINGS)
    def invoke(
        self,
        messages: object,
        *,
        force_final_tool: bool = False,
        targeted_tools: list[str] | None = None,
        thread_id: str | None = None,
        verbose: bool = False,
        reasoning: str | None = None,
        memory_config: object | None = None,
        allow_private_in_system_tools: bool | None = None,
        model: str | ModelConfig | None = None,
        system_tools_config: SystemToolsConfig | Mapping[str, object] | None = None,
        max_cycles: int | None = None,
        stream_response: bool = False,
        options: RunOptions | None = None,
        origin: str | None = None,
    ) -> InvokeResponse:
        """Invoke the bound scope and coerce the response result to the requested model."""
        invoke = cast('Callable[..., InvokeResponse]', _scope_method(self._scope, 'invoke'))
        return invoke(
            messages,
            force_final_tool=force_final_tool,
            targeted_tools=targeted_tools,
            structured_output=self._model,
            thread_id=thread_id,
            verbose=verbose,
            reasoning=reasoning,
            memory_config=memory_config,
            allow_private_in_system_tools=allow_private_in_system_tools,
            model=model,
            system_tools_config=system_tools_config,
            max_cycles=max_cycles,
            stream_response=stream_response,
            options=options,
            origin=origin,
        )

    @refuse_removed_keywords('structured_output(...).ainvoke()', REMOVED_CALL_SETTINGS)
    async def ainvoke(
        self,
        messages: object,
        *,
        force_final_tool: bool = False,
        targeted_tools: list[str] | None = None,
        thread_id: str | None = None,
        verbose: bool = False,
        reasoning: str | None = None,
        memory_config: object | None = None,
        allow_private_in_system_tools: bool | None = None,
        model: str | ModelConfig | None = None,
        system_tools_config: SystemToolsConfig | Mapping[str, object] | None = None,
        max_cycles: int | None = None,
        stream_response: bool = False,
        options: RunOptions | None = None,
        origin: str | None = None,
    ) -> InvokeResponse:
        """Asynchronously invoke the bound scope and coerce the structured result."""
        ainvoke = cast(
            'Callable[..., Awaitable[InvokeResponse]]',
            _scope_method(self._scope, 'ainvoke'),
        )
        return await ainvoke(
            messages,
            force_final_tool=force_final_tool,
            targeted_tools=targeted_tools,
            structured_output=self._model,
            thread_id=thread_id,
            verbose=verbose,
            reasoning=reasoning,
            memory_config=memory_config,
            allow_private_in_system_tools=allow_private_in_system_tools,
            model=model,
            system_tools_config=system_tools_config,
            max_cycles=max_cycles,
            stream_response=stream_response,
            options=options,
            origin=origin,
        )

    def stream(self, messages: object, **kwargs: object) -> Iterator[StreamEvent]:
        """Stream the bound scope while retaining its structured-output contract."""
        stream = cast('Callable[..., Iterator[StreamEvent]]', _scope_method(self._scope, 'stream'))
        return stream(messages, structured_output=self._model, **kwargs)

    async def astream(
        self,
        messages: object,
        **kwargs: object,
    ) -> AsyncIterator[StreamEvent]:
        """Asynchronously stream the bound structured-output scope."""
        astream = cast(
            'Callable[..., AsyncIterator[StreamEvent]]',
            _scope_method(self._scope, 'astream'),
        )
        events = astream(messages, structured_output=self._model, **kwargs)
        try:
            async for event in events:
                yield event
        finally:
            await close_async_iterator(events)


class EventInvocationBuilder:
    """Bound invocable that routes v2 stream events through v1-style filters."""

    def __init__(
        self,
        scope: object,
        *,
        include: Iterable[str] | str | None = None,
        exclude: Iterable[str] | str | None = None,
        on_event: EventPayloadSink | None = None,
        auto_verbose: bool = False,
    ) -> None:
        """Create an event-routing invocation builder bound to one scope."""
        self._scope = scope
        self._include = _string_filter(include)
        self._exclude = _string_filter(exclude)
        self._on_event = on_event
        self._auto_verbose = auto_verbose

    def decide(
        self,
        name: str,
        *,
        client: DecisionClient,
        questions: Mapping[str, DecisionQuestion],
        at: Literal['before', 'after'] = 'before',
        require: DecisionRequirement | None = None,
        max_concurrency: int = 4,
        native_batch: bool = False,
    ) -> DecisionInvocationBuilder:
        """Declare optional decisions around an invocation without executing them."""
        from maivn._internal.decisions.flow import (  # noqa: PLC0415 - avoid initialization cycles.
            DecisionInvocationBuilder,
        )

        return DecisionInvocationBuilder(self, client).decide(
            name,
            questions=questions,
            at=at,
            require=require,
            max_concurrency=max_concurrency,
            native_batch=native_batch,
        )

    def allow_followup_questions(self, **kwargs: object) -> EventInvocationBuilder:
        """Retain event routing while configuring the underlying follow-up policy."""
        configure = _scope_method(self._scope, 'allow_followup_questions')
        scope = configure(**kwargs)
        return EventInvocationBuilder(
            scope,
            include=self._include,
            exclude=self._exclude,
            on_event=self._on_event,
            auto_verbose=self._auto_verbose,
        )

    def invoke(self, *args: object, **kwargs: object) -> InvokeResponse:
        """Invoke by consuming the scope's stream and projecting the final event."""
        return response_from_stream_events(self.stream(*args, **kwargs))

    async def ainvoke(self, *args: object, **kwargs: object) -> InvokeResponse:
        """Asynchronously invoke by consuming the scope's async stream."""
        if not callable(getattr(self._scope, 'astream', None)):
            return await asyncio.to_thread(self.invoke, *args, **kwargs)
        return await response_from_async_events(self.astream(*args, **kwargs))

    def stream(self, *args: object, **kwargs: object) -> Iterator[StreamEvent]:
        """Stream events while routing matching event payloads to ``on_event``."""
        stream = cast('Callable[..., Iterable[StreamEvent]]', _scope_method(self._scope, 'stream'))
        for event in stream(*args, **self._prepare_call_kwargs(kwargs)):
            self._route_event(event)
            yield event

    async def astream(self, *args: object, **kwargs: object) -> AsyncIterator[StreamEvent]:
        """Asynchronously stream events while routing matching payloads."""
        method = getattr(self._scope, 'astream', None)
        if callable(method):
            astream = cast('Callable[..., AsyncIterator[StreamEvent]]', method)
            events = astream(*args, **self._prepare_call_kwargs(kwargs))
            try:
                async for event in events:
                    self._route_event(event)
                    yield event
            finally:
                await close_async_iterator(events)
            return

        events = await asyncio.to_thread(lambda: list(self.stream(*args, **kwargs)))
        for event in events:
            yield event

    def _prepare_call_kwargs(self, kwargs: Mapping[str, object]) -> dict[str, object]:
        call_kwargs = dict(kwargs)
        if self._auto_verbose and 'verbose' not in call_kwargs:
            call_kwargs['verbose'] = True
        return call_kwargs

    def _route_event(self, event: StreamEvent) -> None:
        if self._on_event is None or not self._matches(event):
            return
        self._on_event(_event_payload(event))

    def _matches(self, event: StreamEvent) -> bool:
        categories = _event_categories(event)
        if self._include is not None and not categories.intersection(self._include):
            return False
        return self._exclude is None or not categories.intersection(self._exclude)


def final_tool_result_model(tools: Iterable[object]) -> type[BaseModel] | None:
    """Return the one Pydantic model the final tool(s) in ``tools`` produce, if unambiguous.

    A final tool registered from a ``BaseModel`` class contributes that class; a
    final tool function contributes its ``BaseModel`` return annotation. When the
    tools name no model, or more than one distinct model, return None so the
    caller does not guess.
    """
    models: set[type[BaseModel]] = set()
    for tool in tools:
        if not isinstance(tool, ToolMetadata) or not tool.final_tool:
            continue
        model = _tool_result_model(tool.target)
        if model is not None:
            models.add(model)
    return next(iter(models)) if len(models) == 1 else None


def _tool_result_model(target: object) -> type[BaseModel] | None:
    if isinstance(target, type) and issubclass(target, BaseModel):
        return target
    try:
        hints: dict[str, object] = get_type_hints(cast('object', target))
    except Exception:  # noqa: BLE001 - unresolvable annotations simply mean "no model".
        return None
    annotation = hints.get('return')
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def coerce_final_tool_result(
    response: InvokeResponse,
    tools: Iterable[object],
) -> InvokeResponse:
    """Return ``response`` with a mapping ``result`` validated as the final tool's model.

    Applies only when the final tool's model is unambiguous and the result is a
    mapping that validates; otherwise ``response`` is returned unchanged, so a
    result the SDK cannot type stays the plain JSON value it was before.
    """
    # A caller-supplied response type (a decision flow's own agent, a test double)
    # may have no ``result``; leave anything that is not a mapping result alone.
    if not isinstance(getattr(response, 'result', None), Mapping):
        return response
    model = final_tool_result_model(tools)
    if model is None:
        return response
    try:
        typed = model.model_validate(cast('Mapping[str, object]', response.result))
    except ValidationError:
        return response
    return response.model_copy(update={'result': typed})


def coerce_structured_response(
    response: InvokeResponse,
    model: type[BaseModel] | None,
    *,
    final_tools: Iterable[object] = (),
) -> InvokeResponse:
    """Return ``response`` with ``result`` validated as ``model`` when requested.

    Without a ``model``, a mapping result is typed from the final tool in
    ``final_tools`` when the SDK knows its Pydantic model.
    """
    if model is None:
        return coerce_final_tool_result(response, final_tools)
    try:
        if response.result is not None:
            structured = model.model_validate(response.result)
        else:
            structured = model.model_validate_json(response.response)
    except (ValidationError, ValueError) as exc:
        message = f'structured output did not validate as {model.__name__}'
        raise ValueError(message) from exc
    return response.model_copy(update={'result': structured})


def response_from_stream_events(events: Iterable[StreamEvent]) -> InvokeResponse:
    """Project a consumed event stream into the closest v2 ``InvokeResponse`` shape."""
    response = StreamResponse()
    for event in events:
        response.add(event)
    return response.finish()


def resolve_max_concurrency(max_concurrency: int | None, input_count: int) -> int:
    """Validate and cap a ``max_concurrency`` value for batch invocation.

    ``None`` resolves to :data:`DEFAULT_BATCH_CONCURRENCY` (the
    ``ThreadPoolExecutor`` default) so ``batch()`` and ``abatch()`` share one
    bound. The result never exceeds the input count.
    """
    if max_concurrency is not None and (type(max_concurrency) is not int or max_concurrency < 1):
        message = 'max_concurrency must be greater than 0'
        raise ValueError(message)
    if input_count < 1:
        return 0
    if max_concurrency is None:
        max_concurrency = DEFAULT_BATCH_CONCURRENCY
    return min(max_concurrency, input_count)


def run_batch(
    scope: object,
    inputs: Iterable[object],
    *,
    max_concurrency: int | None,
    invoke_kwargs: Mapping[str, object],
    return_exceptions: bool = False,
) -> list[InvokeResponse | BaseException]:
    """Invoke ``scope`` for each input concurrently, preserving input order.

    With ``return_exceptions=True`` a failing item yields its exception in
    place and the other items still return; otherwise the first failure (in
    input order) is raised.
    """
    input_items = list(inputs)
    max_workers = resolve_max_concurrency(max_concurrency, len(input_items))
    if max_workers == 0:
        return []

    def invoke(item: object) -> InvokeResponse:
        method = cast('Callable[..., InvokeResponse]', _scope_method(scope, 'invoke'))
        return method(item, **invoke_kwargs)

    return threaded_map(input_items, invoke, max_workers, return_exceptions=return_exceptions)


async def run_abatch(
    scope: object,
    inputs: Iterable[object],
    *,
    max_concurrency: int | None,
    invoke_kwargs: Mapping[str, object],
    return_exceptions: bool = False,
) -> list[InvokeResponse | BaseException]:
    """Asynchronously invoke ``scope`` for each input, preserving input order.

    Uses the same concurrency default and ``return_exceptions`` semantics as
    :func:`run_batch`.
    """
    input_items = list(inputs)
    max_workers = resolve_max_concurrency(max_concurrency, len(input_items))
    if max_workers == 0:
        return []

    async def invoke(item: object) -> InvokeResponse | BaseException:
        try:
            method = cast(
                'Callable[..., Awaitable[InvokeResponse]]', _scope_method(scope, 'ainvoke')
            )
            return await method(item, **invoke_kwargs)
        except (Exception, asyncio.CancelledError) as error:
            if return_exceptions:
                return error
            raise

    return await ordered_map(input_items, invoke, max_workers)


def _scope_method(scope: object, method_name: str) -> Callable[..., object]:
    method = getattr(scope, method_name, None)
    if method is None:
        message = f'Scope does not support {method_name}().'
        raise AttributeError(message)
    if not callable(method):
        message = f'Scope attribute {method_name} is not callable.'
        raise TypeError(message)
    return method


def _string_filter(value: Iterable[str] | str | None) -> frozenset[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return frozenset({value})
    return frozenset(str(item) for item in value)


def _event_categories(event: StreamEvent) -> frozenset[str]:
    categories = {event.event_type}
    event_type = event.data.get('type')
    if isinstance(event_type, str):
        categories.add(event_type)
    payload = mapping_value(event.data.get('payload'))
    category = payload.get('category') if payload is not None else None
    if isinstance(category, str):
        categories.add(category)
    return frozenset(categories)


def _event_payload(event: StreamEvent) -> dict[str, object]:
    if event.event_type == 'assignment_received':
        payload = mapping_value(event.data.get('payload')) or {}
        session_id = event.data.get('session_id')
        if isinstance(session_id, str) and session_id:
            payload = {**payload, 'session_id': session_id}
        return {'event': 'session_start', 'payload': payload}
    if event.event_type in {'enrichment', 'system_tool_chunk'}:
        payload = mapping_value(event.data.get('payload'))
        if payload is not None:
            phase = payload.get('phase')
            if isinstance(phase, str) and phase:
                return {'event': 'enrichment', 'payload': payload}
    payload = dict(event.data)
    payload.setdefault('category', event.event_type)
    return payload


__all__ = [
    'DEFAULT_BATCH_CONCURRENCY',
    'EventInvocationBuilder',
    'StructuredOutputInvocationBuilder',
    'coerce_final_tool_result',
    'coerce_structured_response',
    'resolve_max_concurrency',
    'response_from_stream_events',
    'run_abatch',
    'run_batch',
]
