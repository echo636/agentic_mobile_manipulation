"""Minecraft backend through the real VisionHarness on a CPU fake game session (contract fixture, not game evidence).

The fake session is a tiny voxel world with a crosshair ray, hold-to-break mining, item pickup, placing and a
hotbar. It checks the executor logic (aiming at a pixel, A* walking, receipts, tick clock, evaluator) and that no
item or block names cross the public boundary.
"""
import base64
import json
import math
import re
import tempfile
import unittest
from pathlib import Path

from manipulation_agent.contracts import Budget
from manipulation_agent.executors.minecraft import block_grid as bg
from manipulation_agent.executors.minecraft import view_geometry as vg
from manipulation_agent.executors.minecraft.backend import MinecraftBackend
from manipulation_agent.executors.minecraft.gui_geometry import hotbar_slot_centre
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.deadline import EpisodeDeadline
from manipulation_agent.runtime.vision_harness import VisionHarness

BREAK_TICKS = 15
FACE_OF = {(0, 1, 0): 'up', (0, -1, 0): 'down', (1, 0, 0): 'east', (-1, 0, 0): 'west',
           (0, 0, 1): 'south', (0, 0, -1): 'north'}


class FakeSession:
    def __init__(self, *, seed, resolution, gui_scale, gpu, initial_commands, world_path=None, video_dir=None,
                 warmup_ticks=20):
        self.resolution = tuple(resolution)
        self.blocks = {(x, 63, z): 'minecraft:grass_block' for x in range(-15, 16) for z in range(-15, 16)}
        self.blocks[(3, 64, 0)] = self.blocks[(3, 65, 0)] = 'minecraft:oak_log'
        self.blocks[(8, 64, 3)] = 'minecraft:oak_log'
        self.pos, self.yaw, self.pitch = [0.5, 64.0, 0.5], -90.0, 0.0     # facing +X
        self.inventory, self.selected = [], 0
        self.ticks, self.progress, self.drops = 0, (None, 0), []
        self.frame = b'frame-0'
        self.commands = list(initial_commands)
        self.last_hud = self.hud()

    @property
    def tick_count(self):
        return self.ticks

    # -- world helpers --
    def raycast(self, limit=20.0):
        eye = (self.pos[0], self.pos[1] + vg.EYE_HEIGHT, self.pos[2])
        d = vg.forward(self.yaw, self.pitch)
        prev = tuple(math.floor(c) for c in eye)
        t = 0.0
        while t <= limit:
            p = tuple(eye[i] + t * d[i] for i in range(3))
            cell = tuple(math.floor(c) for c in p)
            if cell != prev and cell in self.blocks:
                normal = tuple(prev[i] - cell[i] for i in range(3))
                face = FACE_OF.get(normal, 'up')
                return {'pos': list(cell), 'id': self.blocks[cell], 'face': face, 'in_reach': t <= 4.5}
            prev = cell
            t += 0.005
        return None

    def hud(self):
        hud = {'yaw': self.yaw, 'pitch': self.pitch, 'pos': list(self.pos), 'gui_scale': 2, 'is_gui_open': False,
               'selected_slot': self.selected, 'inventory': [dict(s) for s in self.inventory], 'tick': self.ticks}
        target = self.raycast()
        if target:
            hud['target_block'] = target
        return hud

    def _add_item(self, item, count=1):
        for stack in self.inventory:
            if stack['item'] == item:
                stack['count'] += count
                return
        used = {s['slot'] for s in self.inventory}
        slot = min(i for i in range(36) if i not in used)
        self.inventory.append({'slot': slot, 'item': item, 'count': count})

    def _one_tick(self, action, first):
        if first and 'camera' in action:
            dp, dy = action['camera']
            self.pitch = max(-90.0, min(90.0, self.pitch + dp))
            self.yaw = vg.wrap_degrees(self.yaw + dy)
        for k in range(1, 10):
            if action.get(f'hotbar.{k}'):
                self.selected = k - 1
        target = self.raycast()
        if action.get('attack') and target and target['in_reach']:
            key = tuple(target['pos'])
            held = self.progress[1] + 1 if self.progress[0] == key else 1
            self.progress = (key, held)
            if held >= BREAK_TICKS:
                self.drops.append((key, self.blocks.pop(key)))
                self.progress = (None, 0)
        elif not action.get('attack'):
            self.progress = (None, 0)
        if action.get('use') and target and target['in_reach']:
            stack = next((s for s in self.inventory if s['slot'] == self.selected), None)
            normal = {v: k for k, v in FACE_OF.items()}[target['face']]
            cell = tuple(target['pos'][i] + normal[i] for i in range(3))
            if stack and cell not in self.blocks:
                self.blocks[cell] = stack['item']
                stack['count'] -= 1
                if stack['count'] == 0:
                    self.inventory.remove(stack)
        self.ticks += 1

    def tick(self, action=None, frames=1):
        action = dict(action or {})
        for i in range(int(frames)):
            self._one_tick(action, i == 0)
        self.frame = f'frame-{self.ticks}-{self.yaw:.0f}'.encode()
        self.last_hud = self.hud()
        return self.frame, self.last_hud

    def turn_frames(self, turns):
        frames = []
        for p, y in turns:
            self._one_tick({'camera': [p, y]}, True)
            frames.append(f'frame-{self.ticks}-{self.yaw:.0f}'.encode())
        self.frame = frames[-1]
        self.last_hud = self.hud()
        return frames, self.last_hud

    def command(self, command):
        self.commands.append(command)
        m = re.match(r'tp @s (\S+) (\S+) (\S+) (\S+) (\S+)$', command)
        if m:
            x, y, z, yaw, pitch = (float(v) for v in m.groups())
            self.pos, self.yaw, self.pitch = [x, y, z], yaw, pitch
        elif 'tp @e[type=item' in command:
            for _, block in self.drops:
                self._add_item(block)
            self.drops = []
        return {'success': True}

    def probe(self, grid=None, **_):
        r, down, up = grid['radius'], grid['down'], grid['up']
        cx, cy, cz = (math.floor(c) for c in self.pos)
        cells = bytearray()
        for y in range(cy - down, cy + up + 1):
            for z in range(cz - r, cz + r + 1):
                for x in range(cx - r, cx + r + 1):
                    cells.append(bg.BLOCKS | bg.STAND if (x, y, z) in self.blocks else 0)
        return {'ok': True, 'grid': {'origin': [cx - r, cy - down, cz - r], 'size': [2 * r + 1, down + up + 1, 2 * r + 1],
                                     'order': 'y,z,x', 'cells': base64.b64encode(bytes(cells)).decode()}}

    def state(self):
        return {'tick': self.ticks, 'state': {'inventory': [dict(s) for s in self.inventory], 'pos': list(self.pos)}}

    @staticmethod
    def png(frame):
        return frame

    def close(self):
        pass


