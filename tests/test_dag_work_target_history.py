"""Run with a staged original DAG actor and its MCP dependencies."""
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from mcp import types
from PIL import Image

from manipulation_agent.agent.planning_subagent import PlanningSubagent
from manipulation_agent.agent.work_target_history import WorkTargetHistory
from test_planning_subagent import PLAN, response


def packet(revision, primitive=None):
    frames, parts = [], []
    for index, view in enumerate(('front', 'back', 'left', 'right')):
        image = Image.new('RGB', (96, 96), (45 * index, revision * 15, 120))
        buf = io.BytesIO()
        image.save(buf, 'PNG')
        data = buf.getvalue()
        frames.append({'view': view, 'image_ref': f'{revision}-{view}', 'mime_type': 'image/png',
                       'sha256': hashlib.sha256(data).hexdigest()})
        parts.append(types.ImageContent(type='image', mimeType='image/png', data=base64.b64encode(data).decode()))
    body = {'ok': True, 'observation': {'observation_mode': 'rgb_only', 'images': frames, 'revision': revision}}
    if primitive:
        body['effect'] = {'status': 'request_processed', 'primitive': primitive}
    return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(body)), *parts])


class WorkTargets(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name)
        self.requests = []
        self.planner = self.connect()
        self.planner.observe('initialize', {}, packet(0))
        self.assertTrue(self.planner.consult('initial')['ok'])
        self.planner.update([], 'a', '')

    def connect(self):
        def request(payload):
            self.requests.append(payload)
            return response(PLAN)
        return PlanningSubagent(instruction='Serve cups.', model='test', effort='low',
                                request=request, output=self.output, capabilities='public RGB')

    def act(self, rev, view, primitive='grasp', ref=None):
        args = {'primitive': primitive, 'revision': rev, 'target': {'image_ref': ref or f'{rev}-{view}',
                                                                    'point': [0.15, 0.85]}}
        self.planner.observe('act', args, packet(rev + 1, primitive))

    def enable(self):
        self.planner.work_target_history = WorkTargetHistory(self.output)

    def test_consultation_and_reconnection(self):
        self.enable()
        self.act(0, 'left')
        self.planner.consult('first')
        self.assertNotIn('earlier_work_target', json.loads(self.requests[-1]['input'][0]['content'][0]['text']))
        self.act(1, 'front')
        self.planner = self.connect()
        self.enable()
        self.planner.observe('initialize', {}, packet(2))
        self.planner.consult('compare')
        parts = self.requests[-1]['input'][0]['content']
        evidence = json.loads(parts[0]['text'])['earlier_work_target']
        self.assertEqual((evidence['first_image_ref'], evidence['requests'], evidence['latest_request_revision']),
                         ('0-left', 2, 1))
        self.assertEqual(set(evidence['returned_refs'].values()), {f'1-{v}' for v in ('left','right','back','front')})
        photos = [p for p in parts if p['type'] == 'input_image']
        self.assertEqual(len(photos), 5)
        sheet = Image.open(io.BytesIO(base64.b64decode(photos[-1]['image_url'].split(',')[1])))
        # The return tiles come from the four independent cameras and have no copied selection marker.
        for idx, value in enumerate((0, 135, 45, 90), 2):
            self.assertLess(abs(sheet.getpixel((idx % 3 * 408 + 200, idx // 3 * 442 + 180))[0] - value), 6)
        logged = json.loads((self.output / 'events.jsonl').read_text().splitlines()[-2])
        self.assertEqual(logged['image_count'], 5)

    def test_disabled_stale_and_changed_work(self):
        self.act(0, 'left')
        self.act(1, 'front')
        self.planner.consult('default')
        self.assertFalse((self.output / 'work_target_history').exists())
        self.enable()
        self.act(2, 'left')
        self.act(3, 'right', ref='2-left')
        self.assertEqual(self.planner.work_target_history.for_consultation(self.planner), (None, []))
        self.act(4, 'back')
        evidence, _ = self.planner.work_target_history.for_consultation(self.planner)
        self.assertEqual((evidence['first_image_ref'], evidence['requests']), ('2-left', 2))
        self.planner.plan['nodes'][0] = {**self.planner.plan['nodes'][0], 'work': 'Different work'}
        self.assertEqual(self.planner.work_target_history.for_consultation(self.planner), (None, []))
