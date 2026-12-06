"""Check the plan text visible at the motor and advisor MCP boundaries."""
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from manipulation_agent.tools.feedback_help import feedback_tool_description


class FeedbackHelp(unittest.TestCase):
    def test_strict_motor_describes_only_available_feedback(self):
        from manipulation_agent.tools import tool_specs
        tool = next(t for t in tool_specs('basic-skills') if t['name'] == 'act')
        original = tool['description']
        public = feedback_tool_description(SimpleNamespace(name='act', description=original))
        self.assertIn('request_processed', public)
        self.assertIn('one panel', public)
        self.assertNotIn('source_has_more_material', public)
        self.assertNotIn('hand.grasp_source', public)
        self.assertEqual(tool['description'], original)
        self.assertEqual(feedback_tool_description(SimpleNamespace(name='look', description='Rotate')), 'Rotate')


class ActiveWorkReminder(unittest.IsolatedAsyncioTestCase):
    async def test_motor_receives_one_command_and_actor_gets_only_its_current_work(self):
        try:
            from mcp import types
            from manipulation_agent.agent.planning_subagent import PlanningSubagent
            from manipulation_agent.planner_server import create_server
        except ImportError:
            self.skipTest('Run with the staged original DAG actor and its MCP dependency')
        from test_subagent_review import camera
        from manipulation_agent.evidence_server import Feedback

        first = {'id': 'inspect', 'work': 'Inspect the surface and record what is visible.', 'after': []}
        second = {'id': 'move', 'work': 'Move the load and verify its support.', 'after': ['inspect']}
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as directory:
                feedback = Feedback('evidence')
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = [types.Tool(name='look', inputSchema={'type': 'object'})]
                planner = PlanningSubagent(instruction='Inspect and move', model=None, effort=None,
                    output=directory, request=None, capabilities='')
                self.addCleanup(planner.events.close)
                planner.active_work_reminder = enabled
                planner.plan = {'nodes': [first, second], 'next': ['inspect'], 'version': 1, 'memory': []}
                initial = feedback.receive('initialize', {}, camera(0, 40, 'private-fixture'))
                planner.observe('initialize', {}, initial)
                planner.update([], 'inspect', 'Checking')
                server = await create_server(upstream, planner)
                for revision, node in enumerate((first, second)):
                    args = {'revision': revision, 'yaw_degrees': 30}
                    receipt = feedback.receive('look', args, camera(revision + 1, 70, 'private-fixture'))
                    upstream.call_tool.return_value = receipt
                    result = await server.call_tool('look', args)
                    self.assertEqual(result.content[:-1], receipt.content)
                    context = json.loads(result.content[-1].text)['plan_execution']
                    self.assertEqual(context['actor_selected_work'], node['id'])
                    self.assertEqual(context.get('selected_work_description'), node['work'] if enabled else None)
                    self.assertNotIn('private-fixture', str(context))
                    if revision == 0:
                        self.assertTrue(planner.update([{'id': 'inspect', 'evidence': 'Surface visible'}],
                                                       'move', 'Ready')['ok'])
                self.assertEqual(upstream.call_tool.await_count, 2)
