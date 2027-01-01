"""Synthetic own-vault previews do not need a running server or native vault."""

from __future__ import annotations

import asyncio
from io import BytesIO
from typing import TYPE_CHECKING, cast
from zipfile import ZipFile

import pytest
from maivn_contracts.artifacts import PrivateArtifactRef

from maivn._internal.document_masking import DocumentMask
from maivn._internal.own_generated_files import (
    OwnGeneratedFileError,
    OwnGeneratedFiles,
    generated_preview,
)

if TYPE_CHECKING:
    from maivn._internal.transport.http import HttpJsonClient


def _office(xml: str, *, path: str = 'word/document.xml') -> bytes:
    output = BytesIO()
    with ZipFile(output, 'w') as archive:
        archive.writestr(path, xml)
    return output.getvalue()


def test_plain_and_csv_preview_covers_exact_document_values() -> None:
    """Cover document values in text previews."""
    mask = DocumentMask({'pii_doc0000000000000001_person_1': 'Ada Sample'})
    for name in ('report.txt', 'report.csv'):
        assert generated_preview(name, b'name,Ada Sample\n', mask.text) == (
            'name,{_{pii_doc0000000000000001_person_1}_}\n'
        )


def test_office_preview_joins_split_formatting_runs_before_masking() -> None:
    """Join document text runs before masking."""
    mask = DocumentMask({'pii_doc0000000000000001_person_1': 'Ada Sample'})
    original = _office('<document><p><r><t>Ada </t></r><r><t>Sample</t></r></p></document>')
    result = generated_preview('report.docx', original, mask.text)
    assert result == '{_{pii_doc0000000000000001_person_1}_}'


@pytest.mark.parametrize(
    ('name', 'source'),
    [
        ('report.pdf', b'%PDF'),
        ('report.png', b'not a reviewed image'),
        ('report.docx', _office('<!DOCTYPE d [<!ENTITY x "unsafe">]><d>&x;</d>')),
        ('guest.csv', b'\x00arbitrary binary'),
    ],
)
def test_unsupported_or_incomplete_preview_fails_closed(name: str, source: bytes) -> None:
    """Refuse unsupported or incomplete previews."""
    with pytest.raises(OwnGeneratedFileError):
        generated_preview(name, source, lambda text: text)


def test_pending_server_deletion_never_opens_the_local_vault() -> None:
    """Keep the local original until the server reports a committed deletion."""
    artifact_id = 'own_gen_' + 'a' * 32
    ref = PrivateArtifactRef.model_validate(
        {
            'artifact_id': artifact_id,
            'logical_output_id': artifact_id,
            'revision': 1,
            'kind': 'document',
            'mime_type': 'application/pdf',
            'custody': 'vault_private',
            'state': 'available_in_vault',
            'created_at': '2026-12-27T00:00:00Z',
            'effective_retention': {
                'policy_snapshot_id': 'policy',
                'retention_class': 'test',
                'expires_at': '2026-12-28T00:00:00Z',
            },
            'display_label': 'Private document',
            'producer': {
                'producer_class': 'vault',
                'producer_id': 'customer_own_vault',
                'root_invocation_id': 'invocation',
                'session_id': 'session',
                'call_id': 'call',
            },
            'creation_receipt_id': artifact_id,
            'retrieval_action': {'relation': 'artifact.vault_download_authorization'},
        }
    )

    class Server:
        def for_user(self, user_id: str) -> Server:
            assert user_id == 'owner'
            return self

        async def delete(self, path: str) -> dict[str, object]:
            assert path.endswith(artifact_id + '?session_id=session')
            return {
                'artifact': ref.model_dump(mode='json'),
                'nonce': 'a' * 64,
                'resource_id': 'resource-private-test',
                'state': 'pending',
            }

    async def unexpected_vault() -> object:
        message = 'Pending deletion must not touch the local vault'
        raise AssertionError(message)

    service = OwnGeneratedFiles(
        lambda: cast('HttpJsonClient', Server()),
        enabled=False,
        open_new=unexpected_vault,
        open_existing=unexpected_vault,
        secret=lambda: None,
    )
    result = asyncio.run(service.delete(ref, session_id='session', user_id='owner'))
    assert (result.pending, result.local_removed) == (True, False)


def test_no_office_text_or_empty_mask_never_produces_a_preview() -> None:
    """A reported success must carry visible, covered text from a supported part."""
    with pytest.raises(OwnGeneratedFileError):
        generated_preview('report.docx', _office('<t>a</t>', path='other.xml'), str)
    with pytest.raises(OwnGeneratedFileError):
        generated_preview('report.docx', _office('<unclosed>'), str)
    with pytest.raises(OwnGeneratedFileError):
        generated_preview('report.txt', b'visible', lambda _: '  ')
    document = _office('<d><p><t>  </t></p><p><t>Summary</t></p></d>')
    assert generated_preview('report.docx', document, str) == 'Summary'


def test_duplicate_office_parts_are_not_alternative_sources() -> None:
    """Refuse ambiguous copies even if the last one looks harmless."""
    body = BytesIO()
    with ZipFile(body, 'w') as archive:
        archive.writestr('word/document.xml', '<d><p><t>First</t></p></d>')
        with pytest.warns(UserWarning, match='Duplicate name'):
            archive.writestr('word/document.xml', '<d><p><t>Second</t></p></d>')
    with pytest.raises(OwnGeneratedFileError):
        generated_preview('report.docx', body.getvalue(), str)


def test_office_entry_limit_includes_parts_that_are_not_displayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Count all parts before deciding which ones to read."""
    monkeypatch.setattr('maivn._internal.own_generated_files._MAX_ENTRIES', 1)
    body = BytesIO()
    with ZipFile(body, 'w') as archive:
        archive.writestr('word/document.xml', '<d><p><t>Info</t></p></d>')
        archive.writestr('content/data.xml', '<d/>')
    with pytest.raises(OwnGeneratedFileError):
        generated_preview('report.docx', body.getvalue(), str)
