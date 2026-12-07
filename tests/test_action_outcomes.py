import json
import tempfile
import unittest
from pathlib import Path

from manipulation_agent.evidence_server import Feedback, public_result, txt
from test_action_evidence import body, cmd, packet


class PublicActionOutcomes(unittest.TestCase):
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

    def test_rc5_factual_outcomes_reach_the_actor_without_inventing_a_hand_sensor(self):
        for primitive, raw, outcome, status in [
            ('grasp', {'ok': False, 'error': {'code': 'nothing_lifted'}}, 'failed', 'incomplete'),
            ('place_inside', {'ok': False, 'error': {'code': 'not_placed'}}, 'failed', 'incomplete'),
            ('place_inside', {'ok': False, 'error': {'code': 'result_unconfirmed', 'stage': 'released'}},
             'unconfirmed', 'release_executed'),
            ('wipe', {'ok': True, 'effect': {'primitive': 'wipe', 'status': 'completed',
                                             'verification': 'executor_operation_only'}}, 'success', 'completed')]:
            with self.subTest(primitive=primitive, raw=raw):
                result = public_result('act', cmd(primitive, 0), raw, controller_feedback=True)
                self.assertEqual((result['outcome'], result['effect']['status']), (outcome, status))
                self.assertEqual(result['hand']['state'], 'unavailable')

    def test_wipe_reports_execution_or_the_controller_problem(self):
        args = cmd('wipe', 0)
        motor = {'ok': True, 'effect': {'primitive': 'wipe', 'wipe_command': 'executed'}}
        self.assertEqual(public_result('act', args, motor, controller_feedback=True)['outcome'], 'success')
        motor = {'ok': False, 'error': {'code': 'action_timeout'}}
        result = public_result('act', args, motor, controller_feedback=True)
        self.assertEqual(result['outcome'], 'failed')
        self.assertIn('timed out', result['effect']['message'])

    def test_release_receipt_does_not_reveal_hidden_relation(self):
        raw = {'ok': True, 'effect': {'primitive': 'place_inside', 'status': 'completed',
               'verification': 'executor_operation_only', 'local_adjustment': {'operation_committed': True}},
               'manipulation_command': {'source': 'manipulation_controller', 'dispatched': True}}
        success = public_result('act', cmd('place_inside', 0), raw, controller_feedback=True)
        raw.update(ok=False, error={'code': 'postcondition_error', 'stage': 'released_placement_unconfirmed'})
        raw.pop('effect')
        failure = public_result('act', cmd('place_inside', 0), raw, controller_feedback=True)
        self.assertEqual(success, failure)
        self.assertEqual(failure['outcome'], 'unconfirmed')
        self.assertEqual(failure['effect']['status'], 'release_executed')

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
