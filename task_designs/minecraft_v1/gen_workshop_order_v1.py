"""Generate tasks/workshop_order_seed42_v1.json: the harder "big order" variant of the walled workshop (seed 42).

Same compound as workshop v2 (3x3 cells of 9x9 blocks in the sky, hall in the centre, four wings with their own
floors, no roof), but a ten-item order that needs about 35 smelting operations on four process stations of
different kinds, a two-stage chain, and 14 closed chests (4 decoys). Built on 2026-12-09 because on workshop v2 the
bare base arm of gpt-6.1-sol/medium was already within 10-25% of the reference optimum, the episodes stayed under the
60-step handoff, and no memory tool was used: nothing left for the harness to improve.

Planning structure (all of it ordinary Minecraft rules, nothing task-specific in the harness):
  stations   hall furnace F1 and south furnace F2 (10 s per item, anything), blast furnace in the west wing (5 s per
             item, ores only), smoker in the north wing (5 s per item, food only); each station smelts one input
             stack kind at a time and its result slot must be emptied before a different result can come out.
  chain      cobblestone -> stone -> smooth stone (two smelts, the stone must be taken out and put back in).
  fuel       coal is in the east wing: nothing can be smelted before a trip there.
  travel     materials sit in four wings; some needed items share a wing with decoys.
  length     reference ~70 actions; a model that opens chests to look will need about 100+, i.e. more than one
             60-step rolling handoff and close to gpt-6.1-sol's 272k context in a single session.
Paper schedule: one furnace in sequence ~35 x 10 s = 350 s of smelting; the two plain furnaces only ~180 s; all four
stations used by kind and interleaved ~90 s (iron+gold on the blast furnace, glass on F1, the stone chain on F2,
beef on the smoker).
Reference geometry is exported in the task file's private "reference" block (never shown to the model).
"""
import json
from pathlib import Path

X0, Z0, FLOOR = -60, -40, 119          # same compound as workshop v2: floor blocks at y=119, player stands at y=120
TOP = FLOOR + 5
SPAWN = (X0 + 15.5, FLOOR + 1, Z0 + 15.5)
Y = FLOOR + 1
VERSION = 2
# v2 (2026-12-09): the south-wing decoy gravel looked like the needed cobblestone in the chest screen (both grey stony
# icons, chest-screen check runs/ref_order_v1_chest_screens_r1) -> a perception trap; replaced by red bricks.
S2_DECOY = 'gravel' if VERSION == 1 else 'bricks'


def cmd_fill(a, b, block):
    return f'fill {a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]} {block}'


def chest(pos, facing, items):
    stacks = ','.join(f'{{Slot:{i}b,id:"minecraft:{name}",count:{n}}}' for i, (name, n) in enumerate(items))
    return f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:chest[facing={facing}]{{Items:[{stacks}]}}'


# name: (position, block, facing, items). Chests in a row are two blocks apart so no two merge into a double chest.
FURNITURE = {
    # hall
    'F1_hall_furnace': ((X0 + 18, Y, Z0 + 12), 'furnace', 'south', None),
    # west wing (dark deepslate tiles): ores + blast furnace
    'B_west_blast_furnace': ((X0 + 5, Y, Z0 + 11), 'blast_furnace', 'south', None),
    'chest_W1_raw_iron': ((X0 + 1, Y, Z0 + 12), 'chest', 'east', [('raw_iron', 6)]),
    'chest_W2_raw_copper': ((X0 + 1, Y, Z0 + 14), 'chest', 'east', [('raw_copper', 6)]),
    'chest_W3_raw_gold': ((X0 + 1, Y, Z0 + 16), 'chest', 'east', [('raw_gold', 4)]),
    'chest_W4_raw_iron': ((X0 + 1, Y, Z0 + 18), 'chest', 'east', [('raw_iron', 7)]),
    # east wing (bricks): fuel, redstone, wood
    'chest_E1_coal': ((X0 + 29, Y, Z0 + 12), 'chest', 'west', [('coal', 10)]),
    'chest_E2_wool': ((X0 + 29, Y, Z0 + 14), 'chest', 'west', [('white_wool', 6)]),
    'chest_E3_redstone': ((X0 + 29, Y, Z0 + 16), 'chest', 'west', [('redstone', 4)]),
    'chest_E4_oak_log': ((X0 + 29, Y, Z0 + 18), 'chest', 'west', [('oak_log', 2)]),
    # south wing (mossy cobblestone): building materials + second furnace
    'chest_S1_sand': ((X0 + 12, Y, Z0 + 29), 'chest', 'north', [('sand', 8)]),
    f'chest_S2_{S2_DECOY}': ((X0 + 14, Y, Z0 + 29), 'chest', 'north', [(S2_DECOY, 8)]),
    'chest_S3_cobblestone': ((X0 + 16, Y, Z0 + 29), 'chest', 'north', [('cobblestone', 8)]),
    'F2_south_furnace': ((X0 + 18, Y, Z0 + 29), 'furnace', 'north', None),
    # north wing (oak planks): food, crafting table, smoker
    'table_north': ((X0 + 15, Y, Z0 + 1), 'crafting_table', None, None),
    'chest_N1_wheat': ((X0 + 12, Y, Z0 + 1), 'chest', 'south', [('wheat', 6)]),
    'chest_N2_beef': ((X0 + 18, Y, Z0 + 1), 'chest', 'south', [('beef', 4)]),
    'chest_N3_apple': ((X0 + 11, Y, Z0 + 5), 'chest', 'east', [('apple', 3)]),
    'S_north_smoker': ((X0 + 19, Y, Z0 + 5), 'smoker', 'west', None),
}
ROOM_FLOORS = {(X0 + 11, Z0 + 1): 'oak_planks',          # N wing
               (X0 + 21, Z0 + 11): 'bricks',             # E wing
               (X0 + 11, Z0 + 21): 'mossy_cobblestone',  # S wing
               (X0 + 1, Z0 + 11): 'deepslate_tiles'}     # W wing
