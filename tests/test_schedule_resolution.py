"""Timing regressions for independent public readings rounded to tenths of a second."""
from copy import deepcopy
import json
import random
import pytest

from manipulation_agent.runtime.elapsed_clock import elapsed_interval, elapsed_seconds
from manipulation_agent.agent.schedule_clock_review import threshold_interval
from manipulation_agent.agent.rolling_schedule import ScheduleLedger


def tick(ledger, i, seconds, switch=False):
    receipt = dict(ok=True, observation=dict(revision=i), elapsed_robot_seconds=seconds)
    if switch:
        receipt['effect'] = dict(primitive='toggle_on', status='completed', verification='switch_state_after_step')
    ledger.observe(receipt, primitive='toggle_on' if switch else 'wait')
    return receipt


def plan(ledger, i, work=(), **kwargs):
    return ledger.apply(dict(start_zone='A', evidence='Public activity', revision=i,
                             version=(ledger.current() or {}).get('version', 0), work=list(work), **kwargs))


def fixture(ledger, duration=240):
    tick(ledger, 0, 0.)
    plan(ledger, 0, [dict(id='p', entry='A', active_s=10, passive_s=duration, resource='device'),
                     dict(id='r', entry='A', active_s=5, resume='p', max_delay_s=20)])
    tick(ledger, 76, 1150.1, True)
    return plan(ledger, 76, running=[dict(id='p')])


def test_actual_public_receipts_do_not_report_zero_at_possible_shortfall(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    first = fixture(ledger)
    assert first['running']['p']['remaining_s'] == 240
    assert first['schedule_clock']['clock_resolution_s'] == .1
    before = tick(ledger, 90, 1380.6)
    assert before['schedule_clock']['time_to_threshold_s']['p'] == dict(min_s=9.4, max_s=9.6)
    seen = tick(ledger, 91, 1390.1)
    clock = seen['schedule_clock']
    assert clock['timers'][0]['estimated_remaining_s'] == 1
    assert clock['time_to_threshold_s']['p'] == dict(min_s=-.1, max_s=.1)
    active, = seen['schedule_review']['reported_running']
    assert 'status' not in active
    assert active['time_to_threshold_s'] == clock['time_to_threshold_s']['p']
    assert active['estimated_ready_in_s'] == 1
    assert active['estimated_ready_at_s'] == 1390.2
    assert active['time_to_latest_start_s'] == dict(min_s=19.9, max_s=20.1)
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    assert ledger.current()['running']['p']['remaining_s'] == 1
    assert plan(ledger, 91)['dispatch']['next_visit']['idle_s'] == 1
    ready = tick(ledger, 92, 1390.2)
    assert ready['schedule_clock']['timers'][0]['estimated_remaining_s'] == 0
    assert ready['schedule_clock']['time_to_threshold_s']['p'] == dict(min_s=-.2, max_s=0)
    assert ready['schedule_review']['reported_running'][0]['status'].startswith('estimated ready')
    assert plan(ledger, 92)['dispatch']['next_visit']['idle_s'] == 0
    assert not ledger.current()['finished']


def test_timing_uncertainty_survives_later_rev_and_independent_edit(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    fixture(ledger)
    tick(ledger, 91, 1390.1)
    changed = plan(ledger, 91, running=[dict(id='p', remaining_s=0)])
    assert changed['running']['p']['remaining_s'] == 0
    assert changed['schedule_clock']['time_to_threshold_s']['p']['max_s'] == .1
    state = ledger.path.read_bytes()
    stale = ledger.apply(dict(revision=90, version=1))
    assert stale['latest']['schedule_clock'] == changed['schedule_clock']
    assert ledger.path.read_bytes() == state
    assert plan(ledger, 91, finished=['p'])['finished'] == ['p']


def test_public_resolution_encloses_physical_deltas():
    rng = random.Random(39217)
    for _ in range(10000):
        start = rng.uniform(0, 2e5)
        required = rng.randint(1, 3000)
        actual = required + rng.uniform(-.3, .3)
        a, b = elapsed_seconds(start), elapsed_seconds(start + actual)
        first, last = elapsed_interval(a, b)
        assert first <= actual <= last
        interval = threshold_interval(a, b, required)
        assert interval['min_s'] <= required - actual <= interval['max_s']
        if interval['max_s'] <= 0:
            assert actual >= required
    with pytest.raises(ValueError):
        elapsed_interval(2, 1.9)


def test_ranges_unknown_or_same_tick():
    assert elapsed_interval(7.1, 7.1) == (0., .1)
    assert threshold_interval(7.1, 7.1, 0)['max_s'] == 0
    assert threshold_interval(52.1, 87.5, {'min_s': 30, 'max_s': 40}) == dict(min_s=-5.5, max_s=4.7)
    assert threshold_interval(52.1, 87.5, {'min_s': 30, 'max_s': None}) == dict(min_s=-5.5, max_s=None)
    assert threshold_interval(1230.7, 1231.8, 1)['max_s'] == 0


def test_public_observation_unchanged_and_no_clock_guess(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    fixture(ledger)
    raw = dict(ok=True, observation=dict(revision=91), elapsed_robot_seconds=1390.1)
    backup = deepcopy(raw)
    ledger.observe(raw)
    assert {k:raw[k] for k in backup} == backup
    assert json.loads(ledger.observation.read_text())['clock'] == 1390.1
    missing = tick(ledger, 92, None)
    assert 'schedule_clock' not in missing
    assert missing['schedule_review']['reported_running'][0]['estimated_ready_in_s'] is None


def test_protecting_readiness_does_not_invent_extra_deadline_slack(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    tick(ledger, 0, 0.)
    plan(ledger, 0, [dict(id='p', entry='A', active_s=5, passive_s=20),
                     dict(id='r', entry='B', active_s=3, resume='p', max_delay_s=2)], default_transfer_s=5)
    tick(ledger, 1, 10., True)
    plan(ledger, 1, running=[dict(id='p')])
    tick(ledger, 2, 30.)
    current = plan(ledger, 2)
    assert current['running']['p']['remaining_s'] == 1
    assert current['dispatch']['missed_windows'] == [dict(id='r', late_by_s=3)]
    assert current['schedule_review']['reported_running'][0]['latest_start_in_s'] == 2
