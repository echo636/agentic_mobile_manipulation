"""Exercise both public memory interfaces and a concurrent DAG on one live CPU bridge."""
import asyncio
import json
import shutil
import unittest
from pathlib import Path
import sys
import threading

from test_mcp_transports import RGBBridgeFixture
from test_planning_subagent import PLAN, response


class OriginalMotorIntegration(RGBBridgeFixture):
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
                              ],
        }))
        memory_config = root / 'memory.json'
        memory_config.write_text(json.dumps(dict(directory=str(root / 'memory'), visual_history=True, notes=True,
            state_memory=True, rolling_steps=1, rolling_images=0, upstream_command=sys.executable,
            upstream_args=['-m', 'manipulation_agent.evidence_server', '--config', str(config)])))
        params = StdioServerParameters(command=sys.executable, env=self.env, args=[
            '-m', 'manipulation_agent.memory_server', '--config', str(memory_config)])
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
                inspected = await server.call_tool('inspect_views', {'question': 'Magnify the target.',
                    'views': [{'label': 'target', 'image_ref': old, 'region': [.25, .25, .75, .75]}]})
                crop = json.loads(inspected.content[0].text)['views'][0]['image_ref']
                self.assertTrue(crop.startswith('crop-'))
                invalid = await upstream.call_tool('act', {'revision': obs['revision'], 'primitive': 'toggle_on',
                    'target': {'image_ref': 'crop-unknown', 'point': [.5, .5]}})
                self.assertFalse(json.loads(invalid.content[0].text)['error']['action_step_used'])
                moved = await server.call_tool('act', {'revision': obs['revision'], 'primitive': 'toggle_on',
                    'target': {'image_ref': crop, 'point': [.25, .75]}})
                resolved = moved.meta['resolved_camera_target']
                self.assertEqual(resolved['image_ref'], old)
                self.assertAlmostEqual(resolved['point'][0], .375, delta=.025)
                self.assertAlmostEqual(resolved['point'][1], .625, delta=.025)
                now = json.loads(moved.content[0].text)
                self.assertGreater(now['observation']['revision'], obs['revision'])
                self.assertIn('rolling_handoff', now)
                await server.call_tool('update_notes', {'scene_map': 'Starting view ' + old})
                self.assertIn(old, (await server.call_tool('read_notes', {})).content[0].text)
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
                source = json.loads(captured[0]['input'][0]['content'][0]['text'])
                self.assertEqual(source['actor_visible_state_memory'], json.loads(first.content[0].text)['state_memory'])
                self.assertNotIn('_private_odometry', source['actor_visible_state_memory'])
                refused = await upstream.call_tool('look', {'revision': now['observation']['revision'], 'yaw_degrees': 30})
                self.assertEqual(json.loads(refused.content[0].text)['error']['code'], 'rolling_handoff_checkpoint')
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

    def test_controller_starts_all_four_conditions_with_original_motor(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from unittest.mock import patch
        import os
        from manipulation_agent.clients.claude import ClaudeAdapter
        from manipulation_agent.clients.types import ClientCapability

        script = Path(__file__).resolve().parents[1] / 'scripts/run_codex_controller.py'
        spec = spec_from_file_location('selective_controller', script)
        controller = module_from_spec(spec)
        spec.loader.exec_module(controller)
        root = Path(self.temp.name)
        (root / 'config.toml').write_text('[model_providers.fixture]\nname="fixture"\n')
        common = ['--client', 'claude', '--model', 'fixture', '--instruction', 'Inspect the kitchen.',
                  '--mcp-command', sys.executable,
                  '--mcp-args-json', json.dumps(['-m', 'manipulation_agent.mcp_server', '--bridge', self.url])]

        class ReadyForActor(Exception):
            pass

        env = {'PYTHONPATH': self.env['PYTHONPATH'], 'CODEX_HOME': str(root)}
        with patch.dict(os.environ, env), patch.object(ClaudeAdapter, 'probe', return_value=ClientCapability('claude', 'available')), patch.object(ClaudeAdapter, 'run', side_effect=ReadyForActor):
            for arm in ('base', 'memory', 'dag', 'dag-memory'):
                with self.subTest(arm=arm):
                    output = root / arm
                    settings = ['--planner-provider-profile', 'fixture', '--planner-provider-gateway', self.url] if 'dag' in arm else []
                    try:
                        controller.main([*common, '--experiment-arm', arm, '--output', str(output), *settings], allow_client=True)
                    except ReadyForActor:
                        pass
                    else:
                        self.fail((output / 'mcp_preflight.json').read_text() if (output / 'mcp_preflight.json').exists() else (output / 'controller.json').read_text()[-700:] + '\n' +
                                  ((output / 'mcp_preflight.stderr.log').read_text()[-1800:] if (output / 'mcp_preflight.stderr.log').exists() else ''))
                    preflight = json.loads((output / 'mcp_preflight.json').read_text())
                    self.assertEqual(preflight['status'], 'passed')
                    tools = preflight['tool_names']
                    self.assertIn('inspect_views', tools)
                    self.assertEqual('update_notes' in tools, 'memory' in arm)
                    self.assertEqual('plan_task' in tools, 'dag' in arm)

    def test_rolling_uses_a_new_client_segment_on_the_same_robot(self):
        import time
        from importlib.util import spec_from_file_location, module_from_spec
        from unittest.mock import patch
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from manipulation_agent.clients.claude import ClaudeAdapter
        from manipulation_agent.clients.types import ClientCapability, ClientRunResult

        root = Path(self.temp.name)
        output = root / 'rolling-run'
        spec = spec_from_file_location('rolling_controller', Path(__file__).resolve().parents[1] / 'scripts/run_codex_controller.py')
        controller = module_from_spec(spec)
        spec.loader.exec_module(controller)
        revisions = []

        async def use_tools():
            params = StdioServerParameters(command=sys.executable, env=self.env,
                                          args=['-m', 'manipulation_agent.memory_server',
                                                '--config', str(output / 'episode_memory_config.json')])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                async def use(name, arguments):
                    result = await session.call_tool(name, arguments)
                    return json.loads(result.content[0].text)
                init = await use('initialize', {})
                revision = init['observation']['revision']
                revisions.append(revision)
                if len(revisions) == 1:
                    step = await use('look', {'revision': revision, 'yaw_degrees': 30})
                    self.assertTrue(step['rolling_handoff']['due'])
                    await use('update_notes', {'working': 'Left drawer checked.'})
                    arguments = {'outcome': 'blocked', 'reason': 'Notes saved for the next session.'}
                    refused = await use('finish', arguments)
                    self.assertFalse(refused['closed'])
                    self.assertFalse(refused['error']['action_step_used'])
                    checkpoint = output / 'episode_memory' / 'handoff-request.json'
                    self.assertEqual(json.loads(checkpoint.read_text()), {'tool': 'finish'})
                    return arguments, refused
                else:
                    self.assertEqual(len(revisions), 2)
                    self.assertEqual(revisions[1], revisions[0] + 1)
                    self.assertIn('Left drawer checked.', str(init['notes']))
                    arguments = {'outcome': 'achieved', 'reason': 'Fixture completed.'}
                    closed = await use('finish', arguments)
                    self.assertTrue(closed['closed'])
                    return arguments, closed

        def segment(project, path, timeout, on_start):
            arguments, result = asyncio.run(use_tools())
            call_id = f'toolu_finish_{len(revisions)}'
            events = [{'type':'assistant','message':{'content':[{'type':'tool_use','id':call_id,
                'name':'mcp__manipulation__finish','input':arguments}]}},
                {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':call_id,
                'content':[{'type':'text','text':json.dumps(result)}]}]}}]
            (path / 'model_events.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))
            return ClientRunResult(0, False, time.time(), .1, 1, result['closed'],
                                   None if result['closed'] else 'memory_handoff')
        with patch.object(ClaudeAdapter,'probe',return_value=ClientCapability('claude','available')), patch.object(ClaudeAdapter,'run',side_effect=segment):
            status = controller.main(['--client','claude','--model','fixture','--instruction','Inspect drawer.',
                '--experiment-arm','memory','--rolling-handoff-steps','1','--output',str(output),
                '--mcp-command',sys.executable,'--mcp-args-json',json.dumps(['-m','manipulation_agent.mcp_server','--bridge',self.url])],allow_client=True)
        self.assertEqual(status, 0)
        self.assertEqual(len(revisions), 2)
        self.assertTrue(json.loads((output/'controller.json').read_text())['formal_finish_observed'])

    def test_claude_text_status_resumes_same_thread_until_finish(self):
        import time
        from importlib.util import spec_from_file_location, module_from_spec
        from unittest.mock import patch
        from uuid import uuid4
        from manipulation_agent.clients.claude import ClaudeAdapter
        from manipulation_agent.clients.types import ClientCapability, ClientRunResult

        root = Path(self.temp.name)
        output = root / 'after-text'
        spec = spec_from_file_location('text_controller', Path(__file__).resolve().parents[1] / 'scripts/run_codex_controller.py')
        controller = module_from_spec(spec)
        spec.loader.exec_module(controller)
        sid = str(uuid4())
        calls = []

        def segment(project, path, timeout, on_start):
            calls.append(project.argv)
            if len(calls) == 1:
                events = [{'type':'assistant','session_id':sid,'message':{'content':[{'type':'text','text':'First shelf checked.'}]}}]
            else:
                self.assertEqual(len(calls), 2)
                self.assertIn('--resume', project.argv)
                self.assertEqual(project.argv[project.argv.index('--resume')+1], sid)
                events = [{'type':'assistant','session_id':sid,'message':{'content':[{'type':'tool_use','id':'toolu_end','name':'mcp__manipulation__finish','input':{'outcome':'blocked','reason':'Fixture stopped.'}}]}},
                          {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'toolu_end','content':[{'type':'text','text':'{"ok":true,"closed":true}'}]}]}}]
            events.append({'type':'result','session_id':sid,'subtype':'success','is_error':False})
            (path/'model_events.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))
            return ClientRunResult(0, False, time.time(), .1, 1, False)
        with patch.object(ClaudeAdapter,'probe',return_value=ClientCapability('claude','available')), patch.object(ClaudeAdapter,'run',side_effect=segment):
            status = controller.main(['--client','claude','--model','fixture','--instruction','Inspect drawer.',
                '--experiment-arm','base','--output',str(output),'--mcp-command',sys.executable,
                '--mcp-args-json',json.dumps(['-m','manipulation_agent.mcp_server','--bridge',self.url])],allow_client=True)
        self.assertEqual(status, 0)
        meta = json.loads((output/'controller.json').read_text())
        self.assertTrue(meta['formal_finish_observed'])
        self.assertEqual([v['mode'] for v in meta['session_continuations']], ['continue_open_turn'])
