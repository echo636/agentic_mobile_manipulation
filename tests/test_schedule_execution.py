"""Check the opt-in schedule against public receipts and small independent schedules."""
from copy import deepcopy
from itertools import permutations
import json
import random

import pytest

from manipulation_agent.agent.rolling_schedule import ScheduleLedger, TOOL
from manipulation_agent.agent.schedule_dispatch import dispatch
from manipulation_agent.memory_server import EpisodeMemory, memory_catalog


def work(key, seconds, **fields):
    return dict(id=key, active_s=seconds, entry='a', **fields)


def observe(ledger, revision, clock, switch=False):
    body = dict(observation={'revision': revision}, elapsed_robot_seconds=clock, ok=True,
                private={'completed': True, 'target': 'hidden'})
    if switch:
        body['effect'] = dict(primitive='toggle_on', status='completed', verification='switch_state_after_step')
    ledger.observe(body)
    return body


def apply(ledger, rows=(), **fields):
    version = ledger.current()['version'] if ledger.current() else 0
    revision = json.loads(ledger.observation.read_bytes())['revision']
    return ledger.apply(dict(work=list(rows), version=version, revision=revision, start_zone='a',
                             evidence='Measured public action times', default_transfer_s=5, **fields))


def test_unmodified_baseline_schema(tmp_path):
    original = deepcopy(TOOL)
    cfg = dict(directory=str(tmp_path), actor_solver=True, notes=False, visual_history=False,
               state_memory=False, rolling_steps=0, rolling_images=0)
    extra = {**cfg, 'schedule_execution_review': True}
    assert 'reopen' in memory_catalog([], extra)[0]['inputSchema']['properties']
    assert memory_catalog([], cfg)[0] == TOOL == original
    memory = EpisodeMemory(cfg)
    observe(memory.schedule, 0, 0)
    apply(memory.schedule, [work('x', 1, passive_s=20)])
    body = observe(memory.schedule, 1, 10, True)
    assert 'schedule_review' not in body
    with pytest.raises(ValueError, match='Supply'):
        apply(memory.schedule, running=[dict(id='x')])


def test_control_and_execution_review_share_full_memory_tools(tmp_path):
    common = dict(directory=str(tmp_path), notes=True, visual_history=True, state_memory=True,
                  rolling_steps=0, rolling_images=0)
    control = memory_catalog([], common)
    config = dict(common, actor_solver=True, schedule_execution_review=True)
    enabled = memory_catalog([], config)
    assert [s for s in enabled if s['name'] != 'solve_schedule'] == control
    memory = EpisodeMemory(config)
    memory.notes.update(working='Unverified observation', step=1)
    assert EpisodeMemory(config).notes.read()['working'] == 'Unverified observation'


def test_live_times_and_overdue_window_survive_reconnect(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('start', 10, passive_s=60, resource='unit'),
            work('return', 5, resume='start', max_delay_s=6),
            work('independent', 90, after_active=['start'])]
    plan = apply(ledger, rows)
    assert plan['order'] == ['start', 'return', 'independent']
    assert rows[-1].get('after') is None
    observe(ledger, 1, 10.1, True)
    first = apply(ledger, running=[dict(id='start')])
    assert first['running']['start']['remaining_s'] == 60
    assert first['dispatch']['next_visit']['idle_s'] == 60
    assert first['schedule_clock']['timers'][0]['elapsed_s'] == 0
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    body = observe(ledger, 2, 63.7)
    item, = body['schedule_review']['reported_running']
    assert item['estimated_ready_in_s'] == 7 and item['latest_start_in_s'] == 13
    assert ledger.current()['schedule_review'] == body['schedule_review']
    assert 'hidden' not in str(ledger.current())
    overdue = observe(ledger, 3, 81.1)
    assert overdue['schedule_review']['reported_running'][0]['latest_start_in_s'] == -5
    assert not ledger.current()['finished']
    assert apply(ledger)['dispatch']['missed_windows'] == [dict(id='return', late_by_s=5)]


