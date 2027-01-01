"""Contracts for serving a Swarm: a trigger's start runs the whole roster here.

One stubbed transport answers the serving, claim and invoke routes, so a start is
followed from the claim, through a member's own tool, to the reported result.
"""

from __future__ import annotations

import asyncio
import json
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig, RefusedTool, Swarm
from maivn._internal.claiming import CLAIMS_PATH, ClaimedWork
from maivn._internal.serving import build_serving_manifest

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_PROJECT_ID = '11111111-1111-1111-1111-111111111111'
_SESSION_ID = 'ses-fire-1'
_MEMBER_PROMPT = 'The research runbook is secret.'
_VERSION = 3


def _event(kind: str, position: int, payload: dict[str, Any], **extra: Any) -> str:
    body = {
        'event_id': f'evt-{position}',
        'ordinal': f'ord-{position}',
        'type': kind,
        'session_id': _SESSION_ID,
        'root_event_id': 'evt-root',
        'mode': 'hosted',
        'trigger_chain_depth': 0,
        'job_depth': 0,
        'job_index': 0,
        'payload': payload,
        'ts': '2026-12-24T12:00:00Z',
        **extra,
    }
    return f'id: {position}\nevent: {kind}\ndata: {json.dumps(body)}\n\n'


def _call(name: str) -> dict[str, Any]:
    return {
        'call_id': 'call-1',
        'spec_ref': {'tool_id': name, 'namespace': 'sdk', 'version': 'v1'},
        'arguments': {'topic': 'otters'},
        'lineage': {'session_id': _SESSION_ID, 'invocation_id': 'inv-fire-1'},
    }


def _approval_question(name: str) -> str:
    call = _call(name)
    call['arguments'] = {}
    interrupt = {
        'kind': 'tool_argument',
        'tool_name': name,
        'argument_name': '__tool_approval__',
        'thread_id': _SESSION_ID,
        'checkpoint_id': f'tool-approval-{_SESSION_ID}-call-1-review-' + 'a' * 32,
        'session_id': _SESSION_ID,
        'tool_call': call,
    }
    return _event(
        'interrupt_required',
        1,
        {
            'interrupt': interrupt,
            'sdk_approval_arguments': {'text': 'draft on otters'},
            'sdk_approval_sources': {'sources': None, 'retained': None},
        },
    )


def _tool_call(name: str) -> str:
    return _event(
        'system_tool_start',
        1,
        {'stage': 'tool_start', 'tool_name': name, 'tool_call': _call(name)},
        correlation_id='call-1',
        actor=f'tool:{name}',
    ) + _event('system_tool_chunk', 2, {'stage': 'tool_execution', 'phase': 'started'})


