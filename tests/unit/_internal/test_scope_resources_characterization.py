"""Characterization tests for scope resource declaration validation and registration."""

from __future__ import annotations

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from threading import Event
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from pydantic import AnyUrl

from maivn import Agent, Client, ClientConfig, ResourceRegistrationError, Swarm
from maivn._internal.api.async_stream import owning_tool_loop, run_blocking
from maivn._internal.resources import ResourceRecord
from maivn._internal.scope.resource_binding import aregister_scope_resources_once

if TYPE_CHECKING:
    from pathlib import Path

JsonObject = dict[str, Any]


def _resource_record() -> JsonObject:
    return {
        'memory_id': 'res-1',
        'resource_id': 'res-1',
        'resource_thread_id': 'rth-0123456789abcdef0123456789abcdef',
        'scope': {
            'project_id': 'project-sdk',
            'organization_id': 'org-sdk',
            'agent_id': None,
            'swarm_id': None,
            'sharing_scope': 'project',
        },
        'name': 'notes.txt',
        'description': None,
        'media_type': 'text/plain',
        'content_hash': '0' * 64,
        'size_bytes': 5,
        'status': 'registered',
        'processing_status': 'pending',
        'tags': [],
        'metadata': {},
        'binding_type': 'portal',
        'deduplicated': False,
        'created_at': '2026-07-13T12:00:00Z',
        'updated_at': '2026-07-13T12:00:00Z',
    }


def _final_sse() -> httpx.Response:
    event: JsonObject = {
        'event_id': 'evt-final',
        'ordinal': 'ord-1',
        'type': 'final',
        'session_id': 'ses-res',
        'root_event_id': 'evt-root',
        'payload': {
            'message': {
                'message_id': 'msg-final',
                'role': 'assistant',
                'content': 'done',
                'ts': '2026-07-04T12:00:00Z',
            },
            'usage': {},
            'tool_calls': {'count': 0, 'names': []},
        },
        'ts': '2026-07-04T12:00:00Z',
    }
    return httpx.Response(
        HTTPStatus.OK,
        headers={'content-type': 'text/event-stream'},
        content=f'id: 1\nevent: final\ndata: {json.dumps(event)}\n\n',
    )


class _Server:
    def __init__(self, *, upload_status: int = HTTPStatus.OK) -> None:
        self.calls: list[tuple[str, JsonObject | None]] = []
        self._upload_status = upload_status

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = cast('JsonObject', json.loads(request.content)) if request.content else None
        if request.url.path == '/v1/resources/own-vault/location':
            # An older platform: only the usual upload, so nothing else to observe here.
            return httpx.Response(HTTPStatus.NOT_FOUND, json={'detail': 'not found'})
        self.calls.append((request.url.path, body))
        if request.url.path == '/v1/resources':
            if self._upload_status != HTTPStatus.OK:
                return httpx.Response(self._upload_status, json={'detail': 'storage offline'})
            return httpx.Response(HTTPStatus.OK, json=_resource_record())
        if request.url.path == '/v1/invoke':
            return httpx.Response(
                HTTPStatus.ACCEPTED, json={'session_id': 'ses-res', 'stream_position': 0}
            )
        return _final_sse()

    def client(self) -> Client:
        return Client(
            config=ClientConfig(api_key='test-key', base_url=AnyUrl('http://testserver')),
            transport=httpx.MockTransport(self.handle),
            private_data_store=None,
        )


def _registration_error(resource: JsonObject, *, scope: str = 'agent') -> str:
    server = _Server()
    holder = (
        Agent(name='holder', client=server.client(), resources=[resource])
        if scope == 'agent'
        else Swarm(name='holder', client=server.client(), resources=[resource])
    )
    with pytest.raises(ResourceRegistrationError) as raised:
        _ = holder.invoke('go')
    assert server.calls == []
    return str(raised.value)