def test_concurrent_work_absorbs_wait_and_delays_resource_reuse(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('cycle', 10, passive_s=60, resource='m'),
                   work('second', 20, resource='m'), work('recover', 4, resume='cycle'),
                   work('elsewhere', 25, exit='b')])
    observe(ledger, 1, 10, True)
    result = apply(ledger, running=[dict(id='cycle')])
    assert result['order'] == ['elsewhere', 'recover', 'second']
    assert result['estimated_s'] == 84
    assert result['dispatch']['idle_s'] == 30
    assert result['dispatch']['transfer_s'] == 5
    seen = observe(ledger, 2, 23.1)
    assert seen['schedule_review']['reported_running'][0]['return_work'] == 'recover'
    corrected = apply(ledger, running=[dict(id='cycle', remaining_s=30)])
    assert corrected['running']['cycle']['remaining_s'] == 30
    assert corrected['schedule_clock']['timers'][0]['estimated_remaining_s'] == 47


def test_reopen_is_transactional_and_does_not_reuse_a_switch(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('process', 5, passive_s=10), work('other', 2)])
    observe(ledger, 1, 5, True)
    apply(ledger, running=[dict(id='process')], finished=['other'])
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        apply(ledger, reopen=['process'], running=[dict(id='process')])
    assert ledger.path.read_bytes() == before
    again = apply(ledger, reopen=['process', 'other'])
    assert not again['running'] and not again['finished']
    assert not again.get('schedule_clock') and set(again['order']) == {'process', 'other'}
    with pytest.raises(ValueError):
        apply(ledger, running=[dict(id='process')])
    observe(ledger, 2, 21, True)
    assert apply(ledger, running=[dict(id='process')])['schedule_clock']['timers'][0]['switch_revision'] == 2


def test_ambiguous_or_unverified_edge_never_sets_implicit_start(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work(k, 5, passive_s=10) for k in ('a', 'b')])
    with pytest.raises(ValueError):
        apply(ledger, running=[dict(id='a')])
    observe(ledger, 1, 5, True)
    with pytest.raises(ValueError):
        apply(ledger, running=[dict(id='a'), dict(id='b')])
    observe(ledger, 2, 7)
    with pytest.raises(ValueError):
        apply(ledger, running=[dict(id='b')])
    assert not ledger.current()['running']


def test_unknown_durations_and_deadlock_are_reported_as_such(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    plan = apply(ledger, [work('x', 1, passive_s=None), work('return', 2, resume='x')])
    assert plan['order'] is None and plan['status'] == 'return_timing_unresolved'
    plan = apply(ledger, [work('x', 1, passive_s=dict(min_s=10, max_s=20))])
    assert plan['estimated_s'] == 18 and plan['status'] == 'estimated_order'
    plan = apply(ledger, [work('x', 1, passive_s=10, resource='r'),
                          work('conflict', 1, resource='r', after=['x']),
                          work('return', 1, resume='x', after=['conflict'])])
    assert plan['status'] == 'review_resource_dependencies' and not plan['next_work']


def test_complete_does_not_release_a_resource_before_recovery(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('a', 1, passive_s=25, resource='site'),
                   work('b', 10, resource='site'),
                   work('recover', 1, resume='a', max_delay_s=5)])
    observe(ledger, 1, 2, True)
    apply(ledger, running=[dict(id='a')])
    observe(ledger, 2, 36.4)
    plan = apply(ledger, finished=['a'])
    assert plan['order'] == ['recover', 'b']
    assert plan['dispatch']['missed_windows'] == [dict(id='recover', late_by_s=4)]
    assert apply(ledger, finished=['recover'])['order'] == ['b']


def test_inactive_conditional_return_exposes_a_conflict(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('a', 1, passive_s=25, resource='site'),
                   work('b', 10, resource='site'),
                   work('recover', 1, resume='a', conditions=[dict(name='access', value='yes')])])
    observe(ledger, 1, 2, True)
    result = apply(ledger, running=[dict(id='a')])
    assert result['status'] == 'review_resource_dependencies'
    assert apply(ledger, facts=[dict(name='access', value='yes')])['order'] == ['recover', 'b']


