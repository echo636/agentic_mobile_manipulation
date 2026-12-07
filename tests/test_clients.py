import importlib.util
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from manipulation_agent.clients import ClientConfig, get_adapter
from manipulation_agent.clients.base import run_process
from manipulation_agent.clients.events import parse_events, write_derived_events, event_path
from manipulation_agent.clients.types import PreparedProject, ClientCapability
from manipulation_agent.tools import tool_specs
from manipulation_agent.reporting.transcript import build_transcript
from manipulation_agent.agent.vision_policy import system_prompt

FIXTURES = Path(__file__).parent / 'fixtures' / 'clients'


class ClientAdapterTests(unittest.TestCase):
    def config(self, root, client='codex', **kwargs):
        return ClientConfig(client, 'provider/model', 'Inspect and finish.', '/usr/bin/python',
                            ['-m', 'manipulation_agent.mcp_server'], root, **kwargs)

    def test_configuration_rejects_non_argv_and_nonpositive_timeout(self):
        with self.assertRaises(ValueError):
            self.config(Path('/unused'), timeout=0)
        with self.assertRaises(ValueError):
            ClientConfig('kimi', 'model', 'task', 'python', 'shell command', Path('/unused'))
        with self.assertRaises(ValueError):
            get_adapter('unknown')

    def test_cli_absence_and_old_cli_are_different_outcomes(self):
        with patch('manipulation_agent.clients.base.shutil.which', return_value=None):
            self.assertEqual(get_adapter('kimi').probe().status, 'unavailable')
        with patch('manipulation_agent.clients.base.shutil.which', return_value='/bin/kimi'), \
             patch('manipulation_agent.clients.base.subprocess.check_output', side_effect=['old', '--model']):
            cap = get_adapter('kimi').probe()
        self.assertEqual(cap.status, 'unsupported')
        self.assertIn('--agent-file', cap.reason)

    def test_codex_preparation_keeps_profile_and_non_policy_tools_disabled(self):
        with tempfile.TemporaryDirectory() as folder:
            prepared = get_adapter('codex').prepare_project(self.config(Path(folder)), 'Task-only policy', ['initialize', 'finish'])
            argv = prepared.argv
            self.assertEqual(argv[:6], ['codex','exec','--ignore-user-config','--skip-git-repo-check','--json','--sandbox'])
            configs = [argv[i+1] for i, v in enumerate(argv[:-1]) if v == '-c']
            self.assertIn('mcp_servers.manipulation.enabled_tools=["initialize", "finish"]', configs)
            self.assertIn('mcp_servers.manipulation.required=true', configs)
            self.assertIn('features.code_mode.direct_only_tool_namespaces=["mcp__manipulation"]', configs)
            self.assertIn('mcp_servers.manipulation.tool_timeout_sec=1020', configs)
            for tool in ['shell_tool', 'view_image', 'multi_agent', 'plugins']:
                self.assertIn(tool, argv)
            self.assertEqual(prepared.env_overlay, {})
            self.assertIsNone(prepared.cwd)
            self.assertTrue(prepared.stdin.endswith('Inspect and finish.'))

    def test_codex_direct_mcp_exposure_omits_tools_from_code_mode_only_when_requested(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            default = get_adapter('codex').prepare_project(self.config(Path(first)), 'Policy', ['act'])
            direct = get_adapter('codex').prepare_project(
                self.config(Path(second), mcp_tool_exposure='direct'), 'Policy', ['act'])
            resumed = get_adapter('codex').prepare_resume(direct, '01a19d72-3a1f-7e32-a85c-479ddc8865a3', 'Continue')
        setting = 'mcp_servers.manipulation.omit_tools_from=["code_mode"]'
        self.assertNotIn(setting, default.argv)
        self.assertIn(setting, direct.argv)
        self.assertIn(setting, resumed.argv)
        with self.assertRaises(ValueError):
            self.config(Path('/unused'), 'kimi', mcp_tool_exposure='direct')
        with self.assertRaises(ValueError):
            self.config(Path('/unused'), mcp_tool_exposure='exec')

    def test_codex_minimal_context_replaces_codex_prompt_and_agent_tool_modes(self):
        bundled = {'models': [{'slug': 'gpt-6-luna', 'context_window': 272000, 'tool_mode': 'code_mode_only',
                               'multi_agent_version': 'v2', 'model_messages': {'instructions_template': 'Codex'},
                               'base_instructions': 'You are Codex', 'apply_patch_tool_type': 'freeform',
                               'use_responses_lite': True, 'supports_search_tool': True,
                               'experimental_supported_tools': ['clock']}]}
        with tempfile.TemporaryDirectory() as folder, \
             patch('manipulation_agent.clients.codex.bundled_model_catalog', return_value=bundled):
            root = Path(folder)
            minimal = get_adapter('codex').prepare_project(self.config(root, codex_context='minimal'), 'Policy', ['act'])
            resumed = get_adapter('codex').prepare_resume(minimal, '01a19d72-3a1f-7e32-a85c-479ddc8865a3', 'Continue')
            catalog = json.loads((root / 'codex_model_catalog.json').read_text())
            record = json.loads((root / 'codex_context.json').read_text())
        configs = [minimal.argv[i + 1] for i, v in enumerate(minimal.argv[:-1]) if v == '-c']
        self.assertFalse(any(c.startswith('developer_instructions=') for c in configs))
        for setting in ['skills.include_instructions=false', 'include_environment_context=false',
                        'model_catalog_json=' + json.dumps(str((root / 'codex_model_catalog.json').resolve()))]:
            self.assertIn(setting, configs)
            self.assertIn(setting, resumed.argv)
        self.assertEqual([m['slug'] for m in catalog['models']], ['gpt-6-luna', 'provider/model'])
        for entry in catalog['models']:
            self.assertEqual(entry['base_instructions'], 'Policy')
            self.assertEqual(entry['context_window'], 272000)
            self.assertFalse({'tool_mode', 'multi_agent_version', 'model_messages'} & set(entry))
            self.assertEqual((entry['use_responses_lite'], entry['supports_search_tool']), (False, False))
        self.assertEqual(record['model_entry'], 'cloned_from:gpt-6-luna')
        with self.assertRaises(ValueError):
            self.config(Path('/unused'), 'kimi', codex_context='minimal')

    def test_codex_mcp_process_uses_selected_checkout_pythonpath(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'PYTHONPATH': '/chosen/checkout/src'}):
            prepared = get_adapter('codex').prepare_project(self.config(Path(folder)), 'Policy', ['act'])
        configs = [prepared.argv[i+1] for i, value in enumerate(prepared.argv[:-1]) if value == '-c']
        self.assertIn('mcp_servers.manipulation.env.PYTHONPATH="/chosen/checkout/src"', configs)

    @unittest.skipUnless(shutil.which('bwrap'), 'bubblewrap is required for the mount regression')
    def test_codex_session_symlink_is_isolated_by_actual_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            user_home = root / 'home'
            client_root = user_home / '.codex'
            client_root.mkdir(parents=True)
            shared_sessions = root / 'shared_sessions'
            shared_sessions.mkdir()
            (shared_sessions / 'prior-session').write_text('unchanged')
            (client_root / 'sessions').symlink_to(shared_sessions, target_is_directory=True)
            output = root / 'episode'
            output.mkdir()
            with patch('pathlib.Path.home', return_value=user_home), patch.dict(
                    os.environ, {'MAS_CLIENT_STATE_ROOT': str(root / 'state')}, clear=True):
                prepared = get_adapter('codex').prepare_project(
                    self.config(output, isolate_client_storage=True), 'Policy', ['finish'])
            marker = client_root / 'sessions' / 'new-session'
            process = subprocess.run([*prepared.mcp_prefix, '--', sys.executable, '-c',
                'from pathlib import Path; import sys; Path(sys.argv[1]).write_text("isolated")',
                str(marker)], capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual((prepared.native_sessions / 'new-session').read_text(), 'isolated')
            self.assertFalse((shared_sessions / 'new-session').exists())
            self.assertEqual((shared_sessions / 'prior-session').read_text(), 'unchanged')

    def test_codex_run_records_explicit_effort_and_only_selected_provider(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'CODEX_HOME': folder}):
            Path(folder, 'config.toml').write_text('''[model_providers.example]
name = "Private endpoint"
base_url = "https://example.invalid/v1"
requires_openai_auth = true
wire_api = "responses"
[mcp_servers.unrelated]
command = "ignored"
''')
            prepared = get_adapter('codex').prepare_project(
                self.config(Path(folder), reasoning_effort='low', model_provider_profile='example'),
                'Task-only policy', ['initialize', 'finish'])
            configs = [prepared.argv[i+1] for i, token in enumerate(prepared.argv[:-1]) if token == '-c']
            self.assertIn('model_reasoning_effort="low"', configs)
            self.assertIn('model_provider="example"', configs)
            self.assertIn('model_providers.example.base_url="https://example.invalid/v1"', configs)
            self.assertNotIn('cli_auth_credentials_store="ephemeral"', configs)
            self.assertFalse(any('unrelated' in value for value in configs))

    def test_api_provider_uses_env_key_without_subscription_fallback(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,
                {'CODEX_HOME':folder,'TEST_RELAY_KEY':'credential-not-for-argv'}):
            Path(folder,'config.toml').write_text('[model_providers.relay]\nname="Relay"\n'
                'base_url="https://example.invalid/v1"\nwire_api="responses"\nenv_key="TEST_RELAY_KEY"\n')
            prepared=get_adapter('codex').prepare_project(
                self.config(Path(folder),model_provider_profile='relay'),'Policy',['finish'])
            self.assertIn('model_providers.relay.env_key="TEST_RELAY_KEY"',prepared.argv)
            self.assertIn('model_providers.relay.requires_openai_auth=false',prepared.argv)
            self.assertIn('cli_auth_credentials_store="ephemeral"',prepared.argv)
            self.assertNotIn('credential-not-for-argv',str(prepared))
            del os.environ['TEST_RELAY_KEY']
            second=Path(folder,'second');second.mkdir()
            with self.assertRaisesRegex(ValueError,'credential environment absent'):
                get_adapter('codex').prepare_project(
                    self.config(second,model_provider_profile='relay'),'Policy',['finish'])

    def test_codex_resume_keeps_model_tool_boundary_and_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            adapter = get_adapter('codex')
            original = adapter.prepare_project(
                self.config(Path(folder), reasoning_effort='low'),
                'Task-only policy', ['initialize', 'look', 'act', 'finish'])
            thread_id = '01a12027-d1b5-7c40-a929-4936344a9ad5'
            resumed = adapter.prepare_resume(original, thread_id, 'Continue from RGB.')
            self.assertEqual(resumed.argv[:3], ['codex', 'exec', 'resume'])
            self.assertEqual(resumed.argv[-2:], [thread_id, '-'])
            self.assertEqual(resumed.cwd, Path(folder, 'empty_workspace'))
            self.assertEqual(resumed.stdin, 'Continue from RGB.')
            self.assertNotIn('--cd', resumed.argv)
            self.assertNotIn('--sandbox', resumed.argv)
            self.assertIn('sandbox_mode="read-only"', resumed.argv)
            self.assertIn('model_reasoning_effort="low"', resumed.argv)
            self.assertIn('mcp_servers.manipulation.enabled_tools=["initialize", "look", "act", "finish"]',
                          resumed.argv)
            for feature in ('shell_tool', 'plugins', 'multi_agent'):
                self.assertIn(feature, resumed.argv)
            # A service retry must see the same private session mount, without
            # falling back to the user's global Codex sessions or credentials.
            from dataclasses import replace
            prefix = ['bwrap', '--bind', '/private/sessions', '/existing/sessions']
            isolated = replace(original, argv=[*prefix, '--', *original.argv],
                mcp_prefix=prefix, native_sessions=Path('/private/sessions'),
                client_storage={'auth_copied': False})
            continued = adapter.prepare_resume(isolated, thread_id, 'Continue from RGB.')
            self.assertEqual(continued.argv, [*prefix, '--', *resumed.argv])
            self.assertEqual(continued.native_sessions, isolated.native_sessions)
            self.assertEqual(continued.client_storage, isolated.client_storage)
            self.assertEqual(continued.mcp_prefix, prefix)
            forked = adapter.prepare_fork(isolated, thread_id, 'Continue from RGB.')
            expected = [*prefix, '--', *resumed.argv]
            expected[len(prefix) + 3] = 'fork'
            self.assertEqual(forked.argv, expected)
            self.assertEqual(forked.native_sessions, isolated.native_sessions)
            self.assertEqual(forked.client_storage, isolated.client_storage)
            self.assertEqual(forked.env_overlay, isolated.env_overlay)
            self.assertEqual(forked.cwd, continued.cwd)

    def test_codex_resume_retains_isolated_native_session_mount(self):
        with tempfile.TemporaryDirectory() as folder:
            adapter = get_adapter('codex')
            original = adapter.prepare_project(self.config(Path(folder)), 'Policy', ['act', 'finish'])
            prefix = ['/usr/bin/bwrap', '--bind', '/episode/sessions', '/native/sessions']
            original.argv = [*prefix, '--', *original.argv]
            original.mcp_prefix = prefix
            original.native_sessions = Path('/episode/sessions')
            resumed = adapter.prepare_resume(original, '01a12027-d1b5-7c40-a929-4936344a9ad5', 'Continue.')
            self.assertEqual(resumed.argv[:len(prefix)+4], [*prefix, '--', 'codex', 'exec', 'resume'])
            self.assertEqual(resumed.native_sessions, original.native_sessions)
            self.assertEqual(resumed.mcp_prefix, prefix)
            self.assertEqual(resumed.cwd, Path(folder, 'empty_workspace'))

    def test_dedicated_task_subscription_routes_actor_and_advisor_on_the_configured_relay(self):
        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            root = home / '.local/share/mas-task-chatgpt'
            root.mkdir(parents=True)
            (root / 'config.toml').write_text(
                '[model_providers.task_chatgpt]\nname="robot"\nbase_url="https://chatgpt.com/backend-api/codex"\n'
                'wire_api="responses"\nrequires_openai_auth=true\n')
            relay = 'http://127.0.0.1:22341'
            with patch('pathlib.Path.home', return_value=home), patch.dict(os.environ, {
                    'CODEX_HOME': str(root), 'MAS_TASK_RESPONSE_RELAY': relay}):
                for index, gateway in enumerate((relay, 'http://127.0.0.1:22342')):
                    out = home / f'case{index}'
                    out.mkdir()
                    cfg = ClientConfig('codex', 'fixture', 'Robot.', 'python', [], out,
                                       model_provider_profile='task_chatgpt', model_provider_gateway=gateway)
                    if gateway == relay:
                        argv = get_adapter('codex').prepare_project(cfg, 'Robot.', ['act']).argv
                        self.assertIn('forced_login_method="chatgpt"', argv)
                    else:
                        with self.assertRaises(ValueError):
                            get_adapter('codex').prepare_project(cfg, 'Robot.', [])

    def test_provider_gateway_changes_transport_only(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True), \
                patch('pathlib.Path.home', return_value=Path(folder)):
            root = Path(folder, '.codex'); root.mkdir()
            (root/'config.toml').write_text('[model_providers.relay]\nname="Relay"\n'
                'base_url="https://example.invalid/v1"\nwire_api="responses"\nstream_max_retries=8\n')
            prepared = get_adapter('codex').prepare_project(self.config(Path(folder),
                model_provider_profile='relay', model_provider_gateway='http://127.0.0.1:18081'), 'Policy', ['act'])
            self.assertIn('model_providers.relay.base_url="http://127.0.0.1:18081"', prepared.argv)
            self.assertIn('model_providers.relay.stream_max_retries=8', prepared.argv)
            self.assertIn('provider/model', prepared.argv)
            self.assertEqual(prepared.stdin, self.config(Path(folder)).prompt)

    def test_codex_accepts_private_http_provider_without_url_credentials(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'CODEX_HOME': folder}):
            config_file = Path(folder, 'config.toml')
            config_file.write_text('''[model_providers.local]
name = "Internal endpoint"
base_url = "http://10.130.136.133/v1"
requires_openai_auth = true
wire_api = "responses"
''')
            prepared = get_adapter('codex').prepare_project(
                self.config(Path(folder), model_provider_profile='local'), 'Task-only policy', ['finish'])
            self.assertIn('model_providers.local.base_url="http://10.130.136.133/v1"', prepared.argv)
            config_file.write_text(config_file.read_text().replace('/v1"', '/v1?token=secret"'))
            second = Path(folder, 'second')
            second.mkdir()
            with self.assertRaisesRegex(ValueError, 'without embedded credentials'):
                get_adapter('codex').prepare_project(
                    self.config(second, model_provider_profile='local'), 'Task-only policy', ['finish'])

    def test_non_codex_projects_have_explicit_tool_boundary_without_auth_copy(self):
        for client in ['opencode', 'kimi']:
            with self.subTest(client=client), tempfile.TemporaryDirectory() as folder:
                prepared = get_adapter(client).prepare_project(self.config(Path(folder), client), 'Task-only policy', ['initialize','finish'])
                self.assertNotIn('HOME', prepared.env_overlay)
                self.assertNotIn('CODEX_HOME', prepared.env_overlay)
                if client == 'opencode':
                    cfg = json.loads((prepared.cwd/'opencode.json').read_text())
                    self.assertEqual(cfg['permission'], {'*':'deny','manipulation_initialize':'allow','manipulation_finish':'allow'})
                    self.assertEqual(cfg['agent']['manipulation']['prompt'], 'Task-only policy')
                else:
                    agent = (prepared.cwd/'agent.yaml').read_text()
                    self.assertIn('tools: []', agent)
                    self.assertNotIn('extend:', agent)
                    self.assertIn('--mcp-config-file', prepared.argv)
                    self.assertEqual(set(json.loads((prepared.cwd/'mcp.json').read_text())['mcpServers']), {'manipulation'})

    def test_each_client_receives_the_selected_profile_prompt_and_catalog(self):
        for profile in ['minimal', 'skills', 'workflow']:
            instructions = system_prompt(profile)
            names = [tool['name'] for tool in tool_specs(profile)]
            self.assertIn('initialize', names)
            for client in ['codex', 'opencode', 'kimi']:
                with self.subTest(profile=profile, client=client), tempfile.TemporaryDirectory() as folder:
                    prepared = get_adapter(client).prepare_project(
                        self.config(Path(folder), client, agent_profile=profile), instructions, names)
                    if client == 'codex':
                        configs = dict(value.split('=', 1) for index, value in enumerate(prepared.argv)
                                       if index > 0 and prepared.argv[index - 1] == '-c')
                        actual = json.loads(configs['developer_instructions'])
                        self.assertEqual(json.loads(configs['mcp_servers.manipulation.enabled_tools']), names)
                    elif client == 'opencode':
                        config = json.loads((prepared.cwd / 'opencode.json').read_text())
                        actual = config['agent']['manipulation']['prompt']
                        self.assertEqual(config['permission'],
                                         {'*': 'deny', **{'manipulation_' + name: 'allow' for name in names}})
                    else:
                        actual = (prepared.cwd / 'system.md').read_text().removesuffix('\n')
                        self.assertIn('system_prompt_path: ./system.md',
                                      (prepared.cwd / 'agent.yaml').read_text())
                    self.assertEqual(actual, instructions)
                    self.assertIn('initialize({})', actual)

    def test_default_prompts_and_skills_do_not_require_hidden_observation_tools(self):
        hidden_tools = r'\b(?:observe|start_observation|get_observation|cancel_observation)\b'
        for profile in ['minimal', 'skills']:
            with self.subTest(profile=profile):
                instructions = system_prompt(profile)
                self.assertNotRegex(instructions, hidden_tools)
                catalog = {tool['name']: tool for tool in tool_specs(profile)}
                self.assertIn('latest labeled views', instructions)
                for term in ('finish(achieved)', 'finish(blocked)', 'closed=true'):
                    self.assertIn(term, instructions)
                self.assertIn('closed=true', catalog['finish']['description'])
                self.assertIn('wait_seconds', catalog['act']['inputSchema']['properties'])
                self.assertNotIn(catalog['finish']['description'], instructions)
        skill_root = Path(__file__).resolve().parents[1] / 'skills'
        for resource in sorted(skill_root.glob('*/SKILL.md')) + sorted(skill_root.glob('*/references/*.md')):
            with self.subTest(resource=resource.relative_to(skill_root)):
                self.assertNotRegex(resource.read_text(), hidden_tools)

    def test_recorded_codex_finish_preserved_byte_for_byte(self):
        source = FIXTURES/'codex_recorded.jsonl'
        before = source.read_bytes()
        result = parse_events(source, 'codex')
        self.assertEqual(result.compat, result.raw_events)
        self.assertTrue(result.formal_finish_observed)
        self.assertEqual(source.read_bytes(), before)
        self.assertTrue(any(e['kind'] == 'tool_result' for e in result.canonical))

    def test_formats_link_calls_results_images_and_replay_without_fabricated_summary(self):
        for client in ['opencode','kimi']:
            with self.subTest(client=client):
                result = parse_events(FIXTURES/f'{client}_format.jsonl', client)
                self.assertEqual(result.tools_called, ['observe','finish'])
                self.assertTrue(result.formal_finish_observed)
                self.assertFalse(any(x['kind'] == 'reasoning_summary' for x in result.canonical))
                calls = [x for x in result.canonical if x['kind'] == 'tool_call']
                results = [x for x in result.canonical if x['kind'] == 'tool_result']
                self.assertEqual([x['call_id'] for x in calls], [x['call_id'] for x in results])
                timeline = build_transcript(result.compat, [], [])
                self.assertEqual(sum(x['kind']=='tool_result' for x in timeline), 2)
                if client == 'kimi':
                    self.assertEqual(results[0]['result']['content'][1]['data'], 'RklYVFVSRQ==')
                    self.assertEqual(sum(x.get('image_count',0) for x in timeline), 1)
                with tempfile.TemporaryDirectory() as folder:
                    root = Path(folder); raw = root/'model_events.jsonl'
                    raw.write_bytes((FIXTURES/f'{client}_format.jsonl').read_bytes())
                    before = raw.read_bytes()
                    write_derived_events(root, result, client)
                    self.assertEqual(raw.read_bytes(), before)
                    self.assertEqual(event_path(root).name, 'model_events.compat.jsonl')

    def test_kimi_wire_failure_retains_call_id_and_error(self):
        events = [{'type':'context.append_loop_event','event':{
            'type':'tool.call','toolCallId':'c1','name':'mcp__manipulation__act','args':{'primitive':'wait'}}},
            {'type':'context.append_loop_event','event':{'type':'tool.result','toolCallId':'c1',
             'result':{'output':'{"ok":false}'},'error':{'message':'transport unavailable'}}}]
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'raw.jsonl'; path.write_text(''.join(json.dumps(e)+'\n' for e in events))
            result=parse_events(path,'kimi')
        self.assertFalse(result.formal_finish_observed)
        self.assertEqual(result.canonical[-1]['call_id'],'c1')
        self.assertEqual(result.canonical[-1]['error']['message'],'transport unavailable')

    def test_unknown_records_do_not_become_success_and_partial_json_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'raw.jsonl'; raw='{"role":"assistant","content":"success"}\n{"unfinished":'
            path.write_text(raw)
            parsed=parse_events(path,'kimi')
            self.assertFalse(parsed.formal_finish_observed)
            self.assertEqual(parsed.invalid_lines,[2])
            self.assertEqual(path.read_text(),raw)

    def test_actual_subprocess_budget_stops_process_and_keeps_partial_raw(self):
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)
            code='import sys,time; print(\'{"unfinished":\',flush=True); time.sleep(60)'
            # Site-package discovery on the shared filesystem can consume this
            # deliberately tiny budget before the fixture writes its first byte.
            project=PreparedProject([sys.executable,'-S','-c',code],None,None)
            result=run_process(project,output,0.2)
            self.assertTrue(result.timed_out)
            self.assertEqual(result.returncode,-signal.SIGTERM)
            self.assertLess(result.duration_seconds,3)
            with self.assertRaises(ProcessLookupError):os.kill(result.pid,0)
            self.assertEqual(parse_events(output/'model_events.jsonl','codex').invalid_lines,[1])

    def test_actual_subprocess_nonzero_exit_remains_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            result=run_process(PreparedProject([sys.executable,'-c','raise SystemExit(7)'],None,None),Path(folder),3)
        self.assertEqual(result.returncode,7)
        self.assertFalse(result.timed_out)

    def test_long_prompt_reaches_a_client_that_starts_reading_late(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            code = 'import sys,time; time.sleep(.25); print(len(sys.stdin.read()))'
            result = run_process(PreparedProject([sys.executable, '-S', '-c', code],
                None, 'x' * 200000), output, 3)
            self.assertEqual(result.returncode, 0)
            self.assertEqual((output / 'model_events.jsonl').read_text().strip(), '200000')

    def test_successful_finish_receipt_reaps_lingering_client_without_task_timeout(self):
        event={'type':'item.completed','item':{'type':'mcp_tool_call','server':'manipulation',
            'tool':'finish','result':{'content':[{'type':'text','text':'{"ok":true,"closed":true}'}]}}}
        raw=json.dumps(event)+'\n'
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)
            code='import sys,time; sys.stdin.read(); print('+repr(raw.rstrip())+',flush=True); time.sleep(60)'
            result=run_process(PreparedProject([sys.executable,'-c',code],None,'task'),output,None,finish_exit_grace=.15)
            self.assertFalse(result.timed_out)
            self.assertTrue(result.finish_received)
            self.assertEqual(result.cleanup_reason,'client_linger_after_successful_finish')
            self.assertEqual(result.returncode,-signal.SIGTERM)
            self.assertLess(result.duration_seconds,3)
            self.assertEqual((output/'model_events.jsonl').read_text(),raw)
            with self.assertRaises(ProcessLookupError):os.kill(result.pid,0)

    def test_failed_requested_and_other_server_finish_do_not_trigger_cleanup(self):
        base={'type':'item.completed','item':{'type':'mcp_tool_call','server':'manipulation',
            'tool':'finish','result':{'content':[{'type':'text','text':'{"ok":true,"closed":true}'}]}}}
        cases=[{**base,'type':'item.started'},
            {**base,'item':{**base['item'],'server':'other'}},
            {**base,'item':{**base['item'],'error':{'message':'failed'}}},
            {**base,'item':{**base['item'],'result':{'content':[{'type':'text','text':'{"ok":false,"closed":true}'}]}}},
            {**base,'item':{**base['item'],'result':{**base['item']['result'],'isError':True}}}]
        for event in cases:
            with self.subTest(event=event),tempfile.TemporaryDirectory() as folder:
                code='import time; print('+repr(json.dumps(event))+',flush=True); time.sleep(.25)'
                result=run_process(PreparedProject([sys.executable,'-c',code],None,None),Path(folder),3,finish_exit_grace=.01)
                self.assertEqual(result.returncode,0)
                self.assertFalse(result.finish_received)
                self.assertIsNone(result.cleanup_reason)
                self.assertFalse(parse_events(Path(folder)/'model_events.jsonl','codex').formal_finish_observed)

    def test_unavailable_client_does_not_start_mcp_or_model(self):
        source=Path(__file__).resolve().parents[1]/'scripts'/'run_codex_controller.py'
        spec=importlib.util.spec_from_file_location('client_controller',source)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/'run'
            argv=['--client','kimi','--model','fixture','--instruction','task',
                  '--mcp-command','python','--mcp-args-json','[]','--output',str(output)]
            with patch('manipulation_agent.clients.base.shutil.which',return_value=None), \
                 patch.object(module,'check_server') as handshake:
                self.assertEqual(module.main(argv,allow_client=True),3)
            handshake.assert_not_called()
            metadata=json.loads((output/'controller.json').read_text())
            self.assertEqual(metadata['status'],'unavailable')
            self.assertIsNone(metadata['task_success'])

    def test_native_replay_reads_compat_without_external_controller(self):
        from manipulation_agent.replay import render_replay
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'run.json').write_text(json.dumps({'run_id':'native-fixture','status':'passed',
                'config':{'observation_mode':'rgb_only','model':'fixture-model'}}))
            (root/'events.jsonl').write_text('')
            (root/'captures.jsonl').write_text('')
            event={'type':'item.completed','source':'native_loop','item':{
                'type':'agent_message','id':'message-1','text':'Recorded public output'}}
            (root/'model_events.compat.jsonl').write_text(json.dumps(event)+'\n')
            data=render_replay(root)
            self.assertTrue(data['has_public_trace'])
            self.assertEqual(data['model'],'fixture-model')
            self.assertIsNone(data['audit'])
            self.assertEqual(data['model_transcript'][0]['source'],'native_loop')
            self.assertTrue((root/'model_public_events.jsonl').exists())
