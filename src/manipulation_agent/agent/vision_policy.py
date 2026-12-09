"""RGB model instructions and a Responses loop that attaches actual image pixels."""
import time
from concurrent.futures import ThreadPoolExecutor
from .policies import ResponsesPolicy
from .agent_loop import LoopConfig, VisualToolLoop

MINIMAL_PROMPT = '''Complete the user's task using only the robot's RGB images, feedback and manipulation tools.
Start with initialize({}) and inspect the front, back, left and right views. Targets can be selected from any current view without turning first.
For act, use the current revision and target={image_ref: current image reference, point: [x,y]}. Coordinates run from 0 to 1, left to right and top to bottom. Select a visible part of the intended object. Use navigate_to for travel and exploration.
Inspect the returned images and feedback after each action. A failed action may still have moved or released something; reselect from the new images before trying again.
Use wait to let cooking or other timed processes progress. release and wait take target=null; leave unused optional arguments null.
Before finishing, check the requested objects, quantities, locations and states. Call finish with achieved, blocked or aborted and a brief reason, then wait for closed=true.
'''
# Minecraft domain (tools/minecraft_domain.py): same contract and order as MINIMAL_PROMPT, game wording.
MINECRAFT_MINIMAL_PROMPT = '''Complete the user's task in the Minecraft world using only the first-person screenshots, feedback and game action tools.
Start with initialize({}) and inspect the front, back, left and right views. Targets can be selected from any current view without turning first.
For act, use the current revision and target={image_ref: current image reference, point: [x,y]}. Coordinates run from 0 to 1, left to right and top to bottom. Select a visible part of the intended block or creature. Use navigate_to for travel and exploration.
Inspect the returned images and feedback after each action. A failed action may still have changed something; reselect from the new images before trying again.
Use wait to let timed processes progress. wait takes target=null; leave unused optional arguments null.
Before finishing, check the requested items, quantities, locations and states. Call finish with achieved, blocked or aborted and a brief reason, then wait for closed=true.
'''
BASIC_SKILL_INSTRUCTION = '''
After initialize, read visual-manipulation/SKILL.md through list_skills/read_skill. Read visual-exploration, pick-and-place and failure-recovery as needed, and visual-manipulation/references/material-actions.md before cutting or transferring material. Reread a resource only if it is no longer in context.
'''
BASIC_SKILLS_PROMPT = MINIMAL_PROMPT + BASIC_SKILL_INSTRUCTION
GOAL_TREE_PROMPT = BASIC_SKILLS_PROMPT + '''
Read goal-tree/SKILL.md. Use task_notes to maintain a hierarchy of required results, item progress and your next local actions.
'''
SKILLS_BASE_PROMPT = BASIC_SKILLS_PROMPT + '''
Use task_notes when you need persistent working memory. Keep observations, progress and uncertainties concise. Read it when context is missing; use the format required by your planning skill, if present.
'''
GOAL_SKILL_INSTRUCTION = '''
Read goal-decomposition/SKILL.md before acting. Describe the required results, observed state and available operations in task_notes. A write/update returns a proposed operation order with estimated costs and missing prerequisites. Execute the selected work using current RGB, then update what actually happened. Use select to override the proposed next operation.
'''
SKILLS_PROMPT = SKILLS_BASE_PROMPT + GOAL_SKILL_INSTRUCTION
WORKFLOW_PROMPT = BASIC_SKILLS_PROMPT + '''
Use remember and recall to retain useful observations, completed work and uncertainties across the task.
'''
SYSTEM_PROMPT = SKILLS_PROMPT

# Harness option, off by default (system_prompt(scheduling_mode='text'|'program')).
TEXT_SCHEDULING_INSTRUCTION = '''
Before starting local work or multi-item transport, read time-space-scheduling/SKILL.md via read_skill and follow its principles for starting unattended processes early, carrier batching, and single-pass room tracking.
'''

PROGRAM_SCHEDULING_INSTRUCTION = '''
Use schedule_plan (0 action steps) to coordinate timed processes, cross-room carrier batches, and room passes without filling bloated upfront tables: start with a concise plan of the main areas, timed processes, and cross-room transfers (optional subfields can be omitted), and refine or append completed_job_ids / verified_closed_compartments incrementally as you enter new rooms or close stocked compartments. When loading a multi-stage appliance (e.g. stage 1 before stage 2), verify in close-up RGB that you are placing items into the stage-1 appliance rather than an adjacent stage-2 unit. Check schedule_status before calling wait or reopening verified doors.
'''

