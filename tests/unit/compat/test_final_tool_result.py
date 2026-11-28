"""``response.result`` becomes the final tool's Pydantic model when the SDK knows it."""

from __future__ import annotations

import asyncio
import json
from http import HTTPStatus

import httpx
from pydantic import AnyUrl, BaseModel

from maivn import Agent, Client, ClientConfig, Swarm


class LaunchBrief(BaseModel):
    """Typed final answer used by the tests."""

    households_millions: int
    competitors: list[str]


class Other(BaseModel):
    """A second, unrelated model."""

    label: str


_RESULT = {'households_millions': 42, 'competitors': ['Hearth']}


def _client(result: object) -> Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': 'ses-1', 'stream_position': 0}
            )
        event: dict[str, object] = {
            'event_id': 'evt-final',
            'ordinal': 'ord-1',
            'type': 'final',
            'session_id': 'ses-1',
            'root_event_id': 'evt-root',
            'payload': {
                'message': {
                    'message_id': 'msg-1',
                    'role': 'assistant',
                    'content': 'done',
                    'ts': '2026-07-04T12:00:00Z',
                },
                'usage': {},
                'tool_calls': {'count': 1, 'names': ['LaunchBrief']},
                'result': result,
            },
            'ts': '2026-07-04T12:00:00Z',
        }
        return httpx.Response(
            HTTPStatus.OK,
            headers={'content-type': 'text/event-stream'},
            content=f'id: 1\nevent: final\ndata: {json.dumps(event)}\n\n',
        )

    return Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
        transport=httpx.MockTransport(handler),
    )


def test_agent_final_tool_model_result_is_the_validated_instance() -> None:
    """A BaseModel registered with ``final_tool=True`` types ``response.result``."""
    agent = Agent(name='writer', client=_client(_RESULT))
    _ = agent.toolify(final_tool=True)(LaunchBrief)

    response = agent.invoke('go', force_final_tool=True)

    assert isinstance(response.result, LaunchBrief)
    assert response.result.households_millions == 42  # noqa: PLR2004
    # JSON serialization of the response still works and yields the plain mapping.
    assert json.loads(response.model_dump_json())['result'] == _RESULT


def test_function_final_tool_returning_a_model_types_the_result() -> None:
    """A final tool function annotated to return a model types ``response.result``."""
    agent = Agent(name='writer', client=_client(_RESULT))

    @agent.toolify(final_tool=True)
    def write_brief() -> LaunchBrief:
        """Write the brief."""
        return LaunchBrief(households_millions=1, competitors=[])

    _ = write_brief
    response = asyncio.run(agent.ainvoke('go', force_final_tool=True))

    assert isinstance(response.result, LaunchBrief)


def test_result_that_does_not_validate_is_left_unchanged() -> None:
    """A mismatched result stays a plain dict rather than raising."""
    agent = Agent(name='writer', client=_client({'unexpected': True}))
    _ = agent.toolify(final_tool=True)(LaunchBrief)

    response = agent.invoke('go', force_final_tool=True)

    assert response.result == {'unexpected': True}


def test_swarm_member_final_tool_model_types_the_result() -> None:
    """The designated member's final tool model types the swarm's ``response.result``."""
    client = _client(_RESULT)
    writer = Agent(name='writer', client=client, use_as_final_output=True)
    _ = writer.toolify(final_tool=True)(LaunchBrief)
    other = Agent(name='other', client=client)
    swarm = Swarm(name='team', agents=[writer, other])

    response = swarm.invoke('go', force_final_tool=True)

    assert isinstance(response.result, LaunchBrief)


def test_two_candidate_models_leave_the_result_untyped() -> None:
    """When more than one final-tool model could apply, the SDK does not guess."""
    client = _client(_RESULT)
    first = Agent(name='first', client=client)
    _ = first.toolify(final_tool=True)(LaunchBrief)
    second = Agent(name='second', client=client, use_as_final_output=True)
    _ = second.toolify(final_tool=True)(Other)
    swarm = Swarm(name='team', agents=[first, second])

    response = swarm.invoke('go')

    assert response.result == _RESULT
