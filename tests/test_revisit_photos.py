"""Exercise public cross-view recall through the staged original DAG's action tool."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from manipulation_agent.planner_server import create_server
    from manipulation_agent.tools import tool_specs
    from test_action_evidence import cmd, packet
except ModuleNotFoundError:
    PlanningSubagent = None


@unittest.skipUnless(PlanningSubagent, 'Run against the staged original DAG')
class RevisitPhotos(unittest.IsolatedAsyncioTestCase):
    async def test_cross_camera_scheduled_record_uses_exact_previous_rgb_and_survives_reconnect(self):
        for mode in (None, 'photo', 'review'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                stages = [('load', []), ('start', ['load']), ('check', ['start']), ('side', [])]
                schedule = dict(start='start', check='check', during='side', first_check_s=10,
                                completion_earliest_s=None, completion_latest_s=None,
                                inspection_evidence='Look for a visible change.', handoff_after_request='toggle_on')
                (folder / 'plan.json').write_text(json.dumps(dict(nodes=[dict(id=k, work=k, after=d) for k, d in stages],
                    next=['load'], memory=[], version=1, revisits=[schedule], execution=dict(active='load', completed={}))))
                answer = dict(decision='unresolved', cue='The subjects are partly obscured.', next_observation='Inspect the surface.')
                request = Mock(return_value={'output': [dict(type='message', content=[dict(type='output_text', text=json.dumps(answer))])]})
                motor = AsyncMock()
                motor.list_tools.return_value.tools = [types.Tool(**s) for s in tool_specs('basic-skills')]
                feedback = Feedback('evidence')
                async def connect():
                    planner = PlanningSubagent(instruction='Prepare the requested object.', model='advisor', effort='low',
                                               request=request, output=folder, capabilities='RGB')
                    self.addCleanup(planner.events.close)
                    planner.revisit_close_photo = mode
                    planner.work_revisits = planner.request_handoff = True
                    return planner, await create_server(motor, planner)
                async def action(name, args, frame):
                    motor.call_tool.return_value = feedback.receive(name, args, frame)
                    return await server.call_tool(name, args)
                async def select(active, done=()):
                    response = await server.call_tool('update_plan', dict(active=active, progress='Continuing',
                        completed=[dict(id=k, evidence='Observed the change.') for k in done]))
                    self.assertTrue(json.loads(response[0].text)['ok'])
                planner, server = await connect()
                first = packet(0)
                await action('initialize', {}, first)
                close = cmd('close', 0)
                close['target']['image_ref'] = 'back-0'
                await action('act', close, packet(1))
                await select('start', ['load'])
                await action('act', cmd('toggle_on', 1), packet(2))
                await select('side', ['start'])
                # This later close during independent work cannot replace the start's preparation photo.
                await action('act', cmd('close', 2), packet(3))
                planner, server = await connect()
                await select('check')
                reopened = await action('act', cmd('open', 3), packet(4))
                data = [p.data for p in reopened.content if p.type == 'image']
                notes = [json.loads(p.text) for p in reopened.content if p.type == 'text' and p.text.startswith('{')]
                labels = [v['earlier_close_view'] for v in notes if 'earlier_close_view' in v]
                self.assertEqual([v['image_ref'] for v in labels], ['back-0'] if mode else [])
                self.assertEqual(request.call_count, int(mode == 'review'))
                if mode:
                    self.assertEqual(data[-1], first.content[2].data)
                if mode == 'review':
                    self.assertEqual(notes[-1]['planner_revisit_opinion']['advisor_opinion'], answer)
                    sent = [p['image_url'].partition(',')[2] for p in request.call_args.args[0]['input'][0]['content']
                            if p['type'] == 'input_image']
                    self.assertEqual(sent, [p.data for p in packet(4).content[1:]] + [first.content[2].data])
                    self.assertEqual(planner.plan['execution']['active'], 'check')
                again = await action('act', cmd('open', 4), packet(5))
                self.assertFalse(any('earlier_close_view' in getattr(p, 'text', '') for p in again.content))
                self.assertEqual(request.call_count, int(mode == 'review'))
                self.assertEqual(motor.call_tool.await_count, 6)
