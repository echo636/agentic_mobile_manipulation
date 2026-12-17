"""Public schedule edits used when the actor changes planning granularity."""
from manipulation_agent.agent.advisor_ordering import COST_MODEL
from manipulation_agent.agent.rolling_schedule import ScheduleLedger
from manipulation_agent.memory_server import memory_catalog


def test_move_guidance_is_local_to_the_actor_solver():
    flags = dict(visual_history=False, notes=False, state_memory=False)
    assert memory_catalog([], flags) == []
    for review in (False, True):
        tool, = memory_catalog([], dict(flags, actor_solver=True, schedule_execution_review=review))
        props = tool['inputSchema']['properties']
        fields = props['work']['items']['properties']
        assert 'pickup' in fields['entry']['description']
        assert 'delivery' in fields['exit']['description']
        assert 'internal travel' in fields['active_s']['description']
        assert props['finished']['type'] == 'array'
    shared = COST_MODEL['properties']['work']['items']['properties']
    assert shared['entry'] == shared['exit'] == {'type': 'string'}


def test_refine_pending_moves_then_batch_progress_across_handoff(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    ledger.observe(dict(observation={'revision': 0}, elapsed_robot_seconds=0))
    initial = ledger.apply(dict(
        version=0, revision=0, start_zone='a', default_transfer_s=8, evidence='Initial survey',
        work=[dict(id='sort', entry='a', active_s=60),
              dict(id='check', entry='a', active_s=5, after=['sort'])]))
    assert initial['order'] == ['sort', 'check']

    # Only the destinations learned from observation have changed the available choices.
    ledger.observe(dict(observation={'revision': 1}, elapsed_robot_seconds=2))
    moves = [dict(id=k, entry=origin, exit=target, active_s=15)
             for k, origin, target in [('p', 'a', 'b'), ('q', 'a', 'b'),
                                       ('r', 'b', 'a'), ('s', 'b', 'a')]]
    plan = ledger.apply(dict(
        version=initial['version'], revision=1, start_zone='a', evidence='Pickup and delivery zones identified',
        withdraw=['sort'], work=moves + [dict(id='check', entry='a', active_s=5,
                                            after=[m['id'] for m in moves])]))
    by_id = {m['id']: m for m in moves}
    assert plan['order'][-1] == 'check'
    assert [by_id[k]['entry'] for k in plan['order'][:-1]] == ['a', 'b', 'a', 'b']
    assert plan['dispatch']['transfer_s'] == 0
    assert plan['estimated_s'] == 65

    for rev in (2, 3):
        ledger.observe(dict(observation={'revision': rev}, elapsed_robot_seconds=2 + (rev - 1) * 15))
    done = plan['order'][:2]
    updated = ledger.apply(dict(version=plan['version'], revision=3, start_zone='a',
                                evidence='Two verified placements', finished=done, work=[]))
    resumed = ScheduleLedger(tmp_path, execution_review=True).current()
    assert resumed['version'] == updated['version'] == plan['version'] + 1
    assert resumed['finished'] == done
    assert set(resumed['order']) == set(plan['order'][2:])
    assert resumed['order'][-1] == 'check'
    assert resumed['estimated_s'] == 35


def test_batched_completion_can_accompany_a_live_start(tmp_path):
    ledger = ScheduleLedger(tmp_path, execution_review=True)
    ledger.observe(dict(observation={'revision': 0}, elapsed_robot_seconds=0))
    ledger.apply(dict(
        version=0, revision=0, start_zone='a', evidence='One shared operation',
        work=[dict(id='prepare', entry='a', active_s=20),
              dict(id='load', entry='a', active_s=10, after=['prepare']),
              dict(id='run', entry='a', active_s=10, after=['load'], passive_s=90),
              dict(id='collect', entry='a', active_s=10, resume='run')]))
    ledger.observe(dict(observation={'revision': 3}, elapsed_robot_seconds=40, ok=True,
                        effect=dict(primitive='toggle_on', status='completed',
                                    verification='switch_state_after_step')))
    now = ledger.apply(dict(version=1, revision=3, start_zone='a', evidence='Activation confirmed',
                            work=[], finished=['prepare', 'load'], running=[dict(id='run')]))
    assert now['order'] == ['collect']
    assert now['dispatch']['next_visit']['idle_s'] == 90
    assert now['schedule_clock']['timers'][0]['switch_revision'] == 3
