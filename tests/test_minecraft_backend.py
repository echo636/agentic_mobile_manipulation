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
# Fake crafting recipes: result -> (grid size, ingredients (one item each), result count). Not the game's table.
RECIPES = {'minecraft:oak_planks': (2, ['minecraft:oak_log'], 4),
           'minecraft:stick': (2, ['minecraft:oak_planks'] * 2, 4),
           'minecraft:crafting_table': (2, ['minecraft:oak_planks'] * 4, 1),
           'minecraft:furnace': (3, ['minecraft:cobblestone'] * 8, 1)}
KNOWN_ITEMS = set(RECIPES) | {'minecraft:oak_log', 'minecraft:cobblestone', 'minecraft:coal', 'minecraft:raw_iron',
                              'minecraft:iron_ingot', 'minecraft:chest', 'minecraft:grass_block'}
FUEL_TICKS = {'minecraft:coal': 1600, 'minecraft:oak_planks': 300, 'minecraft:oak_log': 300, 'minecraft:stick': 100}
SMELTS = {'minecraft:raw_iron': 'minecraft:iron_ingot'}
SMELT_TICKS = 200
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
        self.containers, self.gui_open, self.executor_calls = {}, False, []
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
        hud = {'yaw': self.yaw, 'pitch': self.pitch, 'pos': list(self.pos), 'gui_scale': 2, 'is_gui_open': self.gui_open,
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
        if first and action.get('inventory'):
            self.gui_open = True
        if first and action.get('ESC'):
            self.gui_open = False
        for box in self.containers.values():
            if box['kind'] == 'furnace':
                self._smelt_tick(box)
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
        self.frame = f'frame-{self.ticks}-{self.yaw:.0f}{"-gui" if self.gui_open else ""}'.encode()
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

    # -- fake furnace and executor inventory operations (mirror of the fork's ExecutorOps replies) --
    def add_container(self, pos, kind, block):
        self.blocks[pos] = block
        self.containers[pos] = {'kind': kind, 'slots': [None] * (3 if kind == 'furnace' else 27), 'burn': 0, 'cook': 0}

    def _smelt_tick(self, box):
        source, fuel, result = box['slots']
        output = SMELTS.get(source['item']) if source else None
        if box['burn'] == 0 and output and fuel:
            box['burn'] = FUEL_TICKS[fuel['item']]
            fuel['count'] -= 1
            if fuel['count'] == 0:
                box['slots'][1] = None
        if box['burn'] > 0:
            box['burn'] -= 1
            if output:
                box['cook'] += 1
                if box['cook'] >= SMELT_TICKS:
                    box['cook'] = 0
                    source['count'] -= 1
                    if source['count'] == 0:
                        box['slots'][0] = None
                    if result:
                        result['count'] += 1
                    else:
                        box['slots'][2] = {'item': output, 'count': 1}

    def _held(self, item):
        return sum(s['count'] for s in self.inventory if s['item'] == item)

    def _remove(self, item, n):
        for stack in sorted((s for s in self.inventory if s['item'] == item), key=lambda s: s['slot']):
            k = min(n, stack['count'])
            stack['count'] -= k
            n -= k
        self.inventory = [s for s in self.inventory if s['count'] > 0]

    def executor(self, kind, **q):
        op = kind
        self.executor_calls.append((op, q))
        reply = lambda status, **kw: {'ok': True, 'status': status, **kw}
        item = q.get('item')
        if item is not None and item not in KNOWN_ITEMS:
            return reply('unknown_item')
        if op == 'craft':
            if item not in RECIPES:
                return reply('no_recipe')
            size, needs, makes = RECIPES[item]
            if q.get('table') is not None:
                if self.blocks.get(tuple(q['table'])) != 'minecraft:crafting_table':
                    return reply('not_crafting_table')
            elif size > 2:
                return reply('needs_crafting_table')
            crafted = operations = 0
            while operations == 0 or crafted < (q.get('count') or 0):
                if any(self._held(i) < needs.count(i) for i in set(needs)):
                    break
                for i in set(needs):
                    self._remove(i, needs.count(i))
                self._add_item(item, makes)
                crafted, operations = crafted + makes, operations + 1
            return reply('crafted' if operations else 'missing_ingredients', crafted=crafted, operations=operations,
                         dropped=0, requested=q.get('count') or 0)
        if op in ('put', 'take'):
            box = self.containers.get(tuple(q['pos']))
            if box is None:
                return reply('not_container')
            furnace = box['kind'] == 'furnace'
            if op == 'put':
                fuel = q.get('slot') == 'fuel'
                if fuel and not furnace:
                    return reply('not_furnace')
                if fuel and item not in FUEL_TICKS:
                    return reply('not_fuel')
                have = self._held(item)
                if have == 0:
                    return reply('not_in_inventory')
                limit = min(q.get('count') or have, have)
                slots = [1 if fuel else 0] if furnace else range(len(box['slots']))
                moved = 0
                for i in slots:
                    cur = box['slots'][i]
                    if cur is None or cur['item'] == item:
                        n = min(limit - moved, 64 - (cur['count'] if cur else 0))
                        if n > 0:
                            box['slots'][i] = {'item': item, 'count': (cur['count'] if cur else 0) + n}
                            moved += n
                self._remove(item, moved)
                return reply('moved' if moved else 'container_full', moved=moved, held_before=have,
                             requested=q.get('count') or 0)
            slots = ([2] if item is None else [2, 0, 1]) if furnace else range(len(box['slots']))
            limit, moved = q.get('count') or 10 ** 9, 0
            for i in slots:
                cur = box['slots'][i]
                if cur and (item is None or cur['item'] == item) and moved < limit:
                    n = min(cur['count'], limit - moved)
                    self._add_item(cur['item'], n)
                    cur['count'] -= n
                    moved += n
                    if cur['count'] == 0:
                        box['slots'][i] = None
            return reply('moved' if moved else 'nothing_to_take', moved=moved, inventory_full=False,
                         requested=q.get('count') or 0)
        if op == 'hotbar':
            stacks = sorted((s for s in self.inventory if s['item'] == item), key=lambda s: s['slot'])
            if not stacks:
                return reply('not_in_inventory')
            if stacks[0]['slot'] < 9:
                return reply('in_hotbar', slot=stacks[0]['slot'])
            used = {s['slot'] for s in self.inventory}
            target = next((i for i in range(9) if i not in used), self.selected)
            for s in self.inventory:
                if s['slot'] == target:
                    s['slot'] = stacks[0]['slot']
            stacks[0]['slot'] = target
            return reply('moved_to_hotbar', slot=target)
        raise ValueError(op)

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


class HarnessCase(unittest.TestCase):
    """Real VisionHarness (minimal profile) over MinecraftBackend on the fake session; helpers only."""
    HARNESS_OPTIONS = {}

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
                               profile='minimal', agent_step_limit=50, **self.HARNESS_OPTIONS)
        self.h.start_standalone_clock()
        self.n = 0

    def front(self):
        return next(i for i in self.h.snapshot['images'] if i['view'] == 'front')

    def point_of(self, world_point, view='front'):
        image = next(i for i in self.h.snapshot['images'] if i['view'] == view)
        meta = self.backend.views[image['image_ref']]
        u, v = vg.project(world_point, meta['eye'], meta['yaw'], meta['pitch'], meta['width'], meta['height'])
        return {'image_ref': image['image_ref'], 'point': [(u + 0.5) / meta['width'], (v + 0.5) / meta['height']]}

    def act(self, primitive, target=None, wait_seconds=None, item=None, count=None):
        self.n += 1
        return self.h.call('act', {'primitive': primitive, 'target': target, 'revision': self.h.revision,
                                   'wait_seconds': wait_seconds, 'item': item, 'count': count}, f'r{self.n}')

    def assert_nameless(self, result):
        self.assertNotIn('minecraft:', json.dumps(result))
        self.assertNotIn('_private_odometry', result.get('effect', {}))
        for name in ('oak', 'plank', 'iron', 'coal', 'cobble', 'furnace_', 'stick'):
            self.assertNotIn(name, json.dumps(result.get('effect', {})).lower())


