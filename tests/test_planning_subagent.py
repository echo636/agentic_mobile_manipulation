"""Planner wiring contracts, not simulator success or planning-quality tests."""
import asyncio
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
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
    async def test_async_advisor_allows_real_motor_dispatch_and_uses_snapshot(self):
        from manipulation_agent.agent.async_planner import AsyncPlanner
        payloads = []
        started, release = threading.Event(), threading.Event()
        def request(payload):
            payloads.append(payload)
            started.set()
            if not release.wait(4):
                raise TimeoutError('No actor action overlapped this request')
            return response(PLAN)
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                request=request, output=directory, capabilities='grasp, place')
            self.addCleanup(planner.events.close)
            bg = AsyncPlanner(planner)
            def upstream_call(name, _):
                if name=='initialize':
                    return rgb_result(0)
                if name in {'act','look'}:
                    return rgb_result(1)
                return types.CallToolResult(content=[types.TextContent(type='text', text='{"ok":true}')])
            upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=upstream_call))
            server = await create_server(upstream, planner, background=bg)
            await server.call_tool('initialize', {})
            pending = await server.call_tool('plan_task', {'progress': 'Beginning task.'})
            self.assertEqual(json.loads(pending[0].text)['status'], 'pending')
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            repeated = await server.call_tool('plan_task', {'progress': 'Checking status.'})
            self.assertEqual(json.loads(pending[0].text)['call_id'], json.loads(repeated[0].text)['call_id'])
            moved = await server.call_tool('act', {'primitive':'grasp','revision':0})
            self.assertEqual(moved.content, rgb_result(1).content)
            self.assertIsNone(planner.plan)
            release.set()
            await asyncio.wait_for(asyncio.shield(bg.task), 2)
            # The completed result is delivered on an ordinary tool reply without a second model request.
            result = await server.call_tool('list_skills', {})
            notice = json.loads(result.content[-1].text)['async_plan']
            self.assertEqual((notice['status'],notice['source_revision'],notice['current_revision']),('ready',0,1))
            self.assertEqual(notice['actions_since_request'], 1)
            self.assertEqual(planner.feedback_count, 1)
            self.assertEqual(len(planner.feedback),1)
            self.assertEqual(json.loads(payloads[0]['input'][0]['content'][0]['text'])['observation']['revision'],0)
            self.assertEqual(len(payloads),1)
            self.assertEqual(planner.plan['nodes'], PLAN['nodes'])
            self.assertFalse(planner.selected_work_ready())
            denied = await server.call_tool('act', {'primitive':'grasp','revision':1})
            self.assertTrue(denied.isError)
            await server.call_tool('update_plan', {'completed':[], 'active':'a','progress':'Load tray.'})
            self.assertTrue(planner.selected_work_ready())
            kinds=[json.loads(line)['kind'] for line in (Path(directory)/'events.jsonl').read_text().splitlines()]
            self.assertIn('action_dispatched_during_consultation',kinds)
            self.assertIn('async_plan_delivered',kinds)

    async def test_actor_can_save_opening_progress_and_request_fresh_advice(self):
        from manipulation_agent.agent.async_planner import AsyncPlanner

        # Cover both sides of the race between the first answer and the second request.
        for delivery_before_request in (False, True):
            with self.subTest(delivery_before_request=delivery_before_request), tempfile.TemporaryDirectory() as directory:
                contexts = []
                release = threading.Event()
                def request(payload):
                    contexts.append(json.loads(payload['input'][0]['content'][0]['text']))
                    if not release.wait(5):
                        raise TimeoutError('Opening consultation was never released')
                    return response(PLAN if len(contexts) == 1 else {
                        'nodes': [{'id': 'b', 'work': 'Deliver the tray.', 'after': []}],
                        'next': ['b'], 'memory': []})

                planner = PlanningSubagent(instruction='Serve cups.', model='test', effort='high',
                    request=request, output=directory, capabilities='grasp, place')
                self.addCleanup(planner.events.close)
                upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**spec) for spec in tool_specs('basic-skills')])),
                    call_tool=AsyncMock(side_effect=lambda name, _: rgb_result(0 if name == 'initialize' else 1)))
                bg = AsyncPlanner(planner)
                server = await create_server(upstream, planner, background=bg)
                async def call(name, **kwargs):
                    return json.loads((await server.call_tool(name, kwargs))[0].text)

                await server.call_tool('initialize', {})
                await call('plan_task', progress='Starting.')
                evidence = [{'id': 'a', 'evidence': 'Cups visible on tray.'}]
                accepted = await call('update_plan', changes={'upsert': PLAN['nodes'], 'remove': []},
                                      completed=evidence, active='b', progress='Tray loaded.')
                self.assertTrue(accepted['ok'])
                await server.call_tool('act', {'primitive': 'grasp', 'revision': 0})
                opening = bg.task
                if delivery_before_request:
                    release.set()
                    await opening
                reply = await call('plan_task', progress='Calculate the return trip.')
                if not delivery_before_request:
                    self.assertEqual(reply['status'], 'queued')
                    poll = await call('plan_task', progress='Checking status.')
                    self.assertEqual(poll['call_id'], reply['call_id'])
                    release.set()
                    await opening
                    reply = bg.collect()
                self.assertEqual(reply['status'], 'superseded')
                self.assertNotEqual(reply['call_id'], reply['followup']['call_id'])
                self.assertEqual(planner.plan['execution']['active'], 'b')
                self.assertEqual(planner.plan['execution']['completed']['a']['evidence'], evidence[0]['evidence'])
                await bg.task
                self.assertEqual(bg.collect()['status'], 'ready')
                self.assertEqual(len(contexts), 2)
                self.assertEqual(contexts[1]['progress_from_actor'], 'Calculate the return trip.')
                self.assertEqual(contexts[1]['observation']['revision'], 1)
                self.assertIn('a', contexts[1]['previous_plan']['execution']['completed'])
                self.assertEqual(planner.plan['execution']['active'], 'b')
                self.assertEqual([call.args[0] for call in upstream.call_tool.call_args_list], ['initialize', 'act'])

    async def test_async_late_replan_preserves_actor_edit_and_failed_opening_can_continue(self):
        from manipulation_agent.agent.async_planner import AsyncPlanner
        def broken(payload):
            raise OSError('network')
        with tempfile.TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Serve.', model='test', effort='high',request=broken,
                                       output=directory,capabilities='grasp')
            self.addCleanup(planner.events.close)
            planner.observe('initialize',{},rgb_result(2))
            bg=AsyncPlanner(planner)
            bg.submit('First.')
            await bg.task
            failed = bg.collect()
            self.assertEqual(failed['status'], 'failed')
            self.assertIn('call plan_task again', failed['result']['error'])
            self.assertTrue(bg.opening_work_allowed())
            planner.request=lambda payload: response(PLAN)
            self.assertTrue(planner.consult('Retry')['ok'])
            planner.update([], 'a','Current work.')
            bg.submit('Reconsider.')
            planner.update([{'id':'a','evidence':'cups visible on tray'}], 'b','I can carry the tray.')
            durable=json.loads((planner.output/'plan.json').read_bytes())
            await bg.task
            self.assertEqual(bg.collect()['status'],'superseded')
            self.assertEqual(planner.plan,durable)
            self.assertEqual(json.loads((planner.output/'plan.json').read_bytes()),durable)

    def test_cancelled_advisor_reaps_client_without_timeout(self):
        import os
        import signal
        import sys
        from manipulation_agent.clients.base import run_process
        from manipulation_agent.clients.types import PreparedProject

        with tempfile.TemporaryDirectory() as directory:
            cancel = threading.Event()
            command = PreparedProject([sys.executable, '-S', '-c', 'import time; time.sleep(30)'],None,None)
            result = run_process(command, Path(directory), None, lambda pid: cancel.set(), cancel=cancel)
        self.assertEqual(result.returncode,-signal.SIGTERM)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.cleanup_reason,'advisor_request_cancelled')
        with self.assertRaises(ProcessLookupError):
            os.kill(result.pid,0)

    async def test_closed_async_request_never_installs_late_dag(self):
        from manipulation_agent.agent.async_planner import AsyncPlanner
        class SlowRequest:
            def request_cancellable(self, payload, cancel):
                if not cancel.wait(3):
                    raise AssertionError('The closed episode did not cancel its planner')
                return response(PLAN)
        with tempfile.TemporaryDirectory() as directory:
            planner=PlanningSubagent(instruction='Serve.',model='test',effort='high',
                                     request=SlowRequest(),output=directory,capabilities='grasp')
            self.addCleanup(planner.events.close)
            planner.observe('initialize',{},rgb_result(0))
            bg=AsyncPlanner(planner)
            bg.submit('Beginning.')
            bg.close()
            await bg.task
            self.assertIsNone(bg.collect())
            self.assertIsNone(planner.plan)
            self.assertFalse((planner.output/'plan.json').exists())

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
            self.assertEqual(before['memory_written_at_revision'], 0)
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
            self.assertIn('saved DAG', json.loads(result[0].text)['error'])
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
            self.assertEqual(context['previous_plan']['memory_written_at_revision'], 0)
            self.assertEqual(context['previous_plan']['execution']['completed']['a']['revision'], 1)
            self.assertTrue(all(row['actor_selected_work'] == 'b' for row in context['recent_action_feedback']))
            # Returned graph reopens a; b is no longer ready and needs reselection.
            self.assertNotIn('a', planner.plan['execution']['completed'])
            self.assertIsNone(planner.plan['execution']['active'])
            planner.events.close()


if __name__ == '__main__':
    unittest.main()
