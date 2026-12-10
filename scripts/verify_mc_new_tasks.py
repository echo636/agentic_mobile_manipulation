"""Gate-4 pixel-interface reference flows & negative counterexample checks for the two new MC tasks:
  - tasks/quarry_progression_seed42_v1.json (--mode quarry)
  - tasks/factory_supply_chain_seed42_v1.json (--mode factory)

Run via:
  scripts/run_mc_tool.sh $PWD/scripts/verify_new_tasks.py --mode quarry --task tasks/quarry_progression_seed42_v1.json --out runs/ref_quarry_v1_r1 --gpu 1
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
            # Face must point toward player's eye (prevents clicking occluded back/top faces)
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
        print(f"[{n[0]:02d}] {tag}: ok={r.get('ok')} err={err} msg={str(msg)[:90]}", flush=True)
        if not r.get('ok'):
            raise RuntimeError(f"Step {n[0]} ({tag}) failed: {err} {msg}")
        return r

    def act(primitive, target, tag, **kw):
        args = {'primitive': primitive, 'target': target, 'revision': h.revision,
                'wait_seconds': None, 'item': None, 'count': None}
        args.update(kw)
        return call('act', args, tag)

    def floor(x, z, tag):
        hit = aim_block(h, backend, (x, 119, z), ('top',))
        if hit is None:
            raise RuntimeError(f'floor ({x},{z}) not visible for {tag}')
        return act('navigate_to', {'image_ref': hit[0], 'point': hit[1]}, tag)

    def go_pos(pos, tag, faces=('south', 'north', 'east', 'west', 'top'), waypoints=()):
        for wx, wz in waypoints:
            p = backend.session.hud()['pos']
            if math.hypot(p[0] - (wx + 0.5), p[2] - (wz + 0.5)) > 3.5:
                floor(wx, wz, f'hop_{wx}_{wz}_{tag}')
        hit = aim_block(h, backend, pos, faces)
        if hit is None:
            raise RuntimeError(f'{tag} at {pos} not visible after waypoints')
        return act('navigate_to', {'image_ref': hit[0], 'point': hit[1]}, tag)

    def at_pos(pos, primitive, tag, faces=('south', 'north', 'east', 'west', 'top'), **kw):
        hit = aim_block(h, backend, pos, faces)
        if hit is None:
            raise RuntimeError(f'{tag} at {pos} not visible')
        try:
            return act(primitive, {'image_ref': hit[0], 'point': hit[1]}, tag, **kw)
        except RuntimeError as exc:
            if 'mc_out_of_reach' not in str(exc):
                raise
            go_pos(pos, f'approach_{tag}', faces)
            hit2 = aim_block(h, backend, pos, faces)
            if hit2 is None:
                raise RuntimeError(f'{tag} at {pos} not visible after approach')
            return act(primitive, {'image_ref': hit2[0], 'point': hit2[1]}, f'{tag}_retry', **kw)

    return call, act, floor, go_pos, at_pos


def run_quarry(h, backend, ref, checks):
    call, act, floor, go_pos, at_pos = make_helpers(h, backend, checks)
    F = ref['furniture']
    O = ref['ore_veins']
    # Door centers: N(-45,-30), S(-45,-20), W(-50,-25), E(-40,-25); Hall center(-45,-25)
    HALL = (-45, -25)
    DN, DS, DW, DE = (-45, -30), (-45, -20), (-50, -25), (-40, -25)
    CN, CS, CW, CE = (-45, -34), (-45, -17), (-53, -25), (-37, -25)

    call('initialize', {}, 'init')

    # 1. North wing: chop 3 oak logs (12 planks -> 12 sticks + wooden_pickaxe) + grab apple
    floor(*DN, 'enter_N')
    go_pos(O['oak_log'][0], 'go_oak_0', ('south', 'west', 'east'))
    at_pos(O['oak_log'][0], 'mine', 'mine_oak_0', ('south', 'west', 'east'))
    at_pos(O['oak_log'][1], 'mine', 'mine_oak_1', ('south', 'west', 'east'))
    go_pos(O['oak_log'][2], 'go_oak_2', ('south', 'west', 'east'))
    at_pos(O['oak_log'][2], 'mine', 'mine_oak_2', ('south', 'west', 'east'))
    go_pos(F['chest_N1_apple']['pos'], 'go_apple_chest', ('south',), (CN,))
    at_pos(F['chest_N1_apple']['pos'], 'take', 'take_apple', ('south',), item='apple', count=1)

    # 2. Hall crafting table: wooden_pickaxe (need 9 sticks total: 4 pickaxes x2 + 1 sword x1)
    floor(*DN, 'exit_N')
    go_pos(F['table_hall']['pos'], 'go_table_1', ('south', 'east', 'top'), (HALL,))
    act('craft', None, 'craft_planks', item='oak_planks', count=12)
    act('craft', None, 'craft_sticks', item='stick', count=12)
    at_pos(F['table_hall']['pos'], 'craft', 'craft_wood_pick', ('south', 'east', 'top'), item='wooden_pickaxe', count=1)
    act('select', None, 'select_wood_pick', item='wooden_pickaxe')

    # 3. East wing: mine 3 stone + 2 coal_ore (all exposed on west face)
    floor(*DE, 'enter_E')
    go_pos(O['stone'][0], 'go_stone', ('west',), (CE,))
    for i in range(3):
        go_pos(O['stone'][i], f'go_stone_{i}', ('west',))
        at_pos(O['stone'][i], 'mine', f'mine_stone_{i}', ('west',))
    go_pos(O['coal_ore'][0], 'go_coal', ('west',), (CE,))
    for i in range(2):
        go_pos(O['coal_ore'][i], f'go_coal_{i}', ('west',))
        at_pos(O['coal_ore'][i], 'mine', f'mine_coal_{i}', ('west',))

    # 4. Hall: craft stone_pickaxe & equip
    floor(*DE, 'exit_E')
    go_pos(F['table_hall']['pos'], 'go_table_2', ('south', 'east'), (HALL,))
    at_pos(F['table_hall']['pos'], 'craft', 'craft_stone_pick', ('south', 'east'), item='stone_pickaxe', count=1)
    act('select', None, 'select_stone_pick', item='stone_pickaxe')

    # 5. South wing: mine 6 iron_ore (3 for iron_pickaxe + 3 for bucket)
    floor(*DS, 'enter_S')
    floor(*CS, 'center_S')
    for i in range(6):
        if aim_block(h, backend, O['iron_ore'][i], ('north',)) is None:
            floor(*CS, f'stepback_S_{i}')
        go_pos(O['iron_ore'][i], f'go_iron_{i}', ('north',))
        at_pos(O['iron_ore'][i], 'mine', f'mine_iron_{i}', ('north',))

    # 6. Hall blast furnace: smelt 6 raw_iron (30 s)
    floor(*DS, 'exit_S')
    go_pos(F['blast_hall']['pos'], 'go_blast_iron', ('south', 'west'), (HALL,))
    at_pos(F['blast_hall']['pos'], 'put', 'put_raw_iron', ('south', 'west'), item='raw_iron', count=6)
    at_pos(F['blast_hall']['pos'], 'put_fuel', 'fuel_blast_1', ('south', 'west'), item='coal', count=1)
    act('wait', None, 'wait_iron', wait_seconds=33.0)
    at_pos(F['blast_hall']['pos'], 'take', 'take_iron', ('south', 'west'), item=None, count=None)

    # 7. Craft iron_pickaxe & bucket, equip iron_pickaxe
    go_pos(F['table_hall']['pos'], 'go_table_3', ('south', 'east'), (HALL,))
    at_pos(F['table_hall']['pos'], 'craft', 'craft_iron_pick', ('south', 'east'), item='iron_pickaxe', count=1)
    at_pos(F['table_hall']['pos'], 'craft', 'craft_bucket', ('south', 'east'), item='bucket', count=1)
    act('select', None, 'select_iron_pick', item='iron_pickaxe')

    # 8. West wing: mine 8 gold_ore + 5 diamond_ore (exposed on east face)
    floor(*DW, 'enter_W')
    floor(*CW, 'center_W')
    for i in range(8):
        if aim_block(h, backend, O['gold_ore'][i], ('east',)) is None:
            floor(*DW, f'stepback_Wg_{i}')
        go_pos(O['gold_ore'][i], f'go_gold_{i}', ('east',))
        at_pos(O['gold_ore'][i], 'mine', f'mine_gold_{i}', ('east',))
    for i in range(5):
        if aim_block(h, backend, O['diamond_ore'][i], ('east',)) is None:
            floor(*DW, f'stepback_Wd_{i}')
        go_pos(O['diamond_ore'][i], f'go_diamond_{i}', ('east',))
        at_pos(O['diamond_ore'][i], 'mine', f'mine_diamond_{i}', ('east',))

    # 9. Hall: smelt 8 raw_gold on blast furnace (40 s), craft diamond_pickaxe & diamond_sword while smelting!
    floor(*DW, 'exit_W')
    go_pos(F['blast_hall']['pos'], 'go_blast_gold', ('south', 'west'), (HALL,))
    at_pos(F['blast_hall']['pos'], 'put', 'put_raw_gold', ('south', 'west'), item='raw_gold', count=8)
    at_pos(F['blast_hall']['pos'], 'put_fuel', 'fuel_blast_2', ('south', 'west'), item='coal', count=1)
    go_pos(F['table_hall']['pos'], 'go_table_4', ('south', 'east', 'top'), (HALL,))
    at_pos(F['table_hall']['pos'], 'craft', 'craft_diamond_pick', ('south', 'east', 'top'), item='diamond_pickaxe', count=1)
    at_pos(F['table_hall']['pos'], 'craft', 'craft_diamond_sword', ('south', 'east', 'top'), item='diamond_sword', count=1)

    # Negative check before golden_apple: evaluator must say False!
    neg_res = backend.evaluate()
    if neg_res.get('task_success'):
        raise RuntimeError(f"Negative gate failed: evaluator returned True before golden_apple: {neg_res}")
    print("NEGATIVE_GATE_PASS (before golden_apple -> False)", flush=True)

    go_pos(F['blast_hall']['pos'], 'go_blast_collect_gold', ('south', 'west'), (HALL,))
    act('wait', None, 'wait_gold', wait_seconds=38.0)
    at_pos(F['blast_hall']['pos'], 'take', 'take_gold', ('south', 'west'), item=None, count=None)
    go_pos(F['table_hall']['pos'], 'go_table_5', ('south', 'east', 'top'), (HALL,))
    at_pos(F['table_hall']['pos'], 'craft', 'craft_golden_apple', ('south', 'east', 'top'), item='golden_apple', count=1)
    call('finish', {'outcome': 'achieved', 'reason': 'quarry reference complete'}, 'finish')


def run_factory(h, backend, ref, checks):
    call, act, floor, go_pos, at_pos = make_helpers(h, backend, checks)
    F = ref['furniture']
    # X0=-70, Z0=-40; Corridor z=-27 (-29..-25), room door x centers: W=-64, C=-52, E=-40
    # North door z=-30, South door z=-24
    CW, CC, CE = (-64, -27), (-52, -27), (-40, -27)
    DNW, DNC, DNE = (-64, -30), (-52, -30), (-40, -30)
    DSW, DSC, DSE = (-64, -24), (-52, -24), (-40, -24)
    RNW, RNC, RNE = (-64, -35), (-52, -35), (-40, -35)
    RSW, RSC = (-64, -20), (-52, -20)

    call('initialize', {}, 'init')

    # 1. NC (bricks): coal, raw_iron, raw_gold -> start blast_NC with 10 raw_iron (50 s)
    floor(*DNC, 'enter_NC')
    go_pos(F['chest_NC1_coal']['pos'], 'go_coal', ('south',), (RNC,))
    at_pos(F['chest_NC1_coal']['pos'], 'take', 'take_coal', ('south',), item='coal', count=12)
    go_pos(F['chest_NC2_raw_iron']['pos'], 'go_iron_c', ('south',), (RNC,))
    at_pos(F['chest_NC2_raw_iron']['pos'], 'take', 'take_iron', ('south',), item='raw_iron', count=10)
    go_pos(F['chest_NC3_raw_gold']['pos'], 'go_gold_c', ('east',), (RNC,))
    at_pos(F['chest_NC3_raw_gold']['pos'], 'take', 'take_gold', ('east',), item='raw_gold', count=9)
    go_pos(F['blast_NC']['pos'], 'go_blast_1', ('south',), (RNC,))
    at_pos(F['blast_NC']['pos'], 'put', 'put_iron_blast', ('south',), item='raw_iron', count=10)
    at_pos(F['blast_NC']['pos'], 'put_fuel', 'fuel_blast_1', ('south',), item='coal', count=2)

    # 2. SC (sandstone): potato, wheat, egg, milk_bucket x3 -> start smoker_SC with 4 potato (20 s)
    floor(*DNC, 'exit_NC'); floor(*CC, 'corridor_C'); floor(*DSC, 'enter_SC')
    go_pos(F['chest_SC2_potato']['pos'], 'go_potato', ('north',), (RSC,))
    at_pos(F['chest_SC2_potato']['pos'], 'take', 'take_potato', ('north',), item='potato', count=4)
    go_pos(F['smoker_SC']['pos'], 'go_smoker', ('north',), (RSC,))
    at_pos(F['smoker_SC']['pos'], 'put', 'put_potato', ('north',), item='potato', count=4)
    at_pos(F['smoker_SC']['pos'], 'put_fuel', 'fuel_smoker', ('north',), item='coal', count=1)
    go_pos(F['chest_SC1_wheat']['pos'], 'go_wheat', ('north',), (RSC,))
    at_pos(F['chest_SC1_wheat']['pos'], 'take', 'take_wheat', ('north',), item='wheat', count=3)
    go_pos(F['chest_SC3_egg']['pos'], 'go_egg', ('east',), (RSC,))
    at_pos(F['chest_SC3_egg']['pos'], 'take', 'take_egg', ('east',), item='egg', count=1)
    go_pos(F['chest_SC4_milk']['pos'], 'go_milk', ('west',), (RSC,))
    at_pos(F['chest_SC4_milk']['pos'], 'take', 'take_milk', ('west',), item='milk_bucket', count=3)

    # 3. SW (mossy_cobblestone): cobblestone x19, sand x6 -> start furnace_SW with 6 sand (60 s)
    floor(*DSC, 'exit_SC'); floor(*CC, 'corridor_C_sc'); floor(*CW, 'corridor_W'); floor(*DSW, 'enter_SW')
    go_pos(F['chest_SW1_cobblestone']['pos'], 'go_cobble', ('east',), (RSW,))
    at_pos(F['chest_SW1_cobblestone']['pos'], 'take', 'take_cobble', ('east',), item='cobblestone', count=19)
    go_pos(F['chest_SW2_sand']['pos'], 'go_sand', ('east',), (RSW,))
    at_pos(F['chest_SW2_sand']['pos'], 'take', 'take_sand', ('east',), item='sand', count=6)
    go_pos(F['furnace_SW']['pos'], 'go_fSW', ('north',), (RSW,))
    at_pos(F['furnace_SW']['pos'], 'put', 'put_sand', ('north',), item='sand', count=6)
    at_pos(F['furnace_SW']['pos'], 'put_fuel', 'fuel_fSW', ('north',), item='coal', count=1)

    # 4. NE (quartz): redstone x3, string x3 -> start furnace_NE with 4 cobblestone (40 s)
    floor(*DSW, 'exit_SW'); floor(*CW, 'corridor_W_sw'); floor(*CC, 'corridor_C2'); floor(*CE, 'corridor_E'); floor(*DNE, 'enter_NE')
    go_pos(F['chest_NE1_redstone']['pos'], 'go_redstone', ('west',), (RNE,))
    at_pos(F['chest_NE1_redstone']['pos'], 'take', 'take_redstone', ('west',), item='redstone', count=3)
    go_pos(F['chest_NE2_string']['pos'], 'go_string', ('west',), (RNE,))
    at_pos(F['chest_NE2_string']['pos'], 'take', 'take_string', ('west',), item='string', count=3)
    go_pos(F['furnace_NE']['pos'], 'go_fNE', ('south',), (RNE,))
    at_pos(F['furnace_NE']['pos'], 'put', 'put_cobble', ('south',), item='cobblestone', count=4)
    at_pos(F['furnace_NE']['pos'], 'put_fuel', 'fuel_fNE', ('south',), item='coal', count=1)

    # 5. NW (oak_planks): oak_log x5, sugar_cane x11, leather x3 + craft non-metal items
    floor(*DNE, 'exit_NE'); floor(*CE, 'corridor_E_ne'); floor(*CC, 'corridor_C3'); floor(*CW, 'corridor_W2'); floor(*DNW, 'enter_NW')
    go_pos(F['chest_NW1_oak_log']['pos'], 'go_log', ('east',), (RNW,))
    at_pos(F['chest_NW1_oak_log']['pos'], 'take', 'take_log', ('east',), item='oak_log', count=5)
    go_pos(F['chest_NW2_sugar_cane']['pos'], 'go_cane', ('east',), (RNW,))
    at_pos(F['chest_NW2_sugar_cane']['pos'], 'take', 'take_cane', ('east',), item='sugar_cane', count=11)
    go_pos(F['chest_NW3_leather']['pos'], 'go_leather', ('east',), (RNW,))
    at_pos(F['chest_NW3_leather']['pos'], 'take', 'take_leather', ('east',), item='leather', count=3)
    go_pos(F['table_NW']['pos'], 'go_table_NW1', ('south', 'east', 'top'), (RNW,))
    act('craft', None, 'craft_planks', item='oak_planks', count=20)
    act('craft', None, 'craft_sticks', item='stick', count=8)
    act('craft', None, 'craft_sugar', item='sugar', count=2)
    act('craft', None, 'craft_torch', item='torch', count=4)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_paper', ('south', 'east', 'top'), item='paper', count=9)
    act('craft', None, 'craft_book', item='book', count=3)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_bookshelf', ('south', 'east', 'top'), item='bookshelf', count=1)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_cake', ('south', 'east', 'top'), item='cake', count=1)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_bow', ('south', 'east', 'top'), item='bow', count=1)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_dispenser', ('south', 'east', 'top'), item='dispenser', count=1)

    # 6. Collect iron from NC & start smelting 9 raw_gold (45 s)
    floor(*DNW, 'exit_NW'); floor(*CW, 'corridor_W_nw'); floor(*CC, 'corridor_C4'); floor(*DNC, 'enter_NC2')
    go_pos(F['blast_NC']['pos'], 'go_blast_2', ('south',), (RNC,))
    act('wait', None, 'wait_iron_finish', wait_seconds=25.0)
    at_pos(F['blast_NC']['pos'], 'take', 'take_iron_ingot', ('south',), item=None, count=None)
    at_pos(F['blast_NC']['pos'], 'put', 'put_gold_blast', ('south',), item='raw_gold', count=9)
    at_pos(F['blast_NC']['pos'], 'put_fuel', 'fuel_blast_2', ('south',), item='coal', count=2)

    # 7. Collect baked_potato (SC), glass (SW), stone (NE) while gold smelts!
    floor(*DNC, 'exit_NC2'); floor(*CC, 'corridor_C_nc2'); floor(*DSC, 'enter_SC2')
    go_pos(F['smoker_SC']['pos'], 'go_smoker_collect', ('north',), (RSC,))
    at_pos(F['smoker_SC']['pos'], 'take', 'take_baked_potato', ('north',), item=None, count=None)
    floor(*DSC, 'exit_SC2'); floor(*CC, 'corridor_C_sc2'); floor(*CW, 'corridor_W3'); floor(*DSW, 'enter_SW2')
    go_pos(F['furnace_SW']['pos'], 'go_fSW_collect', ('north',), (RSW,))
    at_pos(F['furnace_SW']['pos'], 'take', 'take_glass', ('north',), item=None, count=None)
    floor(*DSW, 'exit_SW2'); floor(*CW, 'corridor_W_sw2'); floor(*CC, 'corridor_C5'); floor(*CE, 'corridor_E2'); floor(*DNE, 'enter_NE2')
    go_pos(F['furnace_NE']['pos'], 'go_fNE_collect', ('south',), (RNE,))
    at_pos(F['furnace_NE']['pos'], 'take', 'take_stone', ('south',), item=None, count=None)

    # 8. Collect gold from NC, then craft all remaining items at table_NW!
    floor(*DNE, 'exit_NE2'); floor(*CE, 'corridor_E_ne2'); floor(*CC, 'corridor_C6'); floor(*DNC, 'enter_NC3')
    go_pos(F['blast_NC']['pos'], 'go_blast_collect_gold', ('south',), (RNC,))
    act('wait', None, 'wait_gold_finish', wait_seconds=25.0)
    at_pos(F['blast_NC']['pos'], 'take', 'take_gold_ingot', ('south',), item=None, count=None)

    floor(*DNC, 'exit_NC3'); floor(*CC, 'corridor_C_nc3'); floor(*CW, 'corridor_W4'); floor(*DNW, 'enter_NW2')
    go_pos(F['table_NW']['pos'], 'go_table_NW2', ('south', 'east', 'top'), (RNW,))
    at_pos(F['table_NW']['pos'], 'craft', 'craft_piston', ('south', 'east', 'top'), item='piston', count=2)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_rail', ('south', 'east', 'top'), item='rail', count=16)
    act('craft', None, 'craft_nuggets', item='iron_nugget', count=18)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_lantern', ('south', 'east', 'top'), item='lantern', count=2)
    at_pos(F['table_NW']['pos'], 'craft', 'craft_glass_pane', ('south', 'east', 'top'), item='glass_pane', count=16)
    act('craft', None, 'craft_stone_bricks', item='stone_bricks', count=4)

    # Negative check before gold_block: evaluator must say False!
    neg_res = backend.evaluate()
    if neg_res.get('task_success'):
        raise RuntimeError(f"Negative gate failed: evaluator returned True before gold_block: {neg_res}")
    print("NEGATIVE_GATE_PASS (before gold_block -> False)", flush=True)

    at_pos(F['table_NW']['pos'], 'craft', 'craft_gold_block', ('south', 'east', 'top'), item='gold_block', count=1)
    call('finish', {'outcome': 'achieved', 'reason': 'factory reference complete'}, 'finish')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=('quarry', 'factory'), required=True)
    ap.add_argument('--task', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--gpu', type=int, default=1)
    a = ap.parse_args()
    task = json.loads(a.task.read_text())
    ref = task['reference']
    recorder = Recorder(a.out, {'backend': 'minecraft', 'reference_mode': a.mode, 'task': str(a.task)})
    backend = MinecraftBackend(a.task, a.out, gpu=a.gpu)
    backend.deadline = EpisodeDeadline()
    h = VisionHarness(backend, recorder, Budget(wall_seconds=None), profile='minimal', agent_step_limit=400)
    h.start_standalone_clock()
    checks = []
    try:
        if a.mode == 'quarry':
            run_quarry(h, backend, ref, checks)
        else:
            run_factory(h, backend, ref, checks)
    finally:
        backend.close()
    run_data = json.loads((a.out / 'run.json').read_text())
    summary = {
        'mode': a.mode,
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
