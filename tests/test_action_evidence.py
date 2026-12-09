"""Regression tests for the real-robot-observable feedback path."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace

try:
    from mcp import types
    from PIL import Image
    from manipulation_agent.agent.action_evidence import crop_at, digest, INSPECT_TOOL, repeated_access
    from manipulation_agent.evidence_server import Feedback, create_server, planner_parts, receipt_id, txt
except ImportError:
    types = None

from manipulation_agent.agent.planning_subagent import PlanningSubagent
from manipulation_agent.tools import tool_specs


def packet(rev, hand='empty', *, ref=False, poison=False, front=None):
    images, parts = [], []
    for view in ('front', 'back', 'left', 'right'):
        buf = io.BytesIO()
        image = front if view == 'front' and front is not None else Image.new('RGB', (120, 80), (33, 60, rev))
        image.save(buf, format='PNG')
        raw = buf.getvalue()
        images.append(dict(view=view, image_ref=f'{view}-{rev}', mime_type='image/png', width=image.width,
                           height=image.height, sha256=digest(raw)))
        parts.append(types.ImageContent(type='image', mimeType='image/png', data=base64.b64encode(raw).decode()))
    body = dict(ok=True, initialized=True, observation=dict(observation_mode='rgb_only', revision=rev, images=images))
    if hand is not None:
        body['hand'] = dict(state=hand, source='gripper_sensor')
    if ref:
        body['reference_image'] = dict(revision=0, image={**images[0], 'image_ref': 'old-front'})
        parts.append(parts[0])
    if poison:
        body.update(ok=False, error={'code': 'postcondition_error', 'stage': 'released_inside_payload_unconfirmed',
                                    'message': 'PRIVATE'}, score=99, effect={'cut': {'pieces_created': 423},
                                    'transfer': {'retained_objects': 79, 'private': 'PRIVATE'}})
        body['observation']['private'] = 'PRIVATE'
        body['observation']['images'][0]['mesh'] = 'PRIVATE'
        if 'hand' in body:
            body['hand']['grasp_source'] = {'entity': 'PRIVATE'}
    return types.CallToolResult(content=[txt(body), *parts, txt('PRIVATE')] if poison else [txt(body), *parts],
                                isError=poison, structuredContent={'private': 'PRIVATE'} if poison else None)


def cmd(op, rev, xy=(.52,.45)):
    return dict(primitive=op, revision=rev, target={'image_ref': f'front-{rev}', 'point': list(xy)})


def body(result):
    return json.loads(result.content[0].text)


@unittest.skipIf(types is None, 'requires MCP and Pillow')
class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_rejected_navigation_arguments_reach_actor_without_a_move(self):
        from manipulation_agent.evidence_server import public_result
        from manipulation_agent.observations.mock_rgb import MockRGBBackend
        from manipulation_agent.records import Recorder
        from manipulation_agent.runtime.vision_harness import VisionHarness
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'episode'
            harness = VisionHarness(MockRGBBackend(root), Recorder(root, {'backend':'mock'}), profile='minimal')
            for field, value in [('wait_seconds', 0), ('placement_yaw_degrees', 0)]:
                args = {**cmd('navigate_to', 0), field: value}
                raw = harness.call('act', args, field)
                receipt = public_result('act', args, raw)
                self.assertEqual(raw['observation']['revision'], 0)
                self.assertEqual(receipt['error']['message'], raw['error']['message'])
                self.assertIn(field, receipt['error']['message'])
            unmarked = {'ok': False, 'error': {'code':'invalid_arguments', 'message':'PRIVATE'}}
            self.assertNotIn('PRIVATE', public_result('act', args, unmarked)['error']['message'])

    async def test_optional_intent_is_recorded_in_the_call_but_never_sent_to_motor(self):
        request = cmd('close', 0)
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp:
                upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**s) for s in tool_specs('basic-skills')])),
                    call_tool=AsyncMock(side_effect=[packet(0), packet(1)]))
                server = await create_server(upstream, dict(mode='evidence', state=str(Path(tmp)/'state.json'),
                                                            action_intent=enabled))
                catalog = {t.name: t.inputSchema for t in await server.list_tools()}
                self.assertEqual('intended_effect' in catalog['act']['required'], enabled)
                self.assertNotIn('intended_effect', catalog['look']['properties'])
                await server.call_tool('initialize', {})
                args = dict(request)
                if enabled:
                    args['intended_effect'] = 'Close the closet so I can leave.'
                result = await server.call_tool('act', args)
                upstream.call_tool.assert_awaited_with('act', request)
                self.assertNotIn('Close the closet', str(result))

    async def test_conditional_plan_follows_its_own_observation_and_never_reaches_the_motor(self):
        with tempfile.TemporaryDirectory() as tmp:
            upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**s) for s in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[packet(0), packet(1), packet(1), packet(2)]))
            path = Path(tmp) / 'state.json'
            server = await create_server(upstream, dict(mode='evidence', state=str(path), action_continuation=True))
            catalog = {t.name: t.inputSchema for t in await server.list_tools()}
            self.assertIn('next_if_observed', catalog['act']['required'])
            self.assertNotIn('next_if_observed', catalog['look']['properties'])
            await server.call_tool('initialize', {})
            physical = cmd('close', 0)
            authored = dict(intended_effect='The compartment is closed.', next_if_observed='Approach the bench.')
            result = await server.call_tool('act', {**physical, **authored})
            upstream.call_tool.assert_awaited_with('act', physical)
            plan = json.loads(result.content[-1].text)['your_last_action_plan']
            self.assertEqual(plan, {**authored, 'selected_in': 'front-0', 'primitive': 'close', 'step': 1})
            self.assertEqual(body(result)['evidence_id'], receipt_id('act', physical, body(result)['observation']))
            for name, args in [('initialize', {}), ('inspect_target', dict(revision=1, image_ref='front-1', point=[.5,.5]))]:
                seen = await server.call_tool(name, args)
                cameras, _ = planner_parts(seen)
                self.assertEqual(json.loads(cameras.content[-1].text)['your_last_action_plan'], plan)
                self.assertEqual(sum(p.type == 'image' for p in cameras.content), 4)
            changed = await server.call_tool('look', dict(revision=1, yaw_degrees=15))
            self.assertNotIn('your_last_action_plan', changed.model_dump_json())
            self.assertIsNone(Feedback('evidence', path, action_continuation=True).last_action_plan)

    def test_base_turn_range_is_visible_in_tool_text_and_rejected_request(self):
        spec = next(tool for tool in tool_specs('basic-skills') if tool['name'] == 'look')
        yaw = spec['inputSchema']['properties']['yaw_degrees']
        bounds = f"{yaw['minimum']} to {yaw['maximum']:+}"
        self.assertIn(bounds, spec['description'])
        feedback = Feedback('evidence')
        feedback.receive('initialize', {}, packet(0))
        rejected = packet(0)
        rejected.content[0] = txt({**body(rejected), 'ok': False,
                                   'error': {'code': 'invalid_arguments', 'message': 'PRIVATE'}})
        result = body(feedback.receive('look', {'revision': 0, 'yaw_degrees': 135}, rejected))
        self.assertEqual(result['observation']['revision'], 0)
        self.assertEqual(result['error']['code'], 'invalid_arguments')
        self.assertIn(bounds, result['error']['message'])
        self.assertNotIn('PRIVATE', result['error']['message'])

    def test_interrupted_or_unrefreshed_motor_cannot_publish_or_reinspect_its_pre_action_rgb(self):
        for code in ('episode_cancelled', 'episode_timeout', None):
            for mode in ('sensor_only', 'evidence'):
                f = Feedback(mode)
                f.receive('initialize', {}, packet(0))
                upstream = packet(0)
                if code:
                    body = json.loads(upstream.content[0].text)
                    body.update(ok=False, error={'code': code})
                    upstream.content[0] = txt(body)
                result = f.receive('act', cmd('grasp', 0), upstream)
                self.assertTrue(result.isError)
                self.assertEqual(len(result.content), 1)
                self.assertEqual(json.loads(result.content[0].text)['error']['code'], code or 'observation_unavailable')
                self.assertTrue(f.inspect({'revision': 0, 'image_ref': 'front-0', 'point': [.5,.5]}).isError)

    def test_motor_privacy_including_envelope(self):
        for mode in ('sensor_only','evidence'):
            for op in ('place_inside','cut','pour','toggle_on','open','grasp'):
                a,b=Feedback(mode),Feedback(mode)
                for f in (a,b):
                    f.receive('initialize',{},packet(0, 'holding'))
                clean = packet(1)
                # Hold the public verdict fixed while varying private data and the MCP envelope.
                clean.content[0] = txt({**body(clean), 'ok': False, 'error': {
                    'code': 'postcondition_error', 'stage': 'released_inside_payload_unconfirmed'}})
                x=a.receive('act',cmd(op,0),clean)
                y=b.receive('act',cmd(op,0),packet(1, poison=True))
                self.assertEqual(x.model_dump(),y.model_dump(),(mode,op))
                self.assertNotIn('PRIVATE',y.model_dump_json())
                self.assertIsNone(y.structuredContent)
                self.assertEqual(planner_parts(x)[1],planner_parts(y)[1])

    async def test_transport_failure_leaves_no_pre_action_image_to_inspect_after_reconnect(self):
        for broken in (RuntimeError('lost camera reply'), types.CallToolResult(content=[txt('motor unavailable')])):
            with tempfile.TemporaryDirectory() as tmp:
                upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                    tools=[types.Tool(**s) for s in tool_specs('basic-skills')])),
                    call_tool=AsyncMock(side_effect=[packet(0),broken]))
                path = Path(tmp) / 'state.json'
                server = await create_server(upstream, dict(mode='evidence', state=str(path)))
                await server.call_tool('initialize', {})
                result = await server.call_tool('act', cmd('grasp', 0))
                self.assertEqual(body(result)['error']['code'], 'observation_unavailable')
                self.assertEqual(len(result.content), 1)
                f = Feedback('evidence', path)
                self.assertIsNone(f.observation)
                self.assertTrue(f.inspect(dict(revision=0,image_ref='front-0',point=[.5,.5])).isError)

    def test_unlabelled_simulator_attachment_is_not_a_gripper_measurement(self):
        for mode in ('sensor_only', 'evidence'):
            for state in ('empty', 'holding'):
                original = packet(0, state)
                raw = json.loads(original.content[0].text)
                del raw['hand']['source']
                raw['hand']['grasp_source'] = {'private_object': 'fixture'}
                original.content[0] = txt(raw)
                result = Feedback(mode).receive('initialize', {}, original)
                self.assertEqual(body(result)['hand'], {'state':'unavailable'})
                self.assertNotIn('private_object', result.content[0].text)

    def test_grasp_occupancy_is_separate_from_selection(self):
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'state.json'
            f=Feedback('evidence',path);f.receive('initialize',{},packet(0))
            original=f.receive('act',cmd('grasp',0),packet(1,'holding'))
            self.assertEqual(body(original)['visual_evidence']['rows'][0]['original']['image_ref'],'front-0')
            f=Feedback('evidence',path)
            again=f.receive('act',cmd('grasp',1,(.1,.9)),packet(2,'holding'))
            self.assertEqual(body(again)['visual_evidence']['rows'][0]['original']['point'],[.52,.45])
            released=f.receive('act',cmd('place_inside',2),packet(3,'empty',poison=True))
            self.assertNotIn('Grasp selection',[r['label'] for r in body(released)['visual_evidence']['rows']])
            self.assertEqual(body(released)['hand'],{'state':'empty'})
            f.receive('act',cmd('grasp',3),packet(4,'holding'))
            f.receive('initialize',{},packet(8,'holding'))
            self.assertIsNone(f.memory.grasp)

    def test_no_occupancy_sensor_and_delayed_duplicate(self):
        f=Feedback('evidence')
        f.receive('initialize',{},packet(0,None))
        a=f.receive('act',cmd('grasp',0),packet(1,None))
        self.assertEqual(body(a)['hand'],{'state':'unavailable'})
        b=f.receive('act',cmd('grasp',0),packet(1,None))
        self.assertEqual(a,b)
        f.receive('act',cmd('place_inside',1),packet(2,None))
        f.receive('initialize',{},packet(0,None))
        self.assertEqual(f.memory.grasp['image_ref'], 'front-0')
        self.assertEqual(f.observation['revision'],2)

    def test_visually_unchanged_unmeasured_grasps_preserve_earlier_selection(self):
        original = Image.new('RGB', (512, 512), 'black')
        moved = original.copy()
        moved.paste('white', (244, 244, 268, 268))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            f = Feedback('evidence', path)
            f.receive('initialize', {}, packet(0, None, front=original))
            f.receive('act', cmd('grasp', 0, (.5,.5)), packet(1, None, front=moved))
            f.receive('act', cmd('grasp', 1), packet(2, None, front=moved))
            f = Feedback('evidence', path)
            result = body(f.receive('act', cmd('grasp', 2), packet(3, None, front=moved, poison=True)))
            info = result['visual_evidence']
            self.assertEqual(info['repeated_similar_images']['count'], 2)
            self.assertEqual([r['original']['image_ref'] for r in info['rows']], ['front-0','front-2'])
            self.assertEqual(result['hand']['state'], 'unavailable')
            # A subsequent small local change is visible even with a nearly identical full-view average.
            result = body(f.receive('act', cmd('grasp', 3, (.5,.5)), packet(4, None, front=original)))
            self.assertNotIn('repeated_similar_images', result['visual_evidence'])
            self.assertEqual(f.memory.grasp['image_ref'], 'front-3')
            released = body(f.receive('act', cmd('place_inside', 4, (.5,.5)), packet(5, None, front=moved)))
            self.assertNotIn('unmeasured_release', released['visual_evidence'])
            self.assertIsNone(f.memory.grasp)

    def test_unmeasured_release_keeps_pickup_context_across_retries_and_reconnect(self):
        black = Image.new('RGB', (120, 80), 'black')
        white = Image.new('RGB', (120, 80), 'white')
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            for mode in ('sensor_only', 'evidence'):
                f = Feedback(mode, path, retain_release_selections=True)
                f.receive('initialize', {}, packet(0, None, front=black))
                f.receive('act', cmd('grasp', 0), packet(1, None, front=white))
                release = body(f.receive('act', cmd('attach', 1), packet(2, None, front=black, poison=True)))
                self.assertEqual(release['hand'], {'state': 'unavailable'})
                if mode == 'sensor_only':
                    self.assertNotIn('visual_evidence', release)
                    path.unlink()
                    continue
                f = Feedback(mode, path, retain_release_selections=True)
                looked = body(f.receive('look', {'revision': 2}, packet(3, None, front=white)))
                info = looked['visual_evidence']
                self.assertEqual([(r['original']['image_ref'],r['original']['primitive']) for r in info['rows']],
                                 [('front-0','grasp'),('front-1','attach')])
                self.assertEqual(info['unmeasured_release']['primitive'], 'attach')
                response = packet(4, None, front=white, poison=True)
                pickup = f.receive('act', cmd('grasp', 3), response)
                info = body(pickup)['visual_evidence']
                self.assertEqual([r['original']['image_ref'] for r in info['rows']], ['front-0','front-1','front-3'])
                self.assertEqual(info['release_between_pickups'], {'primitive':'attach','revision':1})
                self.assertNotIn('unmeasured_release', info)
                self.assertNotIn('PRIVATE', pickup.content[0].text)
                f = Feedback(mode, path, retain_release_selections=True)
                self.assertEqual(f.receive('act', cmd('grasp', 3), response), pickup)
                retry = body(f.receive('act', cmd('grasp', 4), packet(5, None, front=white)))
                self.assertEqual([r['original']['image_ref'] for r in retry['visual_evidence']['rows']],
                                 ['front-0','front-1','front-3','front-4'])
                changed = body(f.receive('act', cmd('grasp', 5), packet(6, None, front=black)))
                self.assertEqual([r['original']['image_ref'] for r in changed['visual_evidence']['rows']],
                                 ['front-3','front-5'])
                self.assertNotIn('release_between_pickups', changed['visual_evidence'])
                bare_release = body(f.receive('act', {'primitive':'release','revision':6}, packet(7,None)))
                self.assertEqual(bare_release['visual_evidence']['unmeasured_release']['primitive'], 'release')
                raised = body(f.receive('act', cmd('grasp', 7), packet(8,None)))
                self.assertEqual(raised['visual_evidence']['release_between_pickups'], {'primitive':'release','revision':6})
                self.assertEqual([r['original']['image_ref'] for r in raised['visual_evidence']['rows']], ['front-5','front-7'])
                empty = body(f.receive('look', {'revision':8}, packet(9,'empty')))
                self.assertNotIn('visual_evidence', empty)
                self.assertIsNone(f.memory.grasp)
                self.assertIsNone(f.memory.previous_pickup)

    def test_repeated_material_requests_do_not_imply_a_failed_action(self):
        for op in ('cut', 'pour'):
            f = Feedback('evidence')
            f.receive('initialize', {}, packet(0, None))
            for rev in range(2):
                result = f.receive('act', cmd(op, rev), packet(rev + 1, None))
                info = body(result)['visual_evidence']
                self.assertTrue(any(row['label'] == 'Prior ' + op + ' selection' for row in info['rows']))
                self.assertNotIn('repeated_similar_images', info)

    def test_small_color_change_at_selected_point_resets_grasp_hint(self):
        original = Image.new('RGB', (512, 512), (255, 0, 0))
        moved = original.copy()
        # Red and this green have the same luminance in Pillow.
        moved.paste((0, 130, 0), (251, 251, 261, 261))
        f = Feedback('evidence')
        f.receive('initialize', {}, packet(0, None, front=original))
        for rev in range(2):
            f.receive('act', cmd('grasp', rev, (.5,.5)), packet(rev + 1, None, front=original))
        self.assertEqual(f.memory.similar_count, 2)
        result = f.receive('act', cmd('grasp', 2, (.5,.5)), packet(3, None, front=moved))
        self.assertNotIn('repeated_similar_images', body(result)['visual_evidence'])
        self.assertEqual(f.memory.grasp['image_ref'], 'front-2')

    async def test_concurrent_finish_clears_rgb_for_reconnected_inspection(self):
        entered, closing = asyncio.Event(), asyncio.Event()
        async def upstream_call(name, args):
            if name == 'act':
                entered.set()
                await closing.wait()
                return packet(1)
            if name == 'finish':
                closing.set()
                return types.CallToolResult(content=[txt({'closed': True})])
            return packet(0)
        with tempfile.TemporaryDirectory() as tmp:
            upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**s) for s in tool_specs('basic-skills')])), call_tool=upstream_call)
            config = dict(mode='evidence', state=str(Path(tmp) / 'state.json'))
            actor = await create_server(upstream, config)
            await actor.call_tool('initialize', {})
            action = asyncio.create_task(actor.call_tool('act', cmd('grasp', 0)))
            await asyncio.wait_for(entered.wait(), 2)
            finish = asyncio.create_task(actor.call_tool('finish', dict(outcome='blocked', reason='fixture')))
            _, closed = await asyncio.wait_for(asyncio.gather(action, finish), 2)
            self.assertTrue(body(closed)['closed'])
            resumed = await create_server(upstream, config)
            inspected = await resumed.call_tool('inspect_target', dict(revision=1, image_ref='front-1', point=[.5,.5]))
            self.assertTrue(inspected.isError)
            self.assertFalse(any(part.type == 'image' for part in inspected.content))

    async def test_policy_cannot_declare_an_external_interruption(self):
        upstream = AsyncMock()
        upstream.list_tools.return_value.tools = [types.Tool(**s) for s in tool_specs('basic-skills')]
        upstream.call_tool.return_value = packet(0)
        with tempfile.TemporaryDirectory() as tmp:
            server = await create_server(upstream, dict(mode='evidence', state=str(Path(tmp) / 'state.json')))
            finish = next(t for t in await server.list_tools() if t.name == 'finish')
            self.assertEqual(finish.inputSchema['properties']['outcome']['enum'], ['achieved', 'blocked'])
            await server.call_tool('initialize', {})
            upstream.call_tool.reset_mock()
            refused = await server.call_tool('finish', dict(outcome='aborted', reason='Execution interrupted.'))
            self.assertFalse(body(refused)['closed'])
            upstream.call_tool.assert_not_awaited()
            await server.call_tool('look', dict(revision=0, yaw_degrees=30))
            upstream.call_tool.assert_awaited_once_with('look', dict(revision=0, yaw_degrees=30))

    def test_only_selected_geometry_and_readonly(self):
        f=Feedback('evidence')
        f.receive('initialize',{},packet(0))
        first=f.inspect(dict(revision=0,image_ref='left-0',point=[1.,0.]))
        src=body(first)['visual_evidence']['rows'][0]['original']
        self.assertEqual(src['pixel'],[119,0])
        self.assertEqual(src['box'],[8,0,120,80])
        self.assertEqual(len([p for p in first.content if p.type=='image']),5)
        self.assertEqual(f.observation['revision'],0)
        for args in (dict(revision=0,image_ref='old-front',point=[0,0]),dict(revision=1,image_ref='left-0',point=[0,0]),
                     dict(revision=0,image_ref='left-0',point=[True,0])):
            self.assertTrue(f.inspect(args).isError)
        self.assertIsNone(f.memory.last)

    def test_camera_reposition_shows_the_whole_current_view_without_an_old_marker(self):
        f = Feedback('evidence')
        old = Image.new('RGB', (352, 352), 'gray')
        current = Image.new('RGB', old.size, 'white')
        current.paste('blue', (20, 12, 334, 85))
        f.receive('initialize', {}, packet(0, None, front=old))
        result = f.receive('act', cmd('open', 0, (.35, .62)), packet(1, None, front=current))
        row, = body(result)['visual_evidence']['rows']
        self.assertEqual(row['original']['point'], [.35, .62])
        self.assertEqual(row['current']['image_ref'], 'front-1')
        self.assertNotIn('point', row['current'])
        self.assertNotIn('pixel', row['current'])
        panel = next(x for x in reversed(result.content) if x.type == 'image')
        returned = Image.open(io.BytesIO(base64.b64decode(panel.data)))
        thumb = returned.width // 3
        last_view = returned.crop((thumb * 2, returned.height-thumb, returned.width, returned.height))
        current.thumbnail((thumb, thumb), Image.Resampling.LANCZOS)
        self.assertEqual(last_view.tobytes(), current.tobytes())

    def test_hashes_and_reference_label(self):
        f=Feedback('evidence');f.receive('initialize',{},packet(0))
        f.receive('act',cmd('cut',0),packet(1))
        res=f.receive('initialize',{'reference_image_ref':'old-front'},packet(1,ref=True))
        self.assertEqual(sum(x.type=='image' for x in res.content),6)
        self.assertEqual(sum(x.type=='image' for x in planner_parts(res)[0].content),5)
        res.content[-1].data='YQ=='
        with self.assertRaises(ValueError):planner_parts(res)
        broken=packet(2);broken.content[1].data='YQ=='
        with self.assertRaises(ValueError): f.receive('act',cmd('cut',1),broken)

    def test_repeated_access_recalls_the_earlier_before_and_after_views_across_camera_changes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'evidence.json'
            f = Feedback('evidence', path, earlier_close_views=True)
            initial = packet(0, None)
            returned = packet(1, None, poison=True)
            f.receive('initialize', {}, initial)
            close = cmd('close', 0)
            close['target']['image_ref'] = 'left-0'
            first = f.receive('act', close, returned)
            self.assertNotIn('earlier_close_comparison', body(first)['visual_evidence'])
            f = Feedback('evidence', path, earlier_close_views=True)
            for rev in (1, 2, 3):
                res = f.receive('act', cmd('close', rev), packet(rev+1, None))
            pair = body(res)['visual_evidence']['earlier_close_comparison']
            original = [body(p)['observation']['images'][2] for p in (initial, returned)]
            self.assertEqual(pair['frames'], [{k:v[k] for k in ('view','image_ref','sha256')} for v in original])
            self.assertEqual(pair['revision'], 0)
            self.assertNotIn('PRIVATE', res.content[0].text)
            motor, evidence = planner_parts(res)
            self.assertEqual(sum(p.type=='image' for p in motor.content), 4)
            self.assertEqual(len(evidence), 2)
            for rev in range(4,17):
                f.receive('look', {'revision':rev}, packet(rev+1, None))
            for rev in (17,18,19):
                res=f.receive('act',cmd('open',rev),packet(rev+1,None))
            self.assertNotIn('earlier_close_comparison',body(res)['visual_evidence'])

    def test_immediate_access_uses_exact_selected_camera_on_first_request_and_retry(self):
        for primitive in ('open', 'close'):
            with self.subTest(primitive=primitive), tempfile.TemporaryDirectory() as root:
                state = Path(root) / 'feedback.json'
                f = Feedback('evidence', state, immediate_access_views=True)
                start = f.receive('initialize', {}, packet(0, None))
                args = cmd(primitive, 0)
                args['target']['image_ref'] = 'right-0'
                result = f.receive('act', args, packet(1, None, poison=True))
                panel = body(result)['visual_evidence']
                pair = panel['latest_access_comparison']
                self.assertEqual(pair['point'], args['target']['point'])
                self.assertEqual(pair['primitive'], primitive)
                self.assertEqual(pair['revision'], 0)
                for response, frame in zip((start, result), pair['frames']):
                    expected = next(f for f in body(response)['observation']['images'] if f['view'] == 'right')
                    self.assertEqual(frame, {k: expected[k] for k in ('view','image_ref','sha256')})
                self.assertNotIn('PRIVATE', result.content[0].text)
                motor, derived = planner_parts(result)
                self.assertEqual(sum(p.type == 'image' for p in motor.content), 4)
                self.assertEqual(sum(p['type'] == 'input_image' for p in derived), 1)
                f = Feedback('evidence', state, immediate_access_views=True)
                self.assertEqual(result.model_dump(), f.receive('act', args, packet(1, None)).model_dump())
                self.assertIsNone(Feedback('evidence', state).memory.access_before)
                other = f.receive('look', {'revision': 1}, packet(2, None))
                self.assertNotIn('latest_access_comparison', body(other).get('visual_evidence', {}))

    def test_immediate_access_ignores_a_replaced_camera_at_the_same_revision(self):
        f = Feedback('evidence', immediate_access_views=True)
        f.receive('initialize', {}, packet(0, None))
        f.receive('act', cmd('close', 0), packet(1, None))
        different = packet(1, None, front=Image.new('RGB', (120, 80), 'white'))
        reattached = f.receive('initialize', {}, different)
        self.assertNotIn('latest_access_comparison', body(reattached).get('visual_evidence', {}))

    def test_release_and_earlier_close_history_are_independent_on_reconnect(self):
        dark = Image.new('RGB', (120,80), 'black')
        light = Image.new('RGB', (120,80), 'white')
        for retain in (False, True):
            for close in (False, True):
                with self.subTest(retain=retain, close=close), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'feedback.json'
                    options = dict(retain_release_selections=retain, earlier_close_views=close)
                    f = Feedback('evidence', path, **options)
                    f.receive('initialize', {}, packet(0, None, front=dark))
                    f.receive('act', cmd('grasp', 0), packet(1, None, front=light))
                    f.receive('act', cmd('attach', 1), packet(2, None, front=dark))
                    f = Feedback('evidence', path, **options)
                    for rev in (2,3,4):
                        res = f.receive('act', cmd('close', rev), packet(rev+1, None, front=dark))
                    panel = body(res)['visual_evidence']
                    self.assertEqual('unmeasured_release' in panel, retain)
                    self.assertEqual('earlier_close_comparison' in panel, close)
                    self.assertIn('recent_access_requests', panel)
                    self.assertEqual(body(res)['hand'], {'state':'unavailable'})

    def test_placement_photos_follow_the_reviewed_revision_and_survive_reconnect(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'feedback.json'
            f = Feedback('evidence', path, placement_history=True)
            f.receive('initialize', {}, packet(0, None))
            for rev in range(3):
                result = f.receive('act', cmd('place_on_top', rev), packet(rev+1, None, poison=True))
                self.assertNotIn('placement_history_photos', body(result))
            f = Feedback('evidence', path, placement_history=True)
            query = {'revision': 3, 'image_ref': 'front-3', 'point': [.3,.6]}
            inspected = f.inspect(query)
            rows = body(inspected)['placement_history_photos']
            self.assertEqual([r['request_revision'] for r in rows], [1,2])
            self.assertTrue(all(len(row['returned']) == 4 for row in rows))
            self.assertNotIn('PRIVATE', inspected.content[0].text)
            motor, derived = planner_parts(inspected)
            self.assertEqual(sum(p.type == 'image' for p in motor.content), 4)
            self.assertEqual(sum(p['type'] == 'input_image' for p in derived), 5)
            inspected.content[-1].data = 'YQ=='
            with self.assertRaises(ValueError):
                planner_parts(inspected)
            historical = packet(3, None)
            earlier = packet(1, None)
            h = body(historical)
            h['reference_image'] = {'revision': 1, 'image': body(earlier)['observation']['images'][0]}
            historical.content[0] = txt(h)
            historical.content.append(earlier.content[1])
            reviewed = f.receive('initialize', {'reference_image_ref':'front-1'}, historical)
            self.assertEqual([r['request_revision'] for r in body(reviewed)['placement_history_photos']], [0])
            motor, _ = planner_parts(reviewed)
            self.assertEqual(sum(p.type == 'image' for p in motor.content), 5)
            grasped = f.receive('act', cmd('grasp', 3), packet(4, None))
            self.assertEqual(body(grasped)['earlier_placement_views'],
                             [f'{view}-{rev}' for rev in (2, 3)
                              for view in ('front', 'back', 'left', 'right')])
            self.assertNotIn('placement_history_photos', body(grasped))
            f.clear_observation()
            self.assertEqual(f.placements.records, [])

    def test_after_grasp_returns_same_placement_photos_as_current_inspection(self):
        for mode, history, expected in (('sensor_only', 'after-grasp', False),
                                        ('evidence', 'on-demand', False),
                                        ('evidence', 'after-grasp', True)):
            with self.subTest(mode=mode, history=history):
                f = Feedback(mode, placement_history=history)
                f.receive('initialize', {}, packet(0, None))
                first = f.receive('act', cmd('grasp', 0), packet(1, None))
                self.assertNotIn('placement_history_photos', body(first))
                for rev, op in enumerate(('place_on_top', 'place_on_top', 'attach'), 1):
                    placed = f.receive('act', cmd(op, rev), packet(rev+1, None, poison=True))
                    self.assertNotIn('placement_history_photos', body(placed))
                grasp = f.receive('act', cmd('grasp', 4), packet(5, None, poison=True))
                receipt = body(grasp)
                self.assertEqual('placement_history_photos' in receipt, expected)
                self.assertEqual(receipt['hand'], {'state': 'unavailable'})
                self.assertNotIn('PRIVATE', grasp.content[0].text)
                if expected:
                    rows = receipt['placement_history_photos']
                    self.assertEqual([r['request_revision'] for r in rows], [2,3])
                    self.assertEqual([r['primitive'] for r in rows], ['place_on_top','attach'])
                    self.assertNotIn('success', rows[-1])
                    motor, extra = planner_parts(grasp)
                    self.assertEqual(sum(part.type == 'image' for part in motor.content), 4)
                    self.assertEqual(sum(part['type'] == 'input_image' for part in extra), 5)
                    review = f.inspect({'revision':5, 'image_ref':'front-5', 'point':[.5,.5]})
                    self.assertEqual(rows, body(review)['placement_history_photos'])
                looked = f.receive('look', {'revision':5}, packet(6,None))
                self.assertNotIn('placement_history_photos', body(looked))

    def test_identical_grasp_retry_resends_the_same_photos_after_reconnect(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'feedback.json'
            f = Feedback('evidence', path, placement_history='after-grasp')
            f.receive('initialize', {}, packet(0, None))
            f.receive('act', cmd('place_on_top', 0), packet(1, None))
            request, response = cmd('grasp', 1), packet(2, None)
            original = f.receive('act', request, response)
            self.assertIn('placement_history_photos', body(original))
            f = Feedback('evidence', path, placement_history='after-grasp')
            self.assertEqual(f.receive('act', request, response), original)
            different = f.receive('act', cmd('grasp', 1, (.2,.7)), response)
            self.assertNotIn('placement_history_photos', body(different))
            self.assertEqual(len(f.placements.records), 1)

    def test_planner_accepts_placement_recall_after_look_clears_selection_panel(self):
        with tempfile.TemporaryDirectory() as root:
            feedback = Feedback('evidence', Path(root) / 'feedback.json', placement_history=True)
            feedback.receive('initialize', {}, packet(0, None))
            after = packet(1, None)
            feedback.receive('act', cmd('place_on_top', 0), after)
            feedback.receive('look', {'revision': 1}, packet(2, None))
            recalled = packet(2, None)
            source = body(after)['observation']['images'][0]
            recalled.content[0] = txt({**body(recalled), 'reference_image': {'revision': 1, 'image': source}})
            recalled.content.append(after.content[1])
            args = {'reference_image_ref': source['image_ref']}
            result = feedback.receive('initialize', args, recalled)
            self.assertNotIn('visual_evidence', body(result))
            self.assertEqual(len(body(result)['placement_history_photos']), 1)

            planner = PlanningSubagent(instruction='Sort items', model='fixture', effort='low',
                                       request=None, output=root, capabilities='visual')
            try:
                planner.observe('initialize', args, result)
                self.assertEqual([p.data for p in planner.images], [p.data for p in recalled.content if p.type == 'image'])
                actual = [p['image_url'].split(',', 1)[1] for p in planner.selection_context if p['type'] == 'input_image']
                self.assertEqual(actual, [p.data for p in result.content if p.type == 'image'][5:])
            finally:
                planner.events.close()

    def test_placement_photos_are_opt_in_and_missing_pairs_do_not_replace_current_rgb(self):
        for mode, enabled in [('sensor_only', True), ('evidence', False), ('evidence', True)]:
            with tempfile.TemporaryDirectory() as root:
                f = Feedback(mode, Path(root)/'state.json', placement_history=enabled)
                f.receive('initialize', {}, packet(0, None))
                placed = f.receive('act', cmd('place_inside', 0), packet(1, None))
                self.assertNotIn('placement_history_photos', body(placed))
                if f.placements is not None:
                    r = f.placements.records[0]
                    (f.placements.root/(r['panorama_sha256']+'.jpg')).write_bytes(b'broken')
                inspected = f.inspect({'revision':1,'image_ref':'front-1','point':[.2,.7]})
                self.assertNotIn('placement_history_photos', body(inspected))
                self.assertEqual(len(body(inspected)['observation']['images']), 4)

    def test_access_needs_both_phase_matches_and_change(self):
        def step(op,point,level,view='front'):
            return dict(primitive=op,point=point,scene=[level]*256,area=[level]*256,view=view)
        a=step('open',[.3,.4],90);b=step('close',[.5,.3],110)
        self.assertTrue(repeated_access([a,b,a,b]))
        for seq in ([a,b], [a,b,a], [a,b,b,a], [a,b,a,dict(b,view='left')],
                    [a,b,dict(a,point=[.6,.4]),b], [a,b,dict(a,area=[40]*256),b],
                    [a,dict(b,scene=a['scene']),a,dict(b,scene=a['scene'])]):
            self.assertFalse(repeated_access(seq))

    def test_repeated_open_requests_show_only_own_recent_selections(self):
        f = Feedback('evidence')
        f.receive('initialize', {}, packet(0, None))
        ops = ['open', 'look', 'open', 'grasp', 'open']
        for rev, op in enumerate(ops):
            if op == 'look':
                result = f.receive('look', {'revision':rev}, packet(rev + 1, None))
            else:
                args = cmd(op, rev, ((rev+1)/6,.5))
                result = f.receive('act', args, packet(rev + 1, None, poison=True))
            info = body(result).get('visual_evidence', {})
            if rev < 4:
                self.assertNotIn('recent_access_requests', info)
        group = info['recent_access_requests']
        self.assertEqual([s['image_ref'] for s in group['selections']], ['front-0','front-2','front-4'])
        self.assertNotIn('repeated_access', info)
        self.assertIn('Earlier access selection', [row['label'] for row in info['rows']])
        self.assertNotIn('PRIVATE', result.content[0].text)
        bright = Image.new('RGB', (120, 80), 'white')
        f.receive('look', {'revision':5}, packet(6, None, front=bright))
        other = body(f.receive('act', cmd('open',6), packet(7,None,front=bright)))
        self.assertNotIn('recent_access_requests', other['visual_evidence'])
        for rev in range(7,15):
            f.receive('look', {'revision':rev}, packet(rev+1,None))
        expired = body(f.receive('act',cmd('open',15),packet(16,None)))
        self.assertNotIn('recent_access_requests', expired['visual_evidence'])

    def test_large_moving_panel_distinct_clicks_and_neighbour_negative(self):
        scene=[80]*256
        first=[125 if 36<=i<=68 else v for i,v in enumerate(scene)]
        other=[125 if 145<=i<=177 else v for i,v in enumerate(scene)]
        def row(op, xy, rgb):
            return dict(primitive=op,point=xy,scene=rgb,area=[80]*256,view='right')
        a=row('open',[.2,.3],scene);b=row('close',[.65,.3],first)
        c=row('open',[.4,.45],scene);d=row('close',[.55,.45],first)
        self.assertTrue(repeated_access([a,b,c,d]))
        self.assertFalse(repeated_access([a,b,c,dict(d,scene=other)]))
        self.assertFalse(repeated_access([a,b,c,dict(d,view='left')]))

    async def test_normal_mcp_and_planner_get_same_pixels(self):
        with tempfile.TemporaryDirectory() as root:
            specs = tool_specs('basic-skills', rgb_reference_review=True)
            initial = packet(0)
            recalled = packet(1, 'holding')
            reference = body(initial)['observation']['images'][0]
            recalled.content[0] = txt({**body(recalled), 'reference_image': {'revision': 0, 'image': reference}})
            recalled.content.append(initial.content[1])
            upstream=SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**spec) for spec in specs])),
                call_tool=AsyncMock(side_effect=[initial,packet(1,'holding',poison=True),recalled]))
            server=await create_server(upstream,dict(mode='evidence',state=str(Path(root)/'s.json')))
            got={t.name:t.inputSchema for t in await server.list_tools()}
            self.assertEqual(got,{s['name']:s['inputSchema'] for s in [*specs,INSPECT_TOOL]})
            await server.call_tool('initialize',{})
            result=await server.call_tool('act',cmd('grasp',0))
            inspect=await server.call_tool('inspect_target',dict(revision=1,image_ref='left-1',point=[.2,.1]))
            self.assertEqual(upstream.call_tool.await_count,2)
            def request(payload):
                self.sent=payload
                return {'output':[{'type':'message','content':[{'type':'output_text',
                    'text':json.dumps({'nodes':[],'next':[],'memory':[]})}]}]}
            planner=PlanningSubagent(instruction='Sort items',model='fixture',effort='low',request=request,
                                     output=root,capabilities='visual')
            try:
                planner.observe('act',cmd('grasp',0),result)
                planner.observe('inspect_target',{},inspect)
                planner.consult('inspect before use')
                images=[p['image_url'].split(',',1)[1] for p in self.sent['input'][0]['content'] if p['type']=='input_image']
                self.assertEqual(images,[p.data for p in inspect.content if p.type=='image'])
                self.assertNotIn('PRIVATE',json.dumps(self.sent))
                args = {'reference_image_ref': reference['image_ref']}
                review = await server.call_tool('initialize', args)
                planner.observe('initialize', args, review)
                planner.consult('compare the earlier pickup with the current view')
                sent = self.sent['input'][0]['content']
                self.assertEqual([part['image_url'].split(',',1)[1] for part in sent if part['type']=='input_image'],
                                 [part.data for part in review.content if part.type=='image'])
                self.assertEqual(len(planner.labeled_frames), 5)
                self.assertIn('Historical RGB', planner.labeled_frames[-1][1])
                entries = (Path(root) / 'events.jsonl').read_text().splitlines()
                request_log = [row for row in map(json.loads, entries) if row['kind']=='planner_request'][-1]
                self.assertEqual(request_log['image_count'], 6)
                self.assertEqual(request_log['image_refs'][-1], reference)
                stopped = types.CallToolResult(content=[txt({'ok':False,'error':{'code':'episode_cancelled'}})], isError=True)
                planner.observe('act', cmd('grasp',1), stopped)
                self.assertFalse(planner.consult('after interruption')['ok'])
                self.assertEqual(planner.images, [])
                self.assertEqual(planner.labeled_frames, [])
                planner.observe('inspect_target', {}, inspect)
                planner.observe('finish', {}, types.CallToolResult(content=[txt({'ok': True, 'closed': True})]))
                self.assertFalse(planner.consult('after closure')['ok'])
                self.assertFalse(planner.images)
            finally:planner.events.close()
