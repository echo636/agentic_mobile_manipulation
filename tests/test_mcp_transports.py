"""Real SDK clients/transports + the real queued bridge with a CPU RGB fixture.

These tests validate wire contracts, not OmniGibson execution or model quality.
"""
import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

from manipulation_agent.mcp_server import loopback_host
from manipulation_agent.tools import tool_specs

HAS_MCP = importlib.util.find_spec('mcp') is not None
ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@unittest.skipUnless(HAS_MCP, 'Install the pinned [mcp] extra for wire integration tests')
class RGBBridgeFixture(unittest.IsolatedAsyncioTestCase):
    profile = "skills"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / 'episode'
        self.env = os.environ.copy()
        self.env['PYTHONPATH'] = str(ROOT / 'src')
        for name in ('MAS_EXECUTION_CLOCK_PATH', 'MAS_EPISODE_DEADLINE_UNIX'):
            self.env.pop(name, None)
        self.port = free_port()
        self.url = f'http://127.0.0.1:{self.port}'
        self.errors = open(Path(self.temp.name) / 'processes.log', 'w+')
        self.addCleanup(self.errors.close)
        # Real main-thread serve loop. Only its post-close cache window is short.
        code = ('from manipulation_agent.transport import bridge; bridge.CLOSED_REPLAY_SECONDS=0.1; '
                'from manipulation_agent.vision_cli import main; raise SystemExit(main())')
        self.backend = subprocess.Popen([sys.executable, '-c', code, '--backend', 'mock',
            '--port', str(self.port), '--output', str(self.output), '--agent-profile', self.profile, '--rgb-reference-review'],
            cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=self.errors)
        self.addCleanup(self.stop, self.backend)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.backend.poll() is not None:
                self.errors.seek(0);self.fail('Mock backend exited before readiness: '+self.errors.read())
            try:
                with opener.open(self.url + '/healthz', timeout=1) as response:
                    self.health = json.load(response)
                    break
            except OSError:
                time.sleep(.03)
        else:
            self.errors.seek(0);self.fail('Mock backend did not become ready: '+self.errors.read())

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait(timeout=5)


