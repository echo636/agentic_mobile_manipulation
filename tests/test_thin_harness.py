"""Unit tests for pure-Harness thin mode (view-diff, fast encode, compact receipts, act_batch, agy fix)."""
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from manipulation_agent.agent.image_pruning import prune_stale_images
from manipulation_agent.agent.thin_harness import (
    ACT_BATCH_TOOL,
    ViewDiffTracker,
    batch_catalog,
    compact_receipt,
    compose_quad_mosaic,
    fast_encode_image,
    resolve_batch_step,
    select_smart_views,
)
from manipulation_agent.clients.agy import HOOK_SCRIPT, AgyAdapter
from manipulation_agent.clients.types import ClientConfig
from manipulation_agent.tools import tool_specs


def _png_bytes(color=(80, 120, 160), size=(960, 540), draw_box=None) -> bytes:
    im = Image.new('RGB', size, color)
    if draw_box is not None:
        d = ImageDraw.Draw(im)
        d.rectangle(draw_box, fill=(255, 40, 40))
    buf = io.BytesIO()
    im.save(buf, format='PNG')
    return buf.getvalue()


class TestThinHarness(unittest.TestCase):
    def test_view_diff_skips_static_and_detects_small_hotbar_change(self):
        tracker = ViewDiffTracker()
        base = {v: _png_bytes(color=(60 + i * 20, 90, 120)) for i, v in enumerate(('front', 'back', 'left', 'right'))}
        changed, unchanged = tracker.filter_changed(base)
        self.assertEqual(changed, ['front', 'back', 'left', 'right'])
        self.assertEqual(unchanged, [])

        # Identical second frame -> all 4 skipped.
        changed2, unchanged2 = tracker.filter_changed(base)
        self.assertEqual(changed2, [])
        self.assertEqual(unchanged2, ['front', 'back', 'left', 'right'])

        # Small change in bottom hotbar region on front only -> only front sent!
        mod = dict(base)
        mod['front'] = _png_bytes(color=(60, 90, 120), draw_box=(420, 490, 470, 535))
        changed3, unchanged3 = tracker.filter_changed(mod)
        self.assertEqual(changed3, ['front'])
        self.assertEqual(unchanged3, ['back', 'left', 'right'])

        # Force front even if identical (e.g. two identical chests opened back-to-back).
        changed4, unchanged4 = tracker.filter_changed(mod, force_views={'front'})
        self.assertEqual(changed4, ['front'])
        self.assertEqual(unchanged4, ['back', 'left', 'right'])

    def test_fast_encode_image_jpeg_and_capped_webp(self):
        # Create a textured 960x540 PNG resembling a game frame
        im = Image.new('RGB', (960, 540), (40, 60, 80))
        d = ImageDraw.Draw(im)
        for x in range(0, 960, 24):
            d.line([(x, 0), (x, 540)], fill=((x * 7) % 255, (x * 13) % 255, 180), width=2)
        for y in range(0, 540, 24):
            d.line([(0, y), (960, y)], fill=(200, (y * 11) % 255, 90), width=2)
        buf = io.BytesIO()
        im.save(buf, format='PNG')
        raw = buf.getvalue()

        # Uncapped JPEG mode
        jpg, mime = fast_encode_image(raw, 'image/png', max_bytes=0, max_width=512, jpeg_quality=80)
        self.assertEqual(mime, 'image/jpeg')
        out_im = Image.open(io.BytesIO(jpg))
        self.assertEqual(out_im.size, (512, 288))
        self.assertLess(len(jpg), 45000)

        # Capped WebP mode (agy <= 9600B)
        t0 = time.monotonic()
        webp, wmime = fast_encode_image(raw, 'image/png', max_bytes=9600)
        dt_ms = (time.monotonic() - t0) * 1000
        self.assertEqual(wmime, 'image/webp')
        self.assertLessEqual(len(webp), 9600)
        self.assertLess(dt_ms, 500)

    def test_compact_receipt_strips_bloat_and_keeps_essentials(self):
        full = {
            'ok': True,
            'effect': {
                'primitive': 'put',
                'status': 'completed',
                'verification': 'executor_operation_only',
                'items_moved': 6,
                'message': 'Moved 6 items into the container. Inspect the updated views.',
            },
            'observation': {
                'observation_mode': 'rgb_only',
                'revision': 7,
                'images': [
                    {'image_ref': 'mc-rgb-00008-front', 'view': 'front', 'width': 960, 'height': 540, 'mime_type': 'image/png', 'sha256': 'a' * 64},
                    {'image_ref': 'mc-rgb-00008-back', 'view': 'back', 'width': 960, 'height': 540, 'mime_type': 'image/png', 'sha256': 'b' * 64},
                ],
                'capture': {'capture_id': 'mc-capture-8', 'sim_step': 120, 'sim_time_seconds': 6.0},
            },
            'robot_time': {'total_s': 12.345, 'this_call': {'travel_m': 0.0, 'manipulation_s': 0.5, 'wait_s': 0.0}},
            'execution_budget': {'scope': 'agent_steps', 'steps_used': 7, 'steps_remaining': 93, 'max_steps': 100},
            'runtime': {'tool_seconds': 0.42},
            'evidence_id': 'ev-7',
        }
        lean = compact_receipt(full, unchanged_views=['back'])
        self.assertTrue(lean['ok'])
        self.assertEqual(lean['rev'], 7)
        self.assertEqual(lean['views'], {'front': 'mc-rgb-00008-front', 'back': 'mc-rgb-00008-back'})
        self.assertEqual(lean['unchanged_views'], ['back'])
        self.assertEqual(lean['effect']['items_moved'], 6)
        self.assertNotIn('verification', lean['effect'])
        self.assertNotIn('sha256', json.dumps(lean))
        self.assertEqual(lean['steps_left'], 93)
        self.assertLess(len(json.dumps(lean)), 360)

    def test_resolve_batch_step_rules(self):
        views = {'front': 'mc-rgb-00002-front', 'left': 'mc-rgb-00002-left', 'back': 'mc-rgb-00002-back', 'right': 'mc-rgb-00002-right'}
        mc_cat = tool_specs('minimal', domain='minecraft')
        schema_info = {
            'act_props': next(s for s in mc_cat if s['name'] == 'act')['inputSchema']['properties'],
            'look_props': next(s for s in mc_cat if s['name'] == 'look')['inputSchema']['properties'],
        }
        # Step 0: view target -> resolves to latest_views['left']
        name, args, last = resolve_batch_step(
            {'primitive': 'navigate_to', 'target': {'view': 'left', 'point': [0.3, 0.6]}},
            idx=0, cur_rev=1, latest_views=views, moved=False, last_target=None, act_schema=schema_info,
        )
        self.assertEqual(name, 'act')
        self.assertEqual(args['target'], {'image_ref': 'mc-rgb-00002-left', 'point': [0.3, 0.6]})
        self.assertIsNone(args['item'])

        # Step 1 after move: front_center works!
        name2, args2, last2 = resolve_batch_step(
            {'primitive': 'use', 'target': 'front_center'},
            idx=1, cur_rev=2, latest_views=views, moved=True, last_target=('front', [0.5, 0.5]), act_schema=schema_info,
        )
        self.assertEqual(args2['target'], {'image_ref': 'mc-rgb-00002-front', 'point': [0.5, 0.5]})

        # Step 2 stationary: target='same' works!
        _, args3, _ = resolve_batch_step(
            {'primitive': 'put', 'target': 'same', 'item': 'raw_iron', 'count': 6},
            idx=2, cur_rev=3, latest_views=views, moved=True, last_target=last2, act_schema=schema_info,
        )
        self.assertEqual(args3['target'], {'image_ref': 'mc-rgb-00002-front', 'point': [0.5, 0.5]})
        self.assertEqual(args3['item'], 'raw_iron')
        self.assertEqual(args3['count'], 6)

        # Stale explicit view after move -> rejected cleanly!
        with self.assertRaises(ValueError):
            resolve_batch_step(
                {'primitive': 'navigate_to', 'target': {'view': 'right', 'point': [0.4, 0.5]}},
                idx=1, cur_rev=2, latest_views=views, moved=True, last_target=last2, act_schema=schema_info,
            )

    def test_prune_stale_images_with_force_detail(self):
        payload = {
            'input': [
                {'type': 'function_call_output', 'output': [{'type': 'input_image', 'image_url': 'data:image/jpeg;base64,AAA', 'detail': 'original'}]},
                {'type': 'function_call_output', 'output': [{'type': 'input_image', 'image_url': 'data:image/jpeg;base64,BBB', 'detail': 'original'}]},
            ]
        }
        stats = prune_stale_images(payload, keep_latest_items=1, force_image_detail='low')
        self.assertEqual(stats['dropped_images'], 1)
        self.assertEqual(stats['kept_images'], 1)
        self.assertEqual(payload['input'][0]['output'][0]['type'], 'input_text')
        self.assertEqual(payload['input'][1]['output'][0]['detail'], 'low')

    def test_agy_dynamic_mc_gemini_md_and_symlink_hook(self):
        self.assertIn('.resolve()', HOOK_SCRIPT)
        mc_cat = batch_catalog(tool_specs('minimal', domain='minecraft'), enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'ctrl'
            out.mkdir()
            cfg = ClientConfig('agy', 'gemini-4-neon', 'test', 'python3', ['-m', 'manipulation_agent.mcp_server'], out)
            proj = AgyAdapter().prepare_project(cfg, 'Base instructions.', [t['name'] for t in mc_cat], tool_catalog=mc_cat)
            gmd = (proj.cwd / 'GEMINI.md').read_text()
            self.assertIn('put_fuel', gmd)
            self.assertIn('act_batch', gmd)
            self.assertNotIn('place_on_top', gmd)
            self.assertNotIn('placement_yaw_degrees', gmd)

    def test_quad_mosaic_and_smart_views_and_compact_history(self):
        raw = {v: _png_bytes(color=(40 + i * 40, 80, 120)) for i, v in enumerate(('front', 'right', 'back', 'left'))}
        jpg, mime = compose_quad_mosaic(raw, max_bytes=0)
        self.assertEqual(mime, 'image/jpeg')
        self.assertGreater(len(jpg), 1000)
        webp, wmime = compose_quad_mosaic(raw, max_bytes=9600)
        self.assertEqual(wmime, 'image/webp')
        self.assertLessEqual(len(webp), 9600)

        avail = ['front', 'back', 'left', 'right']
        self.assertEqual(select_smart_views(tool_name='initialize', primitives_executed=[], ok=True, screen_opened=False, last_front_was_screen=False, available_views=avail), ('mosaic', avail))
        self.assertEqual(select_smart_views(tool_name='act_batch', primitives_executed=['craft', 'craft'], ok=True, screen_opened=False, last_front_was_screen=False, available_views=avail), ('none', []))
        self.assertEqual(select_smart_views(tool_name='act_batch', primitives_executed=['put', 'put_fuel'], ok=True, screen_opened=False, last_front_was_screen=True, available_views=avail), ('single', ['front']))
        self.assertEqual(select_smart_views(tool_name='act_batch', primitives_executed=['navigate_to', 'use'], ok=True, screen_opened=True, last_front_was_screen=False, available_views=avail), ('single', ['front']))

        payload = {
            'input': [
                {'type': 'function_call_output', 'call_id': 'c1', 'output': [
                    {'type': 'input_text', 'text': json.dumps({'ok': True, 'rev': 0, 'views': {'front': 'a', 'back': 'b'}, 'effect': {'primitive': 'take', 'items_moved': 6}})},
                    {'type': 'input_text', 'text': 'front=a'},
                    {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,AAA'},
                ]},
                {'type': 'function_call_output', 'call_id': 'c2', 'output': [
                    {'type': 'input_text', 'text': json.dumps({'ok': True, 'rev': 1, 'views': {'front': 'c'}})},
                    {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,BBB'},
                ]},
            ]
        }
        stats = prune_stale_images(payload, keep_latest_items=1, compact_history=True)
        self.assertEqual(stats['dropped_images'], 1)
        self.assertEqual(stats['compacted_outputs'], 1)
        self.assertEqual(len(payload['input'][0]['output']), 1)
        self.assertNotIn('views', payload['input'][0]['output'][0]['text'])
        self.assertIn('items_moved', payload['input'][0]['output'][0]['text'])

    def test_controller_rolling_handoff_turns_and_steps_left(self):
        import sys
        scripts_dir = str(Path(__file__).resolve().parents[1] / 'scripts')
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import run_codex_controller as ctrl
        ev = {
            'type': 'item.completed',
            'item': {
                'type': 'mcp_tool_call',
                'tool': 'act_batch',
                'result': {
                    'content': [{
                        'type': 'text',
                        'text': json.dumps({
                            'ok': True, 'rev': 8, 'steps_left': 142,
                            'batch': {'executed': 3, 'requested': 3, 'ok': True, 'steps': []},
                            'rolling_handoff': {'due': True, 'segment_turns': 16},
                        }),
                    }],
                },
            },
        }
        self.assertEqual(ctrl.latest_steps_remaining([ev]), 142)
        self.assertTrue(ctrl.saw_rolling_handoff_checkpoint([ev]))
        self.assertEqual(ctrl.segment_robot_calls([ev]), 3)
        self.assertTrue(ctrl.rolling_handoff_due(
            [ev], returncode=0, finish_received=False, timed_out=False,
            rolling_handoff_steps=0, rolling_handoff_images=0, rolling_handoff_turns=16,
        ))


if __name__ == '__main__':
    unittest.main()


def test_compact_receipt_preserves_basic_skills_payloads():
    """list_skills and read_skill responses must pass through compact_receipt untouched."""
    skills_resp = {'ok': True, 'skills': [{'name': 'visual-manipulation', 'path': 'visual-manipulation/SKILL.md'}]}
    assert compact_receipt(skills_resp) == skills_resp
    read_resp = {'ok': True, 'name': 'visual-manipulation/SKILL.md', 'content': '# Visual Manipulation\nRule 1...'}
    assert compact_receipt(read_resp) == read_resp


def test_resolve_batch_step_supports_robot_omnigibson_primitives():
    """act_batch step translation supports OmniGibson robot act parameters (placement angles, wait, release)."""
    robot_schema = {
        'act_props': {
            'primitive': {'type': 'string'},
            'target': {'type': ['object', 'null']},
            'revision': {'type': 'integer'},
            'wait_seconds': {'type': ['number', 'null']},
            'placement_yaw_degrees': {'type': ['number', 'null']},
            'placement_roll_degrees': {'type': ['number', 'null']},
        },
        'look_props': {'yaw_degrees': {'type': 'number'}, 'revision': {'type': 'integer'}},
    }
    views = {'front': 'rgb-0001-front', 'right': 'rgb-0001-right', 'back': 'rgb-0001-back', 'left': 'rgb-0001-left'}
    tool, args, last_t = resolve_batch_step(
        {'primitive': 'place_on_top', 'target': {'view': 'front', 'point': [0.4, 0.6]}, 'placement_yaw_degrees': 90.0},
        idx=0, cur_rev=1, latest_views=views, moved=False, last_target=None, act_schema=robot_schema,
    )
    assert tool == 'act'
    assert args['primitive'] == 'place_on_top'
    assert args['target'] == {'image_ref': 'rgb-0001-front', 'point': [0.4, 0.6]}
    assert args['placement_yaw_degrees'] == 90.0
    assert args['wait_seconds'] is None
    assert last_t == ('front', [0.4, 0.6])
    tool2, args2, _ = resolve_batch_step(
        {'primitive': 'release', 'target': None},
        idx=1, cur_rev=2, latest_views=views, moved=False, last_target=last_t, act_schema=robot_schema,
    )
    assert tool2 == 'act' and args2['primitive'] == 'release' and args2['target'] is None


def test_summarize_batch_step_preserves_inventory_full_drop_warning():
    """act_batch step summaries must NOT swallow non-nominal warnings (e.g. full/dropped) when ok=True."""
    from manipulation_agent.agent.thin_harness import summarize_batch_step

    nominal = summarize_batch_step(
        1, 'craft', 'compass', True,
        {'items_crafted': 2, 'message': 'Crafted 2 item(s) in 2 crafting operation(s). The crafted items are in the inventory.'},
    )
    assert nominal == {'i': 1, 'p': 'craft', 'ok': True, 'item': 'compass', 'items_crafted': 2}
    assert 'msg' not in nominal

    warned = summarize_batch_step(
        6, 'craft', 'lantern', True,
        {'items_crafted': 4, 'dropped': 3, 'message': 'Crafted 4 item(s). The inventory was full; 3 item(s) were dropped at your feet.'},
    )
    assert warned['items_crafted'] == 4
    assert warned['dropped'] == 3
    assert 'dropped at your feet' in warned['msg']