# Harness option, off by default (system_prompt(planning_mode='task_graph')).
TASK_GRAPH_PLANNING_INSTRUCTION = '''
Planning workflow for this episode: after initialize and before your first act, read task-graph-planning/SKILL.md via read_skill and call plan_task_graph once with the task as you currently understand it; call it again with deltas after each operation you complete, when a passive process starts, and before any wait. Use plan_task_graph (0 action steps) to express observed locations, travel_cost, state_vars, entities (with generic movable and capacity attributes), candidate operations (preconditions, effects, active_duration_s, occupies_hand, passive_duration_s, resolves_unknowns), and terminal goals. Start with a compact graph, mark unobserved quantities unknown: true rather than guessing, execute plan.next_step from current RGB, and pass lightweight deltas (completed_operations, started_passive_operations, updated state_vars or entities) as observations evolve.
'''

TASK_GRAPH_INLINE_INSTRUCTION = '''
Planning workflow for this episode: after initialize and before your first act, call plan_task_graph once with the task as you currently understand it; call it again with deltas after each operation you complete, when a passive process starts, and before any wait. Model one operation per single object transfer or single state change, never several objects in one operation. Use plan_task_graph (0 action steps) to model observed locations, travel_cost, state_vars, entities (movable, capacity), candidate operations (location, preconditions, effects, active_duration_s, occupies_hand, passive_duration_s, resolves_unknowns), and goals. Mark unobserved state variables unknown: true instead of guessing, execute plan.next_step grounded in current RGB, and submit small incremental deltas (completed_operations, started_passive_operations, updated state_vars or entities) as new observations arrive.
'''

# Harness option, off by default (system_prompt(autonomy=True), controller --autonomy-instruction on).
# Operating facts only: who reads the messages, what ending a turn does, and when a stop outcome applies.
# The first sentence and the blocked rule come from the frozen experiment line's prompt
# (terra_direct_mcp_20261104 MINIMAL_PROMPT); the rewritten prompt above no longer states them.
AUTONOMY_INSTRUCTION = '''
Work autonomously through the whole instruction in this episode; nobody reads your messages or replies until you finish. Ending a turn without an accepted finish call only pauses the robot, so keep calling tools instead of reporting progress. Use finish(outcome=blocked) or finish(outcome=aborted) only for a concrete obstacle that persists after materially different attempts, or when no act/look steps remain; work that merely remains to be done is not a reason to stop.
'''

STATE_MEMORY_INSTRUCTION = '''
Each tool response includes state_memory summarizing visited locations, measured point-to-point travel times, current hand state, enclosure open/closed states, and verified placements from earlier steps. Consult state_memory across long horizons instead of revisiting or reopening already-verified closed enclosures unless modifying their contents. You may pass optional short item_label / target_label on act calls so state_memory records your own readable names for items, containers, and surfaces.
'''


TOOL_INTENT_PROMPT = '''Every tool call must include intent: one concise public sentence stating the immediate purpose of this particular call. This includes initialize, look, act, list_skills, read_skill, task_notes and finish, and any other enabled tool. Intent is a required tool argument, not a replacement for task_notes or an occasional progress message. Base it on the task and evidence already available; before initialize, state what you intend to inspect without inventing scene facts. Do not provide a private reasoning transcript.
'''

def _replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('Inline skill rewrite no longer matches its source text: ' + old[:60])
    return text.replace(old, new)


# skills_inline: the skill files the skills prompt requires before acting. In 59 recorded
# Codex episodes these were read in 46-55 episodes; failure-recovery (8),
# visual-exploration (1) and evidence.md (0) stay out. Rewrites remove read_skill steps.
INLINE_SKILL_RESOURCES = (
    ('visual-manipulation', 'SKILL.md', [(
        'Read each relevant resource once; reread only if its instructions are no longer available in context:\n\n'
        '- `visual-exploration`: finding objects and traveling between areas.\n'
        '- `pick-and-place`: carrying, placing and attaching objects.\n'
        '- [references/material-actions.md](references/material-actions.md): cleaning, treating, soaking or cutting, before using those actions.\n'
        '- `failure-recovery`: diagnosing a rejected or partially executed action.\n'
        '- [references/evidence.md](references/evidence.md): deciding whether uncertain results support completion.\n\n',
        '')]),
    ('visual-manipulation', 'references/material-actions.md', []),
    ('pick-and-place', 'SKILL.md', []),
    ('goal-decomposition', 'SKILL.md', [(
        'Read [references/working-state.md](references/working-state.md) for the format before the initial write.',
        'Use the format in goal-decomposition/references/working-state.md below for the initial write.')]),
    ('goal-decomposition', 'references/working-state.md', []),
)
# Rewrites follow the 2026-11 prompt layout: one skill-reading paragraph, one planning paragraph.
INLINE_PROMPT_REWRITES = [
    (BASIC_SKILL_INSTRUCTION, '\nFollow the workflow guidance included at the end of these instructions.\n'),
]
INLINE_GOAL_REWRITE = ('Read goal-decomposition/SKILL.md before acting.',
                       'Follow the included goal-decomposition guidance before acting.')