class MCPTransports(RGBBridgeFixture):
    @asynccontextmanager
    async def client(self, transport):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.sse import sse_client
        from mcp.client.streamable_http import streamable_http_client
        import httpx
        argv = ['-m', 'manipulation_agent.mcp_server', '--bridge', self.url, '--transport', transport]
        if transport == 'stdio':
            async with stdio_client(StdioServerParameters(command=sys.executable, args=argv,
                                                          env=self.env, cwd=ROOT), errlog=self.errors) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    yield session
            return
        port = free_port()
        process = subprocess.Popen([sys.executable, *argv, '--port', str(port)], cwd=ROOT,
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=self.errors)
        self.addCleanup(self.stop, process)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None: self.fail('FastMCP HTTP process exited')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.1): break
            except OSError: await asyncio.sleep(.03)
        else: self.fail('FastMCP HTTP did not listen')
        if transport == 'sse':
            def factory(headers=None, timeout=None, auth=None):
                return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, trust_env=False)
            async with sse_client(f'http://127.0.0.1:{port}/sse', httpx_client_factory=factory) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    yield session
        else:
            async with httpx.AsyncClient(trust_env=False) as http:
                async with streamable_http_client(f'http://127.0.0.1:{port}/mcp', http_client=http) as streams:
                    async with ClientSession(*streams[:2]) as session:
                        await session.initialize()
                        yield session

    def result(self, response):
        self.assertFalse(response.isError)
        return json.loads(response.content[0].text)

    def check_images(self, response, body):
        metadata = body['observation']['images']
        images = [part for part in response.content if part.type == 'image']
        self.assertEqual(len(images), 4)
        self.assertEqual({x['view'] for x in metadata}, {'front', 'back', 'left', 'right'})
        hashes = []
        for frame, image in zip(metadata, images):
            raw = base64.b64decode(image.data)
            self.assertTrue(raw.startswith(b'\x89PNG\r\n\x1a\n'))
            self.assertEqual(struct.unpack('!II', raw[16:24]), (96, 64))
            self.assertEqual(image.mimeType, frame['mime_type'])
            self.assertEqual(image.meta, {'codex/imageDetail': 'original'})
            self.assertEqual(hashlib.sha256(raw).hexdigest(), frame['sha256'])
            hashes.append(frame['sha256'])
        return hashes

    async def exercise(self, transport):
        async with self.client(transport) as session:
            listed = await session.list_tools()
            self.assertEqual({t.name: t.inputSchema for t in listed.tools},
                             {t['name']: t['inputSchema'] for t in tool_specs('skills', rgb_reference_review=True)})
            self.assertEqual({t.name for t in listed.tools},
                             {'initialize', 'look', 'act', 'finish', 'list_skills', 'read_skill', 'task_notes'})
            observe_spec = next(t for t in listed.tools if t.name == 'initialize')
            self.assertTrue(observe_spec.annotations.readOnlyHint)
            self.assertTrue(observe_spec.annotations.idempotentHint)
            self.assertFalse(observe_spec.meta['mas']['mutates_world'])
            observed = await session.call_tool('initialize', {})
            observation = self.result(observed)
            before = self.check_images(observed, observation)
            self.assertTrue(observation['initialized'])
            self.assertEqual(observation['observation']['capture']['capture_id'], 'mock-capture-1')
            again = self.result(await session.call_tool('initialize', {}))
            self.assertEqual(again['observation'], observation['observation'])
            target = {'image_ref': observation['observation']['images'][0]['image_ref'], 'point': [.5, .5]}
            args = {'primitive': 'toggle_on', 'target': target, 'revision': 0}
            # Owner-thread validation must see booleans/strings/extras unchanged.
            bad = await session.call_tool('act', {**args, 'revision': True})
            self.assertEqual(self.result(bad)['error']['code'], 'invalid_arguments')
            bad_extra = await session.call_tool('initialize', {'unexpected': 'preserve me'})
            self.assertEqual(self.result(bad_extra)['error']['code'], 'invalid_arguments')
            # Archived clients can omit nullable options; exact advertised schema
            # is still unchanged and the harness owns compatibility defaults.
            acted = await session.call_tool('act', args)
            action = self.result(acted)
            self.assertTrue(action['ok'])
            self.assertEqual(action['effect']['verification'], 'executor_operation_only')
            self.assertNotEqual(before, self.check_images(acted, action))
            self.assertNotIn('PRIVATE_OBJECT_NAME', json.dumps(action))
            ref = target['image_ref']
            recalled = await session.call_tool('initialize', {'reference_image_ref': ref})
            body = self.result(recalled)
            self.assertEqual(body['observation'], action['observation'])
            self.assertEqual(body['reference_image']['revision'], 0)
            self.assertEqual(body['reference_image']['image'], observation['observation']['images'][0])
            images = [part for part in recalled.content if part.type == 'image']
            self.assertEqual(len(images), 5)
            self.assertEqual([part.data for part in images[:4]], [part.data for part in acted.content if part.type == 'image'])
            self.assertEqual(images[-1].data, next(part.data for part in observed.content if part.type == 'image'))
            self.assertIn('Historical RGB', recalled.content[-2].text)
            finished = self.result(await session.call_tool('finish', {'outcome': 'achieved', 'reason': 'Green RGB fixture'}))
            self.assertTrue(finished['closed'])
            self.assertNotIn('evaluation', finished)
            evidence_id = action['evidence_id']
        await asyncio.to_thread(self.backend.wait, 5)
        self.assertEqual(self.backend.returncode, 0)
        run = json.loads((self.output / 'run.json').read_text())
        self.assertTrue(run['task_success'])
        closure = json.loads((self.output / 'closure.json').read_text())
        self.assertEqual(closure['phase'], 'result_ready')
        self.assertEqual(closure['origin'], 'controller')
        self.assertIn('reply_sent_at_unix', closure)
        events = [json.loads(line) for line in (self.output / 'events.jsonl').read_text().splitlines()]
        self.assertTrue(any(e.get('id') == evidence_id and e.get('kind') == 'tool_result' for e in events))
        self.assertTrue(any(e.get('kind') == 'tool_call' and e.get('arguments', {}).get('revision') is True for e in events))
        self.assertTrue(any(e.get('kind') == 'tool_call' and e.get('arguments', {}).get('unexpected') == 'preserve me' for e in events))

    async def test_stdio_rgb_evidence_and_exact_schema(self):
        await asyncio.wait_for(self.exercise('stdio'), 90)

    async def test_sse_rgb_evidence_and_exact_schema(self):
        await asyncio.wait_for(self.exercise('sse'), 90)

    async def test_streamable_http_rgb_evidence_and_exact_schema(self):
        await asyncio.wait_for(self.exercise('streamable-http'), 90)

    def test_existing_readonly_preflight_accepts_fastmcp(self):
        from manipulation_agent.transport.mcp_preflight import check_server
        result = check_server(sys.executable, ['-m', 'manipulation_agent.mcp_server', '--bridge', self.url],
                              tool_specs('skills', rgb_reference_review=True), Path(self.temp.name), timeout=90)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['tool_calls'], 0)


