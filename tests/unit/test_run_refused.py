# The runtime seam is private (reportPrivateUsage), and tools are registered by decorator and
# never called by name (reportUnusedFunction).
# pyright: reportPrivateUsage=false, reportUnusedFunction=false
"""A tool can report that the person it asked said no."""

from __future__ import annotations

import asyncio

import pytest
from maivn_contracts.tools import ErrorToolOutcome

import maivn
from maivn import Agent, RunRefusedError
from maivn._internal.tool_runtime import LocalToolRuntime
from tests.unit._internal.test_tool_runtime import _tool_start_event


def test_the_error_is_public_and_requires_a_plain_text_reason() -> None:
    """The exception is exported from the package root and carries its reason."""
    assert 'RunRefusedError' in maivn.__all__
    assert issubclass(RunRefusedError, maivn.MaivnSDKError)
    error = RunRefusedError('  Not this one.  ')
    assert (error.reason, str(error)) == ('Not this one.', 'Not this one.')
    with pytest.raises(ValueError, match='reason'):
        RunRefusedError('   ')
    with pytest.raises(TypeError, match='reason'):
        RunRefusedError(42)  # type: ignore[arg-type]


@pytest.mark.parametrize('is_async', [False, True])
def test_a_tool_that_raises_it_reports_the_fixed_code(*, is_async: bool) -> None:
    """The model gets the reason, and the platform a code it can act on."""
    agent = Agent(name='Mail', description='mail', api_key='mvn_test_key')
    message = 'Dana declined the refund.'
    if is_async:

        @agent.toolify(name='send', description='Send.')
        async def send_later() -> str:
            raise RunRefusedError(message)
    else:

        @agent.toolify(name='send', description='Send.')
        def send() -> str:
            raise RunRefusedError(message)

    runtime = LocalToolRuntime(agent.compile_tools(), private_data=None, canonical_interrupts=False)
    outcome = asyncio.run(runtime.outcome_for_event(_tool_start_event('send', None)))

    assert isinstance(outcome, ErrorToolOutcome)
    assert outcome.error.code == 'tool_refused_by_person'
    assert message in outcome.error.message
    assert outcome.error.retryable is False
