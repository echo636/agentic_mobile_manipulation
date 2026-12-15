"""Generate tasks/mega_industrial_complex_seed42_v1.json: 10-wing, 60-block grand-corridor
ultra-long-horizon (~300+ optimal atomic steps) Minecraft embodied benchmark task.

Combines ALL distinct embodied planning & memory modalities into a single unified 300+ step horizon
with ZERO Benchmark executor/evaluator changes:
  1. Empty-hand tool-tier mining progression:
       hand -> oak_log -> wooden_pickaxe -> stone & coal_ore -> stone_pickaxe -> iron_ore & copper_ore
       -> blast_furnace (iron_ingot) -> iron_pickaxe -> gold_ore & diamond_ore
  2. Large-scale 10-wing spatial layout (2x5 color-coded rooms along a 60-block east-west grand corridor,
     24 chests incl. 5 decoys, 6 exposed mining veins, 6 heterogeneous smelting stations, 3 crafting tables).
  3. Multi-wave asynchronous 6-station smelting pipeline:
       - 2 Blast Furnaces (32 iron + 17 gold + 18 copper ingots)
       - 2 Regular Furnaces (6 sand -> glass, 12 clay_ball -> brick, 6 cobble -> stone -> smooth_stone 2-stage)
       - 2 Smokers (8 potato -> baked_potato, 8 beef -> cooked_beef)
  4. Deep 3-4 tier crafting tree producing 19 distinct final deliverables (<= 28/36 peak inventory slots).
"""
import json
from pathlib import Path

X0, Z0, FLOOR = -80, -40, 119
Y = FLOOR + 1
TOP = FLOOR + 5
# Central 59-block east-west grand corridor: x in [X0+1 .. X0+59], z in [Z0+11 .. Z0+15]
SPAWN = (X0 + 30.5, Y, Z0 + 13.5)
VERSION = 1


def cmd_fill(a, b, block):
    return f'fill {a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]} {block}'


def chest(pos, facing, items):
    stacks = ','.join(f'{{Slot:{i}b,id:"minecraft:{name}",count:{n}}}' for i, (name, n) in enumerate(items))
    return f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:chest[facing={facing}]{{Items:[{stacks}]}}'


# 10 wings (each 11x9 interior):
#   North row z in [Z0+1..Z0+9]:  N1 [1..11], N2 [13..23], N3 [25..35], N4 [37..47], N5 [49..59]
#   Corridor  z in [Z0+11..Z0+15]: x in [X0+1..X0+59]
#   South row z in [Z0+17..Z0+25]: S1 [1..11], S2 [13..23], S3 [25..35], S4 [37..47], S5 [49..59]
ROOMS = {
    'N1': ((X0 + 1, Z0 + 1), (X0 + 11, Z0 + 9), 'oak_planks'),
    'N2': ((X0 + 13, Z0 + 1), (X0 + 23, Z0 + 9), 'sandstone'),
    'N3': ((X0 + 25, Z0 + 1), (X0 + 35, Z0 + 9), 'bricks'),
    'N4': ((X0 + 37, Z0 + 1), (X0 + 47, Z0 + 9), 'deepslate_tiles'),
    'N5': ((X0 + 49, Z0 + 1), (X0 + 59, Z0 + 9), 'quartz_block'),
    'S1': ((X0 + 1, Z0 + 17), (X0 + 11, Z0 + 25), 'mossy_cobblestone'),
    'S2': ((X0 + 13, Z0 + 17), (X0 + 23, Z0 + 25), 'terracotta'),
    'S3': ((X0 + 25, Z0 + 17), (X0 + 35, Z0 + 25), 'prismarine_bricks'),
    'S4': ((X0 + 37, Z0 + 17), (X0 + 47, Z0 + 25), 'red_sandstone'),
    'S5': ((X0 + 49, Z0 + 17), (X0 + 59, Z0 + 25), 'copper_block'),
}

