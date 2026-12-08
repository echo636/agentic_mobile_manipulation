"""Regression cases derived from archived actuator failures, not task scores."""
import importlib.util
import math
import random
import types
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from manipulation_agent.contracts import SkillError
from manipulation_agent.executors.carry import ControlledCarry, support_closure
from manipulation_agent.executors.navigation.gt_navigation import GridMap
from manipulation_agent.executors.placement import CheckedPlacement
from manipulation_agent.observations.rig import visible_rig_rays
from manipulation_agent.observations.boundary import public_execution_error


class GridSupercoverRegression(unittest.TestCase):
    def test_archived_valid_corner_is_consistent_for_plan_and_substep(self):
        cells=bytearray([1])*(30*45)
        g=GridMap(30,45,.05,(5.025,.025),bytes(cells))
        row,col=g.cell((5.775,1.425));cells[row*30+col]=0
        g=GridMap(30,45,.05,(5.025,.025),bytes(cells))
        a=(5.475000000000001,1.2250000000000014)
        b=(5.775000000000006,1.4750000000000014)
        # The ray passes just above the occupied square. The old distance
        # sampler invented a diagonal crossing inside this short substep.
        self.assertTrue(g.segment_free(a,b))
        self.assertTrue(g.segment_free((5.743898391723633,1.449082612991333),
                                        (5.756702205221132,1.4597522023788885)))

    def test_subdivision_and_direction_cannot_change_collision_decision(self):
        rng=random.Random(71);cells=bytes(int(rng.random()>.2) for _ in range(900))
        g=GridMap(30,30,.1,(-1.,-1.),cells)
        for _ in range(150):
            a=(rng.uniform(-.9,1.8),rng.uniform(-.9,1.8));b=(rng.uniform(-.9,1.8),rng.uniform(-.9,1.8))
            points=[tuple(x+(y-x)*i/17 for x,y in zip(a,b)) for i in range(18)]
            self.assertEqual(g.segment_free(a,b),all(g.segment_free(x,y) for x,y in zip(points,points[1:])))
            self.assertEqual(g.segment_free(a,b),g.segment_free(b,a))

    def test_tangent_edge_includes_adjacent_blocked_cell(self):
        g=GridMap(3,3,1.,(0.,0.),bytes([1,1,1,1,0,1,1,1,1]))
        self.assertFalse(g.segment_free((0.,.5),(2.,.5)))
        self.assertTrue(g.segment_free((0.,.49),(2.,.49)))


