"""Use public robot time only, including across reconnects and schedule edits."""
from manipulation_agent.agent.rolling_schedule import ScheduleLedger


def observe(ledger, revision, seconds, *, switch=False, ok=True):
    body = dict(ok=ok, observation=dict(revision=revision), elapsed_robot_seconds=seconds)
    if switch:
        body['effect'] = dict(primitive='toggle_on', status='completed',
                              verification='switch_state_after_step')
    body['private'] = dict(completed=True, id='not_public')
    ledger.observe(body)
    return body


def start(ledger, *, ok=True, switch=True, delayed=False, duration=100):
    observe(ledger, 0, 0)
    work = [dict(id='spin', entry='lab', resource='motor', active_s=10, passive_s=duration)]
    base = dict(work=work, revision=0, version=0, start_zone='lab', evidence='Observed')
    ledger.apply(base)
    observe(ledger, 1, 10, switch=switch, ok=ok)
    if delayed:
        observe(ledger, 2, 40)
    return ledger.apply(dict(base, revision=2 if delayed else 1, version=1, work=[],
                             running=[dict(id='spin', remaining_s=90, resource='motor')]))


def test_review_is_opt_in(tmp_path):
    ledger = ScheduleLedger(tmp_path)
    assert 'schedule_clock' not in start(ledger)
    assert 'schedule_clock' not in observe(ledger, 2, 55)


def test_public_duration_and_start_survive_revisions(tmp_path):
    ledger = ScheduleLedger(tmp_path, clock_review=True)
    reply = start(ledger)
    assert reply['running']['spin']['remaining_s'] == 90
    assert reply['schedule_clock']['timers'][0]['estimated_remaining_s'] == 100
    observe(ledger, 2, 75.4)
    ledger.apply(dict(start_zone='lab', version=2, revision=2, evidence='New estimate',
                      work=[], running=[dict(id='spin', remaining_s=20, resource='motor')]))
    ledger = ScheduleLedger(tmp_path, clock_review=True)
    observed = observe(ledger, 3, 100.3)
    timer, = observed['schedule_clock']['timers']
    assert timer == dict(id='spin', switch_revision=1, switch_on_s=10, elapsed_s=90.3,
                         planned_s=100, estimated_remaining_s=10)
    assert 'not_public' not in str(observed['schedule_clock'])
    assert ledger.current()['schedule_clock'] == observed['schedule_clock']
    assert 'schedule_clock' not in observe(ledger, 2, 60)
    assert 'schedule_clock' not in observe(ledger, 4, None)
    assert 'schedule_clock' not in ledger.current()
    assert observe(ledger, 5, 120)['schedule_clock']['timers'][0]['estimated_remaining_s'] == 0
    assert not ledger.current()['finished']
    ledger.apply(dict(start_zone='lab', version=3, revision=5, evidence='Observed end',
                      work=[], finished=['spin']))
    assert 'schedule_clock' not in observe(ledger, 6, 130)


def test_only_confirmed_contemporaneous_starts(tmp_path):
    for i, kw in enumerate([dict(ok=False), dict(switch=False), dict(delayed=True)]):
        folder = tmp_path / str(i)
        folder.mkdir()
        ledger = ScheduleLedger(folder, clock_review=True)
        assert 'schedule_clock' not in start(ledger, **kw)


def test_duration_range_uses_public_readings(tmp_path):
    ledger = ScheduleLedger(tmp_path, clock_review=True)
    start(ledger, duration={'min_s': 95, 'max_s': 110})
    obs = observe(ledger, 2, 105.1)
    assert obs['schedule_clock']['timers'][0]['estimated_remaining_s'] == dict(min_s=0, max_s=15)


def test_reconnect_and_memory_only_read_public_receipts(tmp_path):
    from manipulation_agent.memory_server import EpisodeMemory
    config = dict(directory=str(tmp_path), actor_solver=True, visual_history=False, state_memory=False,
                  notes=False, rolling_steps=0, rolling_images=0, schedule_clock_review=True)
    memory = EpisodeMemory(config)
    start(memory.schedule)
    memory = EpisodeMemory(config)
    reply = dict(observation=dict(revision=2), elapsed_robot_seconds=55,
                 effect={'process': {'message': 'not_public'}})
    memory.record('initialize', {}, reply, [])
    assert reply['schedule_clock']['timers'][0]['estimated_remaining_s'] == 55
    assert 'not_public' not in str(reply['schedule_clock'])
    assert reply['schedule_clock'] == reply['schedule']['schedule_clock']
    next_reply = dict(observation=dict(revision=3), elapsed_robot_seconds=87)
    memory.record('look', {'revision': 2}, next_reply, [])
    assert next_reply['schedule_clock']['timers'][0]['estimated_remaining_s'] == 23


def test_no_guess_between_two_new_running_rows(tmp_path):
    ledger = ScheduleLedger(tmp_path, clock_review=True)
    observe(ledger, 0, 0)
    work = [dict(id=key, entry='lab', active_s=3, passive_s=60, resource=key) for key in ['a', 'b']]
    base = dict(work=work, revision=0, version=0, start_zone='lab', evidence='Seen')
    ledger.apply(base)
    observe(ledger, 1, 10, switch=True)
    reply = ledger.apply(dict(base, revision=1, version=1, work=[],
                              running=[dict(id=key, resource=key, remaining_s=55) for key in ['a', 'b']]))
    assert 'schedule_clock' not in reply
    assert 'schedule_clock' not in observe(ledger, 2, 25)


def test_snapshot_does_not_leak_into_a_disabled_session(tmp_path):
    ledger = ScheduleLedger(tmp_path, clock_review=True)
    assert 'schedule_clock' in start(ledger)
    assert 'schedule_clock' not in ScheduleLedger(tmp_path).current()
    observe(ledger, 2, 23)
    stale = ledger.apply(dict(revision=1, version=1))
    assert not stale['ok'] and 'schedule_clock' not in stale['latest']