def inline_skill_guidance(goal_skill='hierarchical'):
    from .skill_runtime import skill_root
    root, sections = skill_root(), []
    for name, resource, rewrites in INLINE_SKILL_RESOURCES:
        if name == 'goal-decomposition' and goal_skill == 'none':
            continue
        text = (root / name / resource).read_text()
        if text.startswith('---\n'):
            text = text.split('\n---\n', 1)[1]
        for old, new in rewrites:
            text = _replace_once(text, old, new)
        sections.append(f'=== {name}/{resource} ===\n{text.strip()}\n')
    return ('\nWorkflow guidance, included in full. There are no skill-reading tools.\n\n' + '\n'.join(sections))


def system_prompt(profile='skills', *, goal_skill='hierarchical', require_tool_intent=False,
                  autonomy=False, scheduling_mode='none', state_memory=False, planning_mode='off', domain='robot'):
    if goal_skill not in {'hierarchical','tree','none'}: raise ValueError('Unknown goal skill mode')
    if domain not in {'robot', 'minecraft'}: raise ValueError('Unknown tool domain')
    # Minecraft: no game skill documents yet, so only the minimal profile; the domain-free harness additions
    # (task-graph planner, memory switches, autonomy) are allowed on top of it (2026-12-09 ablation ladder).
    if domain == 'minecraft' and (profile != 'minimal' or scheduling_mode != 'none'):
        raise ValueError('The minecraft domain has only the minimal profile so far (no game skills yet)')
    if scheduling_mode not in {'none', 'text', 'program'}: raise ValueError('Unknown scheduling mode')
    if planning_mode not in {'off', 'task_graph'}: raise ValueError('Unknown planning mode')
    if profile == 'skills_inline':
        prompt = SKILLS_BASE_PROMPT
        for old, new in INLINE_PROMPT_REWRITES:
            prompt = _replace_once(prompt, old, new)
        if goal_skill == 'hierarchical':
            prompt += _replace_once(GOAL_SKILL_INSTRUCTION, *INLINE_GOAL_REWRITE)
        prompt += inline_skill_guidance(goal_skill)
    else:
        prompt = {'minimal':MINECRAFT_MINIMAL_PROMPT if domain == 'minecraft' else MINIMAL_PROMPT,
                  'basic-skills':BASIC_SKILLS_PROMPT,'goal-tree':GOAL_TREE_PROMPT,
                  'skills':SKILLS_BASE_PROMPT + (GOAL_SKILL_INSTRUCTION if goal_skill=='hierarchical' else ''),
                  'workflow':WORKFLOW_PROMPT}[profile]
    if scheduling_mode == 'text':
        prompt += TEXT_SCHEDULING_INSTRUCTION
    elif scheduling_mode == 'program':
        prompt += PROGRAM_SCHEDULING_INSTRUCTION
    if state_memory:
        prompt += STATE_MEMORY_INSTRUCTION
    if planning_mode == 'task_graph':
        prompt += (TASK_GRAPH_INLINE_INSTRUCTION if profile in {'minimal', 'skills_inline'}
                   else TASK_GRAPH_PLANNING_INSTRUCTION)
    if autonomy:
        prompt += (_replace_once(AUTONOMY_INSTRUCTION, 'pauses the robot', 'pauses the player')
                   if domain == 'minecraft' else AUTONOMY_INSTRUCTION)
    if require_tool_intent:
        intent = TOOL_INTENT_PROMPT
        if profile == 'skills_inline':
            intent = _replace_once(intent, 'list_skills, read_skill, ', '')
        prompt = intent + prompt.replace(
            'initialize({})', 'initialize(intent="Inspect the initial four views to locate the task-relevant items.")')
    return prompt


class RGBResponsesPolicy(ResponsesPolicy):
    def _request_with_observation_jobs(self, harness, payload):
        # Only network I/O runs on a worker; all render/physics stays on the owner thread.
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self._request, payload, deadline=harness.deadline)
            while not future.done():
                harness.tick_background()
                time.sleep(.01)
            return future.result()

    def run(self, harness, instruction, *, image_history_captures=0):
        loop = VisualToolLoop(model=self.model, instructions=system_prompt(harness.profile,goal_skill=harness.goal_skill,
            require_tool_intent=getattr(harness, 'require_tool_intent', False),
            state_memory=getattr(harness, 'state_memory_enabled', False),
            planning_mode=getattr(harness, 'planning_mode', 'off')),
                              request=self._request_with_observation_jobs,
                              config=LoopConfig(max_turns=self.max_turns, max_tokens=self.max_tokens,
                                                image_history_captures=image_history_captures))
        return loop.run(harness, instruction)