class _Platform:
    """The routes a serving process talks to, with a scripted model."""

    def __init__(
        self,
        *,
        script: str = '',
        invoke_status: int = HTTPStatus.ACCEPTED,
        final_reason: str | None = None,
        resend_after: float | None = None,
        refused_tools: object = None,
    ) -> None:
        """Queue one start; ``script`` is what the run streams before its answer."""
        self.manifests: list[dict[str, Any]] = []
        self.invokes: list[dict[str, Any]] = []
        self.tool_outcomes: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.reports: list[dict[str, Any]] = []
        self.serving_methods: list[str] = []
        self._script = script
        self._invoke_status = invoke_status
        self._final_reason = final_reason
        self._resend_after = resend_after
        self._refused_tools = refused_tools
        self._claims: list[object] = [_claim()]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer one request."""
        path = request.url.path
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if path == CLAIMS_PATH:
            claims, self._claims = self._claims, []
            return httpx.Response(200, json={'claims': claims, 'poll_after_seconds': 0.0})
        if path.startswith(f'{CLAIMS_PATH}/'):
            self.reports.append(body)
            resend, self._resend_after = self._resend_after, None
            return httpx.Response(200, json={'status': 'ok', 'resend_after_seconds': resend})
        if '/agents/serving' in path:
            return self._serving(request, body)
        if path == '/v1/invoke':
            return self._start(request, body)
        if path.endswith('/events'):
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'}, content=self._events()
            )
        self.tool_outcomes.extend(body.get('outcomes', []))
        if 'answer' in body:
            self.answers.append(body)
        resumed = {'thread_id': _SESSION_ID, 'session_id': _SESSION_ID, 'stream_position': 2}
        return httpx.Response(202, json=resumed if 'answer' in body else {'accepted': True})

    def _start(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        header = 'X-Maivn-Action-Review'
        if request.method == 'HEAD':
            assert request.headers[header] == 'exact-v1'
            return httpx.Response(204, headers={header: 'exact-v1'})
        self.invokes.append(body)
        accepted = {'session_id': _SESSION_ID, 'stream_position': 0}
        refused = {'detail': 'Run refused.', 'code': 'run_refused'}
        ok = self._invoke_status == HTTPStatus.ACCEPTED
        return httpx.Response(
            self._invoke_status, json=accepted if ok else refused, headers={header: 'exact-v1'}
        )

    def _serving(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        self.serving_methods.append(request.method)
        if request.method != 'POST':
            return httpx.Response(204)
        self.manifests.append(body['manifest'])
        return httpx.Response(
            201,
            json={'process_id': 'prc-1', 'served': {'version': _VERSION, 'serving': 'serving'}},
        )

    def _events(self) -> str:
        final: dict[str, Any] = {
            'message': {
                'message_id': 'msg-final',
                'role': 'assistant',
                'content': 'The brief is ready.',
                'ts': '2026-12-24T12:00:01Z',
            },
            'usage': {'input_tokens': 40, 'output_tokens': 9},
            'tool_calls': {'count': 0, 'names': []},
        }
        if self._final_reason is not None:
            final['reason'] = self._final_reason
        if self._refused_tools is not None:
            final['refused_tools'] = self._refused_tools
        return self._script + _event('final', 3, final)


def _echo(text: str) -> str:
    return text


def _claim() -> dict[str, Any]:
    return {
        'fire_id': 'fire-1',
        'claim_token': 7,
        'claim_until': '2026-12-24T12:02:00Z',
        'work': {
            'invocation_id': 'inv-fire-1',
            'trigger_id': 'trg-a',
            'agent_id': 'brief-team',
            'agent_version': _VERSION,
            'session_id': _SESSION_ID,
            'root_event_id': 'evt-1',
            'payload': {'subject': 'otters'},
            'message_binding': {'kind': 'template', 'messages': ['Brief on {{event.subject}}']},
        },
    }


def _team(platform: Callable[[httpx.Request], httpx.Response]) -> tuple[Swarm, Agent, Agent]:
    client = Client(
        config=ClientConfig(api_key='test-key', base_url=AnyUrl('https://platform.example')),
        transport=httpx.MockTransport(platform),
        private_data_store=None,
    )
    researcher = Agent(name='researcher', system_prompt=_MEMBER_PROMPT, client=client)
    writer = Agent(name='writer', client=client)
    team = Swarm(
        name='Brief team',
        agent_id='brief-team',
        version=_VERSION,
        agents=[researcher, writer],
        client=client,
    )
    return team, researcher, writer


async def _serve_until(
    team: Swarm, outcomes: Sequence[str] = ('completed', 'failed'), **options: Any
) -> None:
    """Serve until the start settles, then stop the way Ctrl-C does."""
    settled = asyncio.Event()

    def watch(_fire_id: str, event: str, _detail: str | None) -> None:
        if event in outcomes:
            settled.set()

    task = asyncio.ensure_future(
        team.serve(project_id=_PROJECT_ID, claim_listener=watch, **options),
    )
    try:
        await asyncio.wait_for(settled.wait(), timeout=5.0)
    finally:
        _ = task.cancel()
        _ = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)


def test_a_start_runs_the_whole_roster_and_reports_the_result() -> None:
    """The claimed start becomes one run of the Swarm, in the start's own session."""
    platform = _Platform()
    team, _researcher, _writer = _team(platform)

    asyncio.run(_serve_until(team))

    manifest = platform.manifests[0]
    assert (manifest['agent_id'], manifest['version']) == ('brief-team', _VERSION)
    assert len(platform.invokes) == 1
    invoke = platform.invokes[0]
    assert [member['name'] for member in invoke['agents']] == ['researcher', 'writer']
    assert 'Brief on otters' in json.dumps(invoke)
    assert _SESSION_ID in json.dumps(invoke)
    assert [report['status'] for report in platform.reports] == ['completed']
    assert platform.reports[0]['output'] == 'The brief is ready.'
    assert platform.reports[0]['usage'] == {'input_tokens': 40, 'output_tokens': 9}
    assert platform.serving_methods[-1] == 'DELETE'


