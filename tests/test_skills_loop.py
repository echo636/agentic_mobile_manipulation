from pathlib import Path
import tempfile
import unittest
from manipulation_agent.observations.mock_rgb import MockRGBBackend
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.vision_harness import VisionHarness

class SkillsLoopTests(unittest.TestCase):
    def test_solver_guide_matches_the_tools_in_the_episode(self):
        from unittest.mock import patch
        from manipulation_agent.tools import tool_specs
        from manipulation_agent.agent.vision_policy import system_prompt
        direct = system_prompt('basic-skills', inline_tool_help=True)
        self.assertIn('when needed', direct)
        self.assertNotIn('Read visual-manipulation/SKILL.md', direct)
        self.assertIn('Read visual-manipulation/SKILL.md', system_prompt('basic-skills'))
        for available in (False, True):
            catalog = tool_specs('basic-skills')
            if available:
                catalog.append({'name': 'plan_task_graph'})
            with self.subTest(available=available), tempfile.TemporaryDirectory() as tmp, patch(
                    'manipulation_agent.runtime.vision_harness.tool_specs', return_value=catalog):
                root = Path(tmp) / 'run'
                harness = VisionHarness(MockRGBBackend(root), Recorder(root, {'backend': 'mock'}),
                                        profile='basic-skills', goal_skill='none')
                skills = harness.call('list_skills', {}, 'list')['skills']
                self.assertEqual('task-graph-planning' in {s['name'] for s in skills}, available)
                result = harness.call('read_skill', {'name': 'task-graph-planning', 'resource': 'SKILL.md'}, 'read')
                if available:
                    self.assertIn('plan_task_graph', result['text'])
                else:
                    self.assertEqual(result['error']['code'], 'unknown_skill_resource')

    def test_skills_without_forced_summary_plan_or_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'run';r=Recorder(root,{'backend':'mock','observation_mode':'rgb_only'})
            h=VisionHarness(MockRGBBackend(root),r)
            self.assertEqual({t['name'] for t in h.tool_specs()},{'initialize','look','act','finish','list_skills','read_skill','task_notes'})
            self.assertFalse(hasattr(h,'plan'));self.assertFalse(hasattr(h,'memory'))
            self.assertTrue(h.call('list_skills',{},'ls')['skills'])
            self.assertTrue(h.call('read_skill',{'name':'pick-and-place','resource':'SKILL.md'},'read')['text'])
            for name in ['update_plan','remember','recall','observe','start_observation','get_observation','cancel_observation']:
                self.assertEqual(h.call(name,{},name)['error']['code'],'unknown_tool')
            obs=h.call('initialize',{},'obs')['observation']
            args={'primitive':'toggle_on','revision':0,'target':{'image_ref':obs['images'][0]['image_ref'],'point':[.5,.5]}}
            self.assertTrue(h.call('act',args,'valid')['ok'])
            self.assertTrue(h.call('finish',{'outcome':'achieved','reason':'验证灯光'},'done')['closed'])
            from manipulation_agent.replay import build_replay
            steps=build_replay(root)['steps']
            self.assertIsNone(next(s for s in steps if s['tool']=='act')['decision'])


class InlineSkillsProfileTests(unittest.TestCase):
    def test_inline_profile_carries_required_skills_without_reading_tools(self):
        from manipulation_agent.agent.vision_policy import system_prompt
        prompt = system_prompt('skills_inline', require_tool_intent=True)
        for name in ['visual-manipulation/SKILL.md', 'visual-manipulation/references/material-actions.md',
                     'pick-and-place/SKILL.md', 'goal-decomposition/SKILL.md',
                     'goal-decomposition/references/working-state.md']:
            self.assertIn(f'=== {name} ===', prompt)
        for absent in ['list_skills', 'read_skill', 'name: ', '=== failure-recovery', '=== visual-exploration',
                       'Read each relevant resource once', 'Read [references/working-state.md]']:
            self.assertNotIn(absent, prompt)
        self.assertIn('Follow the workflow guidance included at the end of these instructions.', prompt)
        self.assertIn('Follow the included goal-decomposition guidance before acting.', prompt)
        self.assertIn('Workflow guidance, included in full', prompt)
        without_goal = system_prompt('skills_inline', goal_skill='none')
        self.assertNotIn('goal-decomposition', without_goal)
        self.assertIn('=== pick-and-place/SKILL.md ===', without_goal)

    def test_inline_profile_harness_exposes_task_notes_and_freezes_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'run'; r = Recorder(root, {'backend': 'mock', 'observation_mode': 'rgb_only'})
            h = VisionHarness(MockRGBBackend(root), r, profile='skills_inline')
            self.assertEqual({t['name'] for t in h.tool_specs()}, {'initialize', 'look', 'act', 'finish', 'task_notes'})
            self.assertEqual(h.call('read_skill', {'name': 'pick-and-place', 'resource': 'SKILL.md'}, 'r')['error']['code'],
                             'unknown_tool')
            self.assertTrue((root / 'skill_manifest.json').exists())
            self.assertEqual(r.run['config']['agent_profile'], 'skills_inline')
