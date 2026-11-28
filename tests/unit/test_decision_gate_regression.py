"""Mapping gates keep their exact pre-3.1 wire bodies, outcomes, records and stream events.

The digest below was captured from the SDK before OR and nested gates existed. Any change
to what a ``require={...}`` mapping sends to the platform, which stage skips, or what the
recorded decisions and lifecycle events contain changes the digest.
"""

# ruff: noqa: D103 - behavioural tests named for what they prove.

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from maivn._internal.decisions.flow import DecisionInvocationBuilder
from maivn.decisions import (
    DecisionAnswer,
    DecisionChoice,
    DecisionClient,
    DecisionConfig,
    DecisionRequest,
    DecisionResults,
    DecisionStep,
    decision_flow,
    depends_on_decision,
)
from tests.unit.decision_platform import OfflinePlatform, choosing
from tests.unit.test_decision_builders import Scope

if TYPE_CHECKING:
    from collections.abc import Mapping

    from maivn.decisions import DecisionResult

# sha256 of the canonical scenario record produced by the 3.1.0 SDK before gate expressions.
GOLDEN_DIGEST = '0ab5b4798a27f71fcf28ba2b258f0f16efc65f5edc4cef9b740f95f37e444201'

_LATENCY = {'primary': {'latency_seconds'}, 'fallback': {'latency_seconds'}}


def _request(topic: str) -> DecisionRequest:
    return DecisionRequest(
        name=topic,
        state=f'{topic} bulletin',
        instructions='Choose',
        privacy='public',
        choices=(
            DecisionChoice(key='yes', description='yes'),
            DecisionChoice(key='no', description='no'),
        ),
    )


async def _baseline(request: DecisionRequest) -> DecisionAnswer:
    return DecisionAnswer(value=request.choices[0].key, provider='local', token_category=None)


def _platform(verdicts: Mapping[str, tuple[str, float] | str]) -> OfflinePlatform:
    return choosing(lambda _question, state: verdicts[state.split()[0]])


def _client(platform: OfflinePlatform) -> DecisionClient:
    return DecisionClient(
        fallback=_baseline,
        config=DecisionConfig(),
        authorize=lambda _request: True,
        client=platform.client(),
    )


def _records(decisions: Mapping[str, Mapping[str, DecisionResult]]) -> dict[str, Any]:
    return {
        stage: {
            name: result.model_dump(mode='json', exclude=_LATENCY)
            for name, result in answers.items()
        }
        for stage, answers in decisions.items()
    }


def _wire(platform: OfflinePlatform) -> list[str]:
    return sorted(json.dumps(body, sort_keys=True) for body in platform.calls)


_SCENARIOS: tuple[Mapping[str, tuple[str, float] | str], ...] = (
    {'urgent': ('no', 0.95), 'public': ('yes', 0.95)},
    {'urgent': ('yes', 0.95), 'public': ('yes', 0.95)},
    {'urgent': ('no', 0.1), 'public': ('no', 0.95)},
    {'urgent': ('no', 0.1), 'public': ('yes', 0.95)},
    {'urgent': 'refused', 'public': ('yes', 0.95)},
    {'urgent': 'invalid', 'public': 'refused'},
)


def _builder_record(verdicts: Mapping[str, tuple[str, float] | str]) -> dict[str, Any]:
    platform = _platform(verdicts)
    plan = DecisionInvocationBuilder(Scope(), _client(platform)).decide(
        'gate',
        questions={'urgent': _request('urgent'), 'public': _request('public')},
        require={'urgent': 'yes', 'public': 'yes'},
    )
    outcome = plan.invoke('original')
    return {
        'status': outcome.status,
        'skipped_by': outcome.skipped_by,
        'responded': outcome.response is not None,
        'decisions': _records(outcome.decisions),
        'wire': _wire(platform),
    }


def _stream_record(verdicts: Mapping[str, tuple[str, float] | str]) -> list[Any]:
    platform = _platform(verdicts)
    plan = DecisionInvocationBuilder(Scope(), _client(platform)).decide(
        'gate',
        questions={'urgent': _request('urgent'), 'public': _request('public')},
        require={'urgent': 'yes', 'public': 'yes'},
    )
    return [[event.event_type, event.model_dump(mode='json')] for event in plan.stream('original')]


def _decorator_record(verdicts: Mapping[str, tuple[str, float] | str]) -> dict[str, Any]:
    platform = _platform(verdicts)

    @depends_on_decision(
        client=_client(platform),
        decisions=[
            DecisionStep('first', questions={'urgent': _request('urgent')}),
            DecisionStep(
                'gate',
                questions={'public': _request('public')},
                after='first',
                require={'public': 'yes'},
            ),
        ],
        arg_name='decision_results',
    )
    def target(message: str, decision_results: DecisionResults) -> str:
        return f'{message}:{sorted(decision_results)}'

    outcome = decision_flow(target).invoke({'message': 'bulletin'})
    return {
        'status': outcome.status,
        'skipped_by': outcome.skipped_by,
        'value': outcome.value,
        'decisions': _records(outcome.decisions),
        'wire': _wire(platform),
    }


def _canonical() -> str:
    record = {
        'builder': [_builder_record(verdicts) for verdicts in _SCENARIOS],
        'stream': _stream_record(_SCENARIOS[0]),
        'decorator': [_decorator_record(verdicts) for verdicts in _SCENARIOS],
    }
    return json.dumps(record, sort_keys=True, separators=(',', ':'))


def test_mapping_gate_outcomes_are_unchanged() -> None:
    builder = [_builder_record(verdicts) for verdicts in _SCENARIOS]
    assert [(item['status'], item['skipped_by']) for item in builder] == [
        ('skipped', 'gate'),
        ('completed', None),
        ('skipped', 'gate'),
        ('completed', None),
        ('completed', None),
        ('completed', None),
    ]


def test_mapping_gate_bytes_match_the_pre_expression_golden() -> None:
    assert hashlib.sha256(_canonical().encode()).hexdigest() == GOLDEN_DIGEST
