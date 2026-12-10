"""Generate tasks/quarry_progression_seed42_v1.json: tool-tier mining progression + parallel smelting + crafting.

Distinct embodied planning mode from workshop/order:
  - Starts empty-handed with NO pre-mined ingots or pickaxes.
  - Enforces Minecraft's native tool-tier dependency tree via real block mining (`mine`) + tool selection (`select`):
      hand -> oak_log -> wooden_pickaxe -> stone & coal_ore -> stone_pickaxe -> iron_ore -> blast_furnace (iron_ingot)
      -> iron_pickaxe -> gold_ore, diamond_ore, redstone_ore -> blast_furnace (gold_ingot)
      -> diamond_pickaxe + golden_apple + compass.
  - Mining an ore with an under-tiered pickaxe yields no drop under vanilla Minecraft rules.
  - Open-air walled quarry compound with four distinct colored wings and exposed free-standing ore benches (1-2 blocks
    high, zero ceiling occlusion, visually distinct from stone_brick perimeter walls).
"""
import json
from pathlib import Path

X0, Z0, FLOOR = -60, -40, 119
Y = FLOOR + 1
TOP = FLOOR + 5
SPAWN = (X0 + 15.5, Y, Z0 + 15.5)
VERSION = 3


def cmd_fill(a, b, block):
    return f'fill {a[0]} {a[1]} {a[2]} {b[0]} {b[1]} {b[2]} {block}'


def chest(pos, facing, items):
    stacks = ','.join(f'{{Slot:{i}b,id:"minecraft:{name}",count:{n}}}' for i, (name, n) in enumerate(items))
    return f'setblock {pos[0]} {pos[1]} {pos[2]} minecraft:chest[facing={facing}]{{Items:[{stacks}]}}'


# Stations & chests
FURNITURE = {
    # Central plaza (smooth_stone): crafting table + blast furnace + regular furnace
    'table_hall': ((X0 + 12, Y, Z0 + 12), 'crafting_table', None, None),
    'blast_hall': ((X0 + 18, Y, Z0 + 12), 'blast_furnace', 'south', None),
    'furnace_hall': ((X0 + 18, Y, Z0 + 18), 'furnace', 'north', None),
    # North wing (oak_planks): supplies chest (apples for golden_apple) + decoy
    'chest_N1_apple': ((X0 + 12, Y, Z0 + 2), 'chest', 'south', [('apple', 4)]),
    'chest_N2_feather': ((X0 + 18, Y, Z0 + 2), 'chest', 'south', [('feather', 6)]),
}

# Exposed free-standing mineable blocks (kept >=2 blocks away from outer walls for easy pickup & zero wall confusion)
ORE_VEINS = {
    # North wing (oak_planks): 4 oak_log pillars (2 blocks tall each = 8 logs = 32 planks)
    'oak_log': [
        (X0 + 13, Y, Z0 + 5), (X0 + 13, Y + 1, Z0 + 5),
        (X0 + 15, Y, Z0 + 5), (X0 + 15, Y + 1, Z0 + 5),
        (X0 + 17, Y, Z0 + 5), (X0 + 17, Y + 1, Z0 + 5),
    ],
    # East wing (sandstone): stone (drops cobblestone) + coal_ore (wooden_pickaxe+)
    'stone': [
        (X0 + 26, Y, Z0 + 12), (X0 + 26, Y + 1, Z0 + 12),
        (X0 + 26, Y, Z0 + 13), (X0 + 26, Y + 1, Z0 + 13),
        (X0 + 26, Y, Z0 + 14), (X0 + 26, Y + 1, Z0 + 14),
    ],
    'coal_ore': [
        (X0 + 26, Y, Z0 + 16), (X0 + 26, Y + 1, Z0 + 16),
        (X0 + 26, Y, Z0 + 17), (X0 + 26, Y + 1, Z0 + 17),
        (X0 + 26, Y, Z0 + 18), (X0 + 26, Y + 1, Z0 + 18),
    ],
    # South wing (red_sandstone): iron_ore (stone_pickaxe+; need 3 for iron_pickaxe + 4 for compass = 7, provide 10)
    'iron_ore': [
        (X0 + 13, Y, Z0 + 26), (X0 + 13, Y + 1, Z0 + 26),
        (X0 + 14, Y, Z0 + 26), (X0 + 14, Y + 1, Z0 + 26),
        (X0 + 15, Y, Z0 + 26), (X0 + 15, Y + 1, Z0 + 26),
        (X0 + 16, Y, Z0 + 26), (X0 + 16, Y + 1, Z0 + 26),
        (X0 + 17, Y, Z0 + 26), (X0 + 17, Y + 1, Z0 + 26),
    ],
    # West wing (deepslate_tiles): gold_ore (need 8, provide 10), diamond_ore (need 5, provide 8)
    'gold_ore': [
        (X0 + 4, Y, Z0 + 12), (X0 + 4, Y + 1, Z0 + 12),
        (X0 + 4, Y, Z0 + 13), (X0 + 4, Y + 1, Z0 + 13),
        (X0 + 4, Y, Z0 + 14), (X0 + 4, Y + 1, Z0 + 14),
        (X0 + 3, Y, Z0 + 12), (X0 + 3, Y + 1, Z0 + 12),
        (X0 + 3, Y, Z0 + 13), (X0 + 3, Y + 1, Z0 + 13),
    ],
    'diamond_ore': [
        (X0 + 4, Y, Z0 + 16), (X0 + 4, Y + 1, Z0 + 16),
        (X0 + 4, Y, Z0 + 17), (X0 + 4, Y + 1, Z0 + 17),
        (X0 + 4, Y, Z0 + 18), (X0 + 4, Y + 1, Z0 + 18),
        (X0 + 3, Y, Z0 + 16), (X0 + 3, Y + 1, Z0 + 16),
    ],
}