def test_a_members_tool_runs_here_and_its_private_data_stays_here() -> None:
    """A member's tool runs in this process; no Swarm run sends a member's private data."""
    platform = _Platform(script=_tool_call('look_up'))
    team, researcher, _writer = _team(platform)
    researcher.private_data = {'desk_key': 'private-desk-key'}
    looked_up: list[str] = []

    @researcher.toolify(name='look_up')
    def look_up(topic: str) -> str:
        looked_up.append(topic)
        return f'facts about {topic}'

    _ = look_up
    asyncio.run(_serve_until(team))

    assert looked_up == ['otters']
    assert 'facts about otters' in json.dumps(platform.tool_outcomes)
    sent = [platform.manifests, platform.invokes, platform.tool_outcomes, platform.reports]
    assert 'private-desk-key' not in json.dumps(sent)
    assert platform.reports[-1]['status'] == 'completed'


@pytest.mark.parametrize('approved', [True, False])
def test_a_members_approval_question_is_answered_here(*, approved: bool) -> None:
    """The handler of a member's tool is asked, and its own answer goes back."""
    platform = _Platform(script=_approval_question('delete_draft'))
    team, _researcher, writer = _team(platform)
    asked: list[dict[str, object]] = []

    def answer(_prompt: str, *, arguments: Mapping[str, object]) -> bool:
        asked.append(dict(arguments))
        return approved

    _ = writer.add_tool(
        _echo,
        name='delete_draft',
        description='Delete a draft.',
        metadata={'destructive': True, 'approval_policy': 'ask', 'approval_handler': answer},
    )

    asyncio.run(_serve_until(team))

    assert asked == [{'text': 'draft on otters'}]
    assert 'draft on otters' not in json.dumps(platform.answers)
    assert [body['answer']['value'] for body in platform.answers] == [approved]
    assert platform.reports[-1]['status'] == 'completed'


def test_a_withheld_output_is_reported_with_its_reason() -> None:
    """A person's No holds for a swarm's trigger as it does for a single agent's."""
    platform = _Platform(final_reason='output_withheld')
    team, _researcher, _writer = _team(platform)

    asyncio.run(_serve_until(team))

    (report,) = platform.reports
    assert report['status'] == 'completed'
    assert report['reason'] == 'output_withheld'


_REFUND = {'tool': 'refund', 'members': ['writer'], 'kind': 'declined'}


