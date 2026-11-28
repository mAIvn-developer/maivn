"""Verbose terminal output for blocked tools, sub-agents, swarms, model tiers and cycles."""

from __future__ import annotations

from io import StringIO

import pytest
from rich.console import Console

from maivn._internal.models import StreamEvent
from maivn._internal.reporting.terminal_reporter import RichReporter, SimpleReporter
from maivn._internal.reporting.terminal_reporter.reporters.simple_reporter import GUTTER_WIDTH
from maivn._internal.scope.stream_reporting import report_event


def _line(verb: str, text: str, detail: str = '') -> str:
    rendered = f'{verb.rjust(GUTTER_WIDTH)} {text}'
    return f'{rendered}  {detail}' if detail else rendered


def _event(
    name: str,
    payload: dict[str, object],
    *,
    data: dict[str, object] | None = None,
) -> StreamEvent:
    envelope: dict[str, object] = {'payload': payload, **(data or {})}
    return StreamEvent(position=1, event_type=name, data=envelope)


def _child_update(child: str, text: str) -> StreamEvent:
    payload: dict[str, object] = {'streaming_content': text, 'assistant_id': f'msg-{child}'}
    return StreamEvent(
        position=1,
        event_type='status_message_chunk',
        data={'session_id': child, 'parent_session_id': 'ses-root', 'payload': payload},
        compat_name='update',
        compat_payload=payload,
    )


def _final(content: str, *, child: str | None = None) -> StreamEvent:
    data: dict[str, object] = {
        'event_id': f'evt-final-{child or "root"}',
        'session_id': child or 'ses-root',
        'payload': {
            'message': {
                'message_id': f'msg-final-{child or "root"}',
                'role': 'assistant',
                'content': content,
                'ts': '2026-07-12T00:00:00Z',
            },
            'usage': {'input_tokens': 10, 'output_tokens': 5},
        },
    }
    if child is not None:
        data['parent_session_id'] = 'ses-root'
    return StreamEvent(position=1, event_type='final', data=data)


# Section: V13 blocked calls.


def _blocked_events() -> list[StreamEvent]:
    call = {'call_id': 'call-refund', 'spec_ref': {'tool_id': 'issue_refund'}}
    return [
        _event('system_tool_start', {'tool_name': 'issue_refund', 'tool_call': call}),
        _event(
            'system_tool_error',
            {
                'tool_name': 'issue_refund',
                'outcome': {
                    'call_id': 'call-refund',
                    'status': 'error',
                    'duration_ms': 2,
                    'error': {
                        'code': 'tool_blocked_by_hook',
                        'message': (
                            'Tool call blocked by a before_execute hook: '
                            'Refunds above 500 need a manager.'
                        ),
                    },
                },
            },
        ),
    ]


def test_blocked_call_renders_as_blocked_and_is_not_counted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V13: a before_execute block is not an executed tool."""
    reporter = SimpleReporter(enabled=True)
    for event in _blocked_events():
        reporter.report_event(event)
    reporter.print_summary()

    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [
        _line('Running', 'issue_refund'),
        _line('Blocked', 'issue_refund: Refunds above 500 need a manager.', '(2ms)'),
    ]
    assert 'Tools Executed: 0' in lines
    assert 'Tools Blocked: 1' in lines


def test_summary_omits_the_blocked_line_when_nothing_was_blocked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The established summary shape is unchanged for runs without blocks."""
    SimpleReporter(enabled=True).print_summary()

    assert not any(line.startswith('Tools Blocked') for line in capsys.readouterr().out.split('\n'))


def test_rich_summary_counts_blocked_calls() -> None:
    """Tier 1 shares the blocked accounting."""
    reporter = RichReporter(enabled=True)
    buffer = StringIO()
    reporter.console = Console(file=buffer, force_terminal=False, width=60)
    for event in _blocked_events():
        reporter.report_event(event)
    reporter.print_summary()

    output = buffer.getvalue()
    assert 'Tools Executed: 0' in output
    assert 'Tools Blocked: 1' in output


# Section: V16 sub-agent terminals.


def test_sub_agent_final_does_not_print_its_own_summary_or_answer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V16: only the run's own final prints the answer and the summary."""
    reporter = SimpleReporter(enabled=True)
    report_event(_final('Researcher findings.', child='ses-child'), reporter)
    report_event(_final('The brief.'), reporter)

    output = capsys.readouterr().out
    assert output.count('EXECUTION SUMMARY') == 1
    assert 'Researcher findings.' not in output
    assert output.count('The brief.') == 1


