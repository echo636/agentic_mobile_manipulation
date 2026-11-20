import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent.dag_dependencies import remaining_dependencies


def node(key, parents=()):
    return {'id': key, 'work': key, 'after': list(parents)}


class Projection(unittest.TestCase):
    def test_each_completed_parent_is_independent_and_explicit_edits_replace_edges(self):
        nodes = {'pack': node('pack', ['locate']), 'locate': node('locate'), 'unwrap': node('unwrap')}
        archived = {'pack': ['unwrap', 'open']}
        pending, saved = remaining_dependencies(nodes, archived, {}, {'open'})
        self.assertEqual(pending[0]['after'], ['locate', 'unwrap'])
        self.assertEqual(saved, {'pack': ['open']})
        self.assertEqual(nodes['pack']['after'], ['locate'])
        pending, saved = remaining_dependencies(nodes, archived, {'pack'}, {'open'})
        self.assertEqual(pending[0]['after'], ['locate'])
        self.assertEqual(saved, {})


class DagTool(unittest.IsolatedAsyncioTestCase):
    async def test_reopen_after_consult_and_reconnect_through_update_plan(self):
        try:
            from manipulation_agent.agent.planning_subagent import PlanningSubagent
            from manipulation_agent.planner_server import create_server
        except ImportError:
            self.skipTest('Run against the staged original DAG and MCP')
        for enabled in (False, True):
            with self.subTest(retain=enabled), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'plan.json'
                graph = {'nodes': [node('prepare'), node('process', ['prepare']), node('fetch')],
                         'next': ['prepare'], 'memory': [], 'version': 1}
                path.write_text(json.dumps(graph))
                # A planner revising remaining work sees an already-satisfied prerequisite.
                proposed = {'nodes': [node('process'), node('fetch')], 'next': ['process'], 'memory': []}
                def request(_):
                    return {'output': [{'type': 'message', 'content': [
                        {'type': 'output_text', 'text': json.dumps(proposed)}]}]}
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = []
                async def connect():
                    planner = PlanningSubagent(instruction='Prepare, process and fetch', model='stub', effort='low',
                                              output=directory, request=request, capabilities='')
                    self.addCleanup(planner.events.close)
                    planner.retain_work_dependencies = enabled
                    planner.observation = {'observation_mode': 'rgb_only', 'revision': 9}
                    return await create_server(upstream, planner)
                async def call(name, args):
                    return json.loads((await server.call_tool(name, args))[0].text)
                async def edit(active, completed=(), upsert=()):
                    return await call('update_plan', {'active': active, 'completed': list(completed),
                        'changes': {'upsert': list(upsert), 'remove': []}, 'progress': 'Inspect current evidence'})

                server = await connect()
                self.assertTrue((await edit('fetch', [{'id': 'prepare', 'evidence': 'Previously seen'}]))['ok'])
                self.assertTrue((await call('plan_task', {'progress': 'Review the remaining work'}))['ok'])
                server = await connect()
                previous = path.read_bytes()
                reply = await edit('process', upsert=[node('prepare')])
                self.assertEqual(reply['ok'], not enabled)
                if enabled:
                    self.assertEqual(reply['unmet_prerequisites'], ['prepare'])
                    self.assertEqual(set(reply['ready']), {'prepare', 'fetch'})
                    self.assertEqual(path.read_bytes(), previous)
                    reopened = await edit('fetch', upsert=[node('prepare')])
                    self.assertTrue(reopened['ok'])
                    self.assertEqual(next(n['after'] for n in reopened['remaining'] if n['id'] == 'process'), ['prepare'])
                    # The actor can split off independent work or explicitly revise old dependencies.
                    self.assertTrue((await edit('search', upsert=[node('search'), node('process', ['search'])]))['ok'])
                    self.assertTrue((await edit('process', [{'id': 'search', 'evidence': 'Found'}]))['ok'])
                upstream.call_tool.assert_not_awaited()
