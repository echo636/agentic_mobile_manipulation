"""Generate tasks/factory_supply_chain_seed42_v1.json: 6-wing corridor factory with deep multi-tier crafting & 4-station smelting.

Distinct embodied planning mode from workshop/order:
  - Different spatial topology: 2x3 six-wing factory connected by a 36-block central east-west corridor (longer A* travel,
    6 color-coded wings, 16 chests including 4 decoys).
  - Deep 3-4 level crafting dependency trees across mechanical, redstone, agricultural, and architectural recipes:
      oak_log -> planks -> sticks / pistons / bookshelf
      sugar_cane -> paper -> book -> bookshelf  AND  sugar_cane -> sugar -> cake
      raw_iron -> iron_ingot -> iron_nugget -> lantern  AND  piston  AND  rail
      cobblestone -> stone -> stone_bricks  AND  piston  AND  dispenser
      string + stick -> bow -> dispenser
      milk_bucket (x3) + sugar + egg + wheat -> cake
      sand -> glass -> glass_pane
      potato -> baked_potato (smoker)
      raw_gold -> gold_ingot -> gold_block (blast furnace)
  - Parallel scheduling across 4 heterogeneous smelting stations (blast furnace, smoker, 2 furnaces) + 2 crafting tables.
"""
import json
from pathlib import Path

X0, Z0, FLOOR = -70, -40, 119
Y = FLOOR + 1
TOP = FLOOR + 5
# Central corridor runs x in [X0+1 .. X0+35], z in [Z0+11 .. Z0+15]
SPAWN = (X0 + 18.5, Y, Z0 + 13.5)
VERSION = 2


def cmd_fill(a, b, block):
    return f'fill {a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]} {block}'


def chest(pos, facing, items):
    stacks = ','.join(f'{{Slot:{i}b,id:"minecraft:{name}",count:{n}}}' for i, (name, n) in enumerate(items))
    return f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:chest[facing={facing}]{{Items:[{stacks}]}}'


# Six 11x9 rooms:
#   North row z in [Z0+1 .. Z0+9]: NW x=[X0+1..X0+11], NC x=[X0+13..X0+23], NE x=[X0+25..X0+35]
#   Corridor  z in [Z0+11 .. Z0+15]: x=[X0+1..X0+35]
#   South row z in [Z0+17 .. Z0+25]: SW x=[X0+1..X0+11], SC x=[X0+13..X0+23], SE x=[X0+25..X0+35]
FURNITURE = {
    # NW (oak_planks): Lumber & Paper + Crafting Table 1
    'table_NW': ((X0 + 6, Y, Z0 + 2), 'crafting_table', None, None),
    'chest_NW1_oak_log': ((X0 + 2, Y, Z0 + 2), 'chest', 'east', [('oak_log', 8)]),
    'chest_NW2_sugar_cane': ((X0 + 2, Y, Z0 + 5), 'chest', 'east', [('sugar_cane', 18)]),
    'chest_NW3_leather': ((X0 + 2, Y, Z0 + 8), 'chest', 'east', [('leather', 4)]),

    # NC (bricks): Fuel & Metals + Blast Furnace
    'blast_NC': ((X0 + 18, Y, Z0 + 2), 'blast_furnace', 'south', None),
    'chest_NC1_coal': ((X0 + 15, Y, Z0 + 2), 'chest', 'south', [('coal', 12)]),
    'chest_NC2_raw_iron': ((X0 + 21, Y, Z0 + 2), 'chest', 'south', [('raw_iron', 14)]),
    'chest_NC3_raw_gold': ((X0 + 14, Y, Z0 + 6), 'chest', 'east', [('raw_gold', 10)]),

    # NE (quartz_block): Redstone & Mechanisms + Furnace 1
    'furnace_NE': ((X0 + 30, Y, Z0 + 2), 'furnace', 'south', None),
    'chest_NE1_redstone': ((X0 + 34, Y, Z0 + 2), 'chest', 'west', [('redstone', 6)]),
    'chest_NE2_string': ((X0 + 34, Y, Z0 + 5), 'chest', 'west', [('string', 4)]),
    'chest_NE3_feather': ((X0 + 34, Y, Z0 + 8), 'chest', 'west', [('feather', 6)]),  # decoy

    # SW (mossy_cobblestone): Stone & Glass + Furnace 2
    'furnace_SW': ((X0 + 6, Y, Z0 + 24), 'furnace', 'north', None),
    'chest_SW1_cobblestone': ((X0 + 2, Y, Z0 + 24), 'chest', 'east', [('cobblestone', 24)]),
    'chest_SW2_sand': ((X0 + 2, Y, Z0 + 21), 'chest', 'east', [('sand', 8)]),
    'chest_SW3_bricks': ((X0 + 2, Y, Z0 + 18), 'chest', 'east', [('bricks', 8)]),  # decoy

    # SC (sandstone): Kitchen & Farm + Smoker
    'smoker_SC': ((X0 + 18, Y, Z0 + 24), 'smoker', 'north', None),
    'chest_SC1_wheat': ((X0 + 15, Y, Z0 + 24), 'chest', 'north', [('wheat', 6)]),
    'chest_SC2_potato': ((X0 + 21, Y, Z0 + 24), 'chest', 'north', [('potato', 4)]),
    'chest_SC3_egg': ((X0 + 14, Y, Z0 + 20), 'chest', 'east', [('egg', 2)]),
    'chest_SC4_milk': ((X0 + 22, Y, Z0 + 20), 'chest', 'west', [('milk_bucket', 1), ('milk_bucket', 1), ('milk_bucket', 1)]),

    # SE (deepslate_tiles): Secondary Workshop & Decoy Storage + Crafting Table 2
    'table_SE': ((X0 + 30, Y, Z0 + 24), 'crafting_table', None, None),
    'chest_SE1_wool': ((X0 + 34, Y, Z0 + 24), 'chest', 'west', [('white_wool', 6)]),  # decoy
    'chest_SE2_apple': ((X0 + 34, Y, Z0 + 20), 'chest', 'west', [('apple', 4)]),      # decoy
}

