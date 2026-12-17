"""Pickup records stay distinct across uncertain releases, repeated labels and session restarts."""
import json

from manipulation_agent.agent.state_memory import StateMemory


def _grasp(rev):
    return ({'primitive': 'grasp', 'target': {'image_ref': f'rgb-{rev}-front', 'point': [0.5, 0.6]}},
            {'ok': True, 'effect': {'primitive': 'grasp', 'status': 'completed'},
             'observation': {'revision': rev, 'images': []}, 'robot': {'hand': 'holding_item'}})


def _place_unverified(rev):
    return ({'primitive': 'place_on_top', 'target': {'image_ref': f'rgb-{rev}-front', 'point': [0.5, 0.4]}},
            {'ok': False, 'error': {'code': 'postcondition_error', 'stage': 'released_placement_unconfirmed',
                                    'message': 'released', 'world_may_have_changed': True},
             'observation': {'revision': rev, 'images': []}, 'robot': {'hand': 'empty'}})


def _place_ok(rev):
    return ({'primitive': 'place_on_top', 'target': {'image_ref': f'rgb-{rev}-front', 'point': [0.5, 0.4]}},
            {'ok': True, 'effect': {'primitive': 'place_on_top', 'status': 'completed'},
             'observation': {'revision': rev, 'images': []}, 'robot': {'hand': 'empty'}})


def _navigate(rev):
    return ({'primitive': 'navigate_to', 'target': {'image_ref': f'rgb-{rev}-front', 'point': [0.5, 0.8]}},
            {'ok': True, 'effect': {'primitive': 'navigate_to', 'status': 'completed', 'navigation_status': 'reached'},
             'observation': {'revision': rev, 'images': []}, 'robot': {'hand': 'empty'},
             'robot_time': {'this_call': {'travel_m': 4.0, 'travel_s': 9.0}, 'total_s': 100.0 + rev}})


def test_two_pickups_at_one_location_with_one_label_keep_separate_records():
    mem = StateMemory()
    for args, result in (_grasp(1), _place_unverified(2), _grasp(3)):
        mem.observe('act', {**args, 'item_label': 'candle'}, result)
    hand = mem.public_view()['hand_holding']
    assert (hand['item'], hand['model_label']) == ('item_2', 'candle')
    assert 'holding(candle)' not in mem.build_handoff_context('')
    assert mem.for_planner()['hand_holding']['model_label'] == 'candle'
    mem.observe('act', *_place_ok(4))
    assert mem.unverified_items() == ['item_1']
    assert 'placement failed after release' in mem.public_view()['summary']
    assert mem.object_states['item_2']['verified_placement'] is True
    assert mem.public_view()['verified_placements_count'] == 1


def test_legacy_model_labels_are_migrated_with_container_and_hand_links():
    mem = StateMemory.from_dict({
        'hand_holding': {'status': 'holding_item', 'item': 'candle', 'label': 'candle'},
        'object_states': {'candle': {'id': 'candle', 'label': 'candle', 'status': 'held'}},
        'container_states': {'bin': {'items_inside': ['candle']}},
    })
    assert mem.for_planner()['hand_holding']['item'] == 'item_1'
    assert mem.container_states['bin']['items_inside'] == ['item_1']
    assert mem.object_states['item_1']['model_label'] == 'candle'
    assert StateMemory.from_dict(mem.to_dict()).to_dict() == mem.to_dict()


def test_grasp_elsewhere_after_unverified_release_is_a_new_item():
    mem = StateMemory()
    for call in (_grasp(1), _place_unverified(2), _navigate(3), _grasp(4)):
        mem.observe('act', *call)
    assert mem.hand_holding['item'] == 'item_2'
    assert mem.unverified_items() == ['item_1']


def _compat(call_id, args, receipt):
    return {'type': 'item.completed', 'item': {
        'id': call_id, 'type': 'mcp_tool_call', 'tool': 'act', 'arguments': args,
        'result': {'content': [{'type': 'text', 'text': json.dumps(receipt)}]}}}


def test_controller_replay_keeps_calls_whose_client_ids_restart_in_a_new_session():
    first = [_compat('item_1', *_grasp(1))]
    second = [_compat('item_1', *_place_ok(2))]  # codex restarts item ids in every session
    mem = StateMemory()
    assert mem.ingest_compat_events(first, namespace='segment0') == 1
    assert mem.ingest_compat_events(second, namespace='segment1') == 1
    assert mem.hand_holding['status'] == 'empty'
    assert mem.object_states['item_1']['verified_placement'] is True
    # Re-ingesting the same session is still de-duplicated.
    assert mem.ingest_compat_events(second, namespace='segment1') == 0


def test_live_memory_restores_the_pickup_across_client_sessions(tmp_path):
    # The live controller delegates state to the MCP memory server. Each
    # invocation reopens the same episode directory, regardless of CLI ids.
    from manipulation_agent.memory_server import EpisodeMemory
    cfg = dict(directory=str(tmp_path), state_memory=True, visual_history=False,
               notes=False, filtered_hand=True, rolling_steps=0, rolling_images=0)
    for rev, action in enumerate((_grasp, _place_ok, _grasp), start=1):
        session = EpisodeMemory(cfg)
        args, receipt = action(rev)
        state = receipt.pop('robot')['hand']
        receipt['hand'] = {'state': 'holding' if state == 'holding_item' else state}
        session.record('act', args, receipt, [])
    restored = EpisodeMemory(cfg).ledger
    assert restored.hand_holding['item'] == 'item_2'
    assert restored.object_states['item_1']['verified_placement'] is True
    assert restored.public_view()['verified_placements_count'] == 1
