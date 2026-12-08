"""RGB model instructions and a Responses loop that attaches actual image pixels."""
import time
from concurrent.futures import ThreadPoolExecutor
from .policies import ResponsesPolicy
from .agent_loop import LoopConfig, VisualToolLoop

MINIMAL_PROMPT = '''Complete the task using the robot's cameras, sensors and tools. Start with initialize({}). Choose targets in the latest labeled views. An attempted action can change the scene even when it fails.
If repeated actions make no progress, including when they undo each other, change your approach. Retry when you have a concrete reason to expect new information or progress.
End the episode with the finish tool.
'''
BASIC_SKILL_INSTRUCTION = '''
Read visual-manipulation/SKILL.md using read_skill. It lists the skills for individual operations.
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


def system_prompt(profile='skills', *, rgb_reference_review=False, goal_skill='hierarchical', inline_tool_help=False):
    if goal_skill not in {'hierarchical','tree','none'}: raise ValueError('Unknown goal skill mode')
    prompt = {'minimal':MINIMAL_PROMPT,'basic-skills':BASIC_SKILLS_PROMPT,'goal-tree':GOAL_TREE_PROMPT,
            'skills':SKILLS_BASE_PROMPT + (GOAL_SKILL_INSTRUCTION if goal_skill=='hierarchical' else ''),
            'workflow':WORKFLOW_PROMPT}[profile]
    if inline_tool_help:
        prompt = prompt.replace(BASIC_SKILL_INSTRUCTION,
                                '\nUse list_skills and read_skill for additional workflow guidance when needed.\n')
    if rgb_reference_review:
        prompt += '\nTo compare an earlier view with the current scene, call initialize with reference_image_ref set to the earlier image_ref.\n'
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
        instructions = system_prompt(harness.profile, goal_skill=harness.goal_skill,
                                     rgb_reference_review=harness.rgb_reference_review)
        loop = VisualToolLoop(model=self.model, instructions=instructions,
                              request=self._request_with_observation_jobs,
                              config=LoopConfig(max_turns=self.max_turns, max_tokens=self.max_tokens,
                                                image_history_captures=image_history_captures))
        return loop.run(harness, instruction)