ROOMS = {
    'NW': ((X0 + 1, Z0 + 1), (X0 + 11, Z0 + 9), 'oak_planks'),
    'NC': ((X0 + 13, Z0 + 1), (X0 + 23, Z0 + 9), 'bricks'),
    'NE': ((X0 + 25, Z0 + 1), (X0 + 35, Z0 + 9), 'quartz_block'),
    'SW': ((X0 + 1, Z0 + 17), (X0 + 11, Z0 + 25), 'mossy_cobblestone'),
    'SC': ((X0 + 13, Z0 + 17), (X0 + 23, Z0 + 25), 'sandstone'),
    'SE': ((X0 + 25, Z0 + 17), (X0 + 35, Z0 + 25), 'deepslate_tiles'),
}

GOAL = [
    ('piston', 2),
    ('dispenser', 1),
    ('rail', 16),
    ('lantern', 2),
    ('cake', 1),
    ('bookshelf', 1),
    ('glass_pane', 16),
    ('baked_potato', 4),
    ('stone_bricks', 4),
    ('gold_block', 1),
]


def build_commands():
    c = [
        f'forceload add {X0 - 4} {Z0 - 4} {X0 + 40} {Z0 + 30}',
        cmd_fill((X0 - 4, FLOOR - 1, Z0 - 4), (X0 + 40, FLOOR - 1, Z0 + 30), 'bedrock'),
        cmd_fill((X0 - 4, FLOOR, Z0 - 4), (X0 + 40, FLOOR, Z0 + 30), 'smooth_stone'),
        # Perimeter walls
        cmd_fill((X0, Y, Z0), (X0 + 36, TOP, Z0), 'stone_bricks'),
        cmd_fill((X0, Y, Z0 + 26), (X0 + 36, TOP, Z0 + 26), 'stone_bricks'),
        cmd_fill((X0, Y, Z0), (X0, TOP, Z0 + 26), 'stone_bricks'),
        cmd_fill((X0 + 36, Y, Z0), (X0 + 36, TOP, Z0 + 26), 'stone_bricks'),
        # Corridor north & south walls
        cmd_fill((X0, Y, Z0 + 10), (X0 + 36, TOP, Z0 + 10), 'stone_bricks'),
        cmd_fill((X0, Y, Z0 + 16), (X0 + 36, TOP, Z0 + 16), 'stone_bricks'),
        # Internal room dividers (north row & south row)
        cmd_fill((X0 + 12, Y, Z0), (X0 + 12, TOP, Z0 + 10), 'stone_bricks'),
        cmd_fill((X0 + 24, Y, Z0), (X0 + 24, TOP, Z0 + 10), 'stone_bricks'),
        cmd_fill((X0 + 12, Y, Z0 + 16), (X0 + 12, TOP, Z0 + 26), 'stone_bricks'),
        cmd_fill((X0 + 24, Y, Z0 + 16), (X0 + 24, TOP, Z0 + 26), 'stone_bricks'),
    ]
    doors = {
        'NW': ((X0 + 5, Y, Z0 + 10), (X0 + 7, Y + 2, Z0 + 10)),
        'NC': ((X0 + 17, Y, Z0 + 10), (X0 + 19, Y + 2, Z0 + 10)),
        'NE': ((X0 + 29, Y, Z0 + 10), (X0 + 31, Y + 2, Z0 + 10)),
        'SW': ((X0 + 5, Y, Z0 + 16), (X0 + 7, Y + 2, Z0 + 16)),
        'SC': ((X0 + 17, Y, Z0 + 16), (X0 + 19, Y + 2, Z0 + 16)),
        'SE': ((X0 + 29, Y, Z0 + 16), (X0 + 31, Y + 2, Z0 + 16)),
    }
    for a, b in doors.values():
        c.append(cmd_fill(a, b, 'air'))
    for (a, b, block) in ROOMS.values():
        c.append(cmd_fill((a[0], FLOOR, a[1]), (b[0], FLOOR, b[1]), block))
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
        'task_id': f'mc_factory_supply_chain_seed42_v{VERSION}',
        'public_instruction': (
            'Get these items into your inventory: 2 pistons, 1 dispenser, 16 rails, 2 lanterns, 1 cake, '
            '1 bookshelf, 16 glass panes, 4 baked potatoes, 4 stone bricks, and 1 block of gold.'
        ),
        'public_context': [
            'You start in the middle of an east-west central corridor inside a 6-wing open-air factory.',
            'Three wings open to the north: northwest oak planks (wood, sugar cane, leather, crafting table), '
            'north-center bricks (coal, raw iron, raw gold, blast furnace), '
            'northeast quartz (redstone, string, furnace).',
            'Three wings open to the south: southwest mossy cobblestone (cobblestone, sand, furnace), '
            'south-center sandstone (wheat, potato, egg, milk buckets, smoker), '
            'southeast dark deepslate tiles (extra crafting table and miscellaneous storage).',
        ],
        'world': {
            'seed': 42, 'resolution': [960, 540], 'gui_scale': 2, 'warmup_ticks': 100,
            'initial_commands': [
                *build,
                f'tp @s {SPAWN[0]} {SPAWN[1]} {SPAWN[2]} 0 0',
                'time set 1000',
                'gamerule doDaylightCycle false',
                'gamerule doWeatherCycle false',
                'difficulty peaceful',
                'gamerule doMobSpawning false',
                'gamerule announceAdvancements false',
                'gamerule sendCommandFeedback false',
            ],
        },
        'goal': {
            'all': [{'inventory_count_at_least': {'items': [f'minecraft:{item}'], 'count': n}} for item, n in GOAL]
        },
        'reference': {
            'note': 'private: generator geometry for reference flows and acceptance gates',
            'spawn': SPAWN,
            'doors': doors,
            'rooms': {k: {'a': v[0], 'b': v[1], 'floor': v[2]} for k, v in ROOMS.items()},
            'furniture': {
                k: {'pos': v[0], 'block': v[1], 'facing': v[2], 'items': v[3]}
                for k, v in FURNITURE.items()
            },
        },
    }
    out = Path(__file__).with_name(f'factory_supply_chain_seed42_v{VERSION}.json')
    if out.exists():
        raise SystemExit(f'{out} exists: inputs are append-only, bump VERSION')
    out.write_text(json.dumps(task, indent=1) + '\n')
    print(out, len(build), 'build commands')


if __name__ == '__main__':
    main()
