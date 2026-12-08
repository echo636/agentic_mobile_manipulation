"""Minecraft domain variants of the look/act model schemas (benchmark interface, operations only).

Selected by tool_specs(domain='minecraft') when the backend declares tool_domain = 'minecraft'. The handlers are
the shared look/act handlers; only the descriptions, the primitive enum and the look pitch differ. Robot-domain
catalogs are unchanged.
"""
from ..contracts import object_schema, INT
from .action import VISUAL_TARGET

MINECRAFT_PRIMITIVES = ('navigate_to', 'mine', 'place', 'use', 'select', 'wait')

ACT_DESCRIPTION = """Perform one action in the Minecraft world on a visible target in the latest four views. Select its image_ref and normalized [x,y]: x runs left to right, y top to bottom. Use the current revision and null for unused options.
navigate_to walks to the selected point: a point on the top of a floor block walks onto it; a point on any other block face walks to a spot within reach of that block, facing it. Points must be within about 20 blocks.
mine holds attack on the selected block until it breaks; items it drops nearby are collected. The selected hotbar item is the tool.
place puts one item from the selected hotbar slot against the selected block face.
use right-clicks the selected block or creature with the selected hotbar item (doors, buttons, containers, beds ...). A screen that opens is shown as the front view of the returned observation and is closed afterwards.
mine, place and use need the target within reach (about 4 blocks); navigate_to it first if it is farther.
select takes a point on one of the nine hotbar slots at the bottom of a view and selects that slot.
wait takes target=null and lets wait_seconds (0.1-120, default 5) of game time pass.
Inspect the returned images and feedback, including after failures."""

ACT_SCHEMA = object_schema({
    'primitive': {'type': 'string', 'enum': list(MINECRAFT_PRIMITIVES)}, 'target': VISUAL_TARGET, 'revision': INT,
    'wait_seconds': {'type': ['number', 'null'], 'minimum': 0.1, 'maximum': 120}})

LOOK_DESCRIPTION = ("Turn in place and return new front/back/left/right first-person views. Positive yaw_degrees "
                    "turns left; negative turns right. pitch_degrees sets the view tilt: 0 is level, positive looks "
                    "down, negative looks up; null keeps the current tilt.")

LOOK_SCHEMA = object_schema({
    'yaw_degrees': {'type': 'number', 'minimum': -180, 'maximum': 180},
    'pitch_degrees': {'type': ['number', 'null'], 'minimum': -90, 'maximum': 90}, 'revision': INT})

OVERRIDES = {'act': (ACT_DESCRIPTION, ACT_SCHEMA), 'look': (LOOK_DESCRIPTION, LOOK_SCHEMA)}
