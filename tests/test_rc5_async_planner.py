"""Exercise both public memory interfaces and a concurrent DAG on one live CPU bridge."""
import asyncio
import json
from pathlib import Path
import sys
import threading

from test_mcp_transports import RGBBridgeFixture
from test_planning_subagent import PLAN, response


class RC5AsyncPlanner(RGBBridgeFixture):
    profile = 'basic-skills'

    async def test_review_old_frame_while_advisor_is_pending(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from manipulation_agent.agent.async_planner import AsyncPlanner
        from manipulation_agent.agent.planning_subagent import PlanningSubagent
        from manipulation_agent.planner_server import create_server

        root = Path(self.temp.name)
        config = root / 'feedback.json'
        config.write_text(json.dumps({
            'mode': 'evidence', 'state': str(root / 'feedback-state.json'),
            'upstream_command': sys.executable,
            'upstream_args': ['-m', 'manipulation_agent.mcp_server', '--bridge', self.url,
                              '--vista-visual-memory', 'on', '--vista-notes', 'on',
                              '--rolling-handoff-steps', '1', '--click-echo', 'on',
                              '--vista-state-dir', str(root / 'vista')],
        }))
        params = StdioServerParameters(command=sys.executable, env=self.env, args=[
            '-m', 'manipulation_agent.evidence_server', '--config', str(config)])
        release = threading.Event()
        captured = []

        def advisor(payload):
            captured.append(payload)
            if not release.wait(15):
                raise TimeoutError('Actor did not make progress during the request')
            return response(PLAN)

        planner = PlanningSubagent(instruction='Serve the cups.', model='fixture', effort='high',
                                   request=advisor, output=root / 'dag', capabilities='look')
        self.addCleanup(planner.events.close)
        bg = AsyncPlanner(planner)
        async with stdio_client(params) as streams, ClientSession(*streams) as upstream:
            await upstream.initialize()
            common = {x.name for x in (await upstream.list_tools()).tools}
            self.assertTrue({'visual_history', 'inspect_views', 'update_notes', 'inspect_target'} <= common)
            self.assertNotIn('plan_task', common)
            server = await create_server(upstream, planner, background=bg)
            try:
                first = await server.call_tool('initialize', {})
                obs = json.loads(first.content[0].text)['observation']
                old = obs['images'][0]['image_ref']
                await server.call_tool('plan_task', {'progress': 'Beginning task.'})
                moved = await server.call_tool('act', {'revision': obs['revision'], 'primitive': 'toggle_on',
                                        'target': {'image_ref': old, 'point': [.5, .5]}})
                now = json.loads(moved.content[0].text)
                self.assertGreater(now['observation']['revision'], obs['revision'])
                self.assertIn('rolling_handoff', now)
                recall = await server.call_tool('initialize', {'reference_image_ref': old})
                recalled = json.loads(recall.content[0].text)
                self.assertEqual(recalled['observation']['revision'], now['observation']['revision'])
                self.assertEqual(recalled['reference_image']['image']['image_ref'], old)
                self.assertEqual([p.data for p in recall.content if p.type == 'image'][-1],
                                 [p.data for p in first.content if p.type == 'image'][0])
                inspect = await server.call_tool('inspect_views', {'question': 'What was visible?',
                                                 'views': [{'label': 'first', 'image_ref': old}]})
                self.assertTrue(any(p.type == 'image' for p in inspect.content))
                release.set()
                await asyncio.wait_for(asyncio.shield(bg.task), 5)
                refreshed = await server.call_tool('visual_history', {})
                notice = json.loads(refreshed.content[-1].text)['async_plan']
                self.assertEqual(notice['actions_since_request'], 1)
                self.assertEqual(notice['status'], 'ready')
                self.assertEqual(len(captured), 1)
                resumed = PlanningSubagent(instruction=planner.instruction, model='fixture', effort='high',
                                           request=advisor, output=root / 'dag', capabilities='look')
                self.addCleanup(resumed.events.close)
                next_session = await create_server(upstream, resumed)
                reopened = await next_session.call_tool('initialize', {})
                saved = json.loads(reopened.content[-1].text)['saved_plan']
                self.assertEqual(saved['nodes'], PLAN['nodes'])
                self.assertEqual(saved['version'], planner.plan['version'])
                again = await next_session.call_tool('initialize', {})
                self.assertFalse(any(p.type == 'text' and '"saved_plan"' in p.text for p in again.content))
            finally:
                release.set()
                bg.close()

    def test_claude_entrypoint_discovers_complete_catalog_in_both_arms(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from unittest.mock import patch
        import os
        from manipulation_agent.clients.claude import ClaudeAdapter
        from manipulation_agent.clients.types import ClientCapability
        from manipulation_agent.contracts import ACTOR_FINISH_CRITERIA

        script = Path(__file__).resolve().parents[1] / 'scripts/run_codex_controller.py'
        spec = spec_from_file_location('joined_controller', script)
        controller = module_from_spec(spec)
        spec.loader.exec_module(controller)
        root = Path(self.temp.name)
        (root / 'config.toml').write_text('[model_providers.fixture]\nname="fixture"\n')
        motor_args = ['-m', 'manipulation_agent.mcp_server', '--bridge', self.url,
                      '--vista-visual-memory', 'on', '--vista-notes', 'on']
        common = ['--client', 'claude', '--model', 'fixture', '--instruction', 'Inspect the kitchen.',
                  '--agent-profile', 'basic-skills', '--rgb-reference-review', '--action-feedback',
                  'evidence', '--mcp-command', sys.executable, '--mcp-args-json', json.dumps(motor_args),
                  '--rolling-handoff-steps', '60', '--state-memory', 'on']
        class ReadyForModel(Exception):
            pass
        schemas = []
        with patch.dict(os.environ, {'CODEX_HOME': str(root), 'PYTHONPATH': self.env['PYTHONPATH']}), \
             patch.object(ClaudeAdapter, 'probe', return_value=ClientCapability('claude', 'available')), \
             patch.object(ClaudeAdapter, 'run', side_effect=ReadyForModel):
            for arm, extra in [('off', []), ('on', ['--async-planner', '--planner-model', 'fixture',
                    '--planner-provider-profile', 'fixture', '--planner-provider-gateway', self.url])]:
                out = root / arm
                with self.assertRaises(ReadyForModel):
                    controller.main([*common, '--output', str(out), *extra], allow_client=True)
                data = json.loads((out / 'mcp_preflight.json').read_text())
                self.assertEqual(data['status'], 'passed')
                prompt = (out / 'claude_project/policy_instructions.md').read_text()
                self.assertIn(ACTOR_FINISH_CRITERIA, prompt)
                self.assertNotIn('blocked or aborted', prompt)
                schemas.append(set(data['tool_names']))
        self.assertTrue({'visual_history','inspect_views','inspect_target','read_notes'} <= schemas[0])
        self.assertEqual(schemas[1] - schemas[0], {'update_plan', 'plan_task'})
        self.assertTrue(schemas[0] <= schemas[1])
