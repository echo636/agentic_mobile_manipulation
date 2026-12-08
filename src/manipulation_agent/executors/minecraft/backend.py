"""Minecraft backend for the RGB harness: atomic actions executed on a real game client (benchmark side).

Same duck-typed contract as MockRGBBackend / RGBBackend (observe, image_bytes, execute_visual, evaluate, provenance,
close, steps, output), so the bridge, MCP server, controller, receipts and memory switches run unchanged.

Observation: four first-person screenshots (front/right/back/left = the player's yaw + 0/90/180/270 degrees, at the
current pitch), each one game tick apart. Only pixels reach the model; HUD/F3/inventory text stays executor-side.

Actions (target = a pixel {image_ref, point} of the latest observation):
  navigate_to  turn the crosshair onto the pixel (as a player moves the mouse); the game's own crosshair ray picks the
               block (F3 "Targeted Block", up to 20 blocks). Clicking the top of a floor block walks onto it; any other
               face walks to the nearest stance within reach. The walk is planned with A* on the executor-private
               block grid, the player is moved to its end and the world advances by the walking time of the path.
  mine         hold attack on the block under the pixel until it breaks (game hardness and held tool decide the
               time); its drops near the block are collected (simplified pickup).
  place        place the selected hotbar item against the clicked face (right click).
  use          right click the block or entity under the pixel (doors, buttons, beds, containers ...). A screen that
               opens is shown as the front view of the next observation and then closed.
  select       a point on one of the nine hotbar slots selects that slot.
  wait         let the world run for wait_seconds.
  look         turn by yaw_degrees (positive = left, as for the robot) and set an absolute pitch.
Simplifications (recorded): walking is a teleport to the path end plus the path's walking time; drops are pulled
to the player; screens are view-only.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from ...contracts import SkillError
from ...records import now
from . import view_geometry as vg
from .block_grid import BlockGrid, path_length, walking_ticks
from .clock import TickClock
from .gui_geometry import hotbar_slot_at
from .tasks import evaluate_goal, load_task

PRIMITIVES = ('navigate_to', 'mine', 'place', 'use', 'select', 'wait')
# Capture order turns right in 90-degree steps and ends facing front again (Minecraft: +yaw turns right).
CAPTURE = (('right', 90.0), ('back', 90.0), ('left', 90.0), ('front', 90.0))
VIEW_OFFSET = {'front': 0.0, 'right': 90.0, 'back': 180.0, 'left': -90.0}
STANCE_REACH = 3.5          # eye to block centre for a navigate_to stance (survival interaction range is 4.5)
GRID = {'radius': 24, 'down': 8, 'up': 8}
MINE_CHUNK_TICKS = 5
MINE_MAX_TICKS = 600        # 30 s of holding attack
PICKUP_TICKS = 12           # dropped items cannot be picked up for 10 ticks
MAX_WAIT_SECONDS = 120.0
PICKUP_RADIUS = 3.0
PLACE_CONFIRM_TICKS = 5


def _cell(pos):
    return tuple(int(math.floor(v)) for v in pos)


class MinecraftBackend:
    mode = 'rgb_only'
    tool_domain = 'minecraft'

    def __init__(self, task_path, output, *, gpu=0, session_factory=None, video_dir=None):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.task_path = Path(task_path)
        self.task = load_task(task_path)
        world = self.task['world']
        self.resolution = tuple(world['resolution'])
        if session_factory is None:
            from .session import LiveCraftSession
            session_factory = LiveCraftSession
        self.session = session_factory(seed=world['seed'], resolution=self.resolution, gui_scale=world['gui_scale'],
                                       gpu=gpu, initial_commands=world['initial_commands'],
                                       world_path=world.get('world_path'), video_dir=video_dir,
                                       warmup_ticks=world['warmup_ticks'])
        self.steps = 0
        self.capture = 0
        self.images = {}
        self.views = {}
        self.robot_clock = TickClock()
        self.start_tick = self.session.tick_count
        self.nav_index = 0
        self._pending_screen = None
        self._event('episode_start', {'task_id': self.task['task_id'], 'tick': self.start_tick,
                                      'hud': self.session.last_hud})

    # ---- private records -----------------------------------------------------

    def _event(self, kind, payload):
        with (self.output / 'minecraft_executor.jsonl').open('a') as stream:
            stream.write(json.dumps({'at': now(), 'kind': kind, **payload}, default=str) + '\n')

    def _tick(self, action, frames, kind):
        frame, hud = self.session.tick(action, frames)
        self.steps += int(frames)
        self.robot_clock.charge(kind, frames)
        return frame, hud

    # ---- observation ----------------------------------------------------------

    def observe(self):
        self.capture += 1
        hud = self.session.hud()
        frames = {}
        if hud.get('is_gui_open'):
            # A screen opened by the last action: show it as the front view, then close it (view-only screens).
            frames['front'] = self.session.frame
            self._tick({'ESC': 1}, 1, 'observation')
            hud = self.session.hud()
        yaw, pitch, pos = float(hud['yaw']), float(hud['pitch']), list(hud['pos'])
        gui_scale = int(hud.get('gui_scale') or self.task['world']['gui_scale'])
        keyframes, _ = self.session.turn_frames([(0.0, d) for _, d in CAPTURE])
        self.steps += len(CAPTURE)
        self.robot_clock.charge('observation', len(CAPTURE))
        for (view, _), frame in zip(CAPTURE, keyframes):
            frames.setdefault(view, frame)
        images = []
        eye = (pos[0], pos[1] + vg.EYE_HEIGHT, pos[2])
        for view in ('front', 'back', 'left', 'right'):
            data = self.session.png(frames[view])
            ref = f'mc-rgb-{self.capture:05d}-{view}'
            self.images[ref] = data
            width, height = self.resolution
            self.views[ref] = {'yaw': vg.wrap_degrees(yaw + VIEW_OFFSET[view]), 'pitch': pitch, 'eye': eye,
                               'width': width, 'height': height, 'gui_scale': gui_scale, 'capture': self.capture}
            images.append({'image_ref': ref, 'view': view, 'width': width, 'height': height,
                           'mime_type': 'image/png', 'sha256': hashlib.sha256(data).hexdigest()})
        tick = self.session.tick_count
        return {'observation_mode': self.mode, 'images': images,
                'capture': {'capture_id': f'mc-capture-{self.capture}', 'captured_at': now(),
                            'sim_step': tick, 'sim_time_seconds': (tick - self.start_tick) / 20.0}}

    def image_bytes(self, ref):
        return self.images[ref], 'image/png'

    # ---- actions -----------------------------------------------------------------

    def execute_visual(self, primitive, target, max_steps, **kwargs):
        clock = self.robot_clock
        clock.begin_action(primitive)
        error = None
        try:
            details = self._dispatch(primitive, target, **kwargs)
            details['tick'] = self.session.tick_count
            return details
        except SkillError as exc:
            error = exc
            raise
        finally:
            clock.end_action(self, primitive, error=error)
            try:
                hud = self.session.hud()
                self._event('action_end', {'primitive': primitive, 'target': target, 'options': kwargs,
                                           'error': getattr(error, 'code', None), 'tick': self.session.tick_count,
                                           **{k: hud.get(k) for k in ('pos', 'yaw', 'pitch', 'selected_slot',
                                                                      'inventory', 'target_block', 'screen')}})
            except Exception as exc:  # private diagnostics never change execution
                self._event('action_end_log_failed', {'error': repr(exc)})

    def _dispatch(self, primitive, target, **kwargs):
        if primitive == 'look':
            return self._look(kwargs.get('yaw_degrees', 0.0), kwargs.get('pitch_degrees'))
        if primitive == 'wait':
            return self._wait(kwargs.get('seconds', 5.0))
        if primitive not in PRIMITIVES:
            raise SkillError('mc_unsupported_primitive', f'unsupported primitive {primitive}')
        meta = self.views[target['image_ref']]
        u = float(target['point'][0]) * meta['width'] - 0.5
        v = float(target['point'][1]) * meta['height'] - 0.5
        handler = {'navigate_to': self._navigate, 'mine': self._mine, 'place': self._place,
                   'use': self._use, 'select': self._select}[primitive]
        return handler(meta, u, v)

    def _aim(self, meta, u, v, kind):
        """Turn the crosshair onto pixel (u, v) of a captured view; return the HUD after the turn."""
        yaw, pitch = vg.direction_angles(vg.pixel_direction(u, v, meta['width'], meta['height'],
                                                            meta['yaw'], meta['pitch']))
        hud = self.session.hud()
        dpitch, dyaw = pitch - float(hud['pitch']), vg.wrap_degrees(yaw - float(hud['yaw']))
        _, hud = self._tick({'camera': [dpitch, dyaw]}, 1, kind)
        return hud

    def _look(self, yaw_degrees, pitch_degrees):
        hud = self.session.hud()
        dpitch = 0.0 if pitch_degrees is None else float(pitch_degrees) - float(hud['pitch'])
        self._tick({'camera': [dpitch, -float(yaw_degrees)]}, 1, 'look')
        return {'yaw_degrees': yaw_degrees, 'pitch_degrees': pitch_degrees}

    def _wait(self, seconds):
        seconds = float(seconds)
        if not 0 < seconds <= MAX_WAIT_SECONDS:
            raise SkillError('invalid_arguments', 'wait_seconds out of range')
        ticks = max(1, int(round(seconds * 20)))
        self._tick({}, ticks, 'wait')
        return {'sim_seconds': ticks / 20.0}

    def _target_block(self, hud, *, need_reach):
        block = hud.get('target_block')
        if block is None:
            raise SkillError('mc_no_block_at_point', 'no block under the crosshair within 20 blocks')
        if need_reach and not block.get('in_reach'):
            raise SkillError('mc_out_of_reach', 'block outside interaction range')
        return block

    def _start_cell(self, grid, pos):
        x, z = int(math.floor(pos[0])), int(math.floor(pos[2]))
        y = int(math.floor(pos[1] + 1e-3))
        for dy in (0, 1, -1):
            if grid.standable(x, y + dy, z):
                return (x, y + dy, z)
        return None

    def _navigate(self, meta, u, v):
        before = self.session.hud()
        hud = self._aim(meta, u, v, 'travel')
        block = self._target_block(hud, need_reach=False)
        bx, by, bz = (int(c) for c in block['pos'])
        grid = BlockGrid.from_probe(self.session.probe(grid=GRID)['grid'])
        start = self._start_cell(grid, hud['pos'])
        if start is None:
            raise SkillError('mc_navigation_invalid_start', 'player is not on a standable cell')
        centre = (bx + 0.5, by + 0.5, bz + 0.5)
        if block.get('face') == 'up' and grid.standable(bx, by + 1, bz):
            goals, status = [(bx, by + 1, bz)], 'reached'
        else:
            goals, status = grid.stances_near(centre, STANCE_REACH), 'approached'
        path = grid.plan(start, goals) if goals else None
        self.nav_index += 1
        row = {'index': self.nav_index, 'start': start, 'target_block': [bx, by, bz], 'face': block.get('face'),
               'goals': len(goals), 'path': path, 'audience': 'executor_private'}
        if path is None:
            self._nav_row({**row, 'status': 'no_route'})
            raise SkillError('mc_no_route', 'no walkable route in the local block grid')
        end = path[-1]
        length, ticks = path_length(path), walking_ticks(path, grid)
        if len(path) == 1:
            status = 'already_at_closest_approach' if status == 'approached' else 'reached'
        eye = (end[0] + 0.5, end[1] + vg.EYE_HEIGHT, end[2] + 0.5)
        if status == 'reached' and len(path) > 1:
            yaw, pitch = vg.yaw_towards(path[-2], end), float(before['pitch'])
        else:
            yaw, pitch = vg.direction_angles(tuple(centre[i] - eye[i] for i in range(3)))
        self.session.command(f'tp @s {end[0] + 0.5} {end[1]} {end[2] + 0.5} {yaw:.3f} {pitch:.3f}')
        self._tick({}, max(1, ticks), 'travel')
        self.robot_clock.charge('travel', 0, distance_m=length)
        after = self.session.hud()
        arrived = _cell(after['pos'])[0::2] == (end[0], end[2])
        self._nav_row({**row, 'status': status, 'end': end, 'length_m': length, 'walk_ticks': ticks,
                       'arrived_cell': list(_cell(after['pos'])), 'arrived': arrived})
        if not arrived:
            raise SkillError('navigation_stalled', 'player not at the planned end cell after the move', changed=True)
        messages = {'reached': 'Walked onto the selected point. Inspect the updated views.',
                    'approached': 'Walked to a spot within reach of the selected block; the front view faces it.',
                    'already_at_closest_approach': 'Already within reach of the selected block; did not walk. '
                                                   'The front view now faces it.'}
        return {'nav_status': status, 'public_effect': {'navigation_status': status, 'message': messages[status]},
                'path_length_m': length, 'walk_ticks': ticks, 'end': end, 'private_target_block': block}

    def _nav_row(self, row):
        with (self.output / 'navigation_plans.jsonl').open('a') as stream:
            stream.write(json.dumps(row, default=list) + '\n')

    def _inventory_total(self, hud):
        return sum(int(s['count']) for s in hud.get('inventory') or [])

    def _mine(self, meta, u, v):
        hud = self._aim(meta, u, v, 'manipulation')
        block = self._target_block(hud, need_reach=True)
        before_total = self._inventory_total(hud)
        pos0, id0 = list(block['pos']), block['id']
        held, broken = 0, False
        while held < MINE_MAX_TICKS:
            _, hud = self._tick({'attack': 1}, MINE_CHUNK_TICKS, 'manipulation')
            held += MINE_CHUNK_TICKS
            now_block = hud.get('target_block')
            if now_block is None or list(now_block['pos']) != pos0 or now_block['id'] != id0:
                broken = True
                break
        if not broken:
            self._tick({}, 1, 'manipulation')
            raise SkillError('mc_not_broken', f'held attack {held} ticks; block unchanged', changed=True)
        x, y, z = (c + 0.5 for c in pos0)
        self.session.command(f'execute positioned {x} {y} {z} run tp @e[type=item,distance=..{PICKUP_RADIUS}] @s')
        _, hud = self._tick({}, PICKUP_TICKS, 'manipulation')
        collected = self._inventory_total(hud) - before_total
        return {'public_effect': {'block_broken': True, 'items_collected': max(0, collected),
                                  'message': 'The block broke. Inspect the updated views and the hotbar.'},
                'private_block': id0, 'private_pos': pos0, 'held_ticks': held}

    def _selected_stack(self, hud):
        slot = int(hud.get('selected_slot', 0))
        for stack in hud.get('inventory') or []:
            if int(stack['slot']) == slot:
                return stack
        return None

    def _get_held(self):
        return self._selected_stack(self.session.hud())

    def _place(self, meta, u, v):
        hud = self._aim(meta, u, v, 'manipulation')
        self._target_block(hud, need_reach=True)
        stack = self._selected_stack(hud)
        if stack is None:
            raise SkillError('mc_empty_hand', 'selected hotbar slot is empty')
        before = int(stack['count'])
        _, hud = self._tick({'use': 1}, 1, 'manipulation')
        for _ in range(PLACE_CONFIRM_TICKS):      # the client inventory follows the server a tick or two later
            _, hud = self._tick({}, 1, 'manipulation')
            after = self._selected_stack(hud)
            if after is None or after['item'] != stack['item'] or int(after['count']) < before:
                break
        else:
            raise SkillError('mc_not_placed', 'held count unchanged after use')
        return {'public_effect': {'placed': True,
                                  'message': 'Placed one held item at the selected face. Inspect the updated views.'},
                'private_item': stack['item']}

    def _use(self, meta, u, v):
        hud = self._aim(meta, u, v, 'manipulation')
        if hud.get('target_entity') is None:
            self._target_block(hud, need_reach=True)
        _, hud = self._tick({'use': 1}, 1, 'manipulation')
        _, hud = self._tick({}, 1, 'manipulation')
        opened = bool(hud.get('is_gui_open'))
        effect = {'screen_opened': opened,
                  'message': ('A game screen opened; it is the front view of this observation and was closed '
                              'afterwards.' if opened else 'Used the selected target. Inspect the updated views.')}
        return {'public_effect': effect, 'private_screen': hud.get('screen')}

    def _select(self, meta, u, v):
        slot = hotbar_slot_at(u, v, meta['width'], meta['height'], meta['gui_scale'])
        if slot is None:
            raise SkillError('mc_not_hotbar', 'point is not on the hotbar')
        self._tick({f'hotbar.{slot + 1}': 1}, 1, 'manipulation')
        return {'public_effect': {'selected_slot': slot + 1,
                                  'message': f'Hotbar slot {slot + 1} (from the left) is selected.'}}

    # ---- scoring and lifecycle -----------------------------------------------------

    def evaluate(self):
        state = self.session.state()
        player = state.get('state', state)
        success, details = evaluate_goal(self.task['goal'], player)
        return {'task_success': bool(success), 'official_task_success': False, 'goal_details': details,
                'protocol': 'minecraft_livecraft_v1', 'official_submission_eligible': False,
                'game_ticks': self.session.tick_count - self.start_tick, 'task_id': self.task['task_id']}

    def provenance(self):
        return {'name': 'minecraft_livecraft', 'observation_mode': self.mode,
                'validation_level': 'rgb_game_client', 'task_file': str(self.task_path),
                'task_id': self.task['task_id']}

    def close(self):
        self.session.close()
