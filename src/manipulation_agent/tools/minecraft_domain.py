"""Minecraft domain variants of the look/act model schemas (benchmark interface, operations only).

Selected by tool_specs(domain='minecraft') when the backend declares tool_domain = 'minecraft'. The handlers are
the shared look/act handlers; only the descriptions, the primitive enum and the look pitch differ. Robot-domain
catalogs are unchanged.
"""
from ..contracts import object_schema, INT
from .action import VISUAL_TARGET

MINECRAFT_PRIMITIVES = ('navigate_to', 'mine', 'place', 'use', 'select', 'craft', 'put', 'put_fuel', 'take',
                        'inventory', 'wait')

ACT_DESCRIPTION = """Perform one action in the Minecraft world, usually on a visible target in the latest four views. Select its image_ref and normalized [x,y]: x runs left to right, y top to bottom. Use the current revision and null for unused options.
navigate_to walks to the selected point: a point on the top of a floor block walks onto it; a point on any other block face walks to a spot within reach of that block, facing it. Points must be within about 20 blocks.
mine holds attack on the selected block until it breaks; items it drops nearby are collected. The selected hotbar item is the tool.
place puts one item from the selected hotbar slot against the selected block face.
use right-clicks the selected block or creature with the selected hotbar item (doors, buttons, beds, containers ...). A screen that opens is shown as the front view of the returned observation and is closed afterwards.
select takes a point on one of the nine hotbar slots at the bottom of a view and selects that slot; or target=null with item brings that item from the inventory into the hotbar and selects it.
craft makes item from the ingredients you carry, using the game's recipes: target=null crafts in the inventory's 2x2 grid; a point on a crafting table uses its 3x3 grid. count is the number of result items wanted (null = one crafting).
put moves count of item (null = all you carry) into the selected container: a chest or barrel, or a furnace's input slot. put_fuel moves it into a furnace's fuel slot.
take moves count of item (null = all) from the selected container into your inventory; item=null takes a furnace's result slot, or everything from a chest.
A furnace smelts by itself while game time passes.
inventory takes target=null and shows the inventory screen as the front view of the returned observation.
mine, place, use, craft at a table, put, put_fuel and take need the target within reach (about 4 blocks); navigate_to it first if it is farther.
item is the item's English name in lowercase with underscores, for example oak_planks.
wait takes target=null and lets wait_seconds (0.1-120, default 5) of game time pass.
Inspect the returned images and feedback, including after failures."""

ACT_SCHEMA = object_schema({
    'primitive': {'type': 'string', 'enum': list(MINECRAFT_PRIMITIVES)}, 'target': VISUAL_TARGET, 'revision': INT,
    'item': {'type': ['string', 'null'], 'minLength': 1, 'maxLength': 64},
    'count': {'type': ['integer', 'null'], 'minimum': 1, 'maximum': 2304},
    'wait_seconds': {'type': ['number', 'null'], 'minimum': 0.1, 'maximum': 120}})

LOOK_DESCRIPTION = ("Turn in place and return new front/back/left/right first-person views. Positive yaw_degrees "
                    "turns left; negative turns right. pitch_degrees sets the view tilt: 0 is level, positive looks "
                    "down, negative looks up; null keeps the current tilt.")

LOOK_SCHEMA = object_schema({
    'yaw_degrees': {'type': 'number', 'minimum': -180, 'maximum': 180},
    'pitch_degrees': {'type': ['number', 'null'], 'minimum': -90, 'maximum': 90}, 'revision': INT})

OVERRIDES = {'act': (ACT_DESCRIPTION, ACT_SCHEMA), 'look': (LOOK_DESCRIPTION, LOOK_SCHEMA)}
