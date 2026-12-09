"""Unit tests for the imported VISTA history and notes."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from manipulation_agent.agent.vista_harness import (
    MAX_INSPECTS_PER_STEP,
    camera_point,
    VisualMemoryStore,
    VistaNotes,
    normalize_region,
    vista_catalog,
    vista_instructions,
)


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
    def test_timeline_keeps_the_public_outcome_after_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'images.json'
            gallery = VisualMemoryStore(path)
            cases = [(None, 'unconfirmed', 'open'), (None, 'unconfirmed', 'close'),
                     (True, 'success', 'grasp'), (False, 'failed', 'grasp')]
            for rev, (ok, outcome, action) in enumerate(cases, 1):
                reply = dict(ok=ok, outcome=outcome, observation=_obs(rev))
                gallery.observe('act', {'primitive': action}, reply)
            restored = VisualMemoryStore(path)
            timeline = restored.query_history()['timeline']
            for record, line, (ok, outcome, action) in zip(restored.records, timeline, cases):
                self.assertIs(record['ok'], ok)
                self.assertIn(f'act:{action} -> {outcome}', line)

    def test_default_off_does_not_mutate_catalog_or_instructions(self):
        base = [{'name': 'act', 'inputSchema': {'type': 'object', 'properties': {}}}]
        self.assertEqual(vista_catalog(base, visual_memory=False, notes=False), base)
        self.assertEqual(vista_instructions(visual_memory=False, notes=False, predict_observe=False), '')

    def test_zero_domain_or_task_specific_words_in_prompts_and_schemas(self):
        cat = vista_catalog([], visual_memory=True, notes=True)
        blob = (json.dumps(cat) + '\n' + vista_instructions(visual_memory=True, notes=True, predict_observe=True)).lower()
        for forbidden in ('microwave', 'hotdog', 'fridge', 'tray', 'washer', 'dryer', 'kiln', 'pantry', 'apple', 'knife'):
            self.assertNotIn(forbidden, blob)

    def test_notes_tool_help_matches_the_enabled_planner(self):
        from manipulation_agent.memory_server import memory_catalog
        for solver, dag, progress in [(True, False, 'solve_schedule'), (False, True, 'update_plan'),
                                      (False, False, None)]:
            with self.subTest(progress=progress):
                config = dict(actor_solver=solver, dag_progress=dag, notes=True, visual_history=False, state_memory=False)
                tools = {s['name']: s for s in memory_catalog([], config)}
                notes_help = json.dumps([tools['read_notes'], tools['update_notes']])
                if progress:
                    self.assertNotIn('checklist', notes_help)
                    self.assertIn(progress, tools['update_notes']['description'])
                    schema = tools['update_notes']['inputSchema']
                    self.assertEqual(set(schema['properties']), {'scene_map'})
                    self.assertEqual(schema['required'], ['scene_map'])
                else:
                    self.assertIn('checklist', notes_help)
                    self.assertIn('working', tools['update_notes']['inputSchema']['properties'])

    def test_planned_notes_hide_legacy_checklist_on_resume(self):
        from manipulation_agent.memory_server import EpisodeMemory
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'notes.json'
            VistaNotes(path).update(scene_map='landmark', working='old list')
            config = dict(directory=folder, notes=True, visual_history=False, state_memory=False,
                          rolling_steps=60, rolling_images=240)
            for mode in ('actor_solver', 'dag_progress'):
                with self.subTest(mode=mode):
                    memory = EpisodeMemory({**config, mode: True})
                    body = {}
                    memory.record('initialize', {}, body, [])
                    self.assertEqual(body['notes']['scene_map'], 'landmark')
                    self.assertNotIn('working', body['notes'])
                    self.assertNotIn('old list', memory.notes.handoff_block())
            self.assertFalse(memory.notes.update(working='late write')['ok'])
            receipt = memory.notes.update(scene_map='new landmark')
            self.assertNotIn('working_chars', receipt)
            self.assertNotIn('working', json.loads(path.read_text()))
            self.assertEqual(EpisodeMemory({**config, 'dag_progress': True}).notes.read()['scene_map'], 'new landmark')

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

            # Current views have a separate, clickable image even beside archived views.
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
            self.assertEqual(len(imgs), 2)
            self.assertFalse(payload['views'][0]['is_current'])
            self.assertTrue(payload['views'][1]['is_current'])
            current = payload['views'][1]
            self.assertEqual(current['source_image_ref'], 'rgb-00002-front')
            self.assertIn(current['image_ref'], vm.crops)
            self.assertNotIn(payload['views'][0]['image_ref'], vm.crops)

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
            self.assertEqual(reloaded.crops, json.loads(json.dumps(vm.crops)))
            self.assertEqual(reloaded.step, 1)
            self.assertEqual(reloaded.stance, 1)
            self.assertEqual(reloaded.inspects_since_step, MAX_INSPECTS_PER_STEP)
            self.assertIn('rgb-00001-front', reloaded.known_refs)
            self.assertIn('Archived visual memory', reloaded.compact_handoff_index())

            # Next real action resets inspect quota
            reloaded.observe('look', {'yaw_degrees': 30}, {'ok': True, 'observation': _obs(2), 'execution_budget': {'steps_used': 2}})
            self.assertEqual(reloaded.inspects_since_step, 0)
            self.assertEqual(reloaded.crops, {})
            comparison, images = reloaded.inspect(
                {'question': 'Compare past views', 'views': [
                    {'label': 'before', 'image_ref': 'rgb-00001-front'},
                    {'label': 'later', 'image_ref': 'rgb-00002-left'}]}, raw_frames.__getitem__)
            self.assertTrue(comparison['ok'])
            self.assertEqual(len(images), 2)
            for (caption, _), view in zip(images, comparison['views']):
                self.assertIn('ARCHIVED (view only)', caption)
                self.assertIn(view['image_ref'], caption)
            self.assertEqual(reloaded.crops, {})

    def test_crop_maps_the_displayed_content_to_original_camera_pixels(self):
        # An RGB ramp independently identifies each source pixel by its colour.
        from manipulation_agent.agent.vista_harness import render_inspect_tile
        image = Image.new('RGB', (111, 75))
        image.putdata([(x, y, 0) for y in range(75) for x in range(111)])
        buf = io.BytesIO()
        image.save(buf, format='PNG')
        for region in ([.2, .3, .75, .8], [0, .5, .4, .8], [0, 0, 1, 1]):
            for side in (21, 129):
                tile, geometry = render_inspect_tile(buf.getvalue(), label='crop', image_ref='front',
                    region=region, is_current=True, draw_grid=False, tile_size=side)
                for point in ([0, 0], [.35, .2], [.5, .5], [.84, .75], [1, 1]):
                    actual = camera_point(point, geometry)
                    pixel = tuple(round(p*(n-1)) for p,n in zip(point,tile.size))
                    expected = tile.getpixel(pixel)
                    for axis, n in enumerate(image.size):
                        self.assertLessEqual(abs(round(actual[axis]*(n-1)) - expected[axis]), 1)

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
