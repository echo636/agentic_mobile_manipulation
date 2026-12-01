import unittest

from manipulation_agent.agent.state_memory import StateMemory
from manipulation_agent.tools.finish_guard import FinishGuard
from manipulation_agent.tools.player import configure_player_act
from manipulation_agent.tools import tool_specs
from manipulation_agent.contracts import validate, SkillError
from manipulation_agent.runtime.vision_harness import VisionHarness


class PlayerContract(unittest.TestCase):
    def test_continuous_planning_clock_preserves_process_start_receipt(self):
        from manipulation_agent.agent.task_graph_planner import TaskGraphSession

        session = TaskGraphSession()
        session.observe_public_action('act', {}, {'ok': True, 'robot_time': {'total_s': 10}})
        graph = dict(agent_location='oven', locations=[{'id': 'oven'}], state_vars={'ready': 0},
                     operations=[dict(id='cook', location='oven', passive_duration_s=12,
                                      passive_effects={'ready': 1})],
                     goals={'predicates': {'ready': 1}})
        update = dict(graph=graph, started_passive_operations=['cook'])
        current = session.update_and_solve(update, planning_clock_s=25)['plan']
        self.assertEqual(session.operations['cook']['started_at_s'], 10)
        self.assertEqual(current['starting_clock_s'], 25)
        self.assertEqual(current['estimated_remaining_s'], 0)
        self.assertEqual(session.robot_clock_s, 10)
        frozen = session.update_and_solve({})['plan']
        self.assertEqual(frozen['starting_clock_s'], 10)
        self.assertEqual(frozen['estimated_remaining_s'], 12)

    def test_catalog_and_normalization(self):
        spec=next(s for s in tool_specs('goal-tree',require_intent=True) if s['name']=='act')
        configure_player_act(spec)
        args=dict(primitive='operate',revision=1,target=dict(image_ref='abc',point=[.5,.5]),
                  intent='Inspect container',instruction='Read the contents',location=None)
        validate(args,spec['inputSchema'])
        with self.assertRaises(SkillError): validate({**args,'target':None},spec['inputSchema'])
        harness=object.__new__(VisionHarness)
        harness.auxiliary_feedback=harness.require_tool_intent=True
        read=harness._normalize_auxiliary_args('read_skill',{'skill':'goal-tree','intent':'Read'})
        self.assertEqual(read,{'name':'goal-tree','resource':'SKILL.md','intent':'Read'})

    def test_movement_and_handoff_require_public_controls_and_odometry(self):
        mem=StateMemory()
        args=dict(primitive='operate',location='near')
        result=dict(ok=True,effect={'status':'reported_complete'},
            robot_time={'total_s':13,'this_call':{'travel_s':1,'travel_m':4}},
            player={'inventory':[],'last_operation':{'status':'done','report':'Arrived','controls_sent':{'use':1}}})
        mem.observe('act',args,result)
        self.assertEqual(mem.current_location,'near')
        self.assertEqual(mem.travel_edges()[0]['seconds'],1)
        self.assertEqual(mem.failure_streak['count'],0)
        resumed=StateMemory.from_dict(mem.to_dict())
        self.assertIn('Arrived',resumed.build_handoff_context('deliver'))
        result['player']['last_operation']['controls_sent']={}
        mem.observe('act',{'primitive':'operate','location':'far'},result)
        self.assertEqual(mem.current_location,'near')
        self.assertEqual(len(mem.travel_edges()),1)

    def test_unbounded_review_keeps_scope_and_allows_finish_after_review(self):
        guard=FinishGuard(review_unbounded=True)
        budget={'scope':'unbounded','steps_remaining':None}
        guard.observe({'execution_budget':budget},'initialize',{})
        self.assertIsNotNone(guard.deferral({'outcome':'achieved'}))
        guard.observe({'ok':True,'execution_budget':budget},'look',{})
        self.assertIsNone(guard.deferral({'outcome':'achieved'}))