def test_dispatch_matches_exhaustive_enumeration_for_small_point_models():
    rng = random.Random(73)
    for _ in range(18):
        rows = [dict(id=str(i), entry=rng.choice('abc'), exit=rng.choice('abc'),
                     active_s=rng.randrange(1, 21), passive_s=rng.randrange(12),
                     resource=rng.choice(('a', 'b', None))) for i in range(5)]
        rows[3].update(after=['0'], resume='0', max_delay_s=7)
        rows[4].update(after=['1'])
        order = dispatch(dict(work=rows, start_zone='a', default_transfer_s=4), {}, signed_ready={})
        candidates = []
        for seq in permutations(range(len(rows))):
            if seq.index(0) > seq.index(3) or seq.index(1) > seq.index(4):
                continue
            if rows[0]['resource'] and any(rows[i]['resource'] == rows[0]['resource']
                    for i in seq[seq.index(0)+1:seq.index(3)]):
                continue
            t = travel = idle = late = 0
            loc, ready, resources = 'a', {}, {}
            for i in seq:
                row = rows[i]
                move = 4 * int(loc != row['entry'])
                travel += move
                t += move
                start = max([t, resources.get(row['resource'], 0)] + [ready[k] for k in row.get('after', [])])
                idle += start - t
                if i == 3:
                    late = max(0, start - ready['0'] - 7)
                loc, t = row['exit'], start + row['active_s']
                ready[str(i)] = t + row['passive_s']
                if row['resource']:
                    resources[row['resource']] = ready[str(i)]
            candidates.append((late, max(ready.values()), travel, idle))
        costs = order['dispatch']
        assert order['status'] == 'optimal_in_model'
        assert (sum(x['late_by_s'] for x in costs['missed_windows']), order['estimated_s'],
                costs['transfer_s'], costs['idle_s']) == min(candidates)


def test_departure_budget_uses_directional_return_and_updates_with_elapsed_time(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('start', 10, passive_s=50, resource='instrument'),
            dict(id='return', active_s=4, entry='b', resume='start', max_delay_s=8)]
    apply(ledger, rows, transfers=[
        dict(origin='a', destination='b', seconds=dict(min_s=5, max_s=12)),
        dict(origin='b', destination='a', seconds=30)])
    body = observe(ledger, 1, 30.1, True)
    assert body['schedule_review']['unassigned_activation']['switch_revision'] == 1
    start = apply(ledger, running=[dict(id='start')])
    measured = start['schedule_review']['last_matched_plan_to_report']
    assert measured == dict(id='start', planned_revision=0, reported_revision=1,
                            expected_s=10, elapsed_to_report_s=30.1, difference_s=20.1)
    assert 'unassigned_activation' not in start['schedule_review']
    observe(ledger, 2, 76.2)
    current = ScheduleLedger(tmp_path, execution_review=True).current()
    assert current['running']['start']['remaining_s'] == 4
    alert, = current['schedule_review']['return_windows']
    assert alert == dict(id='return', latest_start_at_s=88.1, if_departing_from='a',
                         destination='b', travel_s=dict(min_s=5, max_s=12),
                         time_before_departure_s=-1, time_before_departure_best_case_s=6)
    before = ledger.path.read_bytes()
    stale = ledger.apply(dict(version=0, revision=1))
    assert not stale['ok'] and stale['latest'] == current
    assert ledger.path.read_bytes() == before
    observe(ledger, 3, 90.1)
    finished = apply(ledger, finished=['start'])
    assert finished['schedule_review']['return_windows'][0]['time_before_departure_s'] == -14
    assert 'return_windows' not in apply(ledger, finished=['return'])['schedule_review']


def test_explicit_late_registration_uses_original_receipt_only_once(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('one', 20, passive_s=120), work('two', 60, passive_s=30)])
    observe(ledger, 1, 44.7, True)
    observe(ledger, 2, 100.1)
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    pending = ledger.current()['schedule_review']['unassigned_activation']
    assert pending == dict(switch_revision=1, switch_on_s=44.7, elapsed_s=55.4)
    with pytest.raises(ValueError, match='unassigned'):
        apply(ledger, running=[dict(id='one', switch_revision=2)])
    registered = apply(ledger, running=[dict(id='one', switch_revision=1)])
    assert registered['running']['one']['remaining_s'] == 65
    assert registered['schedule_clock']['timers'][0]['estimated_remaining_s'] == 65
    assert 'unassigned_activation' not in registered['schedule_review']
    with pytest.raises(ValueError, match='unassigned'):
        apply(ledger, running=[dict(id='two', switch_revision=1)])
    observe(ledger, 3, 111)
    corrected = apply(ledger, running=[dict(id='one', total_s=100)])
    assert corrected['running']['one']['remaining_s'] == 34
    assert corrected['schedule_clock']['timers'][0]['estimated_remaining_s'] == 54
    assert 'hidden' not in json.dumps(ledger.current())