@pytest.mark.parametrize(
    ('refused', 'named'),
    [
        ([_REFUND, {'tool': 'charge', 'kind': 'a-later-kind', 'added_later': 1}], 'refund, charge'),
        ([_REFUND, _REFUND | {'members': ['billing']}], 'refund'),
        ([{'kind': 'declined'}, 'charge'], 'a step'),
        ('refund', 'a step'),
        (None, 'a step'),
    ],
    ids=['named', 'named-twice', 'unreadable', 'not-a-list', 'older-platform'],
)
def test_a_serving_process_says_why_an_answer_was_not_sent(
    refused: object, named: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The developer sees which step was refused and where to read what to do about it."""
    platform = _Platform(final_reason='output_withheld', refused_tools=refused)
    team, _researcher, _writer = _team(platform)

    with caplog.at_level(logging.WARNING):
        asyncio.run(_serve_until(team))

    (line,) = [record.getMessage() for record in caplog.records if 'not sent' in record.message]
    assert f'did not approve {named}.' in line
    assert 'docs/tools#respond-to-a-no' in line


def test_a_failing_log_handler_does_not_fail_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run has finished, so its report must not depend on the application's logging."""

    class _Broken(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            raise RuntimeError(record.name)

    monkeypatch.setattr(logging.getLogger('maivn'), 'handlers', [_Broken(logging.WARNING)])
    platform = _Platform(final_reason='output_withheld', refused_tools=[_REFUND])
    team, _researcher, _writer = _team(platform)

    asyncio.run(_serve_until(team))

    (report,) = platform.reports
    assert report['status'] == 'completed'


def test_an_answer_that_is_sent_logs_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Refusals are read only from a run whose answer is held back."""
    platform = _Platform(refused_tools=[_REFUND])
    team, _researcher, _writer = _team(platform)

    with caplog.at_level(logging.WARNING):
        asyncio.run(_serve_until(team))

    assert not [record for record in caplog.records if 'not sent' in record.message]


@pytest.mark.parametrize('reason', ['output_withheld', None])
def test_a_response_names_the_tools_that_hold_its_answer(reason: str | None) -> None:
    """A direct call tells the developer the same, and an answer that is sent names nothing."""
    platform = _Platform(final_reason=reason, refused_tools=[_REFUND])
    team, _researcher, _writer = _team(platform)

    response = asyncio.run(team.ainvoke('Send it.'))

    held = reason is not None
    assert response.output_withheld is held
    assert response.refused_tools == ((RefusedTool.model_validate(_REFUND),) if held else ())
    assert 'refused_tools' not in response.model_dump()


def test_a_refused_run_is_reported_as_failed() -> None:
    """A run that can't start ends the start as failed, and the process stays up to stop cleanly."""
    platform = _Platform(invoke_status=HTTPStatus.UNPROCESSABLE_ENTITY)
    team, _researcher, _writer = _team(platform)

    asyncio.run(_serve_until(team))

    assert [report['status'] for report in platform.reports] == ['failed']
    assert platform.reports[0]['reason'] == 'error_type:MaivnHTTPError'
    assert platform.serving_methods[-1] == 'DELETE'


def test_a_swarms_answer_is_sent_again_when_the_platform_asks() -> None:
    """A Swarm's answer lives in this process only, like an agent's."""
    platform = _Platform(resend_after=0.01)
    team, _researcher, _writer = _team(platform)

    async def drive() -> None:
        stop = asyncio.ensure_future(
            team.serve(project_id=_PROJECT_ID, heartbeat_interval_seconds=0.0)
        )
        for _ in range(400):
            if len(platform.reports) > 1:
                break
            await asyncio.sleep(0.01)
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)

    asyncio.run(drive())

    assert [report['status'] for report in platform.reports] == ['completed', 'redeliver']
    assert platform.reports[1]['output'] == 'The brief is ready.'


def test_stopping_mid_run_hands_the_start_back() -> None:
    """Stopping while a member's tool works leaves the start claimable, not lost or finished."""
    platform = _Platform(script=_tool_call('look_up'))
    team, researcher, _writer = _team(platform)

    async def drive() -> None:
        working = asyncio.Event()

        @researcher.toolify(name='look_up')
        async def look_up(topic: str) -> str:
            _ = topic
            working.set()
            await asyncio.Event().wait()
            return 'unreachable'

        _ = look_up
        task = asyncio.ensure_future(team.serve(project_id=_PROJECT_ID))
        await asyncio.wait_for(working.wait(), timeout=5.0)
        _ = task.cancel()
        _ = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)

    asyncio.run(drive())

    assert [report['status'] for report in platform.reports] == ['abandoned']
    assert platform.serving_methods[-1] == 'DELETE'


def test_an_app_can_decide_what_happens_to_each_start() -> None:
    """``runner=`` replaces the run, so an app can skip a start or apply its own limits."""
    platform = _Platform()
    team, _researcher, _writer = _team(platform)

    async def skip(work: ClaimedWork) -> str:
        return f'Skipped {work.fire_id}'

    asyncio.run(_serve_until(team, runner=skip))

    assert platform.invokes == []
    assert platform.reports[0]['output'] == 'Skipped fire-1'


def _digest(team: Swarm) -> str:
    manifest = build_serving_manifest(team, agent_id='brief-team', version=_VERSION)
    return manifest.definition_digest.value


def test_the_fingerprint_covers_every_member() -> None:
    """A changed, added or removed member is drift, exactly as a changed Swarm is."""
    base = _digest(_team(_Platform())[0])
    assert _digest(_team(_Platform())[0]) == base

    prompt, researcher, _writer = _team(_Platform())
    researcher.system_prompt = 'Changed.'
    model, _researcher, writer = _team(_Platform())
    writer.model = 'fast'
    tool, _researcher, writer = _team(_Platform())
    _ = writer.add_tool(_echo, name='polish', description='Polish.')
    smaller, _researcher, _writer = _team(_Platform())
    _ = smaller.agents.pop()

    digests = {base, _digest(prompt), _digest(model), _digest(tool), _digest(smaller)}
    assert len(digests) == len(('base', 'prompt', 'model', 'tool', 'smaller'))


def test_the_announcement_names_member_tools_and_nothing_else_about_them() -> None:
    """Member tool names are shown once each; member prompts never leave."""
    team, researcher, writer = _team(_Platform())
    for member in (researcher, writer):
        _ = member.add_tool(_echo, name='shared', description='Secret detail.')

    manifest = build_serving_manifest(team, agent_id='brief-team', version=_VERSION)

    assert manifest.tool_names == ('shared',)
    assert 'secret' not in manifest.model_dump_json().lower()