@pytest.mark.parametrize(
    ('resource', 'expected'),
    [
        (
            {'text_content': '', 'name': 'n', 'mime_type': 'text/plain'},
            'resources[0].text_content must be a non-empty string',
        ),
        (
            {'text_content': 'x', 'mime_type': 'text/plain'},
            'resources[0].name must be a non-empty string',
        ),
        (
            {'text_content': 'x', 'name': '  ', 'mime_type': 'text/plain'},
            'resources[0].name must be a non-empty string',
        ),
        ({'text_content': 'x', 'name': 'n'}, 'resources[0].mime_type must be a non-empty string'),
        (
            {'text_content': 'x', 'name': 'n', 'mime_type': 'text/plain', 'description': 3},
            'resources[0].description must be a string when provided',
        ),
        (
            {'text_content': 'x', 'name': 'n', 'mime_type': 'text/plain', 'tags': 'tag'},
            'resources[0].tags must be a list of strings when provided',
        ),
        (
            {'text_content': 'x', 'name': 'n', 'mime_type': 'text/plain', 'tags': ['ok', ' ']},
            'resources[0].tags[1] must be a non-empty string',
        ),
        (
            {'text_content': 'x', 'name': 'n', 'mime_type': 'text/plain', 'binding_type': 'portal'},
            'resources[0].binding_type must be agent or swarm when provided',
        ),
        (
            {'text_content': 'x', 'name': 'n', 'mime_type': 'text/plain', 'binding_type': 'swarm'},
            "resources[0].binding_type must be 'agent' for this scope",
        ),
    ],
)
def test_invalid_agent_resource_declarations_fail_before_any_request(
    resource: JsonObject, expected: str
) -> None:
    """Each malformed declaration raises ResourceRegistrationError before the network."""
    assert _registration_error(resource) == expected


def test_swarm_resource_binding_must_match_the_swarm_scope() -> None:
    """A swarm resource cannot request an agent binding."""
    resource = {
        'text_content': 'x',
        'name': 'n',
        'mime_type': 'text/plain',
        'binding_type': 'agent',
    }

    assert (
        _registration_error(resource, scope='swarm')
        == "resources[0].binding_type must be 'swarm' for this scope"
    )


def test_file_resources_must_be_readable_and_non_empty(tmp_path: Path) -> None:
    """Missing and empty files are refused with the same message."""
    empty = tmp_path / 'empty.txt'
    empty.write_bytes(b'')

    for path in (tmp_path / 'missing.txt', empty):
        message = _registration_error({'file': path, 'name': 'n', 'mime_type': 'text/plain'})
        assert message == 'resources[0].file must reference a readable non-empty file'


def test_unbound_resource_uploads_without_binding_and_registers_once(tmp_path: Path) -> None:
    """A resource without binding_type uploads exact file bytes, shared, and is not bound."""
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'notes')
    server = _Server()
    agent = Agent(
        name='holder',
        client=server.client(),
        resources=[
            {
                'file': str(source),
                'name': 'notes.txt',
                'mime_type': 'text/plain',
                'description': 'Team notes.',
            }
        ],
    )

    _ = asyncio.run(agent.ainvoke('go'))
    _ = asyncio.run(agent.ainvoke('again'))

    resource_calls = [body for path, body in server.calls if path.startswith('/v1/resources')]
    assert resource_calls == [
        {
            'scope': {'shared': True},
            'name': 'notes.txt',
            'media_type': 'text/plain',
            'content_base64': base64.b64encode(b'notes').decode('ascii'),
            'description': 'Team notes.',
        },
    ]


def test_sync_tool_can_register_files_while_it_occupies_the_last_worker(tmp_path: Path) -> None:
    """Nested registration must never need the worker that is waiting on it."""
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'notes')
    server = _Server()

    async def register() -> None:
        for agent in (
            Agent(name='empty', client=server.client()),
            Agent(
                name='inline',
                client=server.client(),
                resources=[{'text_content': 'hi', 'name': 'greeting', 'mime_type': 'text/plain'}],
            ),
            Agent(
                name='file',
                client=server.client(),
                resources=[{'file': source, 'name': 'notes.txt', 'mime_type': 'text/plain'}],
            ),
        ):
            await aregister_scope_resources_once(
                agent, scope_name='holder', scope_binding_type='agent'
            )

    async def exercise() -> None:
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        with owning_tool_loop():
            await asyncio.to_thread(run_blocking, lambda: asyncio.wait_for(register(), timeout=3))

    asyncio.run(exercise())
    assert [path for path, _ in server.calls] == ['/v1/resources', '/v1/resources']


