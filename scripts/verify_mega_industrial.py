"""Gate-4 pixel-interface reference flow & negative counterexample check for
tasks/mega_industrial_complex_seed42_v1.json (10-wing, 60-block grand corridor, ~250-320 atomic steps).

Run via:
  scripts/run_mc_tool.sh $PWD/scripts/verify_mega_industrial.py \
    --task tasks/mega_industrial_complex_seed42_v1.json \
    --out runs/ref_mega_v1_r1 --gpu 2
"""
import argparse
import json
import math
from pathlib import Path

from manipulation_agent.contracts import Budget
from manipulation_agent.executors.minecraft import view_geometry as vg
from manipulation_agent.executors.minecraft.backend import MinecraftBackend
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.deadline import EpisodeDeadline
from manipulation_agent.runtime.vision_harness import VisionHarness

FACE = {
    'north': (0.5, 0.5, 0.0),
    'south': (0.5, 0.5, 1.0),
    'west': (0.0, 0.5, 0.5),
    'east': (1.0, 0.5, 0.5),
    'top': (0.5, 1.0, 0.5),
}
FACE_NORM = {
    'north': (0, 0, -1),
    'south': (0, 0, 1),
    'west': (-1, 0, 0),
    'east': (1, 0, 0),
    'top': (0, 1, 0),
}


def aim_block(h, backend, pos, preferred_faces=('south', 'north', 'east', 'west', 'top')):
    best = None
    for face in preferred_faces:
        off = FACE[face]
        nx, ny, nz = FACE_NORM[face]
        pt = (pos[0] + off[0], pos[1] + off[1], pos[2] + off[2])
        for image in h.snapshot['images']:
            meta = backend.views[image['image_ref']]
            ex, ey, ez = meta['eye']
            dot = (ex - pt[0]) * nx + (ey - pt[1]) * ny + (ez - pt[2]) * nz
            if dot < 0.15:
                continue
            dist = math.dist(meta['eye'], pt)
            if dist > 16.0:
                continue
            p = vg.project(pt, meta['eye'], meta['yaw'], meta['pitch'], meta['width'], meta['height'])
            if p is None or not (8 <= p[0] <= meta['width'] - 8 and 8 <= p[1] <= meta['height'] - 6):
                continue
            score = math.hypot(p[0] - meta['width'] / 2, p[1] - meta['height'] / 2) + dist * 2.0
            if best is None or score < best[0]:
                best = (score, image['image_ref'], [(p[0] + 0.5) / meta['width'], (p[1] + 0.5) / meta['height']])
    return None if best is None else (best[1], best[2])


