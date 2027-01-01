"""A developer can name one exact list response without changing an ordinary menu."""

from __future__ import annotations

from typing import Literal

import pytest

from maivn import Agent, depends_on_interrupt
from maivn._internal.wire import _function_tool_spec  # pyright: ignore[reportPrivateUsage]


def _ask(prompt: str) -> str:
    raise AssertionError(prompt)


def test_compiles_the_exact_approval_label_on_a_choice() -> None:
    """Preserve the exact option that grants approval."""
    agent = Agent(name='asker', api_key='local-test', base_url='http://testserver')
    choices = ['Send', 'Cancel']

    @agent.toolify(name='pick')
    @depends_on_interrupt(
        'decision', _ask, prompt='Choose one', choices=choices, approval_choice='Send'
    )
    def pick(decision: str) -> str:
        """Use the answer."""
        return decision

    assert pick is not None
    choices[0] = 'Changed'
    (tool,) = agent.compile_tools()
    (item,) = _function_tool_spec(tool)['interrupt_dependencies']
    assert item == {
        'arg_name': 'decision',
        'question': 'Choose one',
        'prompt_source': 'authored',
        'response_schema': {'type': 'string', 'enum': ['Send', 'Cancel']},
        'approval_choice': 'Send',
    }


def test_fluent_configuration_can_use_inferred_choices() -> None:
    """Resolve the approval against the inferred literal options."""
    agent = Agent(name='asker', api_key='local-test', base_url='http://testserver')

    @agent.toolify(name='pick').depends_on_interrupt(
        'decision', 'Choose one', _ask, approval_choice='Confirm'
    )
    def pick(decision: Literal['Confirm', 'Cancel']) -> str:
        """Use the answer."""
        return decision

    assert pick is not None
    (tool,) = agent.compile_tools()
    (item,) = _function_tool_spec(tool)['interrupt_dependencies']
    assert item['approval_choice'] == 'Confirm'
    assert item['response_schema'] == {'type': 'string', 'enum': ['Confirm', 'Cancel']}


def test_ordinary_list_does_not_get_an_implied_approval_label() -> None:
    """Keep ordinary lists free of implicit approval behavior."""
    agent = Agent(name='asker', api_key='local-test', base_url='http://testserver')

    @agent.toolify(name='pick')
    @depends_on_interrupt('decision', _ask, choices=['Yes', 'No'])
    def pick(decision: str) -> str:
        """Use the answer."""
        return decision

    assert pick is not None
    (tool,) = agent.compile_tools()
    (item,) = _function_tool_spec(tool)['interrupt_dependencies']
    assert 'approval_choice' not in item


@pytest.mark.parametrize(
    'choices', [None, ['Yes'], ['yes', 'No'], ['Yes', ' YES '], ['Yes', 'Yes']]
)
def test_invalid_labels_are_rejected_at_setup(choices: list[str] | None) -> None:
    """Fail configuration when a label cannot identify one option."""

    def pick(decision: str) -> str:
        return decision

    with pytest.raises(ValueError, match='approval_choice'):
        depends_on_interrupt('decision', _ask, choices=choices, approval_choice='Yes')(pick)


def test_explicit_non_choice_input_cannot_request_an_approval_label() -> None:
    """Forbid approval labels on a Boolean answer."""

    def pick(*, decision: bool) -> bool:
        return decision

    with pytest.raises(ValueError, match='approval_choice'):
        depends_on_interrupt(
            'decision', _ask, input_type='boolean', choices=['Yes', 'No'], approval_choice='Yes'
        )(pick)
