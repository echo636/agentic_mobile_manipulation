"""Exercise the original gated release through its public MCP tools."""
import json
from inspect import signature
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent.work_checkpoints import pending_notes

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.planner_server import create_server
    STAGED = hasattr(PlanningSubagent, 'update') and 'partial' in signature(PlanningSubagent.update).parameters
except ModuleNotFoundError:
    STAGED = False


class WorkNotes(unittest.TestCase):
    def test_text_lists_preserve_order_without_coercing_empty_or_nontext_notes(self):
        nodes = [{'id': 'work'}]
        note = {'id': 'work', 'observed': [' First view ', 'Second view'], 'remaining': [' One more check ']}
        self.assertEqual(pending_notes({}, [note], nodes, 9)['work'],
                         {'observed':'First view\nSecond view', 'remaining':'One more check', 'revision':9})
        for value in ([], ['one', '  '], ['one', 2], {'text':'one'}, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pending_notes({}, [{**note, 'remaining': value}], nodes, 9)

    def test_retire_only_completed_or_explicitly_removed_work(self):
        notes = {'a': {'remaining': 'count pending'}, 'b': {'remaining': 'read label'}}
        self.assertEqual(pending_notes(notes, [], [{'id': 'b'}], 2), {'b': notes['b']})
        with self.assertRaises(ValueError):
            pending_notes(notes, [{'id': 'b', 'observed': '  ', 'remaining': 'look'}], [{'id': 'b'}], 2)


@unittest.skipUnless(STAGED, 'Run against an actor built by stage_original_dag.py with the MCP extra')
class WorkCheckpointContracts(unittest.IsolatedAsyncioTestCase):
    async def test_switch_resume_replan_and_retire_without_a_robot_call(self):
        nodes = [
            {'id': 'prepare', 'work': 'Prepare all pieces', 'after': []},
            {'id': 'clear', 'work': 'Clear the other surface', 'after': []},
            {'id': 'pack', 'work': 'Pack prepared material', 'after': ['prepare']},
        ]
        note = {'id': 'prepare', 'observed': 'One unit separated', 'remaining': 'Check the obscured unit'}
        proposed = {'nodes': nodes[1:2], 'next': ['clear'], 'memory': []}
        upstream = AsyncMock()
        upstream.list_tools.return_value.tools = [types.Tool(name='act', inputSchema={'type': 'object'})]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'plan.json'
            path.write_text(json.dumps({'nodes': nodes, 'next': ['prepare'], 'memory': [], 'version': 1}))
            request = lambda _: {'output': [{'type': 'message', 'content': [
                {'type': 'output_text', 'text': json.dumps(proposed)}]}]}
            def connect(enabled):
                planner = PlanningSubagent(instruction='Prepare and pack', model='stub', effort='low',
                    request=request, output=directory, capabilities='public cameras')
                self.addCleanup(planner.events.close)
                planner.work_checkpoints = enabled
                planner.observation = {'observation_mode': 'rgb_only', 'revision': 8}
                return planner
            planner = connect(True)
            server = await create_server(upstream, planner)
            tools = {t.name: t.inputSchema for t in await server.list_tools()}
            self.assertIn('partial', tools['update_plan']['properties'])
            self.assertIn('read_plan', tools)

            async def update(active, partial=None, completed=None):
                args = {'active': active, 'progress': 'Report visible work', 'completed': completed or []}
                if partial is not None:
                    args['partial'] = partial
                return json.loads((await server.call_tool('update_plan', args))[0].text)

            result = await update('clear', [{**note, 'remaining': [note['remaining']]}])
            self.assertTrue(result['ok'])
            self.assertNotIn('pack', result['ready'])
            saved = path.read_bytes()
            self.assertFalse((await update('pack'))['ok'])
            self.assertFalse((await update('clear', [note, note]))['ok'])
            self.assertFalse((await update('clear', [note], [{'id': 'prepare', 'evidence': 'Confirmed'}]))['ok'])
            self.assertEqual(path.read_bytes(), saved)

            planner = connect(True)
            server = await create_server(upstream, planner)
            read = json.loads((await server.call_tool('read_plan', {}))[0].text)['plan']
            self.assertEqual(read['execution']['partial']['prepare']['revision'], 8)
            result = json.loads((await server.call_tool('plan_task', {'progress': 'Reconsider order'}))[0].text)
            self.assertEqual(result['remaining_partial_ids'], ['prepare'])
            self.assertEqual(path.read_bytes(), saved)
            proposed.update(nodes=nodes, next=['prepare'])
            self.assertTrue(json.loads((await server.call_tool('plan_task', {'progress': 'Keep unfinished work'}))[0].text)['ok'])
            self.assertTrue((await update('prepare'))['ok'])
            self.assertEqual(planner.action_context()['actor_reported_partial']['remaining'], note['remaining'])
            self.assertTrue((await update('pack', completed=[{'id': 'prepare', 'evidence': 'Both units visible'}]))['ok'])
            self.assertEqual(planner.plan['execution']['partial'], {})
            upstream.call_tool.assert_not_awaited()

            baseline = connect(False)
            old_server = await create_server(upstream, baseline)
            old = {t.name: t.inputSchema for t in await old_server.list_tools()}
            self.assertNotIn('read_plan', old)
            self.assertNotIn('partial', old['update_plan']['properties'])