class MotorContractRegression(unittest.TestCase):
    def test_attach_is_available_to_visual_skills_agent(self):
        from manipulation_agent.tools import tool_specs
        act=next(tool for tool in tool_specs('skills') if tool['name']=='act')
        self.assertIn('attach',act['inputSchema']['properties']['primitive']['enum'])

    @unittest.skipUnless(importlib.util.find_spec('torch'),'Requires geometry environment')
    def test_distant_attach_requests_navigation_without_hidden_approach(self):
        import torch
        from manipulation_agent.executors.omnigibson_rgb import RGBBackend
        selected=types.SimpleNamespace(states={})
        backend=types.SimpleNamespace(
            _ground=lambda target,**kwargs:(selected,torch.tensor([2.,0.,0.]),{}),
            _get_held=lambda:object(),
            _navigate=lambda *a:self.fail('attach silently initiated navigation'),
            robot=types.SimpleNamespace(get_position_orientation=lambda:(torch.zeros(3),None)),
            torch=torch,steps=0)
        backend._manipulation_preconditions=RGBBackend._manipulation_preconditions.__get__(backend)
        backend._execute_bound_manipulation=RGBBackend._execute_bound_manipulation.__get__(backend)
        states=types.ModuleType('omnigibson.object_states');states.Open=type('Open',(),{});states.Inside=type('Inside',(),{})
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            with self.assertRaises(SkillError) as failure:
                RGBBackend._execute_visual(backend,'attach',object(),700)
        self.assertEqual(failure.exception.code,'out_of_reach')

    @unittest.skipUnless(importlib.util.find_spec('torch'),'Requires geometry environment')
    def test_hang_routes_visible_nail_to_attachment_state(self):
        import torch
        from manipulation_agent.executors.omnigibson_rgb import RGBBackend
        nail=types.SimpleNamespace(states={},category='wall_nail')
        backend=types.SimpleNamespace(
            _ground=lambda target,**kwargs:(nail,torch.tensor([.5,0.,0.]),{}),
            _get_held=lambda:object(),
            _checked_attach=lambda obj,max_steps:{'primitive':'attach','selected':obj.category},
            robot=types.SimpleNamespace(get_position_orientation=lambda:(torch.zeros(3),None)),
            torch=torch,steps=0)
        backend._manipulation_preconditions=RGBBackend._manipulation_preconditions.__get__(backend)
        backend._execute_bound_manipulation=RGBBackend._execute_bound_manipulation.__get__(backend)
        states=types.ModuleType('omnigibson.object_states');states.Open=type('Open',(),{});states.Inside=type('Inside',(),{})
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            result=RGBBackend._execute_visual(backend,'hang',object(),30)
        self.assertEqual(result['primitive'],'hang')
        self.assertEqual(result['selected'],'wall_nail')

    def test_attach_rejects_unavailable_link_before_releasing_child(self):
        attached=type('AttachedTo',(),{})
        state=types.SimpleNamespace(parent=None,_find_attachment_links=lambda *a,**k:(None,None))
        child=types.SimpleNamespace(states={attached:state})
        parent=types.SimpleNamespace(states={attached:object()})
        backend=ControlledCarry();backend.ideal_carry=True;backend._get_held=lambda:child
        backend._carry_detach=lambda:self.fail('carry released before attachment preflight')
        states=types.ModuleType('omnigibson.object_states');states.AttachedTo=attached
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            with self.assertRaises(SkillError) as failure:
                backend._checked_attach(parent,30)
        self.assertEqual(failure.exception.code,'unsupported_relation')

    def test_attach_commits_only_after_official_state_persists(self):
        attached=type('AttachedTo',(),{})
        calls=[];linked=[False]
        def set_value(parent,value,**options):
            calls.append(options);linked[0]=value;return True
        state=types.SimpleNamespace(parent=None,_find_attachment_links=lambda *a,**k:(object(),object()),
                                    set_value=set_value,get_value=lambda parent:linked[0])
        child=types.SimpleNamespace(states={attached:state})
        parent=types.SimpleNamespace(states={attached:object()})
        backend=ControlledCarry();backend.ideal_carry=True;backend._get_held=lambda:child
        backend._grasp_dependencies=lambda obj:[];backend.frames_revision=0
        backend._placement_context=lambda target:nullcontext()
        backend._carry_detach=lambda:calls.append('released')
        backend._relocate_contents=lambda *a:None
        backend._verify_payload=lambda *a:None
        backend._step=lambda *a:None
        backend.primitives=types.SimpleNamespace(_empty_action=lambda:None)
        backend.robot=types.SimpleNamespace(get_joint_positions=lambda:None,q_to_action=lambda q:None)
        states=types.ModuleType('omnigibson.object_states');states.AttachedTo=attached
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            result=backend._checked_attach(parent,2)
        self.assertEqual(result['primitive'],'attach')
        self.assertEqual(calls[0],'released')
        self.assertEqual(calls[1],{'bypass_alignment_checking':True,'check_physics_stability':False})
        # The executor owns settling; a joint broken during those steps fails.
        backend._step=lambda *a:linked.__setitem__(0,False)
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            with self.assertRaises(SkillError) as failure:
                backend._checked_attach(parent,2)
        self.assertEqual(failure.exception.code,'postcondition_error')
        self.assertEqual(public_execution_error(failure.exception)['stage'], 'attachment_did_not_hold')
        self.assertTrue(failure.exception.changed)
        self.assertEqual(backend.frames_revision,-1)
        state.set_value = lambda *a, **k: False
        with patch.dict('sys.modules',{'omnigibson.object_states':states}), self.assertRaises(SkillError) as rejected:
            backend._checked_attach(parent,2)
        self.assertEqual(public_execution_error(rejected.exception)['stage'], 'attachment_rejected_after_release')

    def test_support_payload_closure_includes_nested_items_without_cycles(self):
        plate,pizza,cup,contents,unrelated=[object() for _ in range(5)]
        relationships={(pizza,plate):'OnTop',(cup,plate):'OnTop',(contents,cup):'Inside',(plate,pizza):'OnTop'}
        edges=support_closure(plate,[contents,unrelated,cup,pizza,plate],lambda c,p:relationships.get((c,p)))
        self.assertEqual({c for c,_,_ in edges},{pizza,cup,contents})
        self.assertEqual(len(edges),3)

    def test_selected_surface_failure_never_retries_without_the_point(self):
        b=CheckedPlacement();b._get_held=lambda:object();calls=[]
        def fail(held,target,steps,point,yaw,**kwargs):
            calls.append(point);raise SkillError('sampling_error','no local pose')
        b._try_place_on_top=fail
        states=types.ModuleType('omnigibson.object_states');states.OnTop=object()
        errors=types.ModuleType('omnigibson.action_primitives.action_primitive_set_base');errors.ActionPrimitiveError=RuntimeError
        with patch.dict('sys.modules',{'omnigibson.object_states':states,'omnigibson.action_primitives.action_primitive_set_base':errors}):
            with self.assertRaises(SkillError):b._checked_place_on_top(object(),700,point=(1,2,3))
        self.assertEqual(calls,[(1,2,3)])

    def test_real_camera_frustum_rejects_near_floor_blind_spot(self):
        self.assertEqual(visible_rig_rays((.5,0),math.pi,0,1.53,(0,0,0)),[])
        rays=visible_rig_rays((1.3,0),math.pi,0,1.53,(0,0,0))
        self.assertTrue(rays)
        self.assertTrue(all(.04<=u<=.96 and .04<=v<=.96 for _,_,(u,v) in rays))

    def test_invalid_start_feedback_does_not_suggest_changing_destination(self):
        error=public_execution_error(SkillError('navigation_invalid_start','private pose xyz'))
        self.assertEqual(error['code'],'navigation_invalid_start')
        self.assertNotIn('xyz',error['message'])
        self.assertIn('stop repeating',error['message'])

    def test_blocked_navigation_feedback_preserves_actionable_code(self):
        error=public_execution_error(SkillError('navigation_path_blocked','private map coordinate'))
        self.assertEqual(error['code'],'navigation_path_blocked')
        self.assertIn('different visible approach',error['message'])
        self.assertNotIn('coordinate',error['message'])


