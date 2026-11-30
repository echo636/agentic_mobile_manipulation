import unittest

from manipulation_agent.agent.state_memory import StateMemory
from manipulation_agent.tools.finish_guard import FinishGuard
from manipulation_agent.tools.player import configure_player_act
from manipulation_agent.tools import tool_specs
from manipulation_agent.contracts import validate, SkillError
from manipulation_agent.runtime.vision_harness import VisionHarness


class PlayerContract(unittest.TestCase):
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