def test_streamed_answer_with_trailing_whitespace_is_not_printed_again(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V16: a streamed answer differing only in surrounding whitespace prints once."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(_event('update', {'streaming_content': 'The brief.\n'}))
    reporter.print_final_response('The brief.')

    output = capsys.readouterr().out
    assert output.count('The brief.') == 1
    assert 'FINAL RESPONSE' not in output


# Section: V17 parallel swarm members.


def test_parallel_member_streams_print_whole_labelled_lines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """V17: interleaved member chunks print as complete, labelled lines."""
    reporter = SimpleReporter(enabled=True)
    for child, agent in (('ses-a', 'equity_analyst'), ('ses-b', 'Bond Analyst')):
        reporter.report_event(
            _event(
                'assignment_received',
                {'stage': 'session_started', 'run_config': {'agent_id': agent}},
                data={'session_id': child, 'parent_session_id': 'ses-root'},
            )
        )
    capsys.readouterr()

    reporter.report_event(_child_update('ses-a', 'Stocks lo'))
    reporter.report_event(_child_update('ses-b', 'Bonds'))
    reporter.report_event(_child_update('ses-a', 'Stocks look strong.\nRisk'))
    reporter.report_event(_child_update('ses-b', 'Bonds are flat.\n'))
    reporter.report_event(_child_update('ses-a', 'Stocks look strong.\nRisk is low.'))
    reporter.report_event(_final('Stocks look strong.\nRisk is low.', child='ses-a'))
    reporter.print_summary()

    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [
        '[Equity analyst] Stocks look strong.',
        '[Bond Analyst] Bonds are flat.',
        '[Equity analyst] Risk is low.',
    ]


def test_member_text_left_open_is_flushed_when_the_member_finishes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A member's unterminated last line prints when its run ends."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(_child_update('ses-a', 'Done here'))
    assert capsys.readouterr().out == ''

    reporter.report_event(_final('Done here', child='ses-a'))

    assert capsys.readouterr().out.splitlines() == ['[Sub-agent] Done here']


def test_root_stream_still_prints_live_deltas(capsys: pytest.CaptureFixture[str]) -> None:
    """The run's own answer keeps streaming character by character."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(_event('update', {'streaming_content': 'Hel', 'assistant_id': 'a'}))

    assert capsys.readouterr().out == 'Hel'


# Section: V29 requested model tier.


@pytest.mark.parametrize(
    ('payload', 'detail'),
    [
        (
            {'model': 'auto', 'run_config': {'model_directive': 'fast'}},
            '(1 message, tier fast)',
        ),
        (
            {'model': 'model-x', 'run_config': {'model_directive': 'force'}},
            '(1 message, model model-x)',
        ),
        (
            {'model': 'auto', 'run_config': {'model_directive': 'auto'}},
            '(1 message, model auto)',
        ),
        ({'model': 'auto'}, '(1 message, model auto)'),
    ],
)
def test_session_start_line_shows_the_requested_tier_or_model(
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, object],
    detail: str,
) -> None:
    """V29: the session line names the tier the caller asked for."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(
        _event('assignment_received', {'stage': 'session_started', 'message_count': 1, **payload})
    )

    assert capsys.readouterr().out.splitlines() == [_line('Session', 'started', detail)]


# Section: V15 cycle boundaries.


def _cycle(cycle: int, max_cycles: int) -> StreamEvent:
    return _event(
        'system_tool_chunk',
        {
            'stage': 'cycle',
            'phase': 'cycle_started',
            'turn_index': cycle,
            'cycle': cycle,
            'max_cycles': max_cycles,
        },
    )


def test_cycle_marker_renders_a_cycle_boundary_line(capsys: pytest.CaptureFixture[str]) -> None:
    """V15: each cycle start prints one boundary line."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(_cycle(1, 3))
    reporter.report_event(_cycle(2, 3))

    assert capsys.readouterr().out.splitlines() == [_line('Cycle', '1/3'), _line('Cycle', '2/3')]


def test_rich_cycle_marker_renders_the_same_line() -> None:
    """Tier 1 shows the same cycle boundary."""
    reporter = RichReporter(enabled=True)
    buffer = StringIO()
    reporter.console = Console(file=buffer, force_terminal=False, width=60)
    reporter.report_event(_cycle(2, 3))

    assert buffer.getvalue().splitlines() == [_line('Cycle', '2/3')]


@pytest.mark.parametrize(
    ('counters', 'text'),
    [({}, 'started'), ({'cycle': False}, 'started'), ({'cycle': 2}, '2')],
)
def test_cycle_marker_without_counters_still_prints_a_boundary(
    capsys: pytest.CaptureFixture[str], counters: dict[str, object], text: str
) -> None:
    """A cycle start with no usable cycle or limit prints what it knows."""
    reporter = SimpleReporter(enabled=True)
    reporter.report_event(_event('system_tool_chunk', {'stage': 'cycle', **counters}))

    assert capsys.readouterr().out.splitlines() == [_line('Cycle', text)]
