"""Contract for automatically comparing two RGB views around an access change."""
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw
from mcp import types

from manipulation_agent.evidence_server import Feedback, create_server, planner_parts
from manipulation_agent.tools import tool_specs
from test_action_evidence import body, cmd, packet


def scene(region=None):
    image = Image.new('RGB', (160, 160), '#282828')
    if region:
        ImageDraw.Draw(image).rectangle(region, fill='#dddddd')
    return image


MIDDLE = (56, 56, 96, 96)


class ReopenReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_comparison_survives_resume_and_preserves_original_camera_packet(self):
        with tempfile.TemporaryDirectory() as folder:
            config = dict(mode='evidence', state=str(Path(folder) / 'feedback.json'), reopen_reference=True)
            first, closed = packet(0, front=scene(MIDDLE)), packet(1, front=scene())
            current = packet(3, front=scene(MIDDLE), poison=True)
            session = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**s) for s in tool_specs('basic-skills')])),
                call_tool=AsyncMock(side_effect=[first, closed, packet(2, front=scene()), current, current]))
            rpc = await create_server(session, config)
            await rpc.call_tool('initialize', {})
            await rpc.call_tool('act', cmd('close', 0))
            rpc = await create_server(session, config)
            await rpc.call_tool('act', {'primitive':'wait', 'revision':1, 'target':None})
            result = await rpc.call_tool('act', cmd('open', 2))
            self.assertEqual(result, await rpc.call_tool('act', cmd('open', 2)))
            self.assertEqual(session.call_tool.await_count, 5)
            self.assertNotIn('PRIVATE', result.content[0].text)
            claimed = body(result)
            self.assertEqual(claimed['effect']['status'], 'request_processed')
            self.assertEqual(claimed['reference_image']['image'], body(first)['observation']['images'][0])
            self.assertEqual(claimed['reference_image']['revision'], 0)
            self.assertEqual(len(claimed['observation']['images']), 4)
            original, panel = planner_parts(result)
            raw = [p for p in original.content if p.type == 'image']
            self.assertEqual(len(raw), 5)
            self.assertEqual(raw[-1].data, first.content[1].data)
            self.assertEqual([hashlib.sha256(base64.b64decode(p.data)).hexdigest() for p in raw[:4]],
                             [f['sha256'] for f in body(current)['observation']['images']])
            self.assertTrue(panel)
            self.assertTrue(Feedback('evidence', config['state'], reopen_reference=True).inspect(
                {'revision':3, 'image_ref':'front-0', 'point':[.5,.5]}).isError)

    def test_no_comparison_for_unrelated_or_unobservable_changes(self):
        for enabled, mode, new_scene, selected in (
                (False, 'evidence', scene(MIDDLE), (.5,.5)),
                (True, 'sensor_only', scene(MIDDLE), (.5,.5)),
                (True, 'evidence', scene(), (.5,.5)),
                (True, 'evidence', scene((2, 2, 40, 40)), (.15,.15)),
                (True, 'evidence', scene(MIDDLE), (.98,.98)),
                (True, 'evidence', scene((0, 0, 150, 157)), (.5,.5))):
            with self.subTest(enabled=enabled, mode=mode, selected=selected):
                feedback = Feedback(mode, reopen_reference=enabled)
                feedback.receive('initialize', {}, packet(0, front=scene(MIDDLE)))
                feedback.receive('act', cmd('close', 0), packet(1, front=scene()))
                result = feedback.receive('act', cmd('open', 1, selected), packet(2, front=new_scene))
                self.assertNotIn('reference_image', body(result))

    def test_invalidated_or_skipped_observations_retire_both_sides(self):
        for reset in ('gap', 'interrupted'):
            with self.subTest(reset=reset):
                feedback = Feedback('evidence', reopen_reference=True)
                feedback.receive('initialize', {}, packet(0, front=scene(MIDDLE)))
                feedback.receive('act', cmd('close', 0), packet(1, front=scene()))
                if reset == 'interrupted':
                    feedback.invalidate()
                feedback.receive('initialize', {}, packet(3, front=scene()))
                result = feedback.receive('act', cmd('open', 3), packet(4, front=scene(MIDDLE)))
                self.assertNotIn('reference_image', body(result))

    def test_manual_recall_and_a_static_close_stay_distinct(self):
        feedback = Feedback('evidence', reopen_reference=True)
        feedback.receive('initialize', {}, packet(0, front=scene(MIDDLE)))
        feedback.receive('act', cmd('close', 0), packet(1, front=scene(MIDDLE)))
        result = feedback.receive('act', cmd('open', 1), packet(2, front=scene(MIDDLE)))
        self.assertFalse(feedback.last_close)
        self.assertNotIn('reference_image', body(result))
        manual = feedback.receive('initialize', {'reference_image_ref':'old-front'}, packet(2, ref=True))
        self.assertEqual(body(manual)['reference_image']['image']['image_ref'], 'old-front')
        self.assertNotIn('reference_context', body(manual))

    def test_inspection_keeps_the_same_pair_until_motion_or_explicit_recall(self):
        for next_step in ('move', 'recall'):
            with self.subTest(next_step=next_step):
                feedback = Feedback('evidence', reopen_reference=True)
                feedback.receive('initialize', {}, packet(0, front=scene(MIDDLE)))
                feedback.receive('act', cmd('close', 0), packet(1, front=scene()))
                opened = feedback.receive('act', cmd('open', 1), packet(2, front=scene(MIDDLE)))
                args = dict(revision=2, image_ref='front-2', point=[.5,.5])
                inspected = feedback.inspect(args)
                self.assertEqual(body(inspected)['reference_image'], body(opened)['reference_image'])
                rgb, panel = planner_parts(inspected)
                self.assertEqual(len([p for p in rgb.content if p.type == 'image']), 5)
                self.assertTrue(panel)
                if next_step == 'move':
                    next_result = feedback.receive('look', {'revision':2, 'yaw_degrees':5}, packet(3))
                    self.assertNotIn('reference_image', body(next_result))
                else:
                    chosen = feedback.receive('initialize', {'reference_image_ref':'old-front'},
                                              packet(2, front=scene(MIDDLE), ref=True))
                    self.assertEqual(body(chosen)['reference_image']['image']['image_ref'], 'old-front')
                    self.assertNotIn('reference_context', body(chosen))
                    self.assertNotIn('reference_image', body(feedback.inspect(args)))
