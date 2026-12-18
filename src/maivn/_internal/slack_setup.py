"""One Slack route for the saved connection and its signed sample."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from maivn._internal.connection_setup_http import refuse

if TYPE_CHECKING:
    import argparse

_FIELDS = {'slack_team_id': 'T', 'slack_app_id': 'A', 'slack_channel_id': '[CGD]'}


def add_slack_options(parser: argparse.ArgumentParser) -> None:
    """Keep secrets in the private prompt and identify the exact event destination."""
    for key in _FIELDS:
        _ = parser.add_argument('--' + key.replace('_', '-'), help='Slack app events only.')


def slack_fields(options: argparse.Namespace) -> dict[str, str]:
    """Require the same Slack route for connection setup and signed samples."""
    values = {name: getattr(options, name, None) for name in _FIELDS}
    if options.kind != 'slack_app':
        if any(value is not None for value in values.values()):
            refuse('slack_scope_requires_slack_app')
        return {}
    result: dict[str, str] = {}
    for name, prefix in _FIELDS.items():
        value = values[name]
        if not isinstance(value, str) or not re.fullmatch(prefix + r'[A-Z0-9]{2,31}', value):
            refuse('slack_team_app_and_channel_ids_required')
        result[name] = value
    return result
