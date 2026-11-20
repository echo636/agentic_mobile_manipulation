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

    async def connect(self, enabled=True):
        planner = PlanningSubagent(instruction='Deliver both items.', model='advisor', effort='xhigh',
                                   request=self.request, output=self.folder, capabilities='public cameras')
        self.addCleanup(planner.events.close)
        return planner, await create_server(self.motor, planner, work_evidence_review=enabled)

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