def test_multiple_starts_require_explicit_public_association(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('earlier', 8, passive_s=90), work('latest', 5, passive_s=30)])
    observe(ledger, 1, 10, True)
    observe(ledger, 2, 21, True)
    with pytest.raises(ValueError, match='unassigned'):
        apply(ledger, running=[dict(id='earlier', switch_revision=1)])
    with pytest.raises(ValueError, match='unassigned'):
        apply(ledger, running=[dict(id=i, switch_revision=2) for i in ('earlier', 'latest')])
    r = apply(ledger, running=[dict(id='earlier', remaining_s=80), dict(id='latest', switch_revision=2)])
    assert 'last_matched_plan_to_report' not in r['schedule_review']
    timer, = r['schedule_clock']['timers']
    assert timer['id'] == 'latest' and timer['elapsed_s'] == 0
    assert r['running']['earlier']['remaining_s'] == 80


def test_no_fabricated_cost_or_departure_when_information_is_missing(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    apply(ledger, [work('initial', 10, passive_s=10),
                   dict(id='visit', entry='b', active_s=3, resume='initial', max_delay_s=9)],
          transfers=[dict(origin='a', destination='b', seconds=None)])
    observe(ledger, 1, 10, True)
    plan = apply(ledger, running=[dict(id='initial')])
    review = plan['schedule_review']
    assert 'last_matched_plan_to_report' not in review
    assert 'time_before_departure_s' not in review['return_windows'][0]
    assert review['return_windows'][0]['latest_start_at_s'] == 29
    assert 'switch_revision' not in TOOL['inputSchema']['properties']['running']['items']['properties']


def test_delay_sensitivity_does_not_count_the_return_action_or_start_operation(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('trigger', 100, passive_s=20),
            work('return', 80, resume='trigger', max_delay_s=5),
            work('job', 15, after_active=['trigger'])]
    nominal = dispatch(dict(work=[rows[0], dict(rows[1], after=['trigger']),
                                   dict(rows[2], after=['trigger'])],
                            start_zone='a'), {}, signed_ready={})
    assert nominal['order'] == ['trigger', 'job', 'return']
    safe = apply(ledger, rows)
    assert safe['order'] == ['trigger', 'return', 'job']
    assert safe['dispatch']['delay_check']['exposed'] == []
    observe(ledger, 1, 100, True)
    underway = apply(ledger, running=[dict(id='trigger')])
    assert underway['order'] == ['return', 'job']
    forced = apply(ledger, [dict(rows[1], after=['job'])])
    assert forced['order'] == ['job', 'return']
    assert forced['dispatch']['missed_windows'] == []
    assert forced['dispatch']['delay_check']['exposed'] == [dict(id='return', worst_late_by_s=5)]
    assert forced['estimated_s'] == 100


def test_a_finished_parent_still_holds_its_resource_when_time_is_missing(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('start', 10, passive_s=60, resource='m'),
            work('return', None, resume='start', resource='m'),
            work('other', 1, resource='m')]
    apply(ledger, rows)
    observe(ledger, 1, 70)
    result = apply(ledger, finished=['start'])
    assert result['next_work'] == ['return']
    assert [x['id'] for x in result['first_choices']] == ['return']
    assert apply(ledger, finished=['return'])['order'] == ['other']


@pytest.mark.parametrize("factor", [None, 10, 15, 20, 31])
def test_delay_envelopes_match_explicit_perturbations_including_overlap(factor):
    # Re-simulate every eligible ordering once for every possible delayed
    # segment. Avoid using any dispatch implementation for the oracle.
    rng = random.Random(4700)
    for _ in range(20):
        jobs = [dict(id=str(i), entry=rng.choice('abc'), exit=rng.choice('abc'),
                     active_s=rng.randrange(1, 15), passive_s=rng.randrange(26),
                     resource=rng.choice(('k', 'm', None))) for i in range(5)]
        jobs[3].update(after=['0'], resume='0', max_delay_s=rng.randrange(15))
        jobs[4].update(after=['1'], resume='1', max_delay_s=rng.randrange(20))
        moves = {(a, b): rng.randrange(1, 12) for a, b in permutations('abc', 2)}
        via = [dict(origin=a, destination=b, seconds=t) for (a, b), t in moves.items()]

        def timeline(seq, doubled=None, trigger=None):
            def duration(index, kind, cost):
                if trigger is not None and seq.index(index) > seq.index(trigger):
                    return (cost * factor + 9) // 10
                return cost * (2 if doubled == (index, kind) else 1)

            zone = 'a'
            time = distance = idle = 0
            ready, busy, late = {}, {}, {}
            for i in seq:
                row = jobs[i]
                move = duration(i, 'move', moves.get((zone, row['entry']), 0))
                time += move
                distance += move
                start = max([time, busy.get(row['resource'], 0)] +
                            [ready[p] for p in row.get('after', ())])
                idle += start - time
                if 'resume' in row:
                    late[i] = max(0, start - ready[row['resume']] - row['max_delay_s'])
                time = start + duration(i, 'work', row['active_s'])
                ready[str(i)] = time + row['passive_s']
                if row['resource']:
                    busy[row['resource']] = ready[str(i)]
                zone = row['exit']
            return late, max(ready.values()), distance, idle

        candidates = []
        for seq in permutations(range(5)):
            if any(seq.index(i) > seq.index(i + 3) or jobs[i]['resource'] and any(
                    jobs[k]['resource'] == jobs[i]['resource']
                    for k in seq[seq.index(i)+1:seq.index(i+3)]) for i in (0, 1)):
                continue
            late, finish, distance, idle = timeline(seq)
            if factor is None:
                scenarios = [timeline(seq, (j, kind))[0] for j in seq for kind in ('move', 'work')]
                risk = [max(s[i] for s in scenarios) for i in (3, 4)]
            else:
                risk = [timeline(seq, trigger=i-3)[0][i] for i in (3, 4)]
            candidates.append((sum(x > 0 for x in late.values()), sum(late.values()),
                               sum(x > 0 for x in risk), sum(risk), finish, distance, idle))

        actual = dispatch(dict(work=jobs, start_zone='a', transfers=via), {},
                          signed_ready={}, consider_delays=True, shared_factor_tenths=factor)
        costs = actual['dispatch']
        late, risk = costs['missed_windows'], costs['delay_check']['exposed']
        assert actual['status'] == 'optimal_in_model'
        assert (len(late), sum(x['late_by_s'] for x in late), len(risk),
                sum(x['worst_late_by_s'] for x in risk), actual['estimated_s'],
                costs['transfer_s'], costs['idle_s']) == min(candidates)


def test_partial_plan_retains_start_dependencies_and_never_guesses_a_duration(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('load', 20, resource='r'),
            work('process', 10, resource='r', passive_s=None, after=['load']),
            work('fetch', 12, after_active=['process']),
            work('recover', 10, resume='process'),
            work('serve', 5, after=['recover']),
            work('another', 10, resource='r')]
    result = apply(ledger, rows)
    assert result['order'] is None and 'estimated_s' not in result
    assert result['planned_prefix'] == ['load', 'process', 'fetch']
    assert result['outside_prefix'] == ['another', 'recover', 'serve']
    assert result['unknown_results'] == ['process']
    observe(ledger, 1, 15.3)
    second = apply(ledger, finished=['load'])
    assert second['prefix_dispatch']['next_visit']['result_in_s'] is None
    assert second['next_work'] == ['process']
    observe(ledger, 2, 25.3, True)
    underway = apply(ledger, running=[dict(id='process', remaining_s=None)])
    assert underway['planned_prefix'] == ['fetch']
    assert underway['next_work'] == ['fetch']
    assert underway['schedule_review']['next_planned'] == ['fetch']
    assert 'another' not in [r['id'] for r in underway['first_choices']]
    assert underway['schedule_review']['reported_running'][0]['estimated_ready_in_s'] is None
    observe(ledger, 3, 64.1)
    after = apply(ledger, finished=['process', 'fetch'])
    assert after['order'][0] == 'recover'
    assert set(after['order']) == {'recover', 'serve', 'another'}
    assert 'unknown_results' not in after and 'planned_prefix' not in after


def test_uncertain_duration_blocks_only_its_own_successors(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('a', 20, passive_s=dict(min_s=10, max_s=None)),
            work('b', 20, passive_s=30),
            work('use_a', 5, resume='a'), work('use_b', 10, resume='b', max_delay_s=5)]
    result = apply(ledger, rows)
    assert result['unknown_results'] == ['a']
    assert result['outside_prefix'] == ['use_a']
    assert set(result['planned_prefix']) == {'a', 'b', 'use_b'}
    assert 'delay_check' in result['prefix_dispatch']
    assert apply(ledger, [dict(rows[0], passive_s=20)])['status'] == 'optimal_in_model'


def test_slowdown_uses_distinct_aligned_reports_and_leaves_nominal_times_alone(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    chain = [work('a', 10), work('b', 10, after=['a']), work('c', 10, after=['b']),
             work('launch', 10, after=['c'], passive_s=20),
             work('job', 8, after_active=['launch']),
             work('return', 60, resume='launch', max_delay_s=0)]
    assert apply(ledger, chain)['dispatch']['delay_check']['factor'] == 2
    observe(ledger, 1, 40)
    first = apply(ledger, finished=['a'])
    assert first['dispatch']['delay_check']['matched_samples'] == 1
    assert first['dispatch']['delay_check']['factor'] == 2
    # A reconnect and a duplicate report do not add a sample.
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 1, 40)
    assert apply(ledger, finished=['a'])['dispatch']['delay_check']['matched_samples'] == 1
    observe(ledger, 2, 80)
    second = apply(ledger, finished=['a', 'b'])
    assert second['dispatch']['delay_check']['factor'] == 3
    assert second['dispatch']['delay_check']['matched_samples'] == 2
    assert second['order'] == ['c', 'launch', 'return', 'job']
    assert second['estimated_s'] == 108
    observe(ledger, 3, 100)
    assert apply(ledger, finished=['c'])['dispatch']['delay_check']['factor'] == 2


@pytest.mark.parametrize("scenario", ["wait", "gap", "passive", "late", "mixed", "edited", "missing"])
def test_slowdown_does_not_learn_from_ambiguous_spans(tmp_path, scenario):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    a = work('a', 10, passive_s=50 if scenario in ('passive', 'late') else 0)
    rest = [work('b', 10, after=['a']), work('launch', 10, after=['b'], passive_s=20),
            work('return', 30, resume='launch', max_delay_s=0)]
    assert apply(ledger, [a, *rest])['order'][0] == 'a'
    if scenario == 'wait':
        ledger.observe({'observation': {'revision': 1}, 'elapsed_robot_seconds': 20}, primitive='wait')
        observe(ledger, 1, 20)
    elif scenario == 'late':
        observe(ledger, 1, 10, True)
    elif scenario != 'gap':
        observe(ledger, 1, None if scenario == 'missing' else 10)
    observe(ledger, 2, 80)
    if scenario == 'late':
        result = apply(ledger, running=[dict(id='a', switch_revision=1)])
    elif scenario == 'edited':
        result = apply(ledger, [work('a', 25)], finished=['a'])
    else:
        result = apply(ledger, finished=['a', 'b'] if scenario == 'mixed' else ['a'])
    assert result['dispatch']['delay_check']['matched_samples'] == 0


def test_shared_slowdown_includes_all_trips_and_work_after_launch(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    observe(ledger, 0, 0)
    rows = [work('a', 120, passive_s=30), dict(id='b', entry='b', active_s=10, after_active=['a']),
            work('c', 100, after=['b'], resume='a', max_delay_s=0)]
    plan = apply(ledger, rows)
    costs = plan['dispatch']
    assert costs['missed_windows'] == []
    assert costs['delay_check']['exposed'] == [dict(id='c', worst_late_by_s=10)]
    assert plan['estimated_s'] == 250
    observe(ledger, 1, 120, True)
    assert apply(ledger, running=[dict(id='a')])['dispatch']['delay_check']['exposed'] == [
        dict(id='c', worst_late_by_s=10)]
    observe(ledger, 2, 130)
    assert apply(ledger)['dispatch']['delay_check']['exposed'] == [dict(id='c', worst_late_by_s=20)]
