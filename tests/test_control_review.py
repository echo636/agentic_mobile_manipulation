import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from manipulation_agent.agent.control_review import ControlReview, advance
from manipulation_agent.agent.subagent_review import FIELDS

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from manipulation_agent.planner_server import create_server
    from test_subagent_review import camera
except ModuleNotFoundError:
    PlanningSubagent = None


def sample(revision, scene=70, point=(.4, .5), command='close', view='front'):
    return dict(input_revision=revision-1, primitive=command, view=view, point=point, scene=[scene]*256)


class RepeatedControls(unittest.TestCase):
    def test_same_command_can_recur_among_other_controls(self):
        state = {}
        for rev, action in enumerate(['close','open','close','toggle_on','close'], 1):
            state, matches = advance(state, rev, 'start', sample(rev, command=action))
            if rev < 5:
                self.assertIsNone(matches)
        self.assertEqual([m['input_revision'] for m in matches], [0,2,4])
        self.assertNotIn('scene', matches[0])
        self.assertEqual(advance(state, 5, 'start', sample(5)), (state, None))
        self.assertIsNone(advance(state, 6, 'start', sample(6))[1])

    def test_different_work_scene_camera_point_and_revision_are_independent(self):
        state, _ = advance({}, 1, 'start', sample(1))
        state, _ = advance(state, 2, 'start', sample(2))
        variants = [('other',3,sample(3)), ('start',3,sample(3,scene=120)), ('start',3,sample(3,view='left')),
                    ('start',3,sample(3,point=(.7,.5))), ('start',4,sample(4)), ('start',3,None)]
        for work,rev,selection in variants:
            with self.subTest(work=work, revision=rev, selection=selection):
                self.assertIsNone(advance(state,rev,work,selection)[1])


@unittest.skipUnless(PlanningSubagent, 'Requires the staged original DAG and MCP')
class ControlReviewContract(unittest.IsolatedAsyncioTestCase):
    async def test_consults_once_through_motor_and_preserves_authority(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp:
                session = AsyncMock()
                session.list_tools.return_value.tools = [types.Tool(name=name, inputSchema={'type':'object'})
                                                          for name in ('act','initialize')]
                feedback = Feedback('evidence')
                def reply(name, args):
                    revision = args.get('revision', -1) + 1
                    return feedback.receive(name, args, camera(revision, 75, 'SIM_PRIVATE'))
                session.call_tool.side_effect = reply
                opinion = {k:'Check another view and retain the outstanding work.' for k in FIELDS}
                request = Mock(return_value={'output':[{'type':'message','content':[
                    {'type':'output_text','text':json.dumps(opinion)}]}]})
                p = PlanningSubagent(instruction='Prepare the room', capabilities='RGB and robot tools',
                                     model='test', effort='low', request=request, output=Path(tmp))
                p.plan = {'version':1,'nodes':[{'id':'a','work':'Change setting','after':[]}], 'next':['a'],
                          'execution':{'active':'a','completed':{}}}
                server = await create_server(session,p,control_review=ControlReview(p) if enabled else None)
                await server.call_tool('initialize',{})
                for rev in range(4):
                    args = {'primitive':'close','revision':rev,'target':{'image_ref':f'{rev}-front','point':[.4,.5]}}
                    result = await server.call_tool('act',args)
                    self.assertEqual(any('planner_observation_advice' in part.text for part in result.content
                                         if part.type=='text'), enabled and rev==2)
                self.assertEqual(session.call_tool.await_count, 5)
                self.assertEqual(request.call_count, int(enabled))
                self.assertEqual((p.plan['version'],p.plan['execution']['active']), (1,'a'))
                if enabled:
                    self.assertNotIn('SIM_PRIVATE',json.dumps(request.call_args.args[0]))
                    self.assertTrue(json.loads((Path(tmp)/'control_review_state.json').read_text())['reviewed'])
                p.events.close()