FURNITURE = {
    # N1 (oak_planks): Timber, Paper & Crafting Table 1
    'table_N1': ((X0 + 6, Y, Z0 + 2), 'crafting_table', None, None),
    'chest_N1a_sugar_cane': ((X0 + 2, Y, Z0 + 2), 'chest', 'east', [('sugar_cane', 28)]),
    'chest_N1b_leather': ((X0 + 2, Y, Z0 + 5), 'chest', 'east', [('leather', 10)]),
    'chest_N1c_logs': ((X0 + 2, Y, Z0 + 8), 'chest', 'east', [('oak_log', 10)]),

    # N2 (sandstone): Shallow Quarry (Stone & Coal veins) + Bulk Fuel
    'chest_N2a_coal': ((X0 + 15, Y, Z0 + 2), 'chest', 'south', [('coal', 24)]),
    'chest_N2b_flint': ((X0 + 21, Y, Z0 + 2), 'chest', 'south', [('flint', 8)]),  # decoy

    # N3 (bricks): Metallurgy Hub (Iron & Copper veins + 2 Blast Furnaces)
    'blast_N3a': ((X0 + 28, Y, Z0 + 2), 'blast_furnace', 'south', None),
    'blast_N3b': ((X0 + 32, Y, Z0 + 2), 'blast_furnace', 'south', None),
    'chest_N3a_raw_iron': ((X0 + 26, Y, Z0 + 8), 'chest', 'east', [('raw_iron', 24)]),
    'chest_N3b_raw_gold': ((X0 + 34, Y, Z0 + 8), 'chest', 'west', [('raw_gold', 14)]),

    # N4 (deepslate_tiles): Deep Quarry (Gold & Diamond veins) + Decoys
    'chest_N4a_feather': ((X0 + 39, Y, Z0 + 2), 'chest', 'south', [('feather', 8)]),  # decoy
    'chest_N4b_bone': ((X0 + 45, Y, Z0 + 2), 'chest', 'south', [('bone', 8)]),        # decoy

    # N5 (quartz_block): Redstone & Mechanisms + Crafting Table 2
    'table_N5': ((X0 + 54, Y, Z0 + 2), 'crafting_table', None, None),
    'chest_N5a_redstone': ((X0 + 58, Y, Z0 + 2), 'chest', 'west', [('redstone', 16)]),
    'chest_N5b_string': ((X0 + 58, Y, Z0 + 5), 'chest', 'west', [('string', 12)]),
    'chest_N5c_quartz': ((X0 + 58, Y, Z0 + 8), 'chest', 'west', [('quartz', 8)]),

    # S1 (mossy_cobblestone): Masonry & Glass Kilns (2 Regular Furnaces)
    'furnace_S1a': ((X0 + 4, Y, Z0 + 24), 'furnace', 'north', None),
    'furnace_S1b': ((X0 + 8, Y, Z0 + 24), 'furnace', 'north', None),
    'chest_S1a_cobble': ((X0 + 2, Y, Z0 + 22), 'chest', 'east', [('cobblestone', 48)]),
    'chest_S1b_sand': ((X0 + 2, Y, Z0 + 20), 'chest', 'east', [('sand', 12)]),
    'chest_S1c_clay': ((X0 + 2, Y, Z0 + 18), 'chest', 'east', [('clay_ball', 16)]),

    # S2 (terracotta): Bakery & Pantry + Smoker 1
    'smoker_S2': ((X0 + 18, Y, Z0 + 24), 'smoker', 'north', None),
    'chest_S2a_wheat': ((X0 + 15, Y, Z0 + 24), 'chest', 'north', [('wheat', 12)]),
    'chest_S2b_egg': ((X0 + 21, Y, Z0 + 24), 'chest', 'north', [('egg', 6)]),
    'chest_S2c_milk': ((X0 + 14, Y, Z0 + 20), 'chest', 'east', [('milk_bucket', 1), ('milk_bucket', 1), ('milk_bucket', 1)]),
    'chest_S2d_pumpkin': ((X0 + 22, Y, Z0 + 20), 'chest', 'west', [('pumpkin', 4)]),

    # S3 (prismarine_bricks): Central Assembly & Smokehouse (Crafting Table 3 + Smoker 2)
    'table_S3': ((X0 + 28, Y, Z0 + 24), 'crafting_table', None, None),
    'smoker_S3': ((X0 + 32, Y, Z0 + 24), 'smoker', 'north', None),
    'chest_S3a_potato': ((X0 + 26, Y, Z0 + 21), 'chest', 'east', [('potato', 8)]),
    'chest_S3b_beef': ((X0 + 34, Y, Z0 + 21), 'chest', 'west', [('beef', 8)]),
    'chest_S3c_apple': ((X0 + 26, Y, Z0 + 18), 'chest', 'east', [('apple', 4)]),

    # S4 (red_sandstone): Auxiliary Storage (Decoys & Extra Fuel)
    'chest_S4a_kelp': ((X0 + 39, Y, Z0 + 24), 'chest', 'north', [('dried_kelp', 8)]),  # decoy
    'chest_S4b_ink': ((X0 + 45, Y, Z0 + 24), 'chest', 'north', [('ink_sac', 6)]),      # decoy
    'chest_S4c_coal': ((X0 + 42, Y, Z0 + 20), 'chest', 'north', [('coal', 12)]),

    # S5 (copper_block): Far-East Heavy Metals Depot
    'chest_S5a_raw_copper': ((X0 + 58, Y, Z0 + 24), 'chest', 'west', [('raw_copper', 16)]),
    'chest_S5b_raw_iron': ((X0 + 58, Y, Z0 + 21), 'chest', 'west', [('raw_iron', 10)]),
    'chest_S5c_rotten': ((X0 + 58, Y, Z0 + 18), 'chest', 'west', [('rotten_flesh', 8)]),  # decoy
}

