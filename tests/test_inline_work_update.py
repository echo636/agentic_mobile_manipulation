"""Check single-command DAG handoffs through the staged actor's actual MCP server."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock


class InlineWorkUpdate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from manipulation_agent.agent.planning_subagent import PlanningSubagent
            from manipulation_agent.planner_server import create_server
            from test_planning_subagent import rgb_result
            from mcp import types
        except ImportError:
            self.skipTest('Requires the staged original DAG actor and its MCP dependency')
        from manipulation_agent.tools import tool_specs
        self.create_server, self.rgb_result = create_server, rgb_result
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        self.planner = PlanningSubagent(instruction='Prepare then deliver.', model='fixture', effort='low',
            request=None, capabilities='', output=self.path)
        self.addCleanup(self.planner.events.close)
        self.planner.plan = {'version': 1, 'next': ['prepare'], 'memory': [], 'nodes': [
            {'id': 'prepare', 'work': 'Prepare the item.', 'after': []},
            {'id': 'deliver', 'work': 'Deliver the item.', 'after': ['prepare']}]}
        self.planner.observe('initialize', {}, rgb_result(0))
        self.upstream = AsyncMock()
        self.upstream.list_tools.return_value.tools = [types.Tool(**s) for s in tool_specs('basic-skills')]
        self.args = {'revision': 0, 'yaw_degrees': 15}
        self.handoff = {'active': 'prepare', 'completed': [], 'progress': 'Starting.', 'version': 1}

    async def call(self, server, handoff=None, **args):
        return await server.call_tool('look', {**self.args, **args, 'work_update': handoff or self.handoff})

    async def test_mcp_schema_and_rgb_match_the_ordinary_motor(self):
        plain = await self.create_server(self.upstream, self.planner)
        server = await self.create_server(self.upstream, self.planner, inline_work_update=True)
        for srv, enabled in ((plain, False), (server, True)):
            for tool in await srv.list_tools():
                self.assertEqual('work_update' in tool.inputSchema['properties'], enabled and tool.name in ('act', 'look'))
        receipt = self.rgb_result(1)
        self.upstream.call_tool.return_value = receipt
        first = await self.call(server)
        self.upstream.call_tool.assert_awaited_once_with('look', self.args)
        self.assertEqual(first.content[:-1], receipt.content)
        self.assertEqual(json.loads(first.content[-1].text)['plan_execution'],
                         {'actor_selected_work':'prepare', 'plan_version':2, 'work_update_applied':True})
        self.upstream.call_tool.return_value = self.rgb_result(2)
        next_work = {'active':'deliver','completed':[{'id':'prepare','evidence':'Observed the prepared item.'}],
                     'version':2, 'progress':'Ready.'}
        second = await self.call(server, next_work, revision=1)
        self.assertFalse(second.isError)
        plan = json.loads((self.path/'plan.json').read_text())
        self.assertEqual(plan['execution']['active'], 'deliver')
        self.assertEqual(plan['execution']['completed']['prepare']['revision'], 1)
        self.assertEqual(self.upstream.call_tool.await_count, 2)

    async def test_stale_camera_stale_plan_and_unready_node_do_not_save_or_dispatch(self):
        server = await self.create_server(self.upstream, self.planner, inline_work_update=True)
        for version, revision, node in [(1, 7, 'prepare'), (5, 0, 'prepare'), (1, 0, 'deliver')]:
            result = await self.call(server, {**self.handoff, 'version':version, 'active':node}, revision=revision)
            self.assertTrue(result.isError)
            self.assertFalse(json.loads(result.content[0].text)['motor_dispatched'])
        self.assertEqual(self.planner.plan['version'], 1)
        self.assertFalse((self.path/'plan.json').exists())
        self.upstream.call_tool.assert_not_awaited()

    async def test_first_motor_on_other_ready_work_keeps_a_partial_note(self):
        self.planner.work_checkpoints = True
        self.planner.plan['execution'] = {'active':'prepare','completed':{}}
        self.planner.plan['nodes'].append({'id':'independent','work':'Other work','after':[]})
        server = await self.create_server(self.upstream, self.planner, inline_work_update=True)
        schemas = {t.name: t.inputSchema for t in await server.list_tools()}
        partial = schemas['look']['properties']['work_update']['properties']['partial']
        self.assertEqual(partial, schemas['update_plan']['properties']['partial'])
        entry = {'id':'prepare','observed':'Request sent','remaining':'Inspect result'}
        handoff = {**self.handoff, 'active':'independent', 'partial':[entry]}
        bad = await self.call(server, {**handoff, 'partial':[{**entry, 'id':'unknown'}]})
        self.assertTrue(bad.isError)
        self.upstream.call_tool.assert_not_awaited()
        self.assertEqual(self.planner.plan['version'], 1)
        self.upstream.call_tool.return_value = self.rgb_result(1)
        result = await self.call(server, handoff)
        self.assertFalse(result.isError)
        self.upstream.call_tool.assert_awaited_once_with('look', self.args)
        execution = self.planner.plan['execution']
        self.assertEqual(execution['active'], 'independent')
        self.assertEqual(execution['completed'], {})
        self.assertEqual(execution['partial']['prepare'], {'observed':'Request sent','remaining':'Inspect result','revision':0})

    async def test_lost_motor_reply_preserves_work_and_invalidates_observation(self):
        server = await self.create_server(self.upstream, self.planner, inline_work_update=True)
        self.upstream.call_tool.side_effect = TimeoutError('upstream transport')
        result = await self.call(server)
        body = json.loads(result.content[0].text)
        self.assertTrue(result.isError)
        self.assertEqual(body['error']['code'], 'observation_unavailable')
        self.assertEqual(body['work_update_applied'], {'version':2, 'active':'prepare'})
        self.assertIsNone(self.planner.observation)
        self.assertEqual(json.loads((self.path/'plan.json').read_text())['version'], 2)
        self.assertTrue((await self.call(server)).isError)
        self.assertEqual(self.upstream.call_tool.await_count, 1)

    async def test_duplicate_handoffs_send_at_most_one_motor_and_cancellation_propagates(self):
        server = await self.create_server(self.upstream, self.planner, inline_work_update=True)
        self.upstream.call_tool.return_value = self.rgb_result(1)
        replies = await asyncio.gather(self.call(server), self.call(server))
        self.assertCountEqual([r.isError for r in replies], [True, False])
        self.assertEqual(self.upstream.call_tool.await_count, 1)
        self.upstream.call_tool.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.call(server, {**self.handoff, 'version':2}, revision=1)
        self.assertIsNone(self.planner.observation)
        self.assertEqual(self.planner.plan['version'], 3)
