"""Pure CPU unit & MCP proxy integration tests for VISTA embodied visual memory & dual-note harness."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest

from PIL import Image

from manipulation_agent.agent.vista_harness import (
    MAX_INSPECTS_PER_STEP,
    VisualMemoryStore,
    VistaNotes,
    normalize_region,
    vista_catalog,
    vista_instructions,
)
from manipulation_agent.mcp_server import create_server


def _make_rgb(color: tuple[int, int, int], size: int = 512) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (size, size), color).save(buf, format='JPEG', quality=90)
    return buf.getvalue()


def _obs(revision: int, prefix: str | None = None) -> dict:
    # Mirrors real OmniGibson 1-based capture_index vs 0-based revision!
    idx = revision + 1
    p = prefix or f'rgb-{idx:05d}'
    return {
        'revision': revision,
        'observation_mode': 'rgb_only',
        'images': [
            {'view': v, 'image_ref': f'{p}-{v}', 'mime_type': 'image/jpeg', 'sha256': '0' * 64}
            for v in ('front', 'back', 'left', 'right')
        ],
    }


class TestVistaHarnessUnit(unittest.TestCase):
    def test_default_off_does_not_mutate_catalog_or_instructions(self):
        base = [{'name': 'act', 'inputSchema': {'type': 'object', 'properties': {}}}]
        self.assertEqual(vista_catalog(base, visual_memory=False, notes=False), base)
        self.assertEqual(vista_instructions(visual_memory=False, notes=False, predict_observe=False), '')

    def test_zero_domain_or_task_specific_words_in_prompts_and_schemas(self):
        cat = vista_catalog([], visual_memory=True, notes=True)
        blob = (json.dumps(cat) + '\n' + vista_instructions(visual_memory=True, notes=True, predict_observe=True)).lower()
        for forbidden in ('microwave', 'hotdog', 'fridge', 'tray', 'washer', 'dryer', 'kiln', 'pantry', 'apple', 'knife'):
            self.assertNotIn(forbidden, blob)

    def test_normalize_region_clamps_swaps_and_expands_tiny_boxes(self):
        self.assertEqual(normalize_region(None), [0.0, 0.0, 1.0, 1.0])
        r = normalize_region([0.8, 0.9, 0.2, 0.1])
        self.assertEqual(r, [0.2, 0.1, 0.8, 0.9])
        tiny = normalize_region([0.5, 0.5, 0.51, 0.51])
        self.assertGreaterEqual(tiny[2] - tiny[0], 0.139)
        self.assertGreaterEqual(tiny[3] - tiny[1], 0.139)

    def test_visual_memory_archive_inspect_anti_loop_and_persistence(self):
        raw_frames = {
            'rgb-00001-front': _make_rgb((180, 40, 40)),
            'rgb-00001-back': _make_rgb((40, 180, 40)),
            'rgb-00002-front': _make_rgb((40, 40, 180)),
            'rgb-00002-left': _make_rgb((180, 180, 40)),
        }
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / 'vm.json'
            vm = VisualMemoryStore(state_path)
            vm.observe('initialize', {}, {'initialized': True, 'observation': _obs(0)})
            vm.observe(
                'act',
                {'primitive': 'navigate_to', 'name_here': 'counter', 'target': {'image_ref': 'rgb-00001-front', 'point': [0.5, 0.5]}},
                {'ok': True, 'observation': _obs(1), 'execution_budget': {'steps_used': 1}},
            )

            # History query
            hist = vm.query_history()
            self.assertTrue(hist['ok'])
            self.assertEqual(hist['total_archived_entries'], 2)
            self.assertIn('rgb-00001-front', hist['timeline'][0])
            self.assertIn('@counter', hist['timeline'][1])

            # Cross-time + spatial inspect with contact sheet
            payload, imgs = vm.inspect(
                {
                    'question': 'Compare earlier and current front views',
                    'views': [
                        {'label': 'before', 'image_ref': 'rgb-00001-front', 'region': [0.2, 0.2, 0.8, 0.8]},
                        {'label': 'now', 'image_ref': 'rgb-00002-front', 'region': [0.4, 0.4, 0.7, 0.7]},
                    ],
                },
                lambda ref: raw_frames[ref],
                combine_sheet=True,
            )
            self.assertTrue(payload['ok'])
            self.assertEqual(len(imgs), 1)
            self.assertFalse(payload['views'][0]['is_current'])
            self.assertTrue(payload['views'][1]['is_current'])
            self.assertTrue(payload['views'][1]['grid_full_image_coords'])

            # Duplicate exact request rejected (prevents zoom loop)
            dup_payload, dup_imgs = vm.inspect(
                {
                    'question': 'Repeat exact same views',
                    'views': [
                        {'label': 'before', 'image_ref': 'rgb-00001-front', 'region': [0.2, 0.2, 0.8, 0.8]},
                        {'label': 'now', 'image_ref': 'rgb-00002-front', 'region': [0.4, 0.4, 0.7, 0.7]},
                    ],
                },
                lambda ref: raw_frames[ref],
                combine_sheet=False,
            )
            self.assertFalse(dup_payload['ok'])
            self.assertEqual(dup_payload['error']['code'], 'duplicate_inspect_request')
            self.assertEqual(dup_imgs, [])

            # Separate tile mode (for agy byte-limited clients)
            p2, imgs2 = vm.inspect(
                {
                    'question': 'Inspect two regions separately',
                    'views': [
                        {'label': 'a', 'image_ref': 'rgb-00002-front', 'region': [0.0, 0.0, 0.5, 0.5]},
                        {'label': 'b', 'image_ref': 'rgb-00002-left', 'region': [0.5, 0.5, 1.0, 1.0]},
                    ],
                },
                lambda ref: raw_frames[ref],
                combine_sheet=False,
            )
            self.assertTrue(p2['ok'])
            self.assertEqual(len(imgs2), 2)

            # Hit per-step cap
            p3, _ = vm.inspect(
                {'question': 'Third call', 'views': [{'label': 'c', 'image_ref': 'rgb-00001-back'}]},
                lambda ref: raw_frames[ref],
            )
            self.assertTrue(p3['ok'])
            self.assertEqual(p3['inspects_remaining_before_act'], 0)
            p4, _ = vm.inspect(
                {'question': 'Fourth call should fail', 'views': [{'label': 'd', 'image_ref': 'rgb-00002-left'}]},
                lambda ref: raw_frames[ref],
            )
            self.assertFalse(p4['ok'])
            self.assertEqual(p4['error']['code'], 'inspect_limit_reached')

            # Reload from disk survives proxy restarts / rolling handoffs
            reloaded = VisualMemoryStore(state_path)
            self.assertEqual(reloaded.step, 1)
            self.assertEqual(reloaded.stance, 1)
            self.assertEqual(reloaded.inspects_since_step, MAX_INSPECTS_PER_STEP)
            self.assertIn('rgb-00001-front', reloaded.known_refs)
            self.assertIn('Archived visual memory', reloaded.compact_handoff_index())

            # Next real action resets inspect quota
            reloaded.observe('look', {'yaw_degrees': 30}, {'ok': True, 'observation': _obs(2), 'execution_budget': {'steps_used': 2}})
            self.assertEqual(reloaded.inspects_since_step, 0)

    def test_vista_notes_persistence_and_handoff_block(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'notes.json'
            notes = VistaNotes(p)
            r1 = notes.update(scene_map='- Start area: rgb-00001-front', working='- [ ] Item A', step=3)
            self.assertTrue(r1['ok'])
            r2 = notes.update(working='- [x] Item A (rgb-00005-front)\n- [ ] Item B', step=5)
            self.assertTrue(r2['ok'])
            reloaded = VistaNotes(p)
            cur = reloaded.read()
            self.assertIn('rgb-00001-front', cur['scene_map'])
            self.assertIn('[x] Item A', cur['working'])
            self.assertEqual(cur['updated_at_step'], 5)
            hb = reloaded.handoff_block()
            self.assertIn('SCENE_MAP.md', hb)
            self.assertIn('WORKING.md', hb)


class TestVistaMcpProxyIntegration(unittest.TestCase):
    def test_mcp_proxy_registers_and_runs_vista_tools(self):
        import hashlib

        img_a = _make_rgb((100, 150, 200))
        img_b = _make_rgb((200, 120, 80))
        sha_a = hashlib.sha256(img_a).hexdigest()
        sha_b = hashlib.sha256(img_b).hexdigest()
        images_by_ref = {
            'rgb-00001-front': img_a,
            'rgb-00001-back': img_a,
            'rgb-00001-left': img_a,
            'rgb-00001-right': img_a,
            'rgb-00002-front': img_b,
            'rgb-00002-back': img_b,
            'rgb-00002-left': img_b,
            'rgb-00002-right': img_b,
        }
        shas = {k: (sha_a if '00001' in k else sha_b) for k in images_by_ref}
        rev_box = {'rev': 0}

        def make_obs(rev):
            idx = rev + 1
            return {
                'revision': rev,
                'observation_mode': 'rgb_only',
                'images': [
                    {'view': v, 'image_ref': f'rgb-{idx:05d}-{v}', 'mime_type': 'image/jpeg', 'sha256': shas[f'rgb-{idx:05d}-{v}']}
                    for v in ('front', 'back', 'left', 'right')
                ],
            }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path == '/healthz':
                    body = json.dumps({
                        'ready': True,
                        'closed': False,
                        'tools': [
                            {'name': 'initialize', 'inputSchema': {'type': 'object', 'properties': {}}},
                            {'name': 'look', 'inputSchema': {'type': 'object', 'properties': {'revision': {'type': 'integer'}, 'yaw_degrees': {'type': 'number'}}}},
                            {'name': 'act', 'inputSchema': {'type': 'object', 'properties': {'primitive': {'type': 'string'}, 'revision': {'type': 'integer'}, 'target': {'type': ['object', 'null']}}}},
                            {'name': 'finish', 'inputSchema': {'type': 'object', 'properties': {'outcome': {'type': 'string'}, 'reason': {'type': 'string'}}}},
                        ],
                    }).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith('/image/'):
                    ref = self.path.removeprefix('/image/')
                    data = images_by_ref[ref]
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                req = json.loads(self.rfile.read(length))
                name = req['name']
                if name == 'initialize':
                    resp = {'initialized': True, 'observation': make_obs(rev_box['rev'])}
                else:
                    rev_box['rev'] += 1
                    resp = {'ok': True, 'observation': make_obs(rev_box['rev']), 'execution_budget': {'steps_used': rev_box['rev']}}
                body = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = httpd.server_port
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                async def run_check():
                    server = await create_server(
                        f'http://127.0.0.1:{port}',
                        vista_visual_memory=True,
                        vista_notes=True,
                        vista_predict_observe=True,
                        vista_state_dir=td,
                    )
                    tools = {tool.name: tool for tool in server._tool_manager.list_tools()}
                    for expected in ('visual_history', 'inspect_views', 'read_notes', 'update_notes'):
                        self.assertIn(expected, tools)

                    await tools['initialize'].fn()
                    await tools['look'].fn(revision=0, yaw_degrees=30)

                    hist_blocks = await tools['visual_history'].fn()
                    hist_data = json.loads(hist_blocks[0].text)
                    self.assertEqual(hist_data['total_archived_entries'], 2)

                    insp_blocks = await tools['inspect_views'].fn(
                        question='Verify archived frame vs current',
                        views=[
                            {'label': 'old', 'image_ref': 'rgb-00001-front'},
                            {'label': 'now', 'image_ref': 'rgb-00002-front', 'region': [0.25, 0.25, 0.75, 0.75]},
                        ],
                    )
                    insp_data = json.loads(insp_blocks[0].text)
                    self.assertTrue(insp_data['ok'])
                    self.assertTrue(any(getattr(b, 'type', None) == 'image' for b in insp_blocks))

                    up_blocks = await tools['update_notes'].fn(scene_map='Start: rgb-00001-front', working='- [ ] step 1')
                    self.assertTrue(json.loads(up_blocks[0].text)['ok'])
                    rd_blocks = await tools['read_notes'].fn()
                    rd_data = json.loads(rd_blocks[0].text)
                    self.assertEqual(rd_data['scene_map'], 'Start: rgb-00001-front')

                asyncio.run(run_check())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_rolling_handoff_images_triggers_on_inspect_and_blocks_next_act(self):
        """Image-budget rolling handoff triggers across act/look + inspect_views and blocks subsequent act/look."""
        import asyncio
        import hashlib
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from manipulation_agent.mcp_server import create_server

        img_bytes = _make_rgb((120, 160, 200))
        sha = hashlib.sha256(img_bytes).hexdigest()
        rev_box = {'rev': 0}

        def make_obs(rev):
            idx = rev + 1
            return {
                'revision': rev,
                'observation_mode': 'rgb_only',
                'images': [
                    {'view': v, 'image_ref': f'rgb-{idx:05d}-{v}', 'mime_type': 'image/jpeg', 'sha256': sha}
                    for v in ('front', 'back', 'left', 'right')
                ],
            }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path == '/healthz':
                    body = json.dumps({
                        'ready': True,
                        'closed': False,
                        'tools': [
                            {'name': 'initialize', 'inputSchema': {'type': 'object', 'properties': {}}},
                            {'name': 'look', 'inputSchema': {'type': 'object', 'properties': {'revision': {'type': 'integer'}, 'yaw_degrees': {'type': 'number'}}}},
                            {'name': 'act', 'inputSchema': {'type': 'object', 'properties': {'primitive': {'type': 'string'}, 'revision': {'type': 'integer'}, 'target': {'type': ['object', 'null']}}}},
                            {'name': 'finish', 'inputSchema': {'type': 'object', 'properties': {'outcome': {'type': 'string'}, 'reason': {'type': 'string'}}}},
                        ],
                    }).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith('/image/'):
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/jpeg')
                    self.send_header('Content-Length', str(len(img_bytes)))
                    self.end_headers()
                    self.wfile.write(img_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                req = json.loads(self.rfile.read(length))
                if req['name'] == 'initialize':
                    resp = {'initialized': True, 'observation': make_obs(rev_box['rev'])}
                else:
                    rev_box['rev'] += 1
                    resp = {'ok': True, 'observation': make_obs(rev_box['rev']), 'execution_budget': {'steps_used': rev_box['rev']}}
                body = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = httpd.server_port
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                async def run_check():
                    # Limit = 9 images: initialize sends 4, look sends 4 (total 8 < 9), inspect_views sends 2 (total 10 >= 9).
                    server = await create_server(
                        f'http://127.0.0.1:{port}',
                        rolling_handoff_steps=20,
                        rolling_handoff_images=9,
                        max_inline_image_bytes=9600,
                        vista_visual_memory=True,
                        vista_notes=True,
                        vista_state_dir=td,
                    )
                    tools = {tool.name: tool for tool in server._tool_manager.list_tools()}
                    await tools['initialize'].fn()
                    look1 = json.loads((await tools['look'].fn(revision=0, yaw_degrees=30))[0].text)
                    self.assertNotIn('rolling_handoff', look1)

                    insp = json.loads((await tools['inspect_views'].fn(
                        question='Check two frames',
                        views=[
                            {'label': 'a', 'image_ref': 'rgb-00001-front'},
                            {'label': 'b', 'image_ref': 'rgb-00002-front'},
                        ],
                    ))[0].text)
                    self.assertTrue(insp['ok'])
                    self.assertTrue(insp.get('rolling_handoff', {}).get('due'))
                    self.assertEqual(insp['rolling_handoff']['segment_images'], 10)

                    # update_notes is still allowed after image limit is hit, while look/act hits checkpoint.
                    up = json.loads((await tools['update_notes'].fn(working='- [ ] continue after handoff'))[0].text)
                    self.assertTrue(up['ok'])
                    look2 = json.loads((await tools['look'].fn(revision=1, yaw_degrees=30))[0].text)
                    self.assertFalse(look2['ok'])
                    self.assertEqual(look2['error']['code'], 'rolling_handoff_checkpoint')

                asyncio.run(run_check())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_vista_notes_handoff_truth_precedence_and_controller_image_handoff_due(self):
        import importlib.util
        with tempfile.TemporaryDirectory() as td:
            notes = VistaNotes(Path(td) / 'notes.json')
            notes.update(scene_map='table: item', working='- [x] done', step=5)
            block = notes.handoff_block()
            self.assertIn('trust fresh RGB', block)
            self.assertIn('re-verify [x]', block)

        ctrl_path = Path(__file__).resolve().parents[1] / 'scripts' / 'run_codex_controller.py'
        spec = importlib.util.spec_from_file_location('run_codex_controller_testmod', ctrl_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fake_events = [{
            'type': 'item.completed',
            'item': {
                'type': 'mcp_tool_call',
                'tool': 'inspect_views',
                'result': {'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'rolling_handoff': {'due': True}})}]},
            },
        }]
        self.assertTrue(mod.rolling_handoff_due(
            fake_events, returncode=0, finish_received=False, timed_out=False,
            rolling_handoff_steps=35, rolling_handoff_images=100, handoffs=0,
        ))
        self.assertTrue(mod.rolling_handoff_due(
            fake_events, returncode=0, finish_received=False, timed_out=False,
            rolling_handoff_steps=0, rolling_handoff_images=100, handoffs=0,
        ))
        # Cumulative thread_robot_calls triggers handoff even when the latest segment had fewer steps (after nudge).
        self.assertTrue(mod.rolling_handoff_due(
            [], returncode=0, finish_received=False, timed_out=False,
            rolling_handoff_steps=60, thread_robot_calls=62, handoffs=0,
        ))

    def test_finish_evidence_multiroom_locomotion_preserves_untouched_room_freshness(self):
        """Locomotion (navigate_to/return_to) and manipulation in Room B must not stale Room A's photo."""
        from manipulation_agent.tools.finish_evidence import FinishEvidence

        def _judge(text, imgs):
            verdicts = {}
            for line in text.splitlines():
                if line.startswith('Claim '):
                    idx = int(line.split()[1].rstrip(':'))
                    verdicts[idx] = ('yes', 'ok')
            return verdicts, {'input_tokens': 10}, 0.1

        with tempfile.TemporaryDirectory() as td:
            state_p = Path(td) / 'fe_state.json'
            ev = FinishEvidence(judge=_judge, log_dir=td, crop=lambda d, p: [('close', d)], state_path=state_p)
            # Room A (x=0, y=0): place item at rev 10 -> photo rgb-00011-front captured at Room A
            ev.observe('act', {
                'ok': True, 'execution_budget': {'steps_remaining': 80},
                'observation': {'revision': 10, 'images': [{'view': 'front', 'image_ref': 'rgb-00011-front'}]},
                '_private_odometry': {'xy': [0.0, 0.0], 'yaw_deg': 0.0},
            }, {'primitive': 'place_on_top'})
            # Navigate to Room B (x=6, y=0) at rev 11
            ev.observe('act', {
                'ok': True, 'execution_budget': {'steps_remaining': 79},
                'observation': {'revision': 11, 'images': [{'view': 'front', 'image_ref': 'rgb-00012-front'}]},
                '_private_odometry': {'xy': [6.0, 0.0], 'yaw_deg': 0.0},
            }, {'primitive': 'navigate_to'})
            # Manipulate in Room B at rev 12 -> photo rgb-00013-front captured at Room B
            ev.observe('act', {
                'ok': True, 'execution_budget': {'steps_remaining': 78},
                'observation': {'revision': 12, 'images': [{'view': 'front', 'image_ref': 'rgb-00013-front'}]},
                '_private_odometry': {'xy': [6.0, 0.0], 'yaw_deg': 0.0},
            }, {'primitive': 'place_on_top'})
            # Navigate back to hallway (x=3, y=0) at rev 13 -> locomotion must NOT stale either Room A or Room B!
            ev.observe('act', {
                'ok': True, 'execution_budget': {'steps_remaining': 77},
                'observation': {'revision': 13, 'images': [{'view': 'front', 'image_ref': 'rgb-00014-front'}]},
                '_private_odometry': {'xy': [3.0, 0.0], 'yaw_deg': 0.0},
            }, {'primitive': 'return_to'})

            # Reload across proxy restart to verify persistence of ref_to_xy & manip_history
            ev2 = FinishEvidence(judge=_judge, log_dir=td, crop=lambda d, p: [('close', d)], state_path=state_p)
            reason = (
                'ITEM: dish A -> bed in room A | rgb-00011-front | 0.5, 0.5\n'
                'ITEM: dish B -> table in room B | rgb-00013-front | 0.5, 0.5'
            )
            fwd, payload, _ = ev2.on_finish({'outcome': 'achieved', 'reason': reason}, lambda r: _make_rgb((100, 100, 100)))
            self.assertTrue(fwd, payload)
            self.assertEqual(payload['finish_evidence']['decision'], 'accepted')

            # However, if we return near Room A (x=0.4, y=0.3) and manipulate again at rev 14, old rgb-00011-front MUST become stale!
            ev2.observe('act', {
                'ok': True, 'execution_budget': {'steps_remaining': 76},
                'observation': {'revision': 14, 'images': [{'view': 'front', 'image_ref': 'rgb-00015-front'}]},
                '_private_odometry': {'xy': [0.4, 0.3], 'yaw_deg': 0.0},
            }, {'primitive': 'grasp'})
            ev3 = FinishEvidence(judge=_judge, log_dir=td, crop=lambda d, p: [('close', d)], state_path=state_p)
            fwd2, payload2, _ = ev3.on_finish({'outcome': 'achieved', 'reason': 'ITEM: dish A -> bed | rgb-00011-front | 0.5, 0.5'}, lambda r: _make_rgb((100, 100, 100)))
            self.assertFalse(fwd2)
            self.assertIn('stale image', payload2['error']['message'])


if __name__ == '__main__':
    unittest.main()