def test_upload_failure_is_wrapped_with_the_resource_and_scope_names() -> None:
    """A transport failure during upload becomes a ResourceRegistrationError naming both."""
    server = _Server(upload_status=HTTPStatus.SERVICE_UNAVAILABLE)
    swarm = Swarm(
        name='team',
        client=server.client(),
        resources=[
            {
                'text_content': 'x',
                'name': 'notes.txt',
                'mime_type': 'text/plain',
                'binding_type': 'swarm',
            }
        ],
    )

    with pytest.raises(ResourceRegistrationError) as raised:
        _ = swarm.invoke('go')

    assert str(raised.value) == "failed to register resource 'notes.txt' for swarm 'team'"
    assert raised.value.__cause__ is not None
    assert [path for path, _body in server.calls] == ['/v1/resources']


def test_registration_shares_one_upload_and_bind_across_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two loops using the same scope share exactly one upload and bind."""
    client = _Server().client()
    agent = Agent(
        name='holder',
        client=client,
        resources=[
            {
                'text_content': 'fixture',
                'name': 'notes.txt',
                'mime_type': 'text/plain',
                'binding_type': 'agent',
            }
        ],
    )
    started = Event()
    release = Event()
    follower_ready = Event()
    requests: list[str] = []
    record = ResourceRecord.model_validate(_resource_record())

    async def upload(*_args: object, **_kwargs: object) -> ResourceRecord:
        requests.append('upload')
        started.set()
        assert await asyncio.to_thread(release.wait, 3)
        return record

    async def bind(*_args: object, **_kwargs: object) -> ResourceRecord:
        requests.append('bind')
        return record

    monkeypatch.setattr(client.resources, 'aupload', upload)
    monkeypatch.setattr(client.resources, 'abind', bind)

    async def register(*, follower: bool = False) -> None:
        task = asyncio.create_task(
            aregister_scope_resources_once(agent, scope_name='holder', scope_binding_type='agent')
        )
        if follower:
            await asyncio.sleep(0)
            follower_ready.set()
        await task

    with ThreadPoolExecutor(max_workers=2) as workers:
        owner = workers.submit(asyncio.run, register())
        try:
            assert started.wait(timeout=3)
            follower = workers.submit(asyncio.run, register(follower=True))
            assert follower_ready.wait(timeout=3)
        finally:
            release.set()
        owner.result(timeout=3)
        follower.result(timeout=3)

    assert requests == ['upload', 'bind']


def test_a_cancelled_registration_owner_allows_a_waiter_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted owner does not publish its cancellation to other callers."""
    client = _Server().client()
    agent = Agent(
        name='holder',
        client=client,
        resources=[{'text_content': 'fixture', 'name': 'n', 'mime_type': 'text/plain'}],
    )
    record = ResourceRecord.model_validate(_resource_record())

    async def exercise() -> None:
        first_started = asyncio.Event()
        requests = 0

        async def upload(*_args: object, **_kwargs: object) -> ResourceRecord:
            nonlocal requests
            requests += 1
            if requests == 1:
                first_started.set()
                await asyncio.Event().wait()
            return record

        monkeypatch.setattr(client.resources, 'aupload', upload)

        async def register() -> None:
            await aregister_scope_resources_once(
                agent, scope_name='holder', scope_binding_type='agent'
            )

        owner = asyncio.create_task(register())
        await asyncio.wait_for(first_started.wait(), timeout=3)
        follower = asyncio.create_task(register())
        await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        await asyncio.wait_for(follower, timeout=3)
        await register()
        assert requests == len(('interrupted', 'completed'))

    asyncio.run(exercise())
