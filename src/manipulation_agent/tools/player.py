"""Player actuator catalog and domain instructions for the normal episode controller."""
from .action import VISUAL_TARGET
from ..contracts import INT, object_schema


def configure_player_act(spec):
    from copy import deepcopy
    props = dict(primitive={'type':'string','enum':['operate','navigate_to']},
                 target=deepcopy(VISUAL_TARGET), revision=INT,
                 instruction={'type':'string','minLength':1,'maxLength':1000})
    props['target']['type'] = 'object'
    props['location']={'type':['string','null'],'maxLength':40,
                       'description':'Your own stable landmark name for the selected site. Use null if uncertain.'}
    intent = spec['inputSchema']['properties'].get('intent')
    if intent is not None:
        props['intent'] = intent
    spec['inputSchema'] = object_schema(props)
    spec['description'] = ('Point at a visible surface in a current view and state the local intended effect, '
        'including quantities if relevant. Each call starts a fresh visual motor session. '
        'operate allows local player interaction; navigate_to delegates walking. '
        'Check the returned public motor report, inventory, movement and image evidence.')


DIRECT_FIELDS = {
    'keys': {'type': 'array', 'minItems': 1, 'maxItems': 7, 'items': {
        'type': 'string', 'enum': ['W', 'A', 'S', 'D', 'Space', 'Shift', 'Ctrl']}},
    'ticks': {'type': 'integer', 'minimum': 1, 'maximum': 600},
    'right': {'type': 'number', 'minimum': -180, 'maximum': 180},
    'down': {'type': 'number', 'minimum': -180, 'maximum': 180},
    'button': {'type': 'string', 'enum': ['left', 'right', 'shift_left']},
    'slot': {'type': 'integer', 'minimum': 1, 'maximum': 9},
}
DIRECT_INPUTS = {
    'keys': ('keys', 'ticks'), 'mouse_move': ('right', 'down'),
    'mouse_left': ('ticks',), 'mouse_right': (), 'gui_click': ('button',),
    'escape': (), 'hotbar': ('slot',), 'wait': ('ticks',),
}
DIRECT_DESCRIPTION = """Send one player input yourself. Use the current revision. target is null in the
world. In an open GUI, gui_click needs a current image_ref and normalized point. input contains only
the parameters for its primitive: keys(keys,ticks), mouse_move(right,down) in relative degrees (omit a stationary axis),
mouse_left(ticks) holds at the crosshair, mouse_right() uses at the crosshair, hotbar(slot) selects
1–9, gui_click(button) clicks a slot, escape() closes a window, wait(ticks) idles. Use {} for
parameterless inputs. Each call returns the resulting view. 20 ticks is about one second."""


def configure_direct_act(spec):
    fields = dict(primitive={'type': 'string', 'enum': list(DIRECT_INPUTS)}, target=VISUAL_TARGET,
                  revision=INT, input={**object_schema(DIRECT_FIELDS), 'required': []})
    if 'intent' in spec['inputSchema']['properties']:
        fields['intent'] = spec['inputSchema']['properties']['intent']
    spec.update(inputSchema=object_schema(fields), description=DIRECT_DESCRIPTION)


def player_instructions(profile, *, planning, memory, review, control='motor', front_only=False):
    from ..agent.vision_policy import (AUTONOMY_INSTRUCTION, TOOL_INTENT_PROMPT,
        TASK_GRAPH_PLANNING_INSTRUCTION, TASK_GRAPH_INLINE_INSTRUCTION)
    text = """Control one Minecraft survival player using the manipulation MCP tools. Call initialize first.
Use [u,v] in [0,1] normalized within the selected view, measured from its top left. act needs its current image_ref and revision.
Delegate one local operation on the selected surface to the motor. A player can open and inspect
a container, transfer specified items and quantities, operate a device, wait, and walk. The
motor sees its own successive images and operates the actual game GUI. Its reported result,
inventory and last evidence frame are public. Keep track of observed landmarks and progress.
Use look to turn in place. World time runs continuously, including during inference.
Verify the requested quantities and destination against observed evidence, then call finish."""
    if control == 'direct':
        text = """Control one Minecraft survival player directly. Call initialize first. In the four world views, the
front image shows your actual aim, with the crosshair at its center. Moving the mouse in positive right
or down degrees turns right or down. W/A/S/D move forward/left/back/right relative to where you
face. Space jumps, Shift sneaks, Ctrl sprints. Keys are released after the requested ticks.
Right-click a reachable block under the crosshair to use it. In an open GUI click a slot by its
normalized image point, left to pick/place, right to split/place one, shift_left to quick-transfer.
Use Escape to close. Inspect the returned screen and player feedback after each input. The
world clock continues during inference. Call finish when your evidence supports completion."""
    if front_only:
        text = text.replace("In the four world views, the\nfront image", "The first-person front image")
    text += '\n'+AUTONOMY_INSTRUCTION+'\n'+TOOL_INTENT_PROMPT
    if memory:
        text += ('\nUse public state_memory and task_notes to keep a compact record of landmarks, '
                 'goals, uncertainties and verified results. Read goal-tree/SKILL.md to maintain '
                 'the task hierarchy. After failure, check the click crop and revisit your assumptions.')
    if review:
        text += '\ninitialize can retrieve a previously published view by reference for comparison.'
    if planning:
        text += TASK_GRAPH_INLINE_INSTRUCTION if profile=='minimal' else TASK_GRAPH_PLANNING_INSTRUCTION
    return text