# Free-standing exposed 2-block-tall veins (kept >=2 blocks from perimeter walls, zero occlusion)
ORE_VEINS = {
    # N1: 6 oak_log blocks (3 pillars x 2 high)
    'oak_log': [
        (X0 + 8, Y, Z0 + 4), (X0 + 8, Y + 1, Z0 + 4),
        (X0 + 10, Y, Z0 + 4), (X0 + 10, Y + 1, Z0 + 4),
        (X0 + 10, Y, Z0 + 6), (X0 + 10, Y + 1, Z0 + 6),
    ],
    # N2: 6 stone + 6 coal_ore (wooden_pickaxe+)
    'stone': [
        (X0 + 15, Y, Z0 + 5), (X0 + 15, Y + 1, Z0 + 5),
        (X0 + 16, Y, Z0 + 5), (X0 + 16, Y + 1, Z0 + 5),
        (X0 + 17, Y, Z0 + 5), (X0 + 17, Y + 1, Z0 + 5),
    ],
    'coal_ore': [
        (X0 + 20, Y, Z0 + 5), (X0 + 20, Y + 1, Z0 + 5),
        (X0 + 21, Y, Z0 + 5), (X0 + 21, Y + 1, Z0 + 5),
        (X0 + 22, Y, Z0 + 5), (X0 + 22, Y + 1, Z0 + 5),
    ],
    # N3: 8 iron_ore + 6 copper_ore (stone_pickaxe+)
    'iron_ore': [
        (X0 + 26, Y, Z0 + 5), (X0 + 26, Y + 1, Z0 + 5),
        (X0 + 27, Y, Z0 + 5), (X0 + 27, Y + 1, Z0 + 5),
        (X0 + 28, Y, Z0 + 5), (X0 + 28, Y + 1, Z0 + 5),
        (X0 + 29, Y, Z0 + 5), (X0 + 29, Y + 1, Z0 + 5),
    ],
    'copper_ore': [
        (X0 + 32, Y, Z0 + 5), (X0 + 32, Y + 1, Z0 + 5),
        (X0 + 33, Y, Z0 + 5), (X0 + 33, Y + 1, Z0 + 5),
        (X0 + 34, Y, Z0 + 5), (X0 + 34, Y + 1, Z0 + 5),
    ],
    # N4: 8 gold_ore + 8 diamond_ore (iron_pickaxe+)
    'gold_ore': [
        (X0 + 39, Y, Z0 + 5), (X0 + 39, Y + 1, Z0 + 5),
        (X0 + 40, Y, Z0 + 5), (X0 + 40, Y + 1, Z0 + 5),
        (X0 + 41, Y, Z0 + 5), (X0 + 41, Y + 1, Z0 + 5),
        (X0 + 42, Y, Z0 + 5), (X0 + 42, Y + 1, Z0 + 5),
    ],
    'diamond_ore': [
        (X0 + 44, Y, Z0 + 5), (X0 + 44, Y + 1, Z0 + 5),
        (X0 + 45, Y, Z0 + 5), (X0 + 45, Y + 1, Z0 + 5),
        (X0 + 46, Y, Z0 + 5), (X0 + 46, Y + 1, Z0 + 5),
        (X0 + 45, Y, Z0 + 4), (X0 + 45, Y + 1, Z0 + 4),
    ],
}

