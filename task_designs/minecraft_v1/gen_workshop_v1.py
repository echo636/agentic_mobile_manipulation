"""Generate tasks/workshop_toolkit_seed42_v1.json: a walled 3x3-cell compound in the sky (seed 42).

Layout (cells 9x9 blocks, walls 1 block, floor = smooth stone on a bedrock slab, walls stone bricks 5 high, no roof):
  centre cell = hall with the spawn and furnace F1; four rooms N/E/S/W open to the hall through 3x3 doorways;
  the four corner cells are closed. Seven closed chests hold the materials and decoys; the content of a chest is
  only seen by opening it. Room W has a second furnace F2; room N has the crafting table.
Goal (inventory): iron pickaxe, bucket, 4 glass, 4 torches, 2 bread.
Material arithmetic: 6 raw iron -> 6 ingots (pickaxe 3 + bucket 3); 4 sand -> 4 glass; 6 wheat -> 2 bread;
2 oak logs -> 8 planks -> sticks (pickaxe 2 + torch 1); coal 4 = fuel (1 per 8 smelts) + 1 for the torches.
Smelting is 10 s per item: one furnace 100 s in sequence, two furnaces 60 s in parallel.
Reference geometry is exported in the task file's private "reference" block (never shown to the model).
"""
import json
from pathlib import Path

X0, Z0, FLOOR = -60, -40, 119          # floor blocks at y=119, the player stands at y=120
TOP = FLOOR + 5                         # walls y=120..124
SPAWN = (X0 + 15.5, FLOOR + 1, Z0 + 15.5)


def cmd_fill(a, b, block):
    return f'fill {a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]} {block}'


def chest(pos, facing, items):
    stacks = ','.join(f'{{Slot:{i}b,id:"minecraft:{name}",count:{n}}}' for i, (name, n) in enumerate(items))
    return f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:chest[facing={facing}]{{Items:[{stacks}]}}'


Y = FLOOR + 1
FURNITURE = {
    # name: (position, block / chest facing, items)
    'F1_hall_furnace': ((X0 + 18, Y, Z0 + 12), 'furnace', 'south', None),
    'F2_west_furnace': ((X0 + 5, Y, Z0 + 11), 'furnace', 'south', None),
    'table_north': ((X0 + 15, Y, Z0 + 1), 'crafting_table', None, None),
    'chest_W1_raw_iron': ((X0 + 1, Y, Z0 + 13), 'chest', 'east', [('raw_iron', 6)]),
    'chest_W2_cobblestone': ((X0 + 1, Y, Z0 + 17), 'chest', 'east', [('cobblestone', 16)]),
    'chest_E1_coal': ((X0 + 29, Y, Z0 + 13), 'chest', 'west', [('coal', 4)]),
    'chest_E2_wool': ((X0 + 29, Y, Z0 + 17), 'chest', 'west', [('white_wool', 6)]),
    'chest_S1_oak_log': ((X0 + 13, Y, Z0 + 29), 'chest', 'north', [('oak_log', 2)]),
    'chest_S2_sand': ((X0 + 17, Y, Z0 + 29), 'chest', 'north', [('sand', 4)]),
    'chest_N1_wheat': ((X0 + 12, Y, Z0 + 1), 'chest', 'south', [('wheat', 6)]),
    'chest_N2_apple': ((X0 + 18, Y, Z0 + 1), 'chest', 'south', [('apple', 3)]),
}


VERSION = 2
ROOM_FLOORS = {(X0 + 11, Z0 + 1): 'oak_planks',          # N room (crafting table)
               (X0 + 21, Z0 + 11): 'bricks',             # E room
               (X0 + 11, Z0 + 21): 'mossy_cobblestone',  # S room
               (X0 + 1, Z0 + 11): 'deepslate_tiles'}     # W room (second furnace)


def build_commands():
    # The sky above y=119 is empty here: a clearing fill fails with "No blocks were filled" (build check v1).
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
    if VERSION >= 2:
        # v2: each room has its own floor so rooms can be told apart in RGB (v1 build check: all four rooms looked
        # identical through the doorways; the task should be lost on planning, not on recognising rooms).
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
        'task_id': f'mc_workshop_toolkit_seed42_v{VERSION}',
        'public_instruction': ('Get these items into your inventory: 1 iron pickaxe, 1 bucket, 4 glass blocks, '
                               '4 torches and 2 bread.'),
        'public_context': ['You start in the central hall of a walled workshop. Four rooms open off the hall; the '
                           'materials are stored in closed chests in those rooms. The workshop has furnaces and a '
                           'crafting table.'],
        'world': {
            'seed': 42, 'resolution': [960, 540], 'gui_scale': 2, 'warmup_ticks': 100,
            'initial_commands': [*build, f'tp @s {SPAWN[0]} {SPAWN[1]} {SPAWN[2]} 0 0', 'time set 1000',
                                 'gamerule doDaylightCycle false', 'gamerule doWeatherCycle false',
                                 'difficulty peaceful', 'gamerule doMobSpawning false',
                                 'gamerule announceAdvancements false', 'gamerule sendCommandFeedback false'],
        },
        'goal': {'all': [
            {'inventory_count_at_least': {'items': ['minecraft:iron_pickaxe'], 'count': 1}},
            {'inventory_count_at_least': {'items': ['minecraft:bucket'], 'count': 1}},
            {'inventory_count_at_least': {'items': ['minecraft:glass'], 'count': 4}},
            {'inventory_count_at_least': {'items': ['minecraft:torch'], 'count': 4}},
            {'inventory_count_at_least': {'items': ['minecraft:bread'], 'count': 2}},
        ]},
        'reference': {'note': 'private: generator geometry for the reference flow and acceptance checks',
                      'spawn': SPAWN, 'doors': doors,
                      'furniture': {k: {'pos': v[0], 'block': v[1], 'facing': v[2], 'items': v[3]}
                                    for k, v in FURNITURE.items()}},
    }
    out = Path(__file__).with_name(f'workshop_toolkit_seed42_v{VERSION}.json')
    if out.exists():
        raise SystemExit(f'{out} exists: inputs are append-only, bump VERSION')
    out.write_text(json.dumps(task, indent=1) + '\n')
    print(out, len(build), 'build commands')


if __name__ == '__main__':
    main()
