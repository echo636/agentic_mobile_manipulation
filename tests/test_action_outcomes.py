import json
import tempfile
import unittest
from pathlib import Path

from manipulation_agent.evidence_server import Feedback, public_result, txt
from test_action_evidence import body, cmd, packet


class PublicActionOutcomes(unittest.TestCase):
    def test_motor_stopwatch_reaches_gallery_memory_and_planner_receipt(self):
        import base64
        from unittest.mock import patch
        from mcp import types
        from manipulation_agent.agent.planning_subagent import PlanningSubagent
        from manipulation_agent.memory_server import EpisodeMemory
        from manipulation_agent.observations.mock_rgb import MockRGBBackend
        from manipulation_agent.records import Recorder
        from manipulation_agent.runtime.robot_clock import RobotClock
        from manipulation_agent.runtime.vision_harness import VisionHarness

        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', MAS_PUBLIC_ELAPSED_CLOCK='1'):
            root = Path(tmp) / 'episode'
            backend = MockRGBBackend(root)
            backend.robot_clock = RobotClock()
            motor = VisionHarness(backend, Recorder(root, {'backend': 'mock'}), profile='minimal')
            memory = EpisodeMemory(dict(directory=str(root/'memory'), state_memory=True, visual_history=True,
                                        notes=False, rolling_steps=0, rolling_images=0))
            feedback = Feedback('evidence')
            planner = PlanningSubagent(instruction='Move', model='fixture', effort='low', request=None,
                                       output=root/'planner', capabilities=[])
            self.addCleanup(planner.events.close)

            def call(name, args, request_id):
                raw = motor.call(name, args, request_id)
                parts = [txt(raw)]
                for frame in raw['observation']['images']:
                    data, mime = backend.image_bytes(frame['image_ref'])
                    parts.append(types.ImageContent(type='image', mimeType=mime, data=base64.b64encode(data).decode()))
                reply = feedback.receive(name, args, types.CallToolResult(content=parts))
                result = body(reply)
                memory.record(name, args, result, reply.content[1:])
                planner.observe(name, args, types.CallToolResult(content=[txt(result), *reply.content[1:]]))
                return result

            start = call('initialize', {}, 'start')
            self.assertEqual(start['elapsed_robot_seconds'], 0)
            self.assertIn('clock=0.0s', start['state_memory']['summary'])

            def move(*args, **kwargs):
                backend.robot_clock.add_motion(1.37, 5.744, turn_seconds=0.)
                return {'nav_status': 'reached'}

            backend.execute_visual = move
            args = cmd('navigate_to', 0)
            args['target']['image_ref'] = motor.snapshot['images'][0]['image_ref']
            moved = call('act', args, 'move')
            self.assertEqual(moved['elapsed_robot_seconds'], 5.7)
            self.assertEqual(planner.elapsed_robot_seconds, 5.7)
            planner.observe('act', args, types.CallToolResult(content=[
                txt({'ok': False, 'error': {'code': 'observation_unavailable'}})]))
            self.assertIsNone(planner.elapsed_robot_seconds)
            self.assertIn('clock=5.7s', moved['state_memory']['summary'])
            self.assertEqual(list(moved['state_memory']['measured_travel_s'].values()), [5.7])
            self.assertIsNone(memory.ledger.travel_edges()[0]['meters'])
            self.assertNotIn('robot_time', moved)

            with patch.dict('os.environ', MAS_PUBLIC_ELAPSED_CLOCK='0'):
                raw = motor.call('initialize', {}, 'disabled')
                self.assertNotIn('elapsed_robot_seconds', raw)
            del backend.robot_clock
            raw = motor.call('initialize', {}, 'missing')
            self.assertNotIn('elapsed_robot_seconds', raw)

    def test_gallery_and_state_agree_on_public_and_legacy_navigation_receipts(self):
        from manipulation_agent.memory_server import EpisodeMemory

        cases = [
            ({'ok': True}, 'unconfirmed'),
            ({'ok': True, 'effect': {'status': 'incomplete'}}, 'failed'),
            ({'ok': False, 'effect': {'status': 'request_processed'}}, 'failed'),
            ({'ok': None, 'effect': {'status': 'started'}}, 'unconfirmed'),
            ({'ok': True, 'effect': {'status': 'completed', 'navigation_status': 'endpoint_applied'}}, 'unconfirmed'),
            ({'ok': True, 'outcome': 'success', 'effect': {'status': 'approached'}}, 'success'),
        ]
        for receipt, expected in cases:
            with self.subTest(receipt=receipt), tempfile.TemporaryDirectory() as tmp:
                memory = EpisodeMemory(dict(directory=tmp, state_memory=True, visual_history=True,
                                            notes=False, rolling_steps=0, rolling_images=0))
                camera = packet(1)
                result = {**receipt, 'observation': body(camera)['observation']}
                memory.record('act', cmd('navigate_to', 0), result, camera.content[1:])
                self.assertEqual(memory.gallery.records[-1]['outcome'], expected)
                self.assertEqual(memory.ledger.failure_streak['count'], int(expected == 'failed'))
                self.assertEqual(memory.ledger.current_location != 'loc_0', expected == 'success')

    def test_unmeasured_memory_clock_is_unknown_and_gaps_are_not_charged_to_one_move(self):
        from manipulation_agent.agent.state_memory import StateMemory

        mem = StateMemory()
        mem.observe('initialize', {}, {'observation': {'revision': 0}})
        self.assertIn('clock=unknown', mem.public_view()['summary'])
        for rev, elapsed in [(1, 10.), (3, 40.), (4, 46.)]:
            mem.observe('act', {'revision': rev - 1, 'primitive': 'navigate_to'},
                        dict(ok=True, outcome='success', effect={'status':'completed', 'navigation_status':'reached'},
                             elapsed_robot_seconds=elapsed, observation={'revision':rev}))
        self.assertEqual([r['seconds'] for r in mem.travel_edges()], [6.])
        self.assertIsNone(StateMemory.from_dict({'steps_observed':21,'robot_clock_s':0.}).robot_clock_s)
        self.assertEqual(StateMemory.from_dict(mem.to_dict()).robot_clock_s, 46.)

    def test_settled_attachment_reaches_the_actor_and_memory_without_a_hand_sensor(self):
        from manipulation_agent.memory_server import EpisodeMemory
        from manipulation_agent.observations.mock_rgb import MockRGBBackend
        from manipulation_agent.records import Recorder
        from manipulation_agent.runtime.vision_harness import VisionHarness

        for primitive in ('attach', 'hang'):
            with self.subTest(primitive=primitive), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / 'episode'
                backend = MockRGBBackend(root)
                backend.execute_visual = lambda *a, **kw: {
                    'primitive': primitive, 'postcondition': 'AttachedTo.get_value_after_settling',
                    'private_grounding': 'PRIVATE_MOUNT',
                }
                harness = VisionHarness(backend, Recorder(root, {'backend': 'mock'}), profile='minimal')
                args = cmd(primitive, 0)
                args['target']['image_ref'] = harness.snapshot['images'][0]['image_ref']
                raw = harness.call('act', args, 'attach-1')
                for feedback in (False, True):
                    receipt = public_result('act', args, raw, controller_feedback=feedback)
                    self.assertIs(receipt['ok'], True)
                    self.assertEqual(receipt['hand']['state'], 'unavailable')
                    self.assertEqual(receipt['effect']['verification'], 'attachment_after_settling')
                    self.assertNotIn('PRIVATE', str(receipt))
                memory = EpisodeMemory(dict(directory=tmp, state_memory=True, visual_history=False,
                                            notes=False, rolling_steps=0, rolling_images=0))
                memory.record('act', {'primitive': 'grasp', 'item_label': 'bulb'},
                              {'ok': True, 'outcome': 'success', 'effect': {'status': 'completed'}}, [])
                memory.record('act', args, receipt, [])
                self.assertEqual(receipt['state_memory']['hand_holding']['status'], 'empty')
                self.assertTrue(memory.ledger.object_states['item_1']['verified_placement'])
                legacy = {**raw, 'effect': {**raw['effect'], 'verification': 'executor_operation_only'}}
                self.assertIsNone(public_result('act', args, legacy, controller_feedback=True)['ok'])

    def test_unstable_attachment_is_reported_as_failed_without_a_sensor(self):
        from manipulation_agent.contracts import SkillError
        from manipulation_agent.observations.boundary import public_execution_error
        for code, stage in [('postcondition_error', 'attachment_did_not_hold'),
                            ('execution_error', 'attachment_rejected_after_release')]:
            error = public_execution_error(SkillError(code, 'PRIVATE', changed=True, stage=stage))
            for feedback in (False, True):
                result = public_result('act', cmd('attach', 0), {'ok': False, 'error': error},
                                       controller_feedback=feedback)
                self.assertIs(result['ok'], False)
                self.assertEqual(result['effect']['status'], 'not_attached')
                self.assertNotIn('PRIVATE', str(result))

    def test_switch_refusal_without_dispatch_is_reported_in_both_feedback_modes(self):
        args = cmd('toggle_on', 0)
        rejected = {'ok': False, 'error': {'code': 'pre_condition_error', 'stage': 'unsupported_object_action',
                                          'message': 'PRIVATE_DESK'}}
        for feedback in (True, False):
            failed = public_result('act', args, rejected, controller_feedback=feedback)
            self.assertIs(failed['ok'], False)
            self.assertEqual(failed['effect']['status'], 'not_executed')
            self.assertIn('does not support', failed['effect']['message'])
            self.assertNotIn('PRIVATE', str(failed))
    def test_switch_result_follows_motor_completion_in_both_feedback_modes(self):
        for primitive, state in [('toggle_on', 'on'), ('toggle_off', 'off')]:
            args = cmd(primitive, 0)
            effect = {'primitive': primitive, 'status': 'completed', 'verification': 'executor_operation_only'}
            for feedback in (False, True):
                def result(raw):
                    return public_result('act', args, raw, controller_feedback=feedback)

                done = result({'ok': True, 'effect': effect})
                self.assertIs(done['ok'], True)
                self.assertEqual(done['effect']['message'], f'Switch-{state} succeeded.')
                self.assertEqual(done['effect']['verification'], 'executor_operation_only')
                if feedback:
                    self.assertEqual(done['outcome'], 'success')

                checked = result({'ok': True, 'effect': {**effect, 'verification': 'switch_state_after_step'}})
                self.assertIs(checked['ok'], True)
                self.assertEqual(checked['effect']['message'], f'The selected switch is {state}.')
                self.assertEqual(checked['effect']['verification'], 'switch_state_after_step')

                for error in ('postcondition_error', 'out_of_reach', 'unknown_error'):
                    failed = result({'ok': False, 'effect': effect, 'error': {'code': error, 'message': 'PRIVATE'}})
                    self.assertIs(failed['ok'], False)
                    self.assertNotIn('PRIVATE', str(failed))
                    self.assertNotEqual(failed['effect']['verification'], 'inspect_returned_rgb')
                    if error == 'postcondition_error':
                        self.assertIn('failed its post-action check', failed['effect']['message'])
                    if feedback:
                        self.assertEqual(failed['outcome'], 'failed')

                started = {'source': 'manipulation_controller', 'dispatched': True}
                for incomplete in ({}, {**effect, 'status': 'started'}, {**effect, 'primitive': 'look'}):
                    self.assertIsNone(result({'ok': True, 'effect': incomplete,
                                              'manipulation_command': started})['ok'])

    def test_empty_hand_refusal_corrects_the_episode_memory_without_a_sensor(self):
        from manipulation_agent.memory_server import EpisodeMemory

        args = cmd('attach', 0)
        refused = {'ok': False, 'error': {'code': 'empty_hand', 'world_may_have_changed': False}}
        receipt = public_result('act', args, refused, controller_feedback=True)
        with tempfile.TemporaryDirectory() as directory:
            memory = EpisodeMemory({'directory': directory, 'visual_history': False, 'notes': False,
                                    'state_memory': True, 'rolling_steps': 0, 'rolling_images': 0})
            memory.ledger.hand_holding.update(status='holding_item', item='item_1')
            memory.record('act', args, receipt, [])
        self.assertEqual(receipt['hand']['state'], 'unavailable')
        self.assertEqual(receipt['state_memory']['hand_holding']['status'], 'empty')

    def test_hand_memory_separates_release_occupancy_and_placement(self):
        from manipulation_agent.memory_server import EpisodeMemory

        for primitive, status, outcome, sensor, expected in (
                ('attach', 'command_completed', 'unconfirmed', 'unavailable', 'unknown'),
                ('attach', 'command_completed', 'unconfirmed', 'empty', 'empty'),
                ('attach', 'command_completed', 'unconfirmed', 'holding', 'holding_item'),
                ('hang', 'started', 'unconfirmed', 'unavailable', 'unknown'),
                ('place_on_top', 'release_executed', 'unconfirmed', 'unavailable', 'empty'),
                ('place_inside', 'release_executed', 'unconfirmed', 'holding', 'holding_item'),
                ('release', 'unknown', 'unconfirmed', 'unavailable', 'unknown'),
                ('place_inside', 'incomplete', 'failed', 'unavailable', 'unknown'),
                ('attach', 'not_executed', 'failed', 'unavailable', 'holding_item'),
                ('attach', 'not_attached', 'failed', 'unavailable', 'empty'),
                ('place_inside', 'not_placed', 'failed', 'unavailable', 'holding_item'),
                ('toggle_on', 'command_completed', 'unconfirmed', 'unavailable', 'holding_item')):
            with self.subTest(primitive=primitive, status=status, sensor=sensor), tempfile.TemporaryDirectory() as d:
                config = dict(directory=d, state_memory=True, filtered_hand=True, visual_history=False,
                              notes=False, rolling_steps=0, rolling_images=0)
                memory = EpisodeMemory(config)
                pick = dict(ok=True, outcome='success', effect={'status': 'completed'}, hand={'state':'unavailable'})
                memory.record('act', {'primitive':'grasp','item_label':'bulb'}, pick, [])
                reply = dict(ok=False if outcome == 'failed' else None, outcome=outcome,
                             effect={'status':status}, hand={'state':sensor})
                memory.record('act', {'primitive':primitive}, reply, [])
                self.assertEqual(reply['state_memory']['hand_holding']['status'], expected)
                memory = EpisodeMemory(config)
                self.assertEqual(memory.ledger.for_planner()['hand_occupied'],
                                 {'empty': False, 'holding_item': True}.get(expected))
                self.assertFalse(memory.ledger.object_states['item_1']['verified_placement'])
                if expected != 'holding_item':
                    self.assertIsNone(memory.ledger.hand_holding['item'])
                    self.assertNotEqual(memory.ledger.object_states['item_1']['location'], 'in_hand')
                    self.assertNotIn('holding(bulb)', memory.ledger.build_handoff_context(''))

    def test_unnamed_navigation_records_do_not_claim_distinct_places(self):
        from manipulation_agent.memory_server import EpisodeMemory
        with tempfile.TemporaryDirectory() as d:
            memory = EpisodeMemory(dict(directory=d, state_memory=True, visual_history=False, notes=False,
                                        rolling_steps=0, rolling_images=0))
            for rev in (1, 2):
                reply = dict(ok=True, outcome='success', effect={'status':'reached'},
                             observation={'revision': rev, 'images':[{'image_ref': f'photo-{rev}'}]})
                memory.record('act', {'primitive': 'navigate_to'}, reply, [])
            self.assertIn('different IDs can describe the same place', reply['state_memory']['summary'])
            self.assertEqual(memory.ledger.resolve_place('loc_1'), ('loc_1', 1))
            self.assertEqual(memory.ledger.visited_locations['loc_1']['latest_image_refs'], ['photo-1'])

    def test_partial_open_reports_command_scope_only(self):
        args = cmd('open', 0)
        motor = {'primitive': 'open', 'status': 'completed', 'verification': 'executor_operation_only',
                 'opening': {'other_panels_not_operated': True, 'message': 'PRIVATE_JOINT_AND_CONTENTS'}}
        raw = {'ok': True, 'effect': motor,
               'manipulation_command': {'source': 'manipulation_controller', 'dispatched': True}}
        result = public_result('act', args, raw, controller_feedback=True)
        self.assertEqual((result['outcome'], result['effect']['status']), ('unconfirmed', 'command_completed'))
        self.assertIn('only the selected part', result['effect']['message'])
        self.assertNotIn('PRIVATE', str(result))
        for override in ({'opening': None}, {'opening': {'other_panels_not_operated': False}},
                         {'primitive': 'close'}, {'status': 'unknown'}):
            result = public_result('act', args, {**raw, 'effect': {**motor, **override}}, controller_feedback=True)
            self.assertNotIn('only the selected part', result['effect']['message'])

    def test_closing_command_completion_and_dispatch_are_distinct(self):
        from manipulation_agent.agent.action_outcome import recorded_request

        args = cmd('close', 0)
        raw = {'ok': True, 'manipulation_command': {'source': 'manipulation_controller', 'dispatched': True},
               'effect': {'primitive': 'close', 'status': 'completed', 'verification': 'executor_operation_only'}}
        result = public_result('act', args, raw, controller_feedback=True)
        self.assertIsNone(result['ok'])
        self.assertEqual(result['effect']['status'], 'command_completed')
        self.assertIn('can shut several panels', result['effect']['message'])
        self.assertTrue(recorded_request(result['effect']))
        raw.pop('effect')
        self.assertEqual(public_result('act', args, raw, controller_feedback=True)['effect']['status'], 'started')
        raw['manipulation_command']['dispatched'] = False
        self.assertEqual(public_result('act', args, raw, controller_feedback=True)['effect']['status'], 'not_executed')

    def test_navigation_reports_reached_and_incomplete_even_when_motor_ok(self):
        for nav, expected in [('reached', 'success'), ('approached', 'success'), ('incomplete', 'failed'),
                              ('already_at_closest_approach', 'failed'), ('endpoint_applied', 'unconfirmed')]:
            with self.subTest(nav=nav):
                f = Feedback('evidence')
                f.receive('initialize', {}, packet(0))
                motor = packet(1)
                raw = json.loads(motor.content[0].text)
                raw.update(effect={'primitive': 'navigate_to', 'navigation_status': nav},
                           elapsed_robot_seconds=4.3)
                motor.content[0] = txt(raw)
                reply = f.receive('act', cmd('navigate_to', 0), motor)
                value = body(reply)
                self.assertEqual(value['outcome'], expected)
                self.assertEqual(value['elapsed_robot_seconds'], 4.3)
                self.assertEqual(sum(x.type == 'image' for x in reply.content), 4)
                self.assertFalse(reply.isError)
                self.assertEqual(value['ok'], {'success': True, 'failed': False, 'unconfirmed': None}[expected])

    def test_controller_refusal_and_timeout_explain_the_failure(self):
        for code, phrase in [('fixed_object', 'grasp'), ('same_placement_object', 'release'),
                             ('action_timeout', 'timed out'), ('physics_instability', 'unstable')]:
            motor = {'ok': False, 'error': {'code': code, 'message': 'PRIVATE_OBJECT'}}
            result = public_result('act', cmd('grasp', 0), motor, controller_feedback=True)
            self.assertEqual(result['outcome'], 'failed')
            self.assertFalse(result['ok'])
            self.assertIn(phrase, result['effect']['message'])
            self.assertNotIn('PRIVATE', str(result))

    def test_closed_container_precondition_reaches_actor(self):
        args = cmd('place_inside', 0)
        raw = {'ok': False, 'error': {'code': 'container_closed', 'message': 'PRIVATE_NAME'},
               'manipulation_command': {'source': 'manipulation_controller', 'dispatched': False}}
        result = public_result('act', args, raw, controller_feedback=True)
        self.assertEqual((result['outcome'], result['effect']['status']), ('failed', 'not_executed'))
        self.assertIn('requires an open container', result['effect']['message'])
        self.assertNotIn('PRIVATE_NAME', str(result))

    def test_gripper_refusal_survives_without_a_gripper_sensor(self):
        for primitive, code, reason in [('grasp', 'hand_occupied', 'carrying'),
                                        ('open', 'hand_occupied', 'carrying'),
                                        ('place_on_top', 'empty_hand', 'empty hand'),
                                        ('wipe', 'empty_hand', 'empty hand')]:
            with self.subTest(primitive=primitive):
                raw = {'ok': False, 'error': {'code': code, 'message': 'PRIVATE_OBJECT'},
                       'manipulation_command': {'source': 'manipulation_controller', 'dispatched': False},
                       'hand': {'state': 'holding', 'grasp_source': {'entity': 'PRIVATE_OBJECT'}}}
                result = public_result('act', cmd(primitive, 0), raw, controller_feedback=True)
                self.assertEqual((result['outcome'], result['effect']['status']), ('failed', 'not_executed'))
                self.assertIn(reason, result['effect']['message'])
                self.assertEqual(result['hand'], {'state': 'unavailable'})
                self.assertNotIn('PRIVATE_OBJECT', str(result))

    def test_rejected_action_reaches_both_camera_feedback_modes(self):
        cases = [
            ('place_inside', 'unsupported_relation', None, 'inside the selected target'),
            ('open', 'pre_condition_error', 'unsupported_object_action', 'does not support'),
            ('open', 'local_adjustment_blocked', 'local_target_visibility', 'visibility'),
            ('wipe', 'out_of_reach', None, 'could not reach'),
            ('grasp', 'hand_occupied', None, 'carrying an object'),
            ('attach', 'unsupported_relation', None, 'incompatible'),
            ('grasp', 'PRIVATE_ERROR', None, 'No specific public reason'),
        ]
        for mode in ('sensor_only', 'evidence'):
            for primitive, code, stage, reason in cases:
                with self.subTest(mode=mode, primitive=primitive, code=code):
                    feedback = Feedback(mode)
                    feedback.receive('initialize', {}, packet(0))
                    motor = packet(1)
                    raw = json.loads(motor.content[0].text)
                    raw.update(ok=False, error={'code': code, 'stage': stage, 'message': 'PRIVATE_EXCEPTION'},
                               manipulation_command={'source': 'manipulation_controller', 'dispatched': False})
                    motor.content[0] = txt(raw)
                    result = feedback.receive('act', cmd(primitive, 0), motor)
                    receipt = body(result)
                    self.assertIs(receipt['ok'], False)
                    self.assertEqual(receipt['effect']['status'], 'not_executed')
                    self.assertEqual(receipt['effect']['verification'], 'manipulation_controller')
                    self.assertIn(reason, receipt['effect']['message'])
                    self.assertNotIn('PRIVATE', str(receipt))
                    self.assertEqual(sum(part.type == 'image' for part in result.content), 4)

    def test_refusal_does_not_expose_unobserved_material_or_placement_state(self):
        for code, stage in [('material_dispenser_off', None), ('material_source_empty', None),
                            ('no_removable_material', None),
                            ('postcondition_error', 'released_inside_payload_unconfirmed')]:
            raw = {'ok': False, 'error': {'code': code, 'stage': stage, 'message': 'PRIVATE'},
                   'manipulation_command': {'source': 'manipulation_controller', 'dispatched': False}}
            result = public_result('act', cmd('pour', 0), raw, controller_feedback=True)
            self.assertEqual(result['effect']['status'], 'not_executed')
            for hidden in ('switched off', 'empty', 'clean', 'released', 'PRIVATE'):
                self.assertNotIn(hidden, result['effect']['message'])

    def test_attachment_refusal_reports_selection_problem_without_identifying_objects(self):
        raw = {'ok': False, 'error': {'code': 'unsupported_relation', 'message': 'PRIVATE_SOCKET'},
               'manipulation_command': {'source': 'manipulation_controller', 'dispatched': False},
               'hand': {'state': 'holding'}}
        for primitive in ('attach', 'hang'):
            with self.subTest(primitive=primitive):
                result = public_result('act', cmd(primitive, 0), raw, controller_feedback=True)
                self.assertEqual((result['outcome'], result['effect']['status']), ('failed', 'not_executed'))
                self.assertIn('incompatible with the selection', result['effect']['message'])
                self.assertEqual(result['hand'], {'state': 'unavailable'})
                self.assertNotIn('PRIVATE', str(result))
        other = public_result('act', cmd('spray', 0), raw, controller_feedback=True)
        self.assertNotIn('attachment', other['effect']['message'])
        raw['manipulation_command']['dispatched'] = True
        result = public_result('act', cmd('attach', 0), raw, controller_feedback=True)
        self.assertEqual(result['outcome'], 'unconfirmed')

    def test_wipe_reports_execution_or_the_controller_problem(self):
        args = cmd('wipe', 0)
        motor = {'ok': True, 'effect': {'primitive': 'wipe', 'wipe_command': 'executed'}}
        self.assertEqual(public_result('act', args, motor, controller_feedback=True)['outcome'], 'success')
        motor = {'ok': False, 'error': {'code': 'action_timeout'}}
        result = public_result('act', args, motor, controller_feedback=True)
        self.assertEqual(result['outcome'], 'failed')
        self.assertIn('timed out', result['effect']['message'])

    def test_placement_result_survives_both_feedback_modes(self):
        from manipulation_agent.agent.action_outcome import PLACEMENTS, RELEASE_FAILURE_MESSAGES
        from manipulation_agent.observations.boundary import RELEASED_STAGES
        self.assertEqual(set(RELEASE_FAILURE_MESSAGES), RELEASED_STAGES)
        for primitive in PLACEMENTS:
            args = cmd(primitive, 0)
            effect = dict(primitive=primitive, status='completed', verification='executor_operation_only',
                          local_adjustment={'operation_committed': True})
            for feedback in (True, False):
                def receipt(raw):
                    return public_result('act', args, raw, controller_feedback=feedback)
                success = receipt(dict(ok=True, effect=effect))
                self.assertIs(success['ok'], True)
                self.assertEqual(success['effect']['status'], 'completed')
                for stage in RELEASED_STAGES:
                    failed = receipt(dict(ok=False, error=dict(code='postcondition_error', stage=stage, message='PRIVATE')))
                    self.assertIs(failed['ok'], False)
                    self.assertEqual(failed['effect']['status'], 'failed_after_release')
                    self.assertNotIn('PRIVATE', str(failed))
                for incomplete in ({}, {**effect, 'status': 'started'}, {**effect, 'primitive': 'grasp'}):
                    self.assertIsNone(receipt(dict(ok=True, effect=incomplete))['ok'])
                for stage, status in [('released_rolled_back', 'not_placed'), ('rollback_unconfirmed', 'incomplete')]:
                    r = receipt(dict(ok=False, error=dict(code='postcondition_error', stage=stage)))
                    self.assertIs(r['ok'], False)
                    self.assertEqual(r['effect']['status'], status)

    def test_grasp_uses_terminal_controller_result_without_an_occupancy_sensor(self):
        args = cmd('grasp', 0)
        raw = {'ok': True, 'effect': {'primitive': 'grasp', 'status': 'completed',
                                      'verification': 'executor_operation_only'},
               'manipulation_command': {'source': 'manipulation_controller', 'dispatched': True},
               'hand': {'state': 'holding', 'grasp_source': {'entity': 'PRIVATE'}}}
        result = public_result('act', args, raw, controller_feedback=True)
        self.assertEqual((result['outcome'], result['ok']), ('success', True))
        self.assertEqual(result['hand'], {'state': 'unavailable'})
        self.assertNotIn('PRIVATE', str(result))
        self.assertNotIn('holding', str(result))

        raw['hand'] = {'source': 'gripper_sensor', 'state': 'empty'}
        self.assertEqual(public_result('act', args, raw, controller_feedback=True)['outcome'], 'failed')
        raw.pop('hand')
        raw.pop('effect')
        self.assertEqual(public_result('act', args, raw, controller_feedback=True)['outcome'], 'unconfirmed')
        raw.update(ok=False, error={'code': 'postcondition_error', 'message': 'PRIVATE'})
        failed = public_result('act', args, raw, controller_feedback=True)
        self.assertEqual(failed['outcome'], 'failed')
        self.assertNotIn('PRIVATE', str(failed))

    def test_grasp_sensor_transition_and_retry_reuses_before_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            f = Feedback('evidence', path)
            f.receive('initialize', {}, packet(0, 'empty'))
            args = cmd('grasp', 0)
            motor = packet(1, 'holding')
            raw = json.loads(motor.content[0].text)
            raw['manipulation_command'] = {'source': 'manipulation_controller', 'dispatched': True}
            motor.content[0] = txt(raw)
            first = f.receive('act', args, motor)
            self.assertEqual(body(first)['outcome'], 'success')
            self.assertEqual(Feedback('evidence', path).receive('act', args, motor), first)
            raw['hand'].pop('source')
            self.assertEqual(public_result('act', args, raw, controller_feedback=True)['outcome'], 'unconfirmed')
