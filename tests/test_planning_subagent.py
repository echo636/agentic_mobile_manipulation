"""Planner wiring contracts, not simulator success or planning-quality tests."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

HAS_MCP = importlib.util.find_spec('mcp') is not None
if HAS_MCP:
    from mcp import types

from manipulation_agent.agent.planning_subagent import PlanningSubagent, parse_plan
from manipulation_agent.planner_server import create_server
from manipulation_agent.tools import tool_specs


PLAN = {'nodes': [{'id': 'a', 'work': 'All cups are on the tray', 'after': []},
                  {'id': 'b', 'work': 'Tray and cups are on the table', 'after': ['a']}],
        'next': ['a'], 'memory': ['Tray last observed on the kitchen counter.']}


def response(plan):
    return {'status': 'completed', 'usage': {'total_tokens': 12}, 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(plan)}]}]}


def rgb_result(revision):
    frames, pixels = [], []
    for view in ['front', 'back', 'left', 'right']:
        raw = f'{view}-{revision}'.encode()
        frames.append({'view': view, 'image_ref': f'rgb-{revision}-{view}',
                       'mime_type': 'image/png', 'sha256': hashlib.sha256(raw).hexdigest()})
        pixels.append(types.ImageContent(type='image', mimeType='image/png',
            data=base64.b64encode(raw).decode(), _meta={'codex/imageDetail': 'original'}))
    body = {'ok': True, 'observation': {'observation_mode': 'rgb_only', 'revision': revision, 'images': frames},
            'effect': {'message': 'Container moved'}, 'runtime': {'tool_seconds': 4.},
            'hand': {'state': 'empty', 'grasp_source': None} if revision == 0 else
                    {'state': 'holding', 'grasp_source': {'image_ref': 'rgb-0-front', 'point': [0.4, 0.5]}}}
    return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(body)), *pixels])


@unittest.skipUnless(HAS_MCP, 'Install the pinned MCP extra for planner transport tests')
class PlannerContracts(unittest.IsolatedAsyncioTestCase):
    async def test_historical_reference_is_labeled_and_distinct_from_current_views(self):
        old = rgb_result(0)
        current = rgb_result(1)
        body = json.loads(current.content[0].text)
        prior = json.loads(old.content[0].text)['observation']['images'][0]
        body['reference_image'] = {'revision': 0, 'image': prior}
        reference_pixel = next(part for part in old.content if part.type == 'image')
        current.content = [types.TextContent(type='text', text=json.dumps(body)),
                           *current.content[1:], reference_pixel]
        with tempfile.TemporaryDirectory() as directory:
            payloads = []
            def request(payload):
                payloads.append(payload)
                return response(PLAN)
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='public RGB')
            planner.observe('initialize', {'reference_image_ref': prior['image_ref']}, current)
            planner.consult('Compare the views.')
            parts = payloads[0]['input'][0]['content']
            self.assertEqual(len(planner.observation['images']), 4)
            self.assertEqual(len([part for part in parts if part['type'] == 'input_image']), 5)
            self.assertIn('Historical RGB', parts[-2]['text'])
            self.assertTrue(parts[-1]['image_url'].endswith(reference_pixel.data))
            planner.events.close()

    async def test_actor_authors_and_resumes_graph_without_a_planning_model(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve cups.', model=None, effort=None,
                request=lambda _: self.fail('Actor DAG must not call another model'),
                output=directory, capabilities='grasp, place', actor_authored=True)
            upstream = SimpleNamespace(
                list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[rgb_result(0), rgb_result(1)]))
            server = await create_server(upstream, planner)
            names = {tool.name for tool in await server.list_tools()}
            self.assertNotIn('plan_task', names)
            self.assertTrue({'read_plan', 'update_plan'} <= names)
            await server.call_tool('initialize', {})
            created = await server.call_tool('update_plan', {'completed': [], 'active': 'a',
                'progress': 'Load cups together before carrying.',
                'memory': ['Cups and tray observed on the kitchen counter.'],
                'changes': {'upsert': PLAN['nodes'], 'remove': []}})
            self.assertTrue(json.loads(created[0].text)['ok'])
            acted = await server.call_tool('act', {'primitive': 'grasp', 'revision': 0})
            self.assertEqual(acted.content[:-1], rgb_result(1).content)
            self.assertEqual(json.loads(acted.content[-1].text)['plan_execution']['actor_selected_work'], 'a')
            await server.call_tool('update_plan', {'completed': [{'id': 'a', 'evidence': 'Cups visible on tray.'}],
                'active': 'b', 'progress': 'Carry the loaded tray.'})
            before = json.loads(json.dumps(planner.plan))
            self.assertEqual(before['memory'], ['Cups and tray observed on the kitchen counter.'])
            read = await server.call_tool('read_plan', {})
            self.assertEqual(json.loads(read[0].text)['plan'], before)
            self.assertEqual(planner.plan, before)
            self.assertEqual(upstream.call_tool.await_count, 2)
            planner.events.close()
            resumed = PlanningSubagent(instruction='Serve cups.', model=None, effort=None,
                request=None, output=directory, capabilities='grasp', actor_authored=True)
            self.assertEqual(resumed.plan, before)
            events = [json.loads(line) for line in (Path(directory) / 'events.jsonl').read_text().splitlines()]
            self.assertFalse(any(e['kind'].startswith('planner_') for e in events))
            self.assertEqual([e['actor_selected_work'] for e in events if e['kind'] == 'work_action'], ['a'])
            resumed.events.close()

    async def test_proxy_preserves_images_and_uses_latest_rgb_without_acting(self):
        payloads = []
        def request(payload):
            payloads.append(payload)
            return response(PLAN)
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            upstream = SimpleNamespace(
                list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[rgb_result(0), rgb_result(1)]))
            server = await create_server(upstream, planner)
            initial = await server.call_tool('initialize', {})
            self.assertEqual(len([part for part in initial.content if part.type == 'image']), 4)
            rejected = await server.call_tool('act', {'primitive': 'grasp', 'revision': 0})
            self.assertTrue(rejected.isError)
            self.assertEqual(upstream.call_tool.await_count, 1)
            await server.call_tool('plan_task', {'progress': 'Tray and cups visible.'})
            await server.call_tool('update_plan', {'completed': [], 'active': 'a', 'progress': 'Load cups.'})
            acted = await server.call_tool('act', {'primitive': 'grasp', 'revision': 0})
            self.assertEqual(acted.content[:-1], rgb_result(1).content)
            result = await server.call_tool('plan_task', {'progress': 'Tray found; carrying it.'})
            self.assertEqual(json.loads(result[0].text)['nodes'], PLAN['nodes'])
            self.assertEqual(upstream.call_tool.await_count, 2)  # Planning made no simulator calls.
            content = payloads[-1]['input'][0]['content']
            images = [part['image_url'] for part in content if part['type'] == 'input_image']
            self.assertEqual(images, ['data:image/png;base64,' + part.data for part in acted.content if part.type == 'image'])
            self.assertEqual(len(images), 4)
            self.assertNotIn('tools', payloads[0])  # Planner cannot execute robot actions.
            context = json.loads(content[0]['text'])
            hand = json.loads(acted.content[0].text)['hand']
            self.assertEqual(context['hand'], hand)
            self.assertEqual(context['recent_action_feedback'][0]['hand'], hand)
            self.assertEqual(context['actions_since_plan'], 1)
            self.assertEqual(context['recent_action_feedback'][0]['arguments']['primitive'], 'grasp')
            planner.events.close()
            saved = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            self.assertEqual(saved.plan, planner.plan)
            for revision in range(2, 12):
                saved.observe('act', {'primitive': 'navigate_to'}, rgb_result(revision))
            saved.consult('Ready to gather the cups.')
            later = json.loads(payloads[-1]['input'][0]['content'][0]['text'])
            self.assertEqual(later['earlier_feedback_omitted'], 2)
            self.assertEqual(later['previous_plan']['memory'], PLAN['memory'])
            saved.events.close()

    async def test_failed_planning_preserves_previous_plan_and_allows_actions(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'plan.json').write_text(json.dumps(PLAN))
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=lambda _: response({'nodes': [{'id': 'c', 'work': 'cycle', 'after': ['c']}], 'next': ['c']}),
                output=directory, capabilities='grasp')
            upstream = SimpleNamespace(
                list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[rgb_result(0), rgb_result(1)]))
            server = await create_server(upstream, planner)
            await server.call_tool('initialize', {})
            planner.update([], 'a', 'Continue loading cups.')
            previous = json.loads(json.dumps(planner.plan))
            result = await server.call_tool('plan_task', {'progress': 'Reconsider route.'})
            self.assertFalse(json.loads(result[0].text)['ok'])
            self.assertEqual(planner.plan, previous)
            acted = await server.call_tool('act', {'primitive': 'grasp', 'revision': 0})
            self.assertFalse(acted.isError)
            planner.events.close()

    def test_next_segment_must_follow_dependencies(self):
        self.assertEqual(parse_plan(response(PLAN)), PLAN)
        with self.assertRaises(ValueError):
            parse_plan(response({**PLAN, 'next': ['b']}))

    async def test_work_updates_preserve_feedback_without_extra_planner_calls(self):
        calls = []
        def request(payload):
            calls.append(payload)
            return response(PLAN)
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            failed = rgb_result(1)
            failed.content[0].text = json.dumps({'ok': False,
                'observation': json.loads(failed.content[0].text)['observation'],
                'error': {'code': 'placement_failed'}})
            failed.isError = True
            upstream = SimpleNamespace(
                list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[rgb_result(0), failed, rgb_result(2)]))
            server = await create_server(upstream, planner)
            await server.call_tool('initialize', {})
            await server.call_tool('plan_task', {'progress': 'Cups and tray located.'})
            invalid = await server.call_tool('update_plan', {
                'completed': [], 'active': 'b', 'progress': 'Try to carry before loading.'})
            self.assertFalse(json.loads(invalid[0].text)['ok'])
            self.assertEqual(planner.plan['nodes'], PLAN['nodes'])
            await server.call_tool('update_plan', {
                'completed': [], 'active': 'a', 'progress': 'Load cups before carrying.'})
            acted = await server.call_tool('act', {'primitive': 'place_on_top', 'revision': 0})
            self.assertEqual(acted.content[:-1], failed.content)
            self.assertTrue(acted.isError)
            self.assertEqual(json.loads(acted.content[-1].text)['plan_execution']
                             ['actor_selected_work'], 'a')
            # A failed or successful atomic action never completes a DAG node.
            self.assertEqual(planner.plan['nodes'], PLAN['nodes'])
            self.assertEqual(planner.plan['execution']['completed'], {})
            await server.call_tool('act', {'primitive': 'place_on_top', 'revision': 1})
            self.assertEqual(planner.plan['execution']['completed'], {})
            updated = await server.call_tool('update_plan', {'completed': [
                {'id': 'a', 'evidence': 'All cups visible on the tray in rgb-2-front.'}],
                'active': 'b', 'progress': 'Load is ready; carry the whole tray.'})
            self.assertEqual(json.loads(updated[0].text)['ready'], ['b'])
            self.assertEqual(planner.plan['nodes'], [{'id': 'b', 'work': PLAN['nodes'][1]['work'], 'after': []}])
            finished = await server.call_tool('update_plan', {'completed': [
                {'id': 'b', 'evidence': 'Tray and cups visible on the destination table.'}],
                'active': None, 'progress': 'Observed requested arrangement.'})
            self.assertTrue(json.loads(finished[0].text)['all_work_reported_complete'])
            self.assertEqual(planner.plan['next'], [])
            self.assertEqual(len(calls), 1)
            self.assertEqual(upstream.call_tool.await_count, 3)
            planner.events.close()
            events = [json.loads(line) for line in (Path(directory) / 'events.jsonl').read_text().splitlines()]
            self.assertEqual([e['actor_selected_work'] for e in events if e['kind'] == 'work_action'], ['a', 'a'])
            saved = json.loads((Path(directory) / 'plan.json').read_text())
            self.assertEqual(saved['nodes'], [])
            self.assertEqual(set(saved['execution']['completed']), {'a', 'b'})

    def test_actor_edits_dependencies_and_selects_work_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Prepare food.', model='unused', effort='low',
                request=lambda _: self.fail('Local editing must not call the model'),
                output=directory, capabilities='cut')
            planner.plan = {'nodes': [
                {'id': 'supplies', 'work': 'Find tomato, rice and seasonings', 'after': []},
                {'id': 'cut', 'work': 'Dice tomato', 'after': ['supplies']}],
                'next': ['supplies'], 'memory': []}
            before = json.loads(json.dumps(planner.plan))
            self.assertFalse(planner.update([], 'cut', 'Tomato is already visible')['ok'])
            self.assertEqual(planner.plan, before)
            result = planner.update([], 'cut', 'Tomato is visible and knife held; rice is unrelated.',
                changes={'upsert': [{'id': 'cut', 'work': 'Dice the visible tomato', 'after': []}], 'remove': []})
            self.assertTrue(result['ok'])
            self.assertTrue(planner.selected_work_ready())
            self.assertEqual(len(planner.plan['nodes']), 2)
            self.assertEqual(planner.plan['execution']['completed'], {})
            saved = json.loads(json.dumps(planner.plan))
            bad = planner.update([], 'cut', 'Invalid cycle', changes={'upsert': [
                {'id': 'cut', 'work': 'Dice tomato', 'after': ['supplies']},
                {'id': 'supplies', 'work': 'Find supplies', 'after': ['cut']}], 'remove': []})
            self.assertFalse(bad['ok'])
            self.assertEqual(planner.plan, saved)
            # Replacing work is distinct from claiming it was completed.
            replaced = planner.update([], 'gather', 'Combine remaining supply search into one visit.',
                changes={'upsert': [{'id': 'gather', 'work': 'Find rice and seasonings', 'after': []}],
                         'remove': ['supplies']})
            self.assertTrue(replaced['ok'])
            self.assertNotIn('supplies', planner.plan['execution']['completed'])
            planner.events.close()

    async def test_replanning_sees_durable_completion_and_can_reopen_it(self):
        calls = []
        def request(payload):
            calls.append(payload)
            return response(PLAN)
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            planner.observe('initialize', {}, rgb_result(0))
            planner.consult('Tray and cups found.')
            planner.update([], 'a', 'Load cups.')
            planner.observe('act', {'primitive': 'place_on_top'}, rgb_result(1))
            planner.update([{'id': 'a', 'evidence': 'Cups visible on tray.'}], 'b', 'Carry tray.')
            planner.events.close()
            # Completion survives restart and feedback-window truncation.
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            for revision in range(2, 12):
                planner.observe('act', {'primitive': 'navigate_to'}, rgb_result(revision))
            planner.consult('A cup has fallen; loading needs repair.')
            context = json.loads(calls[-1]['input'][0]['content'][0]['text'])
            self.assertEqual(context['earlier_feedback_omitted'], 2)
            self.assertEqual(context['previous_plan']['execution']['completed']['a']['revision'], 1)
            self.assertTrue(all(row['actor_selected_work'] == 'b' for row in context['recent_action_feedback']))
            # Returned graph reopens a; b is no longer ready and needs reselection.
            self.assertNotIn('a', planner.plan['execution']['completed'])
            self.assertIsNone(planner.plan['execution']['active'])
            planner.events.close()


if __name__ == '__main__':
    unittest.main()