class MotorTransport(unittest.TestCase):
    def test_provider_failure_after_open_preserves_evidence_and_closes_window(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch
        import sys
        import json

        from PIL import Image
        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[1]/'scripts/minecraft'), *sys.path]):
            from harness_backend import MinecraftBackend
            from rgb_policy import TemporaryProviderError
        with TemporaryDirectory() as tmp:
            backend=object.__new__(MinecraftBackend)
            backend.directory=backend.frames=Path(tmp)
            backend.images={}
            backend.sheet_path=Path(tmp)/'current.jpg'
            Image.new('RGB',(8,8)).save(backend.sheet_path)
            backend.sheet=backend.sheet_path.read_bytes()
            backend.current=dict(view='first_person',image_ref='spawn',revision=0,inventory=[],
                                 walked=0.,walking_seconds=0.,feedback='Ready.')
            backend.tiles={'spawn-front':(0,0)}
            backend.sequence=0
            backend.robot_clock=SimpleNamespace(last_action=None)
            issued=[]
            def command(kind,**args):
                issued.append(kind)
                backend.current.update(view='window' if kind=='use' else 'first_person',image_ref=kind,
                    revision=len(issued),feedback=kind+' completed')
            backend.command=command
            with patch('harness_backend.Session') as create:
                motor=create.return_value
                motor.root=Path(tmp)/'motor-001'
                motor.thread='same'
                motor.decide.side_effect=[dict(image_ref='target',revision=1,command=dict(kind='use')),
                    TemporaryProviderError('service busy')]
                with self.assertRaises(SkillError) as err:
                    backend.execute_visual('operate',dict(image_ref='spawn-front',point=[.5,.5]),
                                           None,instruction='Inspect this container')
            self.assertEqual(err.exception.code,'arm_client_error')
            self.assertEqual(issued,['target','use','end_skill'])
            self.assertEqual(backend.last_receipt['controls_sent'],{'use':1})
            self.assertEqual(backend.current['view'],'first_person')
            self.assertEqual(backend.image_bytes('use')[0],backend.sheet)
            self.assertEqual(json.loads((Path(tmp)/'motor_errors.jsonl').read_text())['image_ref'],'use')


class PlayerGraph(unittest.TestCase):
    def test_unsighted_items_at_the_goal_require_an_observation(self):
        from manipulation_agent.agent.task_graph_planner import TaskGraphSession
        session=TaskGraphSession(unknown_entity_locations=True)
        graph=dict(agent_location='desk',locations=['desk','shelf'],entities=[dict(id='stock',movable=True)],
            state_vars=[dict(name='contents',unknown=True)],
            operations=[dict(id='inspect',location='shelf',resolves_unknowns=['contents'])],
            goals=dict(entity_locations=[dict(entity_id='stock',location='desk')]))
        plan=session.update_and_solve(dict(graph=graph))['plan']
        self.assertFalse(plan['complete'])
        self.assertEqual(plan['next_step']['op_id'],'inspect')
        session.update_and_solve(dict(graph=dict(entities=[dict(id='stock',location='shelf')])))
        session.update_and_solve(dict(graph=dict(entities=[dict(id='stock',movable=True)])))
        self.assertEqual(session.entities['stock']['location'],'shelf')


class DirectPlayerContract(unittest.TestCase):
    def test_world_inputs_and_gui_pixel_have_distinct_contracts(self):
        from manipulation_agent.tools.player import configure_direct_act, player_instructions
        import sys
        from pathlib import Path
        from unittest.mock import patch
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts/minecraft'), *sys.path]):
            from harness_backend import DirectMinecraftBackend
        spec = next(s for s in tool_specs('minimal', require_intent=True) if s['name'] == 'act')
        configure_direct_act(spec)
        action = dict(primitive='keys', target=None, revision=0, input=dict(keys=['W','Space'],ticks=4),
                      intent='Walk and jump')
        validate(action,spec['inputSchema'])
        with self.assertRaises(SkillError):
            validate({**action, 'primitive':'operate'},spec['inputSchema'])
        backend = object.__new__(DirectMinecraftBackend)
        backend.validate_action_target('keys',None)
        with self.assertRaises(SkillError):
            backend.validate_action_target('gui_click',None)
        text = player_instructions('minimal', planning=False, memory=False, review=False, control='direct')
        self.assertIn('crosshair',text)
        self.assertNotIn('Delegate',text)

        from types import SimpleNamespace
        from unittest.mock import Mock
        backend.current = dict(game_seconds=2, walking_seconds=0, walked=0, feedback='mouse_move completed')
        backend.command = Mock()
        backend.robot_clock = SimpleNamespace(last_action=None)
        backend.execute_visual('mouse_move',None,None,player_input={'down':45})
        backend.command.assert_called_once_with('mouse_move',right=0,down=45)