class MinecraftBackendTests(HarnessCase):

    def test_catalog_and_four_views(self):
        self.assertEqual(self.h.catalog['act']['inputSchema']['properties']['primitive']['enum'],
                         ['navigate_to', 'mine', 'place', 'use', 'select', 'craft', 'put', 'put_fuel', 'take',
                          'inventory', 'wait'])
        self.assertEqual(set(self.h.catalog['act']['inputSchema']['properties']),
                         {'primitive', 'target', 'revision', 'item', 'count', 'wait_seconds'})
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



class MinecraftInventoryOpsTests(HarnessCase):
    """craft / put / put_fuel / take / inventory / select-by-item on the fake session."""
    TABLE, FURNACE, CHEST = (2, 64, 2), (2, 64, -2), (0, 64, 3)

    def setUp(self):
        super().setUp()
        s = self.backend.session
        s.blocks[self.TABLE] = 'minecraft:crafting_table'
        s.add_container(self.FURNACE, 'furnace', 'minecraft:furnace')
        s.add_container(self.CHEST, 'chest', 'minecraft:chest')

    def give(self, item, count, slot=None):
        s = self.backend.session
        s._add_item(item, count)
        if slot is not None:
            next(x for x in s.inventory if x['item'] == item)['slot'] = slot

    def centre(self, pos, view='front'):
        return self.point_of(tuple(c + 0.5 for c in pos), view)

    def visible(self, pos):
        centre = tuple(c + 0.5 for c in pos)
        for view in ('front', 'right', 'left', 'back'):
            image = next(i for i in self.h.snapshot['images'] if i['view'] == view)
            meta = self.backend.views[image['image_ref']]
            if vg.project(centre, meta['eye'], meta['yaw'], meta['pitch'], meta['width'], meta['height']) is None:
                continue                                    # behind this view
            target = self.centre(pos, view)
            if 0 < target['point'][0] < 1 and 0 < target['point'][1] < 1:
                return target
        raise AssertionError(f'{pos} not in any view')

    def manip_ticks(self):
        return self.backend.robot_clock.tick_counts['manipulation']

    def test_craft_in_inventory_grid(self):
        self.give('minecraft:oak_log', 3)
        before = self.manip_ticks()
        planks = self.act('craft', None, item='Oak Planks', count=12)
        self.assertTrue(planks['ok'], planks)
        self.assertEqual(planks['effect']['items_crafted'], 12)
        self.assertEqual(planks['effect']['crafting_operations'], 3)
        self.assertEqual(self.manip_ticks() - before, 10 + 2 * 3)
        table = self.act('craft', None, item='crafting_table')
        self.assertEqual(table['effect']['items_crafted'], 1)
        sticks = self.act('craft', None, item='minecraft:stick', count=20)
        self.assertEqual(sticks['effect']['items_crafted'], 16)         # 8 planks left -> 4 crafts, then ran out
        self.assertEqual(sticks['effect']['requested_items'], 20)
        self.assertIn('ran out', sticks['effect']['message'])
        for result in (planks, table, sticks):
            self.assert_nameless(result)
        missing = self.act('craft', None, item='crafting_table')
        self.assertEqual(missing['error']['code'], 'mc_missing_ingredients')
        self.assertIn('act inventory', missing['error']['message'])
        self.assert_nameless(missing)

    def test_three_by_three_needs_a_table_in_reach(self):
        self.give('minecraft:cobblestone', 8)
        refused = self.act('craft', None, item='furnace')
        self.assertEqual(refused['error']['code'], 'mc_needs_crafting_table')
        self.assertIn('navigate_to', refused['error']['message'])
        wrong = self.act('craft', self.visible((3, 64, 0)), item='furnace')
        self.assertEqual(wrong['error']['code'], 'mc_not_crafting_table')
        made = self.act('craft', self.visible(self.TABLE), item='furnace')
        self.assertTrue(made['ok'], made)
        self.assertEqual(made['effect']['items_crafted'], 1)
        self.assertEqual(self.backend.session._held('minecraft:furnace'), 1)
        self.assertEqual(self.backend.session.executor_calls[-1][1]['table'], list(self.TABLE))
        no_recipe = self.act('craft', None, item='cobblestone')
        self.assertEqual(no_recipe['error']['code'], 'mc_no_recipe')

    def test_click_on_a_station_top_approaches_it(self):
        top = self.point_of((self.TABLE[0] + 0.5, self.TABLE[1] + 1.0, self.TABLE[2] + 0.5), 'front')
        nav = self.act('navigate_to', top)
        self.assertTrue(nav['ok'], nav)
        self.assertIn(nav['effect']['navigation_status'], ('approached', 'already_at_closest_approach'))  # not onto it
        row = [json.loads(l) for l in (self.backend.output / 'navigation_plans.jsonl').read_text().splitlines()][-1]
        self.assertEqual(row['face'], 'up')
        self.assertNotEqual(row['end'][1], self.TABLE[1] + 1)

    def test_furnace_smelts_in_game_time(self):
        self.give('minecraft:raw_iron', 2)
        self.give('minecraft:coal', 1)
        furnace = self.visible(self.FURNACE)
        wrong_fuel = self.act('put_fuel', furnace, item='raw_iron')
        self.assertEqual(wrong_fuel['error']['code'], 'mc_not_fuel')
        put = self.act('put', self.visible(self.FURNACE), item='raw_iron')
        self.assertEqual(put['effect']['items_moved'], 2)
        fuel = self.act('put_fuel', self.visible(self.FURNACE), item='coal', count=1)
        self.assertEqual(fuel['effect']['items_moved'], 1)
        early = self.act('take', self.visible(self.FURNACE))
        self.assertEqual(early['error']['code'], 'mc_nothing_to_take')
        self.act('wait', None, wait_seconds=21)
        took = self.act('take', self.visible(self.FURNACE))
        self.assertTrue(took['ok'], took)
        self.assertEqual(took['effect']['items_taken'], 2)
        self.assertEqual(self.backend.session._held('minecraft:iron_ingot'), 2)
        for result in (put, fuel, early, took):
            self.assert_nameless(result)

    def test_chest_put_take_and_not_a_container(self):
        self.give('minecraft:oak_log', 3)
        put = self.act('put', self.visible(self.CHEST), item='oak_log', count=2)
        self.assertEqual(put['effect']['items_moved'], 2)
        self.assertEqual(self.backend.session._held('minecraft:oak_log'), 1)
        more = self.act('put', self.visible(self.CHEST), item='oak_log', count=5)
        self.assertEqual(more['effect']['items_moved'], 1)
        self.assertIn('carried only', more['effect']['message'])
        took = self.act('take', self.visible(self.CHEST), item='oak_log', count=5)
        self.assertEqual(took['effect']['items_taken'], 3)
        self.assertEqual(took['effect']['requested_items'], 5)
        empty = self.act('take', self.visible(self.CHEST))
        self.assertEqual(empty['error']['code'], 'mc_nothing_to_take')
        absent = self.act('put', self.visible(self.CHEST), item='coal')
        self.assertEqual(absent['error']['code'], 'mc_not_in_inventory')
        not_box = self.act('put', self.visible((3, 64, 0)), item='oak_log')
        self.assertEqual(not_box['error']['code'], 'mc_not_container')
        no_fuel_box = self.act('put_fuel', self.visible(self.CHEST), item='oak_log')
        self.assertEqual(no_fuel_box['error']['code'], 'mc_not_furnace')
        for result in (put, more, took, empty, absent, not_box):
            self.assert_nameless(result)

    def test_select_by_item_and_argument_checks_do_not_count(self):
        self.give('minecraft:coal', 4, slot=0)
        self.give('minecraft:raw_iron', 5, slot=20)
        moved = self.act('select', None, item='raw iron')
        self.assertTrue(moved['ok'], moved)
        self.assertEqual(moved['effect']['selected_slot'], 2)          # first empty hotbar slot, 1-based
        self.assertTrue(moved['effect']['moved_from_inventory'])
        self.assertEqual(self.backend.session.selected, 1)
        again = self.act('select', None, item='raw_iron')
        self.assertFalse(again['effect']['moved_from_inventory'])
        actions = self.h.actions
        for primitive, target, item, count, code in (
                ('select', self.front_point(), 'coal', None, 'mc_select_arguments'),
                ('select', None, None, None, 'mc_select_arguments'),
                ('mine', self.front_point(), 'coal', None, 'mc_item_not_used'),
                ('craft', None, None, 2, 'mc_item_required'),
                ('craft', None, 'Oak Planks!!', None, 'mc_unknown_item')):
            result = self.act(primitive, target, item=item, count=count)
            self.assertEqual(result['error']['code'], code, (primitive, result))
        self.assertEqual(self.h.actions, actions)
        bad_target = self.act('put', None, item='coal')
        self.assertEqual(bad_target['error']['code'], 'invalid_target')

    def front_point(self):
        return {'image_ref': self.front()['image_ref'], 'point': [0.5, 0.5]}

    def test_inventory_screen_is_next_front_view(self):
        opened = self.act('inventory')
        self.assertTrue(opened['ok'], opened)
        self.assertTrue(opened['effect']['screen_opened'])
        front = self.front()
        self.assertTrue(self.backend.images[front['image_ref']].endswith(b'-gui'))
        self.assertFalse(self.backend.session.gui_open)
        refused = self.act('inventory', self.front_point())
        self.assertEqual(refused['error']['code'], 'invalid_target')


class MinecraftArgumentToleranceTests(HarnessCase):
    """Client argument tolerance (every ladder arm) fills only the minecraft schemas' own nullable keys."""
    HARNESS_OPTIONS = {'argument_tolerance': True}

    def test_full_act_arguments_pass(self):
        result = self.act('wait', None, wait_seconds=1)
        self.assertTrue(result['ok'], result)

    def test_omitted_nullable_keys_are_filled(self):
        result = self.h.call('act', {'primitive': 'inventory', 'target': None}, 'omit-1')
        self.assertTrue(result['ok'], result)
        look = self.h.call('act', {'primitive': 'look', 'yaw_degrees': 30}, 'omit-2')
        self.assertTrue(look['ok'], look)


if __name__ == '__main__':
    unittest.main()