def make_helpers(h, backend, checks):
    n = [0]

    def call(tool, args, tag):
        n[0] += 1
        r = h.call(tool, args, f'ref-{n[0]}')
        err = (r.get('error') or {}).get('code') if not r.get('ok') else None
        msg = (r.get('effect') or {}).get('message') if r.get('ok') else (r.get('error') or {}).get('message')
        checks.append({'n': n[0], 'tag': tag, 'ok': r.get('ok'), 'err': err, 'msg': msg})
        print(f"[{n[0]:03d}] {tag}: ok={r.get('ok')} err={err} msg={str(msg)[:85]}", flush=True)
        if not r.get('ok'):
            raise RuntimeError(f"Step {n[0]} ({tag}) failed: {err} {msg}")
        return r

    def act(primitive, target, tag, **kw):
        args = {'primitive': primitive, 'target': target, 'revision': h.revision,
                'wait_seconds': None, 'item': None, 'count': None}
        args.update(kw)
        return call('act', args, tag)

    def ensure_level(tag):
        p = float(backend.session.hud().get('pitch') or 0.0)
        if abs(p) > 22.0:
            call('look', {'revision': h.revision, 'yaw_degrees': 0.0, 'pitch_degrees': 0.0}, f'level_{tag}')

    def floor(x, z, tag):
        hit = None
        for attempt in range(2):
            for dx, dz in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1)):
                hit = aim_block(h, backend, (x + dx, 119, z + dz), ('top',))
                if hit is not None:
                    break
            if hit is not None:
                break
            ensure_level(tag)
        if hit is None:
            raise RuntimeError(f'floor ({x},{z}) not visible for {tag}')
        return act('navigate_to', {'image_ref': hit[0], 'point': hit[1]}, tag)

    def aim_or_adjust(pos, tag, faces, allow_top=True):
        fb = ('south', 'north', 'east', 'west', 'top') if allow_top else ('south', 'north', 'east', 'west')
        hit = aim_block(h, backend, pos, faces) or aim_block(h, backend, pos, fb)
        if hit is not None:
            return hit
        # Try level view (0 deg) first, then slight downward pitch (30 deg) for adjacent ground-level blocks
        for pitch_try in (0.0, 30.0, 45.0):
            p = float(backend.session.hud().get('pitch') or 0.0)
            if abs(p - pitch_try) > 8.0:
                call('look', {'revision': h.revision, 'yaw_degrees': 0.0, 'pitch_degrees': pitch_try}, f'tilt_{int(pitch_try)}_{tag}')
            hit = aim_block(h, backend, pos, faces) or aim_block(h, backend, pos, fb)
            if hit is not None:
                return hit
        return None

    def go_pos(pos, tag, faces=('south', 'north', 'east', 'west', 'top'), waypoints=(), allow_top=True):
        hit = aim_or_adjust(pos, tag, faces, allow_top=allow_top)
        if hit is None:
            for wx, wz in waypoints:
                p = backend.session.hud()['pos']
                if math.hypot(p[0] - (wx + 0.5), p[2] - (wz + 0.5)) > 1.2:
                    floor(wx, wz, f'hop_{wx}_{wz}_{tag}')
            hit = aim_or_adjust(pos, tag, faces, allow_top=allow_top)
        if hit is None:
            raise RuntimeError(f'{tag} at {pos} not visible after waypoints')
        return act('navigate_to', {'image_ref': hit[0], 'point': hit[1]}, tag)

    def at_pos(pos, primitive, tag, faces=('south', 'north', 'east', 'west', 'top'), **kw):
        allow_top = (primitive != 'mine')
        hit = aim_or_adjust(pos, tag, faces, allow_top=allow_top)
        if hit is None:
            raise RuntimeError(f'{tag} at {pos} not visible')
        try:
            return act(primitive, {'image_ref': hit[0], 'point': hit[1]}, tag, **kw)
        except RuntimeError as exc:
            if 'mc_out_of_reach' not in str(exc):
                raise
            go_pos(pos, f'approach_{tag}', faces, allow_top=allow_top)
            hit2 = aim_or_adjust(pos, tag, faces, allow_top=allow_top)
            if hit2 is None:
                raise RuntimeError(f'{tag} at {pos} not visible after approach')
            return act(primitive, {'image_ref': hit2[0], 'point': hit2[1]}, f'{tag}_retry', **kw)

    return call, act, floor, go_pos, at_pos