TASK = {'task_id': 'fixture_logs', 'public_instruction': 'Collect one log.',
        'world': {'seed': 1, 'initial_commands': ['difficulty peaceful']},
        'goal': {'inventory_count_at_least': {'items': ['minecraft:oak_log', 'minecraft:birch_log'], 'count': 1}}}


class MinecraftBackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        (root / 'task.json').write_text(json.dumps(TASK))
        self.output = root / 'episode'
        recorder = Recorder(self.output, {'backend': 'minecraft'})      # created first, as in vision_cli
        self.backend = MinecraftBackend(root / 'task.json', self.output, session_factory=FakeSession)
        self.backend.deadline = EpisodeDeadline()
        self.h = VisionHarness(self.backend, recorder, Budget(wall_seconds=None),
                               profile='minimal', agent_step_limit=50)
        self.h.start_standalone_clock()
        self.n = 0

    def front(self):
        return next(i for i in self.h.snapshot['images'] if i['view'] == 'front')

    def point_of(self, world_point, view='front'):
        image = next(i for i in self.h.snapshot['images'] if i['view'] == view)
        meta = self.backend.views[image['image_ref']]
        u, v = vg.project(world_point, meta['eye'], meta['yaw'], meta['pitch'], meta['width'], meta['height'])
        return {'image_ref': image['image_ref'], 'point': [(u + 0.5) / meta['width'], (v + 0.5) / meta['height']]}

    def act(self, primitive, target=None, wait_seconds=None):
        self.n += 1
        return self.h.call('act', {'primitive': primitive, 'target': target, 'revision': self.h.revision,
                                   'wait_seconds': wait_seconds}, f'r{self.n}')

    def assert_nameless(self, result):
        self.assertNotIn('minecraft:', json.dumps(result))
        self.assertNotIn('_private_odometry', result.get('effect', {}))

    def test_catalog_and_four_views(self):
        self.assertEqual(self.h.catalog['act']['inputSchema']['properties']['primitive']['enum'],
                         ['navigate_to', 'mine', 'place', 'use', 'select', 'wait'])
        self.assertIn('pitch_degrees', self.h.catalog['look']['inputSchema']['properties'])
        init = self.h.call('initialize', {}, 'init')
        views = {i['view']: i['image_ref'] for i in init['observation']['images']}
        self.assertEqual(set(views), {'front', 'back', 'left', 'right'})
        self.assertTrue(all(ref.endswith('-' + view) for view, ref in views.items()))
        self.assertEqual(self.backend.views[views['right']]['yaw'], 0.0)     # -90 + 90: right of +X is +Z

    def test_walk_onto_floor_point_charges_path_time(self):
        result = self.act('navigate_to', self.point_of((5.5, 64.0, 2.5)))
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['effect']['navigation_status'], 'reached')
        self.assertEqual([math.floor(c) for c in self.backend.session.pos], [5, 64, 2])
        this = result['robot_time']['this_call']
        self.assertGreater(this['travel_m'], 4.0)
        self.assertAlmostEqual(this['travel_s'], (self.backend.robot_clock.tick_counts['travel']) / 20, places=2)
        rows = [json.loads(l) for l in (self.output / 'navigation_plans.jsonl').read_text().splitlines()]
        self.assertEqual(rows[-1]['status'], 'reached')
        self.assert_nameless(result)

    def test_mine_collects_and_scores(self):
        self.assertFalse(self.backend.evaluate()['task_success'])
        result = self.act('mine', self.point_of((3.0, 64.5, 0.5)))
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['effect']['block_broken'])
        self.assertEqual(result['effect']['items_collected'], 1)
        self.assertGreaterEqual(result['robot_time']['this_call']['manipulation_s'], BREAK_TICKS / 20)
        self.assertNotIn((3, 64, 0), self.backend.session.blocks)
        self.assert_nameless(result)
        done = self.h.call('finish', {'outcome': 'achieved', 'reason': 'log'}, 'end')
        self.assertTrue(done['closed'], done)
        run = json.loads((self.output / 'run.json').read_text())
        self.assertTrue(run['task_success'])
        self.assertGreater(run['robot_time_seconds'], 0)
        self.assertEqual(run['robot_clock']['version'], 'game_tick_clock_v1')

    def test_out_of_reach_names_the_next_call(self):
        result = self.act('mine', self.point_of((8.0, 64.5, 3.5)))
        self.assertFalse(result['ok'])
        self.assertEqual(result['error']['code'], 'mc_out_of_reach')
        self.assertIn('navigate_to', result['error']['message'])
        self.assertIn((8, 64, 3), self.backend.session.blocks)
        self.assert_nameless(result)

    def test_approach_then_mine_far_log(self):
        nav = self.act('navigate_to', self.point_of((8.0, 64.5, 3.5)))
        self.assertTrue(nav['ok'], nav)
        self.assertEqual(nav['effect']['navigation_status'], 'approached')
        front = self.front()
        meta = self.backend.views[front['image_ref']]
        self.assertLess(math.dist(meta['eye'], (8.5, 64.5, 3.5)), 3.6)
        mined = self.act('mine', {'image_ref': front['image_ref'], 'point': [0.5, 0.5]})
        self.assertTrue(mined['ok'], mined)
        self.assertNotIn((8, 64, 3), self.backend.session.blocks)

    def test_select_place_and_empty_hand(self):
        self.act('mine', self.point_of((3.0, 64.5, 0.5)))
        u, v = hotbar_slot_centre(5, 960, 540, 2)
        empty = self.act('select', {'image_ref': self.front()['image_ref'], 'point': [(u + .5) / 960, (v + .5) / 540]})
        self.assertEqual(empty['effect']['selected_slot'], 6)
        refused = self.act('place', self.point_of((2.5, 64.0, 1.5)))
        self.assertEqual(refused['error']['code'], 'mc_empty_hand')
        u, v = hotbar_slot_centre(0, 960, 540, 2)
        self.act('select', {'image_ref': self.front()['image_ref'], 'point': [(u + .5) / 960, (v + .5) / 540]})
        placed = self.act('place', self.point_of((2.5, 64.0, 1.5)))
        self.assertTrue(placed['ok'], placed)
        self.assertIn((2, 64, 1), self.backend.session.blocks)
        self.assert_nameless(placed)

    def test_wait_and_look_advance_game_time(self):
        waited = self.act('wait', None, wait_seconds=2)
        self.assertEqual(waited['robot_time']['this_call']['wait_s'], 2.0)
        before = self.backend.session.yaw
        looked = self.h.call('look', {'yaw_degrees': 90, 'pitch_degrees': 30, 'revision': self.h.revision}, 'look')
        self.assertTrue(looked['ok'], looked)
        self.assertAlmostEqual(vg.wrap_degrees(self.backend.session.yaw - before), -90.0)   # positive = left
        self.assertAlmostEqual(self.backend.session.pitch, 30.0)
        record = self.backend.robot_clock.record()
        self.assertEqual(record['robot_clock']['ticks_by_kind']['wait'], 40)
        self.assertAlmostEqual(record['robot_time_seconds'], self.backend.session.ticks / 20)

    def test_point_on_sky_is_refused_with_fixed_text(self):
        result = self.act('navigate_to', {'image_ref': self.front()['image_ref'], 'point': [0.5, 0.02]})
        self.assertEqual(result['error']['code'], 'mc_no_block_at_point')
        self.assert_nameless(result)


if __name__ == '__main__':
    unittest.main()
