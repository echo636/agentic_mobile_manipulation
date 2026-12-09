import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from manipulation_agent.observations.mock_rgb import MockRGBBackend
from manipulation_agent.observations.boundary import public_observation
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.vision_harness import VisionHarness
from manipulation_agent.tools import tool_specs

class RGBBoundary(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.output=Path(self.temp.name)/'episode'
        self.recorder=Recorder(self.output,{'backend':'mock','observation_mode':'rgb_only'})
        self.backend=MockRGBBackend(self.output)
        self.h=VisionHarness(self.backend,self.recorder,profile='workflow')
        self.index=0
    def call(self,tool_name,**args):
        self.index+=1
        return self.h.call(tool_name,args,str(self.index))
    def target(self):return {'image_ref':self.h.snapshot['images'][0]['image_ref'],'point':[0.5,0.5]}
    def act(self,primitive='toggle_on',target=None):
        return self.call('act',primitive=primitive,target=target or self.target(),revision=self.h.revision)
    def test_no_object_truth_in_observation(self):
        obs=self.call('observe')['observation']
        self.assertEqual(set(obs),{'images','observation_mode','revision','capture'})
        self.assertNotIn('PRIVATE_OBJECT_NAME',json.dumps(obs))
    def test_observer_with_truth_fails_closed(self):
        obs=self.backend.observe();obs['objects']=[{'id':'hidden'}]
        with self.assertRaises(RuntimeError):public_observation(obs,0)
    def test_private_error_does_not_leak_names_or_state(self):
        self.backend.fail_next=True;r=self.act()
        self.assertFalse(r['ok'])
        self.assertNotIn('PRIVATE_OBJECT_NAME',json.dumps(r));self.assertNotIn('REAL_STATE',json.dumps(r))
        self.assertEqual(r['observation']['revision'],1)
        self.assertIn('PRIVATE_OBJECT_NAME',(self.output/'events.jsonl').read_text())
    def test_success_effect_does_not_leak_grounding(self):
        r=self.act()
        self.assertTrue(r['ok']);self.assertNotIn('private_object',json.dumps(r));self.assertNotIn('private_pose',json.dumps(r))
    def test_partial_open_reports_unoperated_panels_without_private_geometry(self):
        for partial in (False, True):
            self.backend.execute_visual=lambda *a,**kw:{
                'other_panels_not_operated':partial,
                'selected_link':'PRIVATE_OBJECT_NAME', 'goal_joints':[1.047]}
            result=self.act('open')
            self.assertTrue(result['ok'])
            self.assertEqual('opening' in result['effect'],partial)
            if partial:
                self.assertEqual(result['effect']['opening']['other_panels_not_operated'], partial)
                self.assertEqual('Other doors or drawers were not operated' in result['effect']['opening']['message'], partial)
            self.assertNotIn('PRIVATE_OBJECT_NAME',json.dumps(result))
            self.assertNotIn('goal_joints',json.dumps(result))
    def test_action_failure_categories_survive_the_public_boundary(self):
        from manipulation_agent.contracts import SkillError
        for code, phrase in [('same_transfer_vessel','same object'),
                             ('invalid_transfer_destination','receiving object'),
                             ('material_dispenser_off','switched off'),
                             ('material_source_empty','No transferable contents'),
                             ('cutting_tool_required','held object cannot cut'),
                             ('cut_target_unsupported','target cannot be sliced or diced'),
                             ('placement_surface_unavailable','visible top surface')]:
            def fail(*args, **kwargs):
                raise SkillError(code, 'PRIVATE_OBJECT_NAME / private geometry and diagnostics')
            self.backend.execute_visual=fail
            result=self.act('place_on_top' if code=='placement_surface_unavailable' else 'pour')
            self.assertFalse(result['ok'])
            self.assertEqual(result['error']['code'],code)
            self.assertIn(phrase,result['error']['message'])
            self.assertNotIn('PRIVATE_OBJECT_NAME',json.dumps(result))
            self.assertNotIn('private geometry',json.dumps(result))
    def test_transfer_reports_partial_source_without_private_material_identity(self):
        for remaining, expected, receiver in ((0,False,'container'),(12,True,'surface'),
                                               (None,None,None),(0,False,'PRIVATE_OBJECT_NAME')):
            self.backend.execute_visual=lambda *a,**kw:{'materials':[{
                'material':'PRIVATE_MATERIAL_SYSTEM','moved_particles':512,
                'source_remaining_particles':remaining}], 'source_has_more_material':expected,
                'receiver_kind':receiver, 'private_pose':[1,2,3]}
            result=self.act('pour')
            self.assertIs(result['effect']['transfer']['source_has_more_material'],expected)
            self.assertTrue(result['effect']['transfer']['held_object_retained'])
            if receiver in {'container','surface'}:
                self.assertEqual(result['effect']['transfer']['receiver_kind'],receiver)
                self.assertIn('selected '+receiver,result['effect']['transfer']['message'])
            else:
                self.assertNotIn('receiver_kind',result['effect']['transfer'])
            self.assertNotIn('PRIVATE_OBJECT_NAME',json.dumps(result))
            self.assertNotIn('PRIVATE_MATERIAL_SYSTEM',json.dumps(result))
            self.assertNotIn('moved_particles',json.dumps(result))
        self.backend.execute_visual=lambda *a,**kw:{'materials':[
            {'material':'PRIVATE_FOOD_A','moved_particles':16,'retained_particles':16},
            {'material':'PRIVATE_FOOD_B','moved_particles':1,'retained_particles':0}]}
        partial=self.act('scoop')
        self.assertTrue(partial['ok'])
        self.assertTrue(partial['effect']['transfer']['some_material_not_retained'])
        self.assertIn('partial',partial['effect']['transfer']['message'])
        self.assertNotIn('PRIVATE_FOOD',json.dumps(partial))
        self.backend.execute_visual=lambda *a,**kw:{'materials':[
            {'material':'PRIVATE_FOOD_A','moved_particles':16,'retained_particles':16}],
            'source_has_more_material':True, 'some_material_not_transferred':True}
        partial=self.act('scoop')['effect']['transfer']
        self.assertTrue(partial['some_material_not_transferred'])
        self.assertNotIn('some_material_not_retained',partial)
        self.assertIn('could not be transferred',partial['message'])
        self.assertNotIn('PRIVATE_FOOD',json.dumps(partial))
    def test_unsupported_object_action_is_distinct_from_other_preconditions(self):
        from manipulation_agent.contracts import SkillError
        for stage in ('unsupported_object_action', None, 'PRIVATE_STAGE'):
            def fail(*args, **kwargs):
                raise SkillError('pre_condition_error', 'PRIVATE_OBJECT_NAME has no Open state', stage=stage)
            self.backend.execute_visual = fail
            result = self.act('open')
            self.assertEqual(result['error']['code'], 'pre_condition_error')
            self.assertEqual('does not support' in result['error']['message'], stage == 'unsupported_object_action')
            self.assertFalse(result['error']['world_may_have_changed'])
            self.assertNotIn('PRIVATE_', json.dumps(result))
    def test_supported_placement_failure_keeps_the_release_result_without_private_state(self):
        from manipulation_agent.contracts import SkillError
        for stage in ('released_supported_not_adjacent', 'released_supported_payload_unconfirmed',
                      'released_inside_payload_unconfirmed', 'released_placement_unconfirmed', 'PRIVATE_STAGE'):
            def fail(*args, **kwargs):
                raise SkillError('postcondition_error', 'PRIVATE_OBJECT_NAME hidden geometry',
                                 changed=True, stage=stage)
            self.backend.execute_visual = fail
            result = self.act('place_inside' if stage == 'released_inside_payload_unconfirmed' else 'place_next_to')
            self.assertFalse(result['ok'])
            self.assertTrue(result['error']['world_may_have_changed'])
            if stage == 'released_placement_unconfirmed':
                self.assertIn('your hand is empty', result['error']['message'])
                self.assertNotIn('remains on', result['error']['message'])
                self.assertNotIn('remains inside', result['error']['message'])
                self.assertEqual(result['error']['stage'], stage)
            elif stage != 'PRIVATE_STAGE':
                relation = ('inside the selected container' if stage == 'released_inside_payload_unconfirmed'
                            else 'on the receiving surface')
                self.assertIn('remains ' + relation, result['error']['message'])
                self.assertEqual(result['error']['stage'], stage)
                self.assertIn('Your hand is empty', result['error']['message'])
            else:
                self.assertNotIn('stage', result['error'])
            self.assertNotIn('PRIVATE_', json.dumps(result))
    def test_switch_state_readback_is_scoped_to_the_selected_action(self):
        for primitive in ('toggle_on', 'toggle_off'):
            for reported, expected in ((primitive, 'switch_state_after_step'), ('look', 'executor_operation_only')):
                self.backend.execute_visual = lambda *args, **kwargs: {
                    'primitive': reported, 'postcondition': 'official_state_and_containment_after_step',
                    'private_grounding': 'PRIVATE_SWITCH',
                }
                result = self.act(primitive)
                self.assertIs(result['ok'], True)
                self.assertEqual(result['effect']['verification'], expected)
                self.assertNotIn('PRIVATE_SWITCH', str(result))

    def test_cut_reports_actual_transformation_without_private_identity(self):
        for transition, count, expected in (
                ('SlicingRule',2,{'result':'sliced','pieces_created':2}),
                ('DicingRule',0,{'result':'diced_material'})):
            self.backend.execute_visual=lambda *a,**kw:{
                'transition':transition,'created_objects':count,
                'private_grounding':{'selected_object_prim':'PRIVATE_OBJECT_NAME'},
                'material_system':'PRIVATE_MATERIAL_SYSTEM','goal_satisfied':True}
            result=self.act('cut')
            self.assertTrue(result['ok'])
            self.assertEqual(result['effect']['cut'],expected)
            self.assertEqual(result['effect']['verification'],'executor_operation_only')
            for private in ('PRIVATE_OBJECT_NAME','PRIVATE_MATERIAL_SYSTEM','goal_satisfied','transition'):
                self.assertNotIn(private,json.dumps(result))
    def test_navigation_partial_approach_is_public_but_geometry_stays_private(self):
        for status in ('reached','approached','already_at_closest_approach','incomplete'):
            self.backend.execute_visual=lambda *a,**kw:{'nav_status':status,'private_pose':[1,2,3],
                'target_projection_distance_m':2.5,'private_object':'hidden'}
            result=self.act('navigate_to')
            self.assertEqual(result['effect']['navigation_status'],status)
            if status=='incomplete':self.assertEqual(result['effect']['status'],'incomplete')
            self.assertNotIn('private_pose',json.dumps(result))
            self.assertNotIn('target_projection_distance_m',json.dumps(result))
            self.assertNotIn('hidden',json.dumps(result))
    def test_invalid_private_diagnostic_does_not_abort_act_or_scoring(self):
        execute = self.backend.execute_visual
        diagnostic = {'surface_point_distance_m': float('nan'),
                      'visual_triangle_position': [float('inf'), -float('inf'), 1.]}
        def nonfinite_details(*args, **kwargs):
            return {**execute(*args, **kwargs), 'private_grounding': diagnostic}
        self.backend.execute_visual = nonfinite_details
        result = self.act()
        self.assertTrue(result['ok'])
        self.assertEqual(result['observation']['revision'], 1)
        self.assertNotIn('private_grounding', json.dumps(result, allow_nan=False))
        finished = self.call('finish', outcome='achieved', reason='test')
        self.assertTrue(finished['closed'])
        self.assertTrue(self.recorder.run['task_success'])
        # Diagnostic serialization must not modify the original backend result.
        self.assertNotEqual(diagnostic['surface_point_distance_m'], diagnostic['surface_point_distance_m'])
        events = [json.loads(line, parse_constant=lambda x: self.fail('Nonstandard JSON: '+x))
                  for line in (self.output/'events.jsonl').read_text().splitlines()]
        private = next(e for e in events if e['kind'] == 'private_executor_result')
        self.assertIsNone(private['details']['private_grounding']['surface_point_distance_m'])
        self.assertEqual(private['serialization_warnings'], [
            {'path': ['details','private_grounding','surface_point_distance_m'], 'value': 'nan'},
            {'path': ['details','private_grounding','visual_triangle_position',0], 'value': 'inf'},
            {'path': ['details','private_grounding','visual_triangle_position',1], 'value': '-inf'}])
        self.assertTrue(any(e['kind'] == 'independent_evaluation' for e in events))

    def test_handoff_exposes_only_approved_readiness_category(self):
        for handoff in ('travel_only','selected_surface_nearby','within_local_range','needs_closer_approach','PRIVATE_OBJECT'):
            self.backend.execute_visual=lambda *a,**kw:{'nav_status':'approached','manipulation_handoff':handoff}
            result=self.act('navigate_to')
            if handoff=='PRIVATE_OBJECT':
                self.assertNotIn(handoff,json.dumps(result))
            else:self.assertEqual(result['effect']['manipulation_handoff'],handoff)
    def test_nonfinite_evaluator_values_are_not_silently_sanitized(self):
        with self.assertRaises(ValueError):
            self.recorder.event('independent_evaluation', {'q_score': float('nan')})
    def test_old_image_ref_expires_even_without_physics(self):
        old=self.target();self.call('observe')
        r=self.act(target=old)
        self.assertEqual(r['error']['code'],'stale_image_ref');self.assertEqual(self.backend.steps,0)
    def test_object_id_target_is_rejected(self):
        r=self.call('act',primitive='grasp',target='hidden.n.01_1',revision=0)
        self.assertEqual(r['error']['code'],'invalid_arguments');self.assertEqual(self.backend.steps,0)
    def test_invalid_pixel_is_rejected(self):
        for point in ([1.01,0.5],[-1,0.5],[True,0.5],[0.5], [float('nan'),0.5]):
            r=self.act(target={'image_ref':self.target()['image_ref'],'point':point})
            self.assertFalse(r['ok'])
        self.assertEqual(self.backend.steps,0)
    def test_rgb_bytes_match_metadata(self):
        f=self.h.snapshot['images'][0];data,mime=self.h.image_bytes(f['image_ref'])
        self.assertEqual(hashlib.sha256(data).hexdigest(),f['sha256']);self.assertEqual(mime,'image/png')
        self.assertTrue(data.startswith(b'\x89PNG'))
    def test_skill_library_is_frozen_and_whitelisted(self):
        r=self.call('read_skill',name='visual-manipulation',resource='SKILL.md')
        self.assertTrue(r['ok']);self.assertTrue((self.output/'skill_snapshot/visual-manipulation/SKILL.md').exists())
        bad=self.call('read_skill',name='visual-manipulation',resource='../../run.json')
        self.assertEqual(bad['error']['code'],'unknown_skill_resource')
    def test_false_visual_claim_does_not_pass_task(self):
        result=self.call('finish',outcome='achieved',reason='unfounded claim')
        self.assertTrue(result['closed']);self.assertNotIn('evaluation',result)
        self.assertFalse(self.recorder.run['task_success'])
    def test_tool_surface_has_workflows_and_look(self):
        self.assertEqual({x['name'] for x in tool_specs('workflow')},{'initialize','observe','look','act','update_plan','remember','recall','list_skills','read_skill','finish','start_observation','get_observation','cancel_observation','task_notes'})
    def test_duplicate_request_does_not_repeat_motion(self):
        args={'primitive':'toggle_on','target':self.target(),'revision':0}
        one=self.h.call('act',args,'repeat');two=self.h.call('act',args,'repeat')
        self.assertEqual(one,two);self.assertEqual(self.backend.steps,1)

if __name__=='__main__':unittest.main()