GOAL = [('iron_pickaxe', 1), ('bucket', 1), ('shears', 1), ('compass', 1), ('clock', 1), ('glass', 6),
        ('smooth_stone', 4), ('cooked_beef', 4), ('bread', 2), ('torch', 8)]


def build_commands():
    c = [f'forceload add {X0 - 4} {Z0 - 4} {X0 + 34} {Z0 + 34}',
         cmd_fill((X0 - 4, FLOOR - 1, Z0 - 4), (X0 + 34, FLOOR - 1, Z0 + 34), 'bedrock'),
         cmd_fill((X0 - 4, FLOOR, Z0 - 4), (X0 + 34, FLOOR, Z0 + 34), 'smooth_stone')]
    for i in range(4):
        c.append(cmd_fill((X0 + 10 * i, Y, Z0), (X0 + 10 * i, TOP, Z0 + 30), 'stone_bricks'))
        c.append(cmd_fill((X0, Y, Z0 + 10 * i), (X0 + 30, TOP, Z0 + 10 * i), 'stone_bricks'))
    doors = {'N': ((X0 + 14, Y, Z0 + 10), (X0 + 16, Y + 2, Z0 + 10)),
             'S': ((X0 + 14, Y, Z0 + 20), (X0 + 16, Y + 2, Z0 + 20)),
             'W': ((X0 + 10, Y, Z0 + 14), (X0 + 10, Y + 2, Z0 + 16)),
             'E': ((X0 + 20, Y, Z0 + 14), (X0 + 20, Y + 2, Z0 + 16))}
    for a, b in doors.values():
        c.append(cmd_fill(a, b, 'air'))
    for (x0, z0), block in ROOM_FLOORS.items():
        c.append(cmd_fill((x0, FLOOR, z0), (x0 + 8, FLOOR, z0 + 8), block))
    for name, (pos, block, facing, items) in FURNITURE.items():
        if block == 'chest':
            c.append(chest(pos, facing, items))
        else:
            state = f'[facing={facing}]' if facing else ''
            c.append(f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:{block}{state}')
    return c, doors


def main():
    build, doors = build_commands()
    task = {
        'task_id': f'mc_workshop_order_seed42_v{VERSION}',
        'public_instruction': ('Get these items into your inventory: 1 iron pickaxe, 1 bucket, 1 shears, 1 compass, '
                               '1 clock, 6 glass blocks, 4 smooth stone, 4 steaks (cooked beef), 2 bread and '
                               '8 torches.'),
        'public_context': [
            'You start in the central hall of a walled workshop. Four wings open off the hall, each with its own '
            'floor: north oak planks, east bricks, south mossy cobblestone, west dark deepslate tiles.',
            'The materials are stored in closed chests: the west wing keeps ores, the east wing fuel, redstone and '
            'wood, the south wing building materials, the north wing food.',
            'The workshop has two furnaces (in the hall and in the south wing), a blast furnace (west wing), a smoker '
            '(north wing) and a crafting table (north wing).'],
        'world': {
            'seed': 42, 'resolution': [960, 540], 'gui_scale': 2, 'warmup_ticks': 100,
            'initial_commands': [*build, f'tp @s {SPAWN[0]} {SPAWN[1]} {SPAWN[2]} 0 0', 'time set 1000',
                                 'gamerule doDaylightCycle false', 'gamerule doWeatherCycle false',
                                 'difficulty peaceful', 'gamerule doMobSpawning false',
                                 'gamerule announceAdvancements false', 'gamerule sendCommandFeedback false'],
        },
        'goal': {'all': [{'inventory_count_at_least': {'items': [f'minecraft:{item}'], 'count': n}}
                         for item, n in GOAL]},
        'reference': {'note': 'private: generator geometry for the reference flow and acceptance checks',
                      'spawn': SPAWN, 'doors': doors,
                      'furniture': {k: {'pos': v[0], 'block': v[1], 'facing': v[2], 'items': v[3]}
                                    for k, v in FURNITURE.items()}},
    }
    out = Path(__file__).with_name(f'workshop_order_seed42_v{VERSION}.json')
    if out.exists():
        raise SystemExit(f'{out} exists: inputs are append-only, bump VERSION')
    out.write_text(json.dumps(task, indent=1) + '\n')
    print(out, len(build), 'build commands')


if __name__ == '__main__':
    main()