class InProcessRobotStack(RGBBridgeFixture):
    profile = 'basic-skills'

    def configs(self, name, shared):
        folder = Path(self.temp.name) / name
        folder.mkdir(exist_ok=True)
        feedback = folder / 'feedback.json'
        feedback.write_text(json.dumps(dict(
            state=str(folder / 'feedback_state.json'), mode='evidence', upstream_command=sys.executable,
            upstream_args=['-m', 'manipulation_agent.mcp_server', '--bridge', self.url])))
        config = dict(directory=str(folder / 'memory'), filtered_hand=True, visual_history=True,
                      state_memory=True, rolling_steps=0, rolling_images=0, notes=True,
                      actor_solver=True, schedule_clock_review=True, schedule_execution_review=True,
                      in_process_robot_stack=shared, upstream_command=sys.executable,
                      upstream_args=['-m', 'manipulation_agent.evidence_server', '--config', str(feedback)])
        path = folder / 'memory.json'
        path.write_text(json.dumps(config))
        return path

    @asynccontextmanager
    async def client(self, name, shared):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        args = ['-m', 'manipulation_agent.memory_server', '--config', str(self.configs(name, shared))]
        server = StdioServerParameters(command=sys.executable, args=args, env=self.env, cwd=ROOT)
        async with stdio_client(server, errlog=self.errors) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session

    def body(self, result):
        self.assertFalse(result.isError, result.content[0].text[:300])
        self.assertNotIn('PRIVATE_OBJECT_NAME', result.content[0].text)
        return json.loads(result.content[0].text)

    async def test_equal_tools_rgb_reconnection_and_single_action(self):
        async with self.client('original', False) as original:
            catalog = await original.list_tools()
            baseline = await original.call_tool('initialize', {})
        async with self.client('shared', True) as session:
            self.assertEqual((await session.list_tools()).model_dump(), catalog.model_dump())
            first = await session.call_tool('initialize', {})
            self.assertEqual(first.model_dump(), baseline.model_dump())
            initial = self.body(first)['observation']
            self.assertEqual(initial['revision'], 0)
            images = [part for part in first.content if part.type == 'image']
            self.assertEqual(len(images), 4)
            self.assertEqual([hashlib.sha256(base64.b64decode(p.data)).hexdigest() for p in images],
                             [frame['sha256'] for frame in initial['images']])
            plan = self.body(await session.call_tool('solve_schedule', {
                'work': [dict(id='a', active_s=10, entry='room')], 'start_zone': 'room',
                'revision': 0, 'version': 0, 'default_transfer_s': 5, 'evidence': 'First public view'}))
            self.assertTrue(plan['ok'])
            args = dict(primitive='toggle_on', revision=0,
                        target={'image_ref': initial['images'][0]['image_ref'], 'point': [.5, .5]})
            acted = self.body(await session.call_tool('act', args))
            self.assertTrue(acted['ok'])
            self.assertEqual(acted['observation']['revision'], 1)
            refused = await session.call_tool('act', args)
            self.assertTrue(refused.isError)
            stale = json.loads(refused.content[0].text)
            self.assertEqual(stale['observation']['revision'], 1)
            self.assertFalse(stale['ok'])
            self.assertEqual(stale['error']['code'], 'stale_observation')
            self.body(await session.call_tool('update_notes', {'working': 'Test reconnect'}))
        async with self.client('shared', True) as session:
            resumed = self.body(await session.call_tool('initialize', {}))
            self.assertEqual(resumed['observation'], acted['observation'])
            self.assertEqual(self.body(await session.call_tool('read_notes', {}))['working'], 'Test reconnect')
            looked = self.body(await session.call_tool('look', {'yaw_degrees': 15, 'revision': 1}))
            self.assertEqual(looked['observation']['revision'], 2)
            closed = self.body(await session.call_tool('finish', {'outcome': 'achieved', 'reason': 'Fixture'}))
            self.assertTrue(closed['closed'])
            self.assertNotIn('evaluation', closed)
        await asyncio.to_thread(self.backend.wait, 5)
        events = [json.loads(line) for line in (self.output / 'events.jsonl').read_text().splitlines()]
        calls = [e for e in events if e['kind'] == 'tool_call']
        self.assertEqual(sum(e.get('arguments') == args for e in calls), 2)

    async def test_preflight_and_fresh_clients_share_only_interpreter_and_persisted_state(self):
        from contextlib import ExitStack
        from unittest.mock import patch
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from manipulation_agent.transport.episode_stdio import EpisodeStdio
        from manipulation_agent.transport.mcp_preflight import check_server

        path = self.configs('warm', True)
        with patch.dict(os.environ, self.env), ExitStack() as stack:
            endpoint = EpisodeStdio(stack, sys.executable, path)
            pid = stack.enter_context(endpoint.run([], path.parent, 30))
            params = StdioServerParameters(command=sys.executable, args=endpoint.args, env=self.env, cwd=ROOT)

            @asynccontextmanager
            async def connect():
                async with stdio_client(params, errlog=self.errors) as streams, ClientSession(*streams) as client:
                    await client.initialize()
                    yield client

            async with connect() as client:
                schema = [t.model_dump(by_alias=True) for t in (await client.list_tools()).tools]
            probe = await asyncio.to_thread(check_server, sys.executable, endpoint.args, schema, path.parent)
            self.assertEqual(probe['tool_calls'], 0)
            self.assertEqual(probe['status'], 'passed')
            async with connect() as client:
                init = self.body(await client.call_tool('initialize', {}))
                self.assertEqual(init['observation']['revision'], 0)
                self.body(await client.call_tool('update_notes', {'working': 'saved'}))
                look = self.body(await client.call_tool('look', {'revision': 0, 'yaw_degrees': 10}))
                self.assertEqual(look['observation']['revision'], 1)
            async with connect() as client:
                self.assertEqual(self.body(await client.call_tool('read_notes', {}))['working'], 'saved')
                self.assertEqual(self.body(await client.call_tool('initialize', {}))['observation'], look['observation'])
                closed = self.body(await client.call_tool('finish', {'outcome': 'blocked', 'reason': 'Fixture'}))
                self.assertTrue(closed['closed'])
                os.kill(pid, 0)
        self.assertFalse(Path(endpoint.address).exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_long_unicode_lines_across_packet_boundaries(self):
        from manipulation_agent.transport.warm_stdio import _lines
        reader = asyncio.StreamReader()
        values = ['x' * 65535 + '计时器' + 'y' * 125000 + '\n', '{}\n', 'end']
        reader.feed_data(''.join(values).encode())
        reader.feed_eof()
        self.assertEqual([x async for x in _lines(reader)], values)

    async def test_finish_can_cancel_action_across_all_layers(self):
        import threading
        from unittest.mock import patch
        from mcp.shared.memory import create_connected_server_and_client_session as connect
        from manipulation_agent import memory_server
        from manipulation_agent.transport.robot_stack import in_process_feedback
        config = json.loads(self.configs('shared', True).read_text())
        started = threading.Event()
        cancelled = threading.Event()
        order = []

        def rpc(url, name, arguments, request_id, **kwargs):
            order.append(name)
            if name == 'act':
                started.set()
                if not cancelled.wait(8):
                    raise TimeoutError('finish was held behind an action')
                return {'ok': False, 'error': {'code': 'episode_cancelled'}}
            cancelled.set()
            return {'ok': True, 'closed': True}

        with patch('manipulation_agent.mcp_server.rpc', side_effect=rpc):
            async with in_process_feedback(config) as feedback:
                async with connect(await memory_server.create_server(feedback, config)) as session:
                    action = asyncio.create_task(session.call_tool('act', {}))
                    try:
                        self.assertTrue(await asyncio.to_thread(started.wait, 3))
                        finish = await asyncio.wait_for(session.call_tool(
                            'finish', {'outcome': 'blocked', 'reason': 'Fixture'}), 4)
                        self.assertTrue(self.body(finish)['closed'])
                        self.assertEqual(order, ['act', 'finish'])
                    finally:
                        cancelled.set()
                        await action


class RobotStackConfiguration(unittest.TestCase):
    def test_custom_upstreams_are_not_silently_replaced(self):
        from manipulation_agent.transport.robot_stack import stack_config
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'feedback.json'
            config = dict(upstream_command=sys.executable,
                          upstream_args=['-m', 'manipulation_agent.evidence_server', '--config', str(path)])
            args = ['-m', 'manipulation_agent.mcp_server', '--bridge', 'http://127.0.0.1:28000']
            def write(command, argv):
                path.write_text(json.dumps(dict(upstream_command=command, upstream_args=argv)))
            write(sys.executable, args)
            self.assertEqual(stack_config(config)[1], args[3])
            for bad in (dict(upstream_command='/other/python'), dict(upstream_args=['custom'])):
                with self.assertRaises(ValueError):
                    stack_config({**config, **bad})
            for command, argv in (('/other/python', args), (sys.executable, args + ['--verbose']),
                                  (sys.executable, args[:3] + ['http://example.com:28000']),
                                  (sys.executable, args[:3] + ['http://user@127.0.0.1:28000'])):
                write(command, argv)
                with self.assertRaises((ValueError, argparse.ArgumentTypeError)):
                    stack_config(config)


class LoopbackBinding(unittest.TestCase):
    def test_loopback_binding_only(self):
        for host in ('127.0.0.1', '::1', 'localhost'):
            self.assertEqual(loopback_host(host), host)
        for host in ('0.0.0.0', '::', '10.76.5.241', 'example.com'):
            with self.assertRaises(argparse.ArgumentTypeError): loopback_host(host)


class ToolContextBinding(unittest.TestCase):
    def test_context_tracks_request_and_episode_without_changing_handler_contract(self):
        from dataclasses import replace
        from unittest.mock import patch
        from manipulation_agent.observations.mock_rgb import MockRGBBackend
        from manipulation_agent.records import Recorder
        from manipulation_agent.runtime.tool_context import ToolContext
        from manipulation_agent.tools import REGISTRY
        from manipulation_agent.runtime.vision_harness import VisionHarness
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'episode'
            harness = VisionHarness(MockRGBBackend(output), Recorder(output, {}), profile='minimal')
            contexts = []
            original = REGISTRY['initialize']
            def capture(context):
                contexts.append(context)
                return original.handler(context)
            with patch.dict(REGISTRY, initialize=replace(original, handler=capture)):
                first = harness.call('initialize', {}, 'request-one')
                second = harness.call('initialize', {}, 'request-two')
            self.assertTrue(first['ok'] and second['ok'])
            self.assertTrue(all(isinstance(ctx, ToolContext) for ctx in contexts))
            self.assertEqual([ctx.request_id for ctx in contexts], ['request-one', 'request-two'])
            self.assertEqual(contexts[0].tool_name, 'initialize')
            self.assertEqual(contexts[0].profile, 'minimal')
            harness.call('act', {'primitive': 'release', 'target': None, 'revision': 0}, 'move')
            self.assertEqual(contexts[0].revision, 1)


if __name__ == '__main__': unittest.main()