ROOM_FLOORS = {
    (X0 + 11, Z0 + 1): 'oak_planks',       # N wing: timber & supplies
    (X0 + 21, Z0 + 11): 'sandstone',       # E wing: stone & coal
    (X0 + 11, Z0 + 21): 'red_sandstone',   # S wing: iron
    (X0 + 1, Z0 + 11): 'deepslate_tiles',  # W wing: deep gold, diamond & redstone
}

GOAL = [
    ('diamond_pickaxe', 1),
    ('diamond_sword', 1),
    ('golden_apple', 1),
    ('bucket', 1),
]


def build_commands():
    c = [
        f'forceload add {X0 - 4} {Z0 - 4} {X0 + 34} {Z0 + 34}',
        cmd_fill((X0 - 4, FLOOR - 1, Z0 - 4), (X0 + 34, FLOOR - 1, Z0 + 34), 'bedrock'),
        cmd_fill((X0 - 4, FLOOR, Z0 - 4), (X0 + 34, FLOOR, Z0 + 34), 'smooth_stone'),
    ]
    for i in range(4):
        c.append(cmd_fill((X0 + 10 * i, Y, Z0), (X0 + 10 * i, TOP, Z0 + 30), 'stone_bricks'))
        c.append(cmd_fill((X0, Y, Z0 + 10 * i), (X0 + 30, TOP, Z0 + 10 * i), 'stone_bricks'))
    doors = {
        'N': ((X0 + 14, Y, Z0 + 10), (X0 + 16, Y + 2, Z0 + 10)),
        'S': ((X0 + 14, Y, Z0 + 20), (X0 + 16, Y + 2, Z0 + 20)),
        'W': ((X0 + 10, Y, Z0 + 14), (X0 + 10, Y + 2, Z0 + 16)),
        'E': ((X0 + 20, Y, Z0 + 14), (X0 + 20, Y + 2, Z0 + 16)),
    }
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
    for block, coords in ORE_VEINS.items():
        for x, y, z in coords:
            c.append(f'setblock {x} {y} {z} minecraft:{block}')
    return c, doors


def main():
    build, doors = build_commands()
    task = {
        'task_id': f'mc_quarry_progression_seed42_v{VERSION}',
        'public_instruction': (
            'Craft and hold these items in your inventory: 1 diamond pickaxe, 1 diamond sword, 1 golden apple, and 1 bucket.'
        ),
        'public_context': [
            'You start empty-handed in the central plaza of an open-air quarry workshop equipped with a crafting table, '
            'a blast furnace, and a regular furnace.',
            'Four colored wings open off the plaza: north oak planks (standing oak logs and supply chests), '
            'east sandstone (exposed stone and coal ore veins), south red sandstone (iron ore vein), '
            'and west dark deepslate tiles (deep gold and diamond ore veins).',
            'Standard Minecraft mining tool tiers apply: equip the proper pickaxe with select before mining harder ores.',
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
            'furniture': {
                k: {'pos': v[0], 'block': v[1], 'facing': v[2], 'items': v[3]}
                for k, v in FURNITURE.items()
            },
            'ore_veins': ORE_VEINS,
        },
    }
    out = Path(__file__).with_name(f'quarry_progression_seed42_v{VERSION}.json')
    if out.exists():
        raise SystemExit(f'{out} exists: inputs are append-only, bump VERSION')
    out.write_text(json.dumps(task, indent=1) + '\n')
    print(out, len(build), 'build commands')


if __name__ == '__main__':
    main()
