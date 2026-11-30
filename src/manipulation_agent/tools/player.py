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


def player_instructions(profile, *, planning, memory, review):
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