@unittest.skipUnless(importlib.util.find_spec('torch'),'Requires geometry environment')
class AnchoringAndPlacementRegression(unittest.TestCase):
    def test_plate_support_ray_ignores_food_but_rejects_unrelated_support(self):
        import torch
        def obj(name):
            return types.SimpleNamespace(name=name,links={'root':types.SimpleNamespace(prim_path='/'+name)})
        plate,pizza,robot,table=[obj(name) for name in ('plate','pizza','robot','table')]
        plate.aabb=(torch.tensor([-.2,-.2,0.]),torch.tensor([.2,.2,.02]))
        plate.get_linear_velocity=lambda:torch.zeros(3)
        plate.get_angular_velocity=lambda:torch.zeros(3)
        b=CheckedPlacement();b.robot=robot;b.torch=torch;b._get_held=lambda:None
        b._collision_vertices=lambda obj:torch.tensor([[-.2,-.2,0.],[.2,.2,0.],[-.2,-.2,.02],[.2,.2,.02]]).numpy()
        b._placement_contacts=lambda *args:[]
        b._placement_contact_report=lambda *args, **kwargs:{'admissible':True}
        sampling=types.ModuleType('omnigibson.utils.sampling_utils');seen=[];support=['/table']
        def raytest(start,end,ignore_bodies):
            seen.append(ignore_bodies)
            return {'hit':True,'rigidBody':support[0] if '/pizza' in ignore_bodies else '/pizza',
                    'position':torch.zeros(3),'normal':torch.tensor([0.,0.,1.])}
        sampling.raytest=raytest
        with patch.dict('sys.modules',{'omnigibson.utils.sampling_utils':sampling}):
            valid,_=b._selected_surface_support(plate,table,torch.zeros(3),True,[pizza])
            self.assertTrue(valid);self.assertIn('/pizza',seen[-1]);self.assertNotIn('/table',seen[-1])
            support[0]='/unrelated'
            valid,_=b._selected_surface_support(plate,table,torch.zeros(3),True,[pizza])
            self.assertFalse(valid)


    def test_final_placement_checks_selected_support_without_rejecting_residual_motion(self):
        import torch
        states=types.ModuleType('omnigibson.object_states')
        for name in ('OnTop','Touching','VerticalAdjacency'):setattr(states,name,type(name,(),{}))
        errors=types.ModuleType('omnigibson.action_primitives.action_primitive_set_base');errors.ActionPrimitiveError=RuntimeError
        target=object();held=types.SimpleNamespace(name='held',states={
            states.OnTop:types.SimpleNamespace(get_value=lambda t:True),
            states.Touching:types.SimpleNamespace(get_value=lambda t:True),
            states.VerticalAdjacency:types.SimpleNamespace(get_value=lambda:types.SimpleNamespace(negative_neighbors=[target],positive_neighbors=[]))},
            set_position_orientation=lambda *a:None,keep_still=lambda:None,wake=lambda:None,get_position_orientation=lambda:(torch.zeros(3),torch.tensor([0.,0.,0.,1.])))
        target=types.SimpleNamespace(name='fridge',links={'root':types.SimpleNamespace(prim_path='/fridge')});b=CheckedPlacement();b.ideal_carry=True;b._carry_contents=[]
        b._surface_candidates=lambda *a,**kw:[{'index':0,'pose':(torch.zeros(3),torch.tensor([0.,0.,0.,1.])),
            'clearance_m':.025,'support_position':[0.,0.,0.]}]
        b.og=types.SimpleNamespace(sim=types.SimpleNamespace(dump_state=lambda **kw:{},get_physics_dt=lambda:1.,get_sim_step_dt=lambda:1.))
        b._placement_physics_step=lambda:None;b._placement_contacts=lambda *args:[]
        b._carry_detach=lambda:None;b._relocate_contents=lambda *a:None;b._step=lambda action:None
        b.robot=types.SimpleNamespace(get_joint_positions=lambda:None,q_to_action=lambda q:None)
        b.primitives=types.SimpleNamespace(_empty_action=lambda:None)
        b._placement_record=lambda data:None;b._get_held=lambda:None
        b._verify_payload=lambda *a,**kw:self.fail('Placement must not require every payload relation to persist')
        b._inside_pose_overlap_ranker=lambda *a,**kw:None
        b._thin_support_base = lambda *a, **kw: ()  # needs a simulator ray query
        b._settle_surface_contacts=lambda *a,**kw:None
        with patch.dict('sys.modules',{'omnigibson.object_states':states}):
            for correct_shelf in (False,True):
                with self.subTest(correct_shelf=correct_shelf):
                    # R387: the accepted placement retained support and native
                    # OnTop, but a small residual rotation failed the rest window.
                    b._selected_surface_support=lambda *a,**kw:(False,{'checks':{
                        'selected_shelf_height':correct_shelf,'settled':False}})
                    if correct_shelf:
                        self.assertEqual(b._try_place_on_top(held,target,1,torch.zeros(3)),
                                         'selected_surface_collision_support_after_free_settling')
                    else:
                        with self.assertRaisesRegex(SkillError,'selected surface'):
                            b._try_place_on_top(held,target,1,torch.zeros(3))


if __name__=='__main__':unittest.main()
