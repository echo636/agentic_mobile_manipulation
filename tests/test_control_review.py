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
    def test_sustained_controls_can_use_different_points(self):
        for alternatives in ([], ['other']):
            state = {}
            for revision in range(1, 10):
                point = (.1 * revision, .45)
                item = sample(revision, point=point, command='close' if revision % 2 else 'toggle_on')
                state, claim = advance(state, revision, 'a', item, alternatives=alternatives)
                if alternatives and revision == 8:
                    self.assertEqual(claim['alternative_ready_work'], ['other'])
                    self.assertEqual(claim['similar_view_input_revisions'], list(range(8)))
                    self.assertEqual([v['point'] for v in claim['control_request_sequence']],
                                     [(.1 * r, .45) for r in range(1, 9)])
                    self.assertNotIn('scene', claim['control_request_sequence'][0])
                else:
                    self.assertIsNone(claim)

    def test_sequence_resets_and_requires_visual_recurrence(self):
        for interruption in ('other_camera', 'changed_view', 'other_work', 'non_control', 'revision_gap'):
            state = {}
            for rev in range(1, 9):
                work = 'other' if interruption == 'other_work' and rev == 5 else 'a'
                scene = rev * 15 if interruption == 'changed_view' else 80
                view = str(rev % 4) if interruption == 'other_camera' else 'front'
                item = sample(rev, scene, point=(rev * .09, .3), view=view)
                if interruption == 'non_control' and rev == 5:
                    item = None
                state, claim = advance(state, rev + int(interruption == 'revision_gap' and rev >= 5),
                                       work, item, alternatives=['b'])
                self.assertIsNone(claim, interruption)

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
    async def test_last_placement_photos_go_only_to_the_advisor(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp:
                session = AsyncMock()
                session.list_tools.return_value.tools = [types.Tool(name=n, inputSchema={'type':'object'})
                                                          for n in ('initialize','act')]
                feedback = Feedback('evidence')
                def receive(name, args):
                    revision = args.get('revision', -1) + 1
                    return feedback.receive(name, args, camera(revision, 74+min(revision,2), 'PRIVATE_TARGET'))
                session.call_tool.side_effect = receive
                answer = {k:'Choose an unoccluded working view.' for k in FIELDS}
                request = Mock(return_value={'output':[{'type':'message','content':[
                    {'type':'output_text','text':json.dumps(answer)}]}]})
                planner = PlanningSubagent(instruction='Prepare the room', capabilities='RGB and robot tools',
                    model='test', effort='low', request=request, output=Path(tmp))
                planner.plan = {'version':1, 'nodes':[{'id':'a','work':'Load','after':[]}], 'next':['a'],
                                'execution':{'active':'a','completed':{}}}
                review = ControlReview(planner, placement_photos=enabled)
                server = await create_server(session,planner,control_review=review)
                await server.call_tool('initialize',{})
                for rev,cmd in enumerate(('place_inside','place_inside','close','close','close')):
                    result = await server.call_tool('act',{'primitive':cmd,'revision':rev,
                        'target':{'image_ref':f'{rev}-left','point':[.4,.5]}})
                self.assertEqual(session.call_tool.await_count, 6)
                self.assertEqual(request.call_count, 1)
                content = request.call_args.args[0]['input'][0]['content']
                context = json.loads(content[0]['text'])
                self.assertNotIn('PRIVATE_TARGET',json.dumps(content))
                self.assertEqual('previous_placement_request' in context, enabled)
                self.assertFalse(any('previous_placement_request' in p.text for p in result.content if p.type=='text'))
                self.assertEqual(sum(p.get('text','').startswith('Earlier robot ') for p in content), 5*enabled)
                if enabled:
                    record = context['previous_placement_request']
                    self.assertEqual(record['input_revision'],1)
                    self.assertEqual(record['reply_revision'],2)
                    self.assertEqual([f['image_ref'] for f in record['frames']],
                                     ['1-left','2-left','2-front','2-back','2-right'])
                    planner.plan['nodes'][0]['work'] = 'Inspect another station'
                    self.assertEqual(review.placement_photos.context(planner), ({},[]))
                    review.placement_photos.observe(planner,'act',{'primitive':'place_inside'}, {}, None)
                    self.assertIsNone(review.placement_photos.record)
                planner.events.close()

    async def test_control_sequence_advice_through_existing_motor(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = AsyncMock()
            session.list_tools.return_value.tools = [types.Tool(name=n, inputSchema={'type':'object'})
                                                      for n in ('initialize','act')]
            feedback = Feedback('evidence')
            session.call_tool.side_effect = lambda name, args: feedback.receive(
                name, args, camera(args.get('revision', -1) + 1, 75, 'SIM_PRIVATE'))
            opinion = {k:'Read the label before deciding.' for k in FIELDS}
            request = Mock(return_value={'output':[{'type':'message','content':[
                {'type':'output_text','text':json.dumps(opinion)}]}]})
            planner = PlanningSubagent(instruction='Prepare the room', capabilities='RGB and robot tools',
                model='test', effort='low', request=request, output=Path(tmp))
            planner.plan = {'version':1, 'nodes':[{'id':'a','work':'Change setting','after':[]},
                {'id':'b','work':'Prepare supplies','after':[]}], 'next':['a'],
                'execution':{'active':'a','completed':{}}}
            server = await create_server(session,planner,control_review=ControlReview(planner,review_sequences=True))
            await server.call_tool('initialize',{})
            for rev in range(9):
                args = {'primitive':'close' if rev % 2 else 'toggle_on','revision':rev,
                        'target':{'image_ref':f'{rev}-front','point':[.1 + rev * .09,.5]}}
                result = await server.call_tool('act',args)
                self.assertEqual(any('planner_observation_advice' in b.text for b in result.content
                                     if b.type=='text'), rev == 7)
            self.assertEqual(request.call_count, 1)
            payload = request.call_args.args[0]
            context = json.loads(payload['input'][0]['content'][0]['text'])
            self.assertEqual(context['alternative_ready_work'], ['b'])
            self.assertEqual(len(context['control_request_sequence']), 8)
            self.assertNotIn('SIM_PRIVATE',json.dumps(payload))
            self.assertEqual(session.call_tool.await_count, 10)
            self.assertEqual(planner.plan['execution']['active'], 'a')
            planner.events.close()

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
