"""Public RGB agent tools. Historical oracle contracts are not this catalog."""
from dataclasses import replace
from .base import REGISTRY, ToolMetadata
from . import observation, action, planning, memory, skills, session, surround, notes, schedule, task_graph
from copy import deepcopy
from .intent import INTENT_SCHEMA, PROTOCOL as INTENT_PROTOCOL
from ..executors.primitives import HELD_TARGET_DESCRIPTION

MINIMAL_TOOLS = frozenset({'initialize', 'look', 'act', 'finish'})
BASIC_SKILL_TOOLS = MINIMAL_TOOLS | {'list_skills', 'read_skill'}
SKILL_TOOLS = BASIC_SKILL_TOOLS | {'task_notes'}
INLINE_SKILL_TOOLS = MINIMAL_TOOLS | {'task_notes'}
PROFILE_TOOLS = {'minimal': MINIMAL_TOOLS, 'basic-skills': BASIC_SKILL_TOOLS, 'goal-tree': SKILL_TOOLS,
                 'skills': SKILL_TOOLS, 'skills_inline': INLINE_SKILL_TOOLS}

# Execution hints, not additional permission gates or changed input contracts.
_METADATA = {
    'initialize': ToolMetadata(read_only=True, idempotent=True),
    'observe': ToolMetadata(read_only=True),
    'look': ToolMetadata(mutates_world=True, requires_fresh_observation=True),
    'act': ToolMetadata(mutates_world=True, requires_fresh_observation=True),
    'finish': ToolMetadata(closes_episode=True),
    'list_skills': ToolMetadata(read_only=True, idempotent=True),
    'read_skill': ToolMetadata(read_only=True, idempotent=True),
    'task_notes': ToolMetadata(),
    'schedule_plan': ToolMetadata(read_only=True),
    'plan_task_graph': ToolMetadata(read_only=True),
    'start_observation': ToolMetadata(read_only=True),
    'get_observation': ToolMetadata(read_only=True),
    'cancel_observation': ToolMetadata(read_only=True),
    'update_plan': ToolMetadata(),
    'remember': ToolMetadata(requires_fresh_observation=True),
    'recall': ToolMetadata(read_only=True, idempotent=True),
}
for _name, _metadata in _METADATA.items():
    if _name in REGISTRY:
        REGISTRY[_name] = replace(REGISTRY[_name], metadata=_metadata)

def tool_specs(profile='skills', *, require_intent=False, scheduling_mode='none', planning_mode='off',
               rgb_reference_review=False, arm_executor='ideal', astra_control_scope=None):
    if profile not in {*PROFILE_TOOLS, 'workflow'}:
        raise ValueError('Unknown agent profile')
    if scheduling_mode not in {'none', 'text', 'program'}:
        raise ValueError('Unknown scheduling mode')
    if planning_mode not in {'off', 'task_graph'}:
        raise ValueError('Unknown planning mode')
    allowed = PROFILE_TOOLS.get(profile)
    if allowed is not None and scheduling_mode == 'program':
        allowed = allowed | {'schedule_plan'}
    if allowed is not None and planning_mode == 'task_graph':
        allowed = allowed | {'plan_task_graph'}
    result = []
    for t in REGISTRY.values():
        if profile == 'workflow' and t.name == 'schedule_plan' and scheduling_mode != 'program':
            continue
        if profile == 'workflow' and t.name == 'plan_task_graph' and planning_mode != 'task_graph':
            continue
        if profile != 'workflow' and t.name not in allowed: continue
        schema = deepcopy(t.schema)
        metadata = {'profile': profile, **t.metadata.as_dict()}
        description = t.description
        if t.name == 'act' and arm_executor == 'astra':
            description = action.JOINT_ARM_DESCRIPTION
            if astra_control_scope in (None, 'whole-body'):
                description += (" The motor agent chooses and coordinates both hands, the trunk and local base "
                                "for the requested effect. For release, select the held item to let go of, "
                                "or use a null target to release all held items.")
                description += " " + HELD_TARGET_DESCRIPTION
            else:
                description += " Release takes a null target."
        if rgb_reference_review and t.name == 'initialize':
            description = observation.REFERENCE_REVIEW_DESCRIPTION
            schema['properties']['reference_image_ref'] = {'type': ['string', 'null'], 'minLength': 1}
        if profile == 'goal-tree' and t.name == 'task_notes':
            schema['properties']['operation']['enum'] = ['read', 'write', 'update']
            description = ('Store the model-authored goal tree and progress. read returns notes and recent public action receipts; '
                'write replaces the JSON text; update merges goals by id and replaces other supplied fields. '
                'Omitted goals persist; supply active when updating the current local plan. '
                'Use the current expected_version for writes/updates, initially 0. For read, content and expected_version are null. '
                'Notes do not execute actions, choose goals, search plans or verify task success.')
        if require_intent:
            schema['properties']['intent'] = deepcopy(INTENT_SCHEMA)
            schema['required'].append('intent')
            metadata['tool_intent_protocol'] = INTENT_PROTOCOL
            description += ' Include intent stating the immediate purpose of this call.'
        result.append({'name':t.name,'description':description,'inputSchema':schema,
                       'annotations':t.metadata.annotations(),
                       '_meta':{'mas':metadata}})
    return result
