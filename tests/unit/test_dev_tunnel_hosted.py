"""`maivn dev-tunnel` against a hosted platform: no tunnel, the hosted receivers instead.

A hosted platform's receiver is already public and already verifies provider
signatures, and `maivn serve` pointed at the same platform claims the fires it
admits. So a hosted account needs no tunnel to exercise its real connections
from a laptop - only the right callback URLs and the reminder to serve locally.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from maivn import cli

if TYPE_CHECKING:
    from pathlib import Path

EXIT_ERROR = 1


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
    monkeypatch.setattr(sys, 'argv', ['maivn', *args])
    try:
        cli.main()
    except SystemExit as stopped:
        return stopped.code
    return None


@pytest.fixture(autouse=True)
def no_cloudflared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide every cloudflared, so any attempt to open a tunnel would fail loudly."""
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('PATH', str(tmp_path / 'empty-path'))
    monkeypatch.delenv('MAIVN_BASE_URL', raising=False)


def test_hosted_base_url_prints_hosted_receivers_and_opens_no_tunnel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A hosted origin needs no tunnel: its own receiver URLs are listed instead."""
    monkeypatch.setenv('MAIVN_BASE_URL', 'https://api.maivn.io')

    code = _run(monkeypatch, 'dev-tunnel', '--connection-id', 'conn-b', '--connection-id', 'conn-a')

    out, err = capsys.readouterr()
    assert code is None
    assert err == ''
    assert '  https://api.maivn.io/v1/connections/conn-a/events\n' in out
    assert '  https://api.maivn.io/v1/connections/conn-b/events\n' in out
    assert out.index('conn-a/events') < out.index('conn-b/events')
    assert 'No tunnel is needed' in out
    assert 'maivn serve' in out
    assert 'maivn connections send-test' in out
    assert 'trycloudflare' not in out


def test_explicit_base_url_overrides_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An explicit --base-url wins over MAIVN_BASE_URL."""
    monkeypatch.setenv('MAIVN_BASE_URL', 'http://127.0.0.1:8000')

    code = _run(
        monkeypatch,
        'dev-tunnel',
        '--base-url',
        'https://staging-api.example.test/',
        '--connection-id',
        'conn-a',
    )

    assert code is None
    assert (
        '  https://staging-api.example.test/v1/connections/conn-a/events\n'
        in capsys.readouterr().out
    )


def test_hosted_mode_still_refuses_an_unsafe_connection_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Connection IDs keep the receiver grammar however they are printed."""
    code = _run(
        monkeypatch, 'dev-tunnel', '--base-url', 'https://api.maivn.io', '--connection-id', '../x'
    )

    out, err = capsys.readouterr()
    assert code == EXIT_ERROR
    assert out == ''
    assert 'Provide connection IDs' in err


def test_plain_http_to_another_machine_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A remote platform must be HTTPS; plain HTTP is only for this machine."""
    code = _run(
        monkeypatch, 'dev-tunnel', '--base-url', 'http://10.0.0.5:8000', '--connection-id', 'c'
    )

    assert code == EXIT_ERROR
    assert 'HTTPS' in capsys.readouterr().err


def test_loopback_base_url_still_needs_the_local_tunnel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A platform on this machine still goes through the cloudflared tunnel."""
    code = _run(
        monkeypatch, 'dev-tunnel', '--base-url', 'http://127.0.0.1:8000', '--connection-id', 'c'
    )

    assert code == EXIT_ERROR
    assert 'cloudflared is not installed' in capsys.readouterr().err