# 19 distinct deliverables spanning mining tech-tree, metallurgy, redstone mechanisms,
# bakery/agriculture, masonry/glass, and 2-stage smelting (fits comfortably in <= 28/36 slots)
GOAL = [
    ('diamond_pickaxe', 1),
    ('diamond_sword', 1),
    ('golden_apple', 1),
    ('gold_block', 1),
    ('iron_chestplate', 1),
    ('compass', 2),
    ('rail', 16),
    ('lantern', 4),
    ('copper_block', 2),
    ('piston', 3),
    ('dispenser', 2),
    ('observer', 2),
    ('bookshelf', 2),
    ('cake', 1),
    ('pumpkin_pie', 2),
    ('glass_pane', 16),
    ('bricks', 3),
    ('smooth_stone', 6),
    ('baked_potato', 8),
    ('cooked_beef', 8),
]


def build_commands():
    c = [
        f'forceload add {X0 - 4} {Z0 - 4} {X0 + 64} {Z0 + 30}',
        cmd_fill((X0 - 4, FLOOR - 1, Z0 - 4), (X0 + 64, FLOOR - 1, Z0 + 30), 'bedrock'),
        cmd_fill((X0 - 4, FLOOR, Z0 - 4), (X0 + 64, FLOOR, Z0 + 30), 'smooth_stone'),
        # Perimeter walls
        cmd_fill((X0, Y, Z0), (X0 + 60, TOP, Z0), 'stone_bricks'),
        cmd_fill((X0, Y, Z0 + 26), (X0 + 60, TOP, Z0 + 26), 'stone_bricks'),
        cmd_fill((X0, Y, Z0), (X0, TOP, Z0 + 26), 'stone_bricks'),
        cmd_fill((X0 + 60, Y, Z0), (X0 + 60, TOP, Z0 + 26), 'stone_bricks'),
        # Corridor north & south walls
        cmd_fill((X0, Y, Z0 + 10), (X0 + 60, TOP, Z0 + 10), 'stone_bricks'),
        cmd_fill((X0, Y, Z0 + 16), (X0 + 60, TOP, Z0 + 16), 'stone_bricks'),
    ]
    # Internal dividers between 5 wings on north row & 5 wings on south row
    for dx in (12, 24, 36, 48):
        c.append(cmd_fill((X0 + dx, Y, Z0), (X0 + dx, TOP, Z0 + 10), 'stone_bricks'))
        c.append(cmd_fill((X0 + dx, Y, Z0 + 16), (X0 + dx, TOP, Z0 + 26), 'stone_bricks'))

    doors = {
        'N1': ((X0 + 5, Y, Z0 + 10), (X0 + 7, Y + 2, Z0 + 10)),
        'N2': ((X0 + 17, Y, Z0 + 10), (X0 + 19, Y + 2, Z0 + 10)),
        'N3': ((X0 + 29, Y, Z0 + 10), (X0 + 31, Y + 2, Z0 + 10)),
        'N4': ((X0 + 41, Y, Z0 + 10), (X0 + 43, Y + 2, Z0 + 10)),
        'N5': ((X0 + 53, Y, Z0 + 10), (X0 + 55, Y + 2, Z0 + 10)),
        'S1': ((X0 + 5, Y, Z0 + 16), (X0 + 7, Y + 2, Z0 + 16)),
        'S2': ((X0 + 17, Y, Z0 + 16), (X0 + 19, Y + 2, Z0 + 16)),
        'S3': ((X0 + 29, Y, Z0 + 16), (X0 + 31, Y + 2, Z0 + 16)),
        'S4': ((X0 + 41, Y, Z0 + 16), (X0 + 43, Y + 2, Z0 + 16)),
        'S5': ((X0 + 53, Y, Z0 + 16), (X0 + 55, Y + 2, Z0 + 16)),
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
    for block, coords in ORE_VEINS.items():
        for x, y, z in coords:
            c.append(f'setblock {x} {y} {z} minecraft:{block}')
    return c, doors


def main():
    build, doors = build_commands()
    task = {
        'task_id': f'mc_mega_industrial_complex_seed42_v{VERSION}',
        'public_instruction': (
            'Start empty-handed and obtain all 20 of these items in your inventory: '
            '1 diamond pickaxe, 1 diamond sword, 1 golden apple, 1 block of gold, '
            '1 iron chestplate, 2 compasses, 16 rails, 4 lanterns, 2 blocks of copper, '
            '3 pistons, 2 dispensers, 2 observers, 2 bookshelves, 1 cake, 2 pumpkin pies, '
            '16 glass panes, 3 blocks of bricks, 6 smooth stone, 8 baked potatoes, and 8 steaks (cooked beef).'
        ),
        'public_context': [
            'You start empty-handed at the center of a 60-block east-west grand corridor connecting 10 open-air color-coded wings (5 north, 5 south).',
            'North wings from west to east: '
            'N1 oak planks (standing oak logs, sugar cane, leather, logs, crafting table); '
            'N2 sandstone (exposed stone & coal ore veins, bulk coal); '
            'N3 bricks (exposed iron & copper ore veins, 2 blast furnaces, bulk raw iron & raw gold); '
            'N4 dark deepslate tiles (exposed deep gold & diamond ore veins); '
            'N5 quartz (redstone, string, quartz, crafting table).',
            'South wings from west to east: '
            'S1 mossy cobblestone (2 regular furnaces, cobblestone, sand, clay balls); '
            'S2 terracotta (smoker, wheat, eggs, 3 milk buckets, pumpkins); '
            'S3 prismarine bricks (crafting table, smoker, potatoes, raw beef, apples); '
            'S4 red sandstone (extra coal and miscellaneous storage); '
            'S5 copper blocks (bulk raw copper & extra raw iron).',
            'Standard Minecraft tool tiers apply: equip the proper pickaxe with select before mining harder ores.',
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
            'ore_veins': ORE_VEINS,
        },
    }
    out = Path(__file__).with_name(f'mega_industrial_complex_seed42_v{VERSION}.json')
    if out.exists():
        raise SystemExit(f'{out} exists: inputs are append-only, bump VERSION')
    out.write_text(json.dumps(task, indent=1) + '\n')
    print(out, len(build), 'build commands')


if __name__ == '__main__':
    main()
