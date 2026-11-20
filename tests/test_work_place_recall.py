import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent.work_place_recall import related_selection

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from manipulation_agent.planner_server import create_server
    from test_subagent_review import camera
except ModuleNotFoundError:
    PlanningSubagent = None


class PhraseMatching(unittest.TestCase):
    def test_ambiguous_and_unrelated_reports_are_not_selected(self):
        first = {'report': 'I used the long shelf'}
        second = {'report': 'Long shelf on the left'}
        self.assertEqual(related_selection('Collect the bowl on the long shelf', [first]), first)
        self.assertIsNone(related_selection('Move to the long shelf', [first, second]))
        self.assertIsNone(related_selection('Clean the shelf', [first]))


@unittest.skipUnless(PlanningSubagent, 'Run with the staged original DAG actor')
class PlaceRecallContract(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, mode, *, late=False):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        graph = {'nodes': [{'id': 'move', 'work': 'Move a package.', 'after': []},
                           {'id': 'return', 'work': 'Return a cup to the long shelf.', 'after': []}],
                 'next': ['move'], 'memory': [], 'version': 1, 'execution': {'active': 'move', 'completed': {}}}
        (folder / 'plan.json').write_text(json.dumps(graph))
        motor = AsyncMock()
        motor.list_tools.return_value.tools = [types.Tool(name=t, inputSchema={'type': 'object'})
                                               for t in ('act', 'initialize', 'look')]
        feedback = Feedback('evidence')
        async def connect():
            p = PlanningSubagent(instruction='Reset', model=None, effort=None, request=None,
                                 output=folder, capabilities='RGB')
            self.addCleanup(p.events.close)
            p.work_place_recall = mode
            return p, await create_server(motor, p)

        p, server = await connect()
        async def call(name, arguments, revision):
            reply = feedback.receive(name, arguments, camera(revision, 25 + 35 * revision, 'ENGINE_PRIVATE'))
            motor.call_tool.return_value = reply
            out = await server.call_tool(name, arguments)
            self.assertEqual(out.content[:len(reply.content)], reply.content)
            return out
        def act(primitive, revision):
            return {'primitive': primitive, 'revision': revision,
                    'target': {'image_ref': f'{revision}-left', 'point': [.3, .5]}}
        initial = await call('initialize', {}, 0)
        original = [part for part in initial.content if part.type == 'image'][2]
        await call('act', act('place_on_top', 0), 1)
        if late:
            await call('look', {'revision': 1}, 2)
        await server.call_tool('update_plan', {'completed': [{'id': 'move', 'evidence': 'Box on long shelf.'}],
                                               'progress': 'Returning', 'active': 'return'})
        self.assertEqual('place_selection' in p.plan['execution']['completed']['move'], bool(mode and not late))
        # A new transport recovers only this episode's committed report and photo.
        p, server = await connect()
        rev = 2 if late else 1
        await call('initialize', {}, rev)
        count = motor.call_tool.await_count
        result = await call('act', act('grasp', rev), rev+1)
        self.assertEqual(motor.call_tool.await_count, count + 1)
        text = [part.text for part in result.content if part.type == 'text']
        self.assertNotIn('ENGINE_PRIVATE', ''.join(text))
        rows = [json.loads(t) for t in text if '"earlier_place_selections"' in t]
        self.assertEqual(len(rows), int(bool(mode and not late)))
        if rows:
            item, = rows[0]['earlier_place_selections']
            self.assertEqual((item['image_ref'], item['point'], item['report']),
                             ('0-left', [.3, .5], 'Box on long shelf.'))
            self.assertEqual('attached_earlier_image_ref' in rows[0], mode == 'photo')
            if mode == 'photo':
                self.assertEqual(result.content[-1].data, original.data)
                self.assertEqual(rows[0]['attached_earlier_image_ref'], '0-left')
                # A damaged cache may withhold the optional photo while the motor reply and index survive.
                (folder / 'place_photos' / (item['sha256']+'.json')).write_text('{"data":"!"}')
                again = await call('act', act('grasp', rev+1), rev+2)
                self.assertNotIn('attached_earlier_image_ref', again.content[-1].text)
        if not mode:
            self.assertFalse((folder / 'last_place_selection.json').exists())

    async def test_control_index_and_photo_use_the_same_motor_reply(self):
        for mode in (None, 'index', 'photo'):
            with self.subTest(mode=mode):
                await self.exercise(mode)

    async def test_an_intervening_action_breaks_the_placement_report_link(self):
        await self.exercise('photo', late=True)
