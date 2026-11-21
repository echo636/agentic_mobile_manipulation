"""Public receipt bookkeeping and integration with the frozen original DAG actor."""
import json
from inspect import signature
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent.control_requests import FIELD, READINGS, context, receipt, reconcile, record_camera_views, resolve
try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.planner_server import create_server
    STAGED = 'control_observations' in signature(PlanningSubagent.update).parameters
except ModuleNotFoundError:
    STAGED = False


def command(revision):
    return {'primitive': 'toggle_on', 'revision': revision,
            'target': {'image_ref': f'before-{revision}', 'point': [.4, .3]}}


def reply(revision):
    return {'ok': True, 'effect': {'status': 'request_processed'}, 'elapsed_robot_seconds': 4.,
            'observation': {'observation_mode': 'rgb_only', 'revision': revision,
                            'images': [{'image_ref': 'after', 'view': 'front'}]}}


class ReceiptBoundary(unittest.TestCase):
    def test_historical_readings_preserve_capture_time_and_require_a_delivered_post_request_view(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'control_camera_refs.jsonl'
            def view(rev, ref):
                return {'revision':rev, 'images':[{'image_ref':ref, 'hidden_control_state':True}]}
            record_camera_views(path, view(3, 'before'))
            record_camera_views(path, view(5, 'after'))
            record_camera_views(path, view(8, 'later'), {'revision':5, 'image':{'image_ref':'after'}})
            record_camera_views(path, view(11, 'future'))
            self.assertNotIn('hidden_control_state', path.read_text())
            current = view(9, 'now')
            plan = {FIELD:[receipt('act', command(4), reply(5), 4, 2., 'a')]}
            report = {'receipt_revision':5, 'image_ref':'later', 'observed':'The door was open in this view.'}
            changed = reconcile(plan, [report], current, path)
            self.assertEqual(changed[FIELD], [])
            self.assertEqual(changed[READINGS][0]['observed_at_revision'], 8)
            self.assertEqual(changed[READINGS][0]['reported_at_revision'], 9)
            record_camera_views(path, view(6, 'ambiguous'))
            record_camera_views(path, view(7, 'ambiguous'))
            for ref in ('before','unseen','future','ambiguous'):
                with self.subTest(ref=ref), self.assertRaises(ValueError):
                    reconcile(plan, [{**report,'image_ref':ref}], current, path)

    def test_clock_revision_and_public_fields_only(self):
        body = {**reply(5), 'private_grounding': {'object': 'hidden'}, 'evaluator': True}
        row = receipt('act', command(4), body, 4, 2., 'a')
        self.assertEqual(row, {'primitive': 'toggle_on', 'selected_work': 'a', 'receipt_revision': 5,
                               'image_ref': 'before-4', 'point': [.4, .3],
                               'request_robot_s': 2., 'reply_robot_s': 4.})
        for bad in ({**body, 'ok': False}, {**body, 'effect': {}}, reply(8)):
            self.assertIsNone(receipt('act', command(4), bad, 4, 2., 'a'))
        self.assertIsNone(receipt('look', command(4), body, 4, None, 'a'))
        self.assertIsNone(receipt('act', command(4), body, 3, None, 'a'))

    def test_repeated_points_remain_distinct_and_display_is_bounded(self):
        rows = [receipt('act', command(i), reply(i+1), i, 1., 'a') for i in range(8)]
        plan = {FIELD: rows, 'execution': {'active': 'a'}, 'nodes': [
            {'id': 'a', 'after': []}, {'id': 'b', 'after': []}, {'id': 'c', 'after': ['a']}]}
        self.assertEqual([r['receipt_revision'] for r in context(plan)[FIELD]], [1, 6, 7, 8])
        self.assertEqual(context(plan)['pending_request_count'], 8)
        self.assertEqual(context(plan)['other_ready_work'], ['b'])
        note = {'receipt_revision': 2, 'image_ref': 'after', 'observed': 'The door is still closed.'}
        self.assertEqual(len(resolve(rows, [note], reply(8)['observation'])), 7)
        for notes in ([note, note], [{**note, 'receipt_revision': 12}], [{**note, 'image_ref': 'unknown'}]):
            with self.assertRaises(ValueError):
                resolve(rows, notes, reply(8)['observation'])

    def test_handoff_keeps_access_and_power_for_selected_work(self):
        rows = [receipt('act', {**command(i), 'primitive': primitive}, reply(i+1), i, 1., work)
                for i, (work, primitive) in enumerate([
                    ('a', 'open'), ('a', 'toggle_on'), ('a', 'close'), ('b', 'open'),
                    ('b', 'close'), ('b', 'toggle_on'), ('b', 'open')])]
        plan = {FIELD: rows, 'nodes': [], 'execution': {'active': 'a'}}
        self.assertEqual([r['receipt_revision'] for r in context(plan)[FIELD]], [1, 2, 3, 7])
        self.assertEqual(len(plan[FIELD]), 7)

    def test_observations_keep_both_views_and_the_original_work(self):
        rows = [receipt('act', command(i), reply(i+1), i, 1., work)
                for i, work in enumerate(('a', 'b', 'c', 'd'))]
        plan = {FIELD: rows, 'execution': {'active': 'a'}, 'nodes': []}
        for i in (3, 1, 2):
            plan.update(reconcile(plan, [{'receipt_revision': i, 'image_ref': 'after',
                        'observed': 'Door still closed.'}], reply(5)['observation']))
        self.assertEqual([r['receipt_revision'] for r in context(plan)[READINGS]], [1, 2])
        self.assertEqual([r['receipt_revision'] for r in plan[READINGS]], [3, 1, 2])
        self.assertEqual(plan[READINGS][1], {**rows[0], 'observed_at_revision': 5,
                                             'observed_image_ref': 'after', 'actor_observed': 'Door still closed.'})
        with self.assertRaises(ValueError):
            reconcile(plan, [{'receipt_revision': 4, 'image_ref': 'stale', 'observed': 'open'}], reply(5)['observation'])
        self.assertEqual(plan[FIELD], rows[-1:])


@unittest.skipUnless(STAGED, 'Requires a staged original DAG actor')
class PublicPlannerContracts(unittest.IsolatedAsyncioTestCase):
    async def test_actual_act_handoff_restart_and_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = {'nodes': [{'id': key, 'work': key, 'after': []} for key in ('a', 'b')],
                    'memory': [], 'next': ['a'], 'version': 1, 'execution': {'active': 'a', 'completed': {}}}
            path = Path(directory) / 'plan.json'
            path.write_text(json.dumps(plan))
            session = AsyncMock()
            session.list_tools.return_value.tools = [types.Tool(name='act', inputSchema={'type': 'object'})]
            async def connect(enabled):
                planner = PlanningSubagent(instruction='Do two jobs', model='stub', effort='low',
                    request=None, output=directory, capabilities='cameras')
                self.addCleanup(planner.events.close)
                planner.work_checkpoints = True
                planner.track_control_requests = enabled
                planner.observation = reply(4)['observation']
                planner.elapsed_robot_seconds = 1.
                return planner, await create_server(session, planner)
            planner, server = await connect(True)
            session.call_tool.return_value = types.CallToolResult(content=[
                types.TextContent(type='text', text=json.dumps(reply(5))),
                types.ImageContent(type='image', data='AA==', mimeType='image/jpeg')])
            response = await server.call_tool('act', command(4))
            self.assertEqual(json.loads(response.content[-1].text)['plan_execution'][FIELD][0]['receipt_revision'], 5)
            self.assertIn('after', (path.parent/'control_camera_refs.jsonl').read_text())
            planner, server = await connect(True)
            planner.observation = reply(5)['observation']
            async def update(**extra):
                args = {'active': 'b', 'progress': 'Doing independent work', 'completed': [], **extra}
                return json.loads((await server.call_tool('update_plan', args))[0].text)
            self.assertTrue((await update())['ok'])
            self.assertEqual(json.loads(path.read_text())[FIELD][0]['selected_work'], 'a')
            # A fresh advisor plan may change the active node. The unresolved
            # request still belongs to the originally selected work.
            def advise(_):
                return {'output': [{'type': 'message', 'content': [{'type': 'output_text',
                    'text': json.dumps({'nodes': plan['nodes'], 'next': ['b'], 'memory': []})}]}]}
            planner.request = advise
            replanned = json.loads((await server.call_tool('plan_task', {'progress': 'Reschedule'}))[0].text)
            self.assertEqual(replanned[FIELD][0]['selected_work'], 'a')
            planner.work_checkpoints = False
            standalone = await create_server(session, planner)
            self.assertIn('read_plan', {t.name for t in await standalone.list_tools()})
            note = {'receipt_revision': 5, 'image_ref': 'old', 'observed': 'Door remains closed'}
            saved = path.read_bytes()
            self.assertFalse((await update(control_observations=[note]))['ok'])
            self.assertEqual(path.read_bytes(), saved)
            self.assertTrue((await update(control_observations=[{**note, 'image_ref': 'after'}]))['ok'])
            stored = json.loads(path.read_text())
            self.assertEqual(stored[FIELD], [])
            self.assertEqual(stored['execution']['completed'], {})
            observation, = stored[READINGS]
            self.assertEqual(observation['selected_work'], 'a')
            self.assertEqual(observation['image_ref'], 'before-4')
            self.assertEqual(observation['observed_image_ref'], 'after')
            self.assertEqual(observation['actor_observed'], 'Door remains closed')
            planner, server = await connect(True)
            planner.request = advise
            self.assertEqual((await update())[READINGS], [observation])
            new_plan = json.loads((await server.call_tool('plan_task', {'progress': 'Reschedule'}))[0].text)
            self.assertEqual(new_plan[READINGS], [observation])
            restored = json.loads((await server.call_tool('read_plan', {}))[0].text)['plan']
            self.assertEqual(restored[READINGS], [observation])
            _, baseline = await connect(False)
            schema = next(t.inputSchema for t in await baseline.list_tools() if t.name == 'update_plan')
            self.assertNotIn('control_observations', schema['properties'])
            session.call_tool.assert_awaited_once()