def run_mega(h, backend, ref, checks):
    call, act, floor, go_pos, at_pos = make_helpers(h, backend, checks)
    F = ref['furniture']
    O = ref['ore_veins']
    X0, Z0 = -80, -40

    # Corridor waypoints (z = Z0 + 13 = -27) spaced <= 12 blocks apart
    C = {
        1: (X0 + 6, Z0 + 13),
        2: (X0 + 18, Z0 + 13),
        3: (X0 + 30, Z0 + 13),
        4: (X0 + 42, Z0 + 13),
        5: (X0 + 54, Z0 + 13),
    }
    DN = {i: (X0 + 6 + 12 * (i - 1), Z0 + 10) for i in range(1, 6)}
    DS = {i: (X0 + 6 + 12 * (i - 1), Z0 + 16) for i in range(1, 6)}
    RN = {i: (X0 + 6 + 12 * (i - 1), Z0 + 7) for i in range(1, 6)}
    RS = {i: (X0 + 6 + 12 * (i - 1), Z0 + 20) for i in range(1, 6)}
    cur_room = [None]  # None means corridor

    def move_corridor(from_col, to_col, tag):
        if from_col == to_col:
            return
        step = 1 if to_col > from_col else -1
        for col in range(from_col + step, to_col + step, step):
            floor(*C[col], f'corr_{col}_{tag}')

    def goto_wing(wing, tag):
        target_side, target_col = wing[0], int(wing[1])
        if cur_room[0] == wing:
            return
        # Exit current wing to corridor if inside one
        if cur_room[0] is not None:
            cs, cc = cur_room[0][0], int(cur_room[0][1])
            floor(*(RN[cc] if cs == 'N' else RS[cc]), f'mid_exit_{cur_room[0]}_{tag}')
            floor(*(DN[cc] if cs == 'N' else DS[cc]), f'door_exit_{cur_room[0]}_{tag}')
            floor(*C[cc], f'corr_exit_{cur_room[0]}_{tag}')
            from_col = cc
        else:
            p = backend.session.hud()['pos']
            from_col = min(range(1, 6), key=lambda k: abs(p[0] - (C[k][0] + 0.5)))
        move_corridor(from_col, target_col, tag)
        floor(*(DN[target_col] if target_side == 'N' else DS[target_col]), f'door_enter_{wing}_{tag}')
        floor(*(RN[target_col] if target_side == 'N' else RS[target_col]), f'mid_enter_{wing}_{tag}')
        cur_room[0] = wing

    call('initialize', {}, 'init')

    # === PHASE 1: EMPTY-HAND TECH-TREE MINING (N1 -> N2 -> N3 -> N4) ===
    # 1a. N1: chop 4 oak_log + grab extra logs/sugar_cane/leather + craft wooden_pickaxe
    goto_wing('N1', 'timber')
    for i in range(4):
        go_pos(O['oak_log'][i], f'go_log_{i}', ('south', 'west', 'east'), allow_top=False)
        at_pos(O['oak_log'][i], 'mine', f'mine_log_{i}', ('south', 'west', 'east'))
    go_pos(F['chest_N1c_logs']['pos'], 'go_c_logs', ('east',))
    at_pos(F['chest_N1c_logs']['pos'], 'take', 'take_logs', ('east',), item='oak_log', count=6)
    go_pos(F['chest_N1a_sugar_cane']['pos'], 'go_c_cane', ('east',), (RN[1],))
    at_pos(F['chest_N1a_sugar_cane']['pos'], 'take', 'take_cane', ('east',), item='sugar_cane', count=22)
    go_pos(F['chest_N1b_leather']['pos'], 'go_c_leather', ('east',))
    at_pos(F['chest_N1b_leather']['pos'], 'take', 'take_leather', ('east',), item='leather', count=6)
    go_pos(F['table_N1']['pos'], 'go_table_N1', ('south', 'east', 'top'), (RN[1],))
    act('craft', None, 'craft_planks', item='oak_planks', count=40)
    act('craft', None, 'craft_sticks', item='stick', count=20)
    at_pos(F['table_N1']['pos'], 'craft', 'craft_wood_pick', ('south', 'east', 'top'), item='wooden_pickaxe', count=1)
    act('select', None, 'select_wood_pick', item='wooden_pickaxe')

    # 1b. N2: mine 3 stone + 3 coal_ore + grab bulk coal (24)
    goto_wing('N2', 'shallow_quarry')
    for i in range(3):
        go_pos(O['stone'][i], f'go_stone_{i}', ('south',), (RN[2],), allow_top=False)
        at_pos(O['stone'][i], 'mine', f'mine_stone_{i}', ('south',))
    for i in range(3):
        go_pos(O['coal_ore'][i], f'go_coal_{i}', ('south',), (RN[2],), allow_top=False)
        at_pos(O['coal_ore'][i], 'mine', f'mine_coal_{i}', ('south',))
    floor(X0 + 18, Z0 + 3, 'aisle_N2')
    go_pos(F['chest_N2a_coal']['pos'], 'go_c_coal', ('south',))
    at_pos(F['chest_N2a_coal']['pos'], 'take', 'take_coal', ('south',), item='coal', count=24)
    floor(X0 + 18, Z0 + 3, 'aisle_N2_exit')

    # 1c. Craft stone_pickaxe at S3 central table, then mine iron & copper in N3 + launch Wave 1 Blast Furnaces!
    goto_wing('S3', 'craft_stone_pick')
    go_pos(F['table_S3']['pos'], 'go_tS3_1', ('north', 'east', 'top'))
    at_pos(F['table_S3']['pos'], 'craft', 'craft_stone_pick', ('north', 'east', 'top'), item='stone_pickaxe', count=1)
    act('select', None, 'select_stone_pick', item='stone_pickaxe')
    # Also grab potatoes, beef, apples & start smoker_S3 with 8 beef (40s)!
    go_pos(F['chest_S3a_potato']['pos'], 'go_potato', ('east',))
    at_pos(F['chest_S3a_potato']['pos'], 'take', 'take_potato', ('east',), item='potato', count=8)
    go_pos(F['chest_S3b_beef']['pos'], 'go_beef', ('west',))
    at_pos(F['chest_S3b_beef']['pos'], 'take', 'take_beef', ('west',), item='beef', count=8)
    go_pos(F['chest_S3c_apple']['pos'], 'go_apple', ('east',))
    at_pos(F['chest_S3c_apple']['pos'], 'take', 'take_apple', ('east',), item='apple', count=1)
    go_pos(F['smoker_S3']['pos'], 'go_smoker_S3', ('north',))
    at_pos(F['smoker_S3']['pos'], 'put', 'put_beef', ('north',), item='beef', count=8)
    at_pos(F['smoker_S3']['pos'], 'put_fuel', 'fuel_smoker_S3', ('north',), item='coal', count=1)

    # 1d. S2: start smoker_S2 with 8 potato (40s) + grab wheat, egg, milk, pumpkin
    goto_wing('S2', 'bakery')
    go_pos(F['smoker_S2']['pos'], 'go_smoker_S2', ('north',))
    at_pos(F['smoker_S2']['pos'], 'put', 'put_potato', ('north',), item='potato', count=8)
    at_pos(F['smoker_S2']['pos'], 'put_fuel', 'fuel_smoker_S2', ('north',), item='coal', count=1)
    go_pos(F['chest_S2a_wheat']['pos'], 'go_wheat', ('north',))
    at_pos(F['chest_S2a_wheat']['pos'], 'take', 'take_wheat', ('north',), item='wheat', count=3)
    go_pos(F['chest_S2b_egg']['pos'], 'go_egg', ('north',))
    at_pos(F['chest_S2b_egg']['pos'], 'take', 'take_egg', ('north',), item='egg', count=3)
    go_pos(F['chest_S2c_milk']['pos'], 'go_milk', ('east',))
    at_pos(F['chest_S2c_milk']['pos'], 'take', 'take_milk', ('east',), item='milk_bucket', count=3)
    go_pos(F['chest_S2d_pumpkin']['pos'], 'go_pumpkin', ('west',))
    at_pos(F['chest_S2d_pumpkin']['pos'], 'take', 'take_pumpkin', ('west',), item='pumpkin', count=2)

    # 1e. S1: grab cobble/sand/clay & launch BOTH regular furnaces (S1a: 6 cobble -> stone 60s; S1b: 12 clay -> brick 120s)!
    goto_wing('S1', 'kilns')
    go_pos(F['chest_S1a_cobble']['pos'], 'go_cobble', ('east',))
    at_pos(F['chest_S1a_cobble']['pos'], 'take', 'take_cobble', ('east',), item='cobblestone', count=45)
    go_pos(F['chest_S1b_sand']['pos'], 'go_sand', ('east',))
    at_pos(F['chest_S1b_sand']['pos'], 'take', 'take_sand', ('east',), item='sand', count=6)
    go_pos(F['chest_S1c_clay']['pos'], 'go_clay', ('east',))
    at_pos(F['chest_S1c_clay']['pos'], 'take', 'take_clay', ('east',), item='clay_ball', count=12)
    go_pos(F['furnace_S1a']['pos'], 'go_fS1a', ('north',))
    at_pos(F['furnace_S1a']['pos'], 'put', 'put_cobble_S1a', ('north',), item='cobblestone', count=6)
    at_pos(F['furnace_S1a']['pos'], 'put_fuel', 'fuel_S1a', ('north',), item='coal', count=2)
    go_pos(F['furnace_S1b']['pos'], 'go_fS1b', ('north',))
    at_pos(F['furnace_S1b']['pos'], 'put', 'put_clay_S1b', ('north',), item='clay_ball', count=12)
    at_pos(F['furnace_S1b']['pos'], 'put_fuel', 'fuel_S1b', ('north',), item='coal', count=2)

    # 1f. N3: mine 8 iron_ore + 4 copper_ore + grab bulk iron (24) & gold (14) -> launch BOTH Blast Furnaces!
    #     blast_N3a: 16 raw_iron (80s), blast_N3b: 16 raw_iron (80s) -> total 32 iron_ingot!
    goto_wing('N3', 'metallurgy_1')
    for i in range(8):
        go_pos(O['iron_ore'][i], f'go_iron_{i}', ('south',), (RN[3],), allow_top=False)
        at_pos(O['iron_ore'][i], 'mine', f'mine_iron_{i}', ('south',))
    for i in range(4):
        go_pos(O['copper_ore'][i], f'go_copper_{i}', ('south',), (RN[3],), allow_top=False)
        at_pos(O['copper_ore'][i], 'mine', f'mine_copper_{i}', ('south',))
    go_pos(F['chest_N3a_raw_iron']['pos'], 'go_c_iron', ('east',), (RN[3],))
    at_pos(F['chest_N3a_raw_iron']['pos'], 'take', 'take_raw_iron', ('east',), item='raw_iron', count=24)
    go_pos(F['chest_N3b_raw_gold']['pos'], 'go_c_gold', ('west',))
    at_pos(F['chest_N3b_raw_gold']['pos'], 'take', 'take_raw_gold', ('west',), item='raw_gold', count=14)
    # Walk through aisle x=30, z=3 to blast furnaces at z=2
    floor(X0 + 30, Z0 + 3, 'aisle_N3_1')
    go_pos(F['blast_N3a']['pos'], 'go_bN3a_1', ('south',))
    at_pos(F['blast_N3a']['pos'], 'put', 'put_iron_a', ('south',), item='raw_iron', count=16)
    at_pos(F['blast_N3a']['pos'], 'put_fuel', 'fuel_bN3a_1', ('south',), item='coal', count=2)
    go_pos(F['blast_N3b']['pos'], 'go_bN3b_1', ('south',))
    at_pos(F['blast_N3b']['pos'], 'put', 'put_iron_b', ('south',), item='raw_iron', count=16)
    at_pos(F['blast_N3b']['pos'], 'put_fuel', 'fuel_bN3b_1', ('south',), item='coal', count=2)

    # === PHASE 2: FAR-EAST SUPPLY RUN (N5 + S5) WHILE ALL 6 STATIONS RUN IN PARALLEL ===
    # 2a. N5: redstone (11), string (6), quartz (2) + early non-metal crafting (paper, books, sugar, cake, pie, bookshelf, bows, dispensers, observers)
    goto_wing('N5', 'redstone_wing')
    go_pos(F['chest_N5a_redstone']['pos'], 'go_redstone', ('west',))
    at_pos(F['chest_N5a_redstone']['pos'], 'take', 'take_redstone', ('west',), item='redstone', count=11)
    go_pos(F['chest_N5b_string']['pos'], 'go_string', ('west',))
    at_pos(F['chest_N5b_string']['pos'], 'take', 'take_string', ('west',), item='string', count=6)
    go_pos(F['chest_N5c_quartz']['pos'], 'go_quartz', ('west',))
    at_pos(F['chest_N5c_quartz']['pos'], 'take', 'take_quartz', ('west',), item='quartz', count=2)
    go_pos(F['table_N5']['pos'], 'go_tN5_1', ('south', 'west', 'top'), (RN[5],))
    act('craft', None, 'craft_sugar', item='sugar', count=4)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_paper', ('south', 'west', 'top'), item='paper', count=18)
    act('craft', None, 'craft_book', item='book', count=6)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_bookshelf', ('south', 'west', 'top'), item='bookshelf', count=2)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_cake', ('south', 'west', 'top'), item='cake', count=1)
    act('craft', None, 'craft_pie', item='pumpkin_pie', count=2)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_bow_1', ('south', 'west', 'top'), item='bow', count=1)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_bow_2', ('south', 'west', 'top'), item='bow', count=1)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_dispenser', ('south', 'west', 'top'), item='dispenser', count=2)
    at_pos(F['table_N5']['pos'], 'craft', 'craft_observer', ('south', 'west', 'top'), item='observer', count=2)
    act('craft', None, 'craft_torch', item='torch', count=4)

    # 2b. S5: grab bulk raw_copper (16)
    goto_wing('S5', 'copper_depot')
    go_pos(F['chest_S5a_raw_copper']['pos'], 'go_c_copper', ('west',))
    at_pos(F['chest_S5a_raw_copper']['pos'], 'take', 'take_raw_copper', ('west',), item='raw_copper', count=16)

    # === PHASE 3: COLLECT WAVE 1 IRON, CRAFT IRON PICKAXE, MINE DEEP GOLD & DIAMOND, LAUNCH WAVE 2 SMELTING ===
    # 3a. N3: collect 32 iron_ingot from both blast furnaces, immediately load 18 raw_copper into blast_N3b (90s)!
    goto_wing('N3', 'collect_iron')
    floor(X0 + 30, Z0 + 3, 'aisle_N3_2')
    go_pos(F['blast_N3a']['pos'], 'go_bN3a_2', ('south',))
    act('wait', None, 'wait_iron_done', wait_seconds=40.0)
    at_pos(F['blast_N3a']['pos'], 'take', 'take_iron_a', ('south',), item=None, count=None)
    go_pos(F['blast_N3b']['pos'], 'go_bN3b_2', ('south',))
    at_pos(F['blast_N3b']['pos'], 'take', 'take_iron_b', ('south',), item=None, count=None)
    at_pos(F['blast_N3b']['pos'], 'put', 'put_copper', ('south',), item='raw_copper', count=18)
    at_pos(F['blast_N3b']['pos'], 'put_fuel', 'fuel_bN3b_2', ('south',), item='coal', count=3)

    # 3b. S3: collect cooked_beef from smoker_S3 + craft iron_pickaxe & all iron deliverables right now!
    goto_wing('S3', 'craft_iron_tier')
    go_pos(F['smoker_S3']['pos'], 'go_smoker_S3_collect', ('north',))
    at_pos(F['smoker_S3']['pos'], 'take', 'take_cooked_beef', ('north',), item=None, count=None)
    go_pos(F['table_S3']['pos'], 'go_tS3_2', ('north', 'east', 'top'))
    at_pos(F['table_S3']['pos'], 'craft', 'craft_iron_pick', ('north', 'east', 'top'), item='iron_pickaxe', count=1)
    act('select', None, 'select_iron_pick', item='iron_pickaxe')
    at_pos(F['table_S3']['pos'], 'craft', 'craft_iron_chest', ('north', 'east', 'top'), item='iron_chestplate', count=1)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_compass', ('north', 'east', 'top'), item='compass', count=2)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_rail', ('north', 'east', 'top'), item='rail', count=16)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_piston', ('north', 'east', 'top'), item='piston', count=3)
    act('craft', None, 'craft_nuggets', item='iron_nugget', count=36)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_lantern', ('north', 'east', 'top'), item='lantern', count=4)

    # 3c. N4: Deep Quarry — mine 4 gold_ore + 5 diamond_ore using iron_pickaxe!
    goto_wing('N4', 'deep_quarry')
    for i in range(4):
        go_pos(O['gold_ore'][i], f'go_gold_{i}', ('south',), (RN[4],), allow_top=False)
        at_pos(O['gold_ore'][i], 'mine', f'mine_gold_{i}', ('south',))
    for i in range(5):
        go_pos(O['diamond_ore'][i], f'go_diamond_{i}', ('south',), (RN[4],), allow_top=False)
        at_pos(O['diamond_ore'][i], 'mine', f'mine_diamond_{i}', ('south',))

    # 3d. N3: start smelting 17 raw_gold in blast_N3a (85s) while we finish S1 & S2!
    goto_wing('N3', 'start_gold')
    floor(X0 + 30, Z0 + 3, 'aisle_N3_3')
    go_pos(F['blast_N3a']['pos'], 'go_bN3a_gold', ('south',))
    at_pos(F['blast_N3a']['pos'], 'put', 'put_gold', ('south',), item='raw_gold', count=17)
    at_pos(F['blast_N3a']['pos'], 'put_fuel', 'fuel_bN3a_gold', ('south',), item='coal', count=3)

    # 3e. S2: collect baked_potato from smoker_S2!
    goto_wing('S2', 'collect_potato')
    go_pos(F['smoker_S2']['pos'], 'go_smoker_S2_collect', ('north',))
    at_pos(F['smoker_S2']['pos'], 'take', 'take_baked_potato', ('north',), item=None, count=None)

    # 3f. S1: collect stone (from S1a) -> immediately re-load 6 stone into S1a for smooth_stone (60s)
    #         collect 12 brick (from S1b) -> immediately load 6 sand into S1b for glass (60s)!
    goto_wing('S1', 'kilns_wave2')
    go_pos(F['furnace_S1a']['pos'], 'go_fS1a_2', ('north',))
    at_pos(F['furnace_S1a']['pos'], 'take', 'take_stone', ('north',), item=None, count=None)
    at_pos(F['furnace_S1a']['pos'], 'put', 'put_stone_smooth', ('north',), item='stone', count=6)
    at_pos(F['furnace_S1a']['pos'], 'put_fuel', 'fuel_S1a_2', ('north',), item='coal', count=1)
    go_pos(F['furnace_S1b']['pos'], 'go_fS1b_2', ('north',))
    at_pos(F['furnace_S1b']['pos'], 'take', 'take_brick', ('north',), item=None, count=None)
    at_pos(F['furnace_S1b']['pos'], 'put', 'put_sand', ('north',), item='sand', count=6)
    at_pos(F['furnace_S1b']['pos'], 'put_fuel', 'fuel_S1b_2', ('north',), item='coal', count=1)

    # === PHASE 4: COLLECT WAVE 2 GOLD + COPPER + SMOOTH_STONE + GLASS & FINAL ASSEMBLY ===
    # 4a. N3: collect 18 copper_ingot (blast_N3b) & 17 gold_ingot (blast_N3a)
    goto_wing('N3', 'collect_gold_copper')
    floor(X0 + 30, Z0 + 3, 'aisle_N3_4')
    go_pos(F['blast_N3b']['pos'], 'go_bN3b_collect', ('south',))
    act('wait', None, 'wait_wave2_done', wait_seconds=65.0)
    at_pos(F['blast_N3b']['pos'], 'take', 'take_copper_ingot', ('south',), item=None, count=None)
    go_pos(F['blast_N3a']['pos'], 'go_bN3a_collect', ('south',))
    at_pos(F['blast_N3a']['pos'], 'take', 'take_gold_ingot', ('south',), item=None, count=None)

    # 4b. S1: collect 6 smooth_stone (S1a) & 6 glass (S1b)
    goto_wing('S1', 'collect_smooth_glass')
    go_pos(F['furnace_S1a']['pos'], 'go_fS1a_collect', ('north',))
    at_pos(F['furnace_S1a']['pos'], 'take', 'take_smooth_stone', ('north',), item=None, count=None)
    go_pos(F['furnace_S1b']['pos'], 'go_fS1b_collect', ('north',))
    at_pos(F['furnace_S1b']['pos'], 'take', 'take_glass', ('north',), item=None, count=None)

    # 4c. S3: Final Assembly! Craft bricks, glass_pane, copper_block, gold_block, golden_apple, diamond_sword, (NEG GATE), diamond_pickaxe!
    goto_wing('S3', 'final_assembly')
    go_pos(F['table_S3']['pos'], 'go_tS3_final', ('north', 'east', 'top'))
    act('craft', None, 'craft_bricks', item='bricks', count=3)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_glass_pane', ('north', 'east', 'top'), item='glass_pane', count=16)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_copper_block', ('north', 'east', 'top'), item='copper_block', count=2)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_gold_block', ('north', 'east', 'top'), item='gold_block', count=1)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_golden_apple', ('north', 'east', 'top'), item='golden_apple', count=1)
    at_pos(F['table_S3']['pos'], 'craft', 'craft_diamond_sword', ('north', 'east', 'top'), item='diamond_sword', count=1)

    # Negative Gate: before final diamond_pickaxe, evaluator MUST return False!
    neg_res = backend.evaluate()
    if neg_res.get('task_success'):
        raise RuntimeError(f"Negative gate failed: evaluator returned True before diamond_pickaxe: {neg_res}")
    print("NEGATIVE_GATE_PASS (before diamond_pickaxe -> False)", flush=True)

    at_pos(F['table_S3']['pos'], 'craft', 'craft_diamond_pick', ('north', 'east', 'top'), item='diamond_pickaxe', count=1)
    call('finish', {'outcome': 'achieved', 'reason': 'mega industrial complex reference complete'}, 'finish')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--task', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--gpu', type=int, default=2)
    a = ap.parse_args()
    task = json.loads(a.task.read_text())
    ref = task['reference']
    recorder = Recorder(a.out, {'backend': 'minecraft', 'reference_mode': 'mega_industrial', 'task': str(a.task)})
    backend = MinecraftBackend(a.task, a.out, gpu=a.gpu)
    backend.deadline = EpisodeDeadline()
    h = VisionHarness(backend, recorder, Budget(wall_seconds=None), profile='minimal', agent_step_limit=500)
    h.start_standalone_clock()
    checks = []
    try:
        run_mega(h, backend, ref, checks)
    finally:
        backend.close()
    run_data = json.loads((a.out / 'run.json').read_text())
    summary = {
        'mode': 'mega_industrial',
        'task_success': run_data.get('task_success'),
        'agent_steps': run_data.get('agent_steps'),
        'robot_time_seconds': run_data.get('robot_time_seconds'),
        'travel_distance_m': run_data.get('travel_distance_m'),
        'wall_seconds': run_data.get('wall_seconds'),
        'checks_total': len(checks),
        'checks_passed': sum(1 for c in checks if c['ok']),
        'goal_details': (run_data.get('evaluation') or {}).get('goal_details'),
    }
    (a.out / 'reference_summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print('REFERENCE_SUMMARY:', json.dumps(summary))
    if not summary['task_success']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
