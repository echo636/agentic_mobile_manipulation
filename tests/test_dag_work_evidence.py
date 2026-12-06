"""Contracts for an optional, read-only work review on the staged original DAG."""
import json
from inspect import signature
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from manipulation_agent.planner_server import create_server
    from manipulation_agent.tools import tool_specs
    from test_subagent_review import camera
    STAGED = 'work_evidence_review' in signature(create_server).parameters
except ModuleNotFoundError:
    STAGED = False


@unittest.skipUnless(STAGED, 'Run in the staged original DAG actor with MCP')
class WorkEvidenceReview(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def revisit_opinion(result):
        return next(json.loads(part.text)['planner_revisit_opinion'] for part in result.content
                    if part.type == 'text' and part.text.startswith('{"planner_revisit_opinion":'))

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.graph = {'nodes': [{'id': 'deliver', 'work': 'Deliver both items', 'after': []}],
                      'next': ['deliver'], 'memory': [], 'version': 1,
                      'execution': {'active': 'deliver', 'completed': {}, 'progress': 'Moving items'}}
        (self.folder / 'plan.json').write_text(json.dumps(self.graph))
        self.motor = AsyncMock()
        self.motor.list_tools.return_value.tools = [types.Tool(**entry) for entry in tool_specs('basic-skills')]
        self.request = Mock()
        self.args = {'id': 'deliver', 'revision': 0, 'evidence': 'Both items appear on the surface.'}
        self.answer = {'decision': 'unresolved', 'cue': 'One outline is obscured.',
                       'next_observation': 'Inspect the far edge.'}
        self.request.return_value = {'output': [{'type': 'message', 'content': [
            {'type': 'output_text', 'text': json.dumps(self.answer)}]}]}
        self.feedback = Feedback('evidence')

    async def connect(self, enabled=True, **options):
        planner = PlanningSubagent(instruction='Deliver both items.', model='advisor', effort='xhigh',
                                   request=self.request, output=self.folder, capabilities='public cameras')
        self.addCleanup(planner.events.close)
        return planner, await create_server(self.motor, planner, work_evidence_review=enabled, **options)

    async def test_matched_reopen_at_selected_inspection_gets_one_advisory(self):
        from test_action_evidence import cmd, packet
        from test_reopen_reference import MIDDLE, scene
        from manipulation_agent.agent.work_evidence import review_reopened_work
        self.graph['revisits'] = [{'check': 'deliver', 'start': 'setup',
                                   'inspection_evidence': 'Compare both materials in the opening.'}]
        self.graph['execution']['completed'] = {'setup': {'work': 'Start the process'}}
        (self.folder / 'plan.json').write_text(json.dumps(self.graph))
        earlier = packet(0, front=scene(MIDDLE))
        feedback = Feedback('evidence', automatic_visual_history=True, reopen_reference=True)
        feedback.receive('initialize', {}, earlier)
        feedback.receive('act', cmd('close', 0), packet(1, front=scene()))
        result = feedback.receive('act', cmd('open', 1), packet(2, front=scene(MIDDLE), poison=True))
        self.motor.call_tool.return_value = result
        args = cmd('open', 1)
        baseline_planner, server = await self.connect(False)
        self.assertEqual((await server.call_tool('act', args)).content[:len(result.content)], result.content)
        self.request.assert_not_called()
        planner, server = await self.connect(False, review_reopened_work=True)
        reviewed = await server.call_tool('act', args)
        self.assertEqual(reviewed.content[:len(result.content)], result.content)
        opinion = self.revisit_opinion(reviewed)
        self.assertEqual((opinion['revision'], opinion['before_close_revision']), (2, 0))
        self.assertEqual(opinion['advisor_opinion'], self.answer)
        payload = self.request.call_args.args[0]
        self.assertNotIn('PRIVATE', json.dumps(payload))
        originals = [p.data for p in result.content if p.type == 'image']
        sent = [p['image_url'].partition(';base64,')[2] for p in payload['input'][0]['content']
                if p['type'] == 'input_image']
        self.assertEqual(sent, originals)
        self.assertEqual(planner.plan, self.graph)
        self.assertEqual(self.motor.call_tool.await_count, 2)
        body = json.loads(result.content[0].text)
        self.assertTrue(review_reopened_work(planner, 'act', args, body)['reused'])
        for edit in ({'reference_context': None}, {'ok': False, 'outcome': 'failed'}, {'reference_image': None}):
            self.assertIsNone(review_reopened_work(planner, 'act', args, {**body, **edit}))
        self.assertIsNone(review_reopened_work(planner, 'act', {**args, 'revision': 0}, body))
        self.assertIsNone(review_reopened_work(planner, 'look', args, body))
        planner.plan['execution']['active'] = 'elsewhere'
        self.assertIsNone(review_reopened_work(planner, 'act', args, body))
        planner.plan['execution'].update(active='deliver', completed={})
        self.assertIsNone(review_reopened_work(planner, 'act', args, body))
        self.request.assert_called_once()

    async def test_matched_reopen_before_start_is_reported_reviews_the_pending_check(self):
        from test_action_evidence import cmd, packet
        from test_reopen_reference import MIDDLE, scene
        from manipulation_agent.agent.work_evidence import review_reopened_work
        self.graph['nodes'].append({'id': 'setup', 'work': 'Start the process', 'after': []})
        self.graph['nodes'][0]['after'] = ['setup']
        self.graph['execution']['active'] = 'setup'
        revisit = {'start': 'setup', 'check': 'deliver', 'inspection_evidence': 'Compare both materials.',
                   'handoff_request': {'revision': 2}}
        self.graph['revisits'] = [revisit]
        (self.folder / 'plan.json').write_text(json.dumps(self.graph))
        planner, server = await self.connect(False, review_reopened_work=True)
        feedback = Feedback('evidence', automatic_visual_history=True, reopen_reference=True)
        feedback.receive('initialize', {}, packet(0, front=scene(MIDDLE)))
        feedback.receive('act', cmd('close', 0), packet(1, front=scene()))
        feedback.receive('act', cmd('toggle_on', 1), packet(2, front=scene()))
        args = cmd('open', 2)
        original = feedback.receive('act', args, packet(3, front=scene(MIDDLE)))
        self.motor.call_tool.return_value = original
        result = await server.call_tool('act', args)
        self.assertEqual(result.content[:len(original.content)], original.content)
        reply = self.revisit_opinion(result)
        self.assertEqual(reply['node'], 'deliver')
        self.assertEqual(planner.plan, self.graph)
        packet_text = json.loads(self.request.call_args.args[0]['input'][0]['content'][0]['text'])
        self.assertEqual(packet_text['comparison']['unconfirmed_start_request_revision'], 2)
        body = json.loads(original.content[0].text)
        for stamp in (None, 0, 3, 4):
            planner.plan['revisits'] = [{**revisit, 'handoff_request': {'revision': stamp}}]
            self.assertIsNone(review_reopened_work(planner, 'act', args, body))
        planner.plan['revisits'] = [revisit, {**revisit, 'check': 'another_check'}]
        self.assertIsNone(review_reopened_work(planner, 'act', args, body))
        self.request.assert_called_once()
        self.motor.call_tool.assert_awaited_once()

    async def test_review_is_optional_and_reuses_an_identical_public_packet(self):
        planner, baseline = await self.connect(False)
        self.assertNotIn('review_work', [tool.name for tool in await baseline.list_tools()])
        planner, server = await self.connect()
        raw_secret = 'private-object-and-goal-binding'
        self.motor.call_tool.return_value = self.feedback.receive('initialize', {}, camera(0, 50, raw_secret))
        await server.call_tool('initialize', {})
        async def review(server, **edits):
            return json.loads((await server.call_tool('review_work', {**self.args, **edits}))[0].text)
        self.assertFalse((await review(server, revision=1))['ok'])
        self.assertFalse((await review(server, id='missing'))['ok'])
        self.request.assert_not_called()
        first = await review(server)
        self.assertEqual(first['advisor_opinion'], self.answer)
        self.assertFalse(first['reused'])
        self.assertEqual(planner.plan, self.graph)
        self.assertEqual(self.motor.call_tool.await_count, 1)
        payload = self.request.call_args.args[0]
        self.assertNotIn(raw_secret, json.dumps(payload))
        images = [p for p in payload['input'][0]['content'] if p['type'] == 'input_image']
        self.assertEqual(len(images), 4)
        self.assertTrue((await review(server))['reused'])
        resumed, server = await self.connect()
        await server.call_tool('initialize', {})
        self.assertTrue((await review(server))['reused'])
        self.request.assert_called_once()
        self.assertEqual(json.loads((self.folder / 'plan.json').read_text()), self.graph)
        # The same robot revision can be freshly inspected at another image point.
        # Its selection panel is new evidence and must invalidate the cached opinion.
        args = {'revision': 0, 'image_ref': '0-front', 'point': [.25, .5]}
        resumed.observe('inspect_target', args, self.feedback.inspect(args))
        self.assertFalse((await review(server))['reused'])
        self.assertEqual(self.request.call_count, 2)

    async def test_failed_or_stale_review_leaves_the_work_executable(self):
        planner, server = await self.connect()
        result = self.feedback.receive('initialize', {}, camera(0, 50, 'private'))
        planner.observe('initialize', {}, result)
        self.request.side_effect = RuntimeError('Connection failed')
        result = json.loads((await server.call_tool('review_work', self.args))[0].text)
        self.assertFalse(result['ok'])
        self.assertTrue(planner.selected_work_ready())
        self.assertFalse((self.folder / 'last_work_review.json').exists())
        self.request.side_effect = None
        recovered = json.loads((await server.call_tool('review_work', self.args))[0].text)
        self.assertEqual(recovered['advisor_opinion'], self.answer)
        planner.observation = None
        stale = json.loads((await server.call_tool('review_work', self.args))[0].text)
        self.assertFalse(stale['ok'])
        self.assertEqual(self.request.call_count, 2)
        self.motor.call_tool.assert_not_awaited()
