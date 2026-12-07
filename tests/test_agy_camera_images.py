import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from manipulation_agent.clients.agy_images import attach_camera_images


class AgyCameraTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = Path('/test-user/.gemini/antigravity-cli')
        self.history = {'contents': []}

    def response(self, step, data, *, server='manipulation'):
        folder = Path('brain/12345678-1234-1234-1234-123456789abc/.system_generated/steps') / str(step)
        (self.root / folder).mkdir(parents=True)
        result = {'id': str(step), 'name': 'call_mcp_tool', 'response': {}}
        refs = []
        for i, frame in enumerate(data):
            media = folder / f'media_{i}.jpg'
            (self.root / media).write_bytes(frame)
            refs.append('[Resource offloaded to ' + (self.cli / media).as_uri() + ']')
        result['response']['output'] = '\n'.join(refs)
        self.history['contents'].extend([
            {'parts': [{'functionCall': {'id': str(step), 'name': 'call_mcp_tool', 'args': {'ServerName': server}},
                        'thoughtSignature': 'preserved'}]},
            {'parts': [{'functionResponse': result}]},
        ])
        return result

    def attach(self):
        return attach_camera_images(self.history, self.root, self.cli)

    def test_latest_receipt_keeps_exact_images_order_and_ids(self):
        first = self.response(1, [b'a', b'b'])
        next_result = self.response(2, [b'c', b'd'])
        unrelated = self.response(3, [b'e'], server='another-server')
        self.assertEqual(len(self.attach()), 2)
        self.assertNotIn('parts', first)
        self.assertNotIn('parts', unrelated)
        self.assertEqual(next_result['id'], '2')
        self.assertEqual([base64.b64decode(p['inlineData']['data']) for p in next_result['parts']], [b'c', b'd'])
        self.assertEqual(self.history['contents'][2]['parts'][0]['thoughtSignature'], 'preserved')
        self.assertEqual(self.attach(), [])

    def test_native_inline_and_offloaded_images_can_share_a_receipt(self):
        response = self.response(1, [b'first', b'second'])
        response['parts'] = [{'inlineData': {'mimeType': 'image/jpeg', 'data': 'Zmlyc3Q='}}]
        self.assertEqual(len(self.attach()), 1)
        self.assertEqual(len(response['parts']), 2)

    def test_missing_current_frame_cannot_be_silently_replaced_by_an_old_one(self):
        self.response(1, [b'old'])
        self.response(2, [b'current'])
        next(self.root.glob('brain/*/.system_generated/steps/2/media_0.jpg')).unlink()
        with self.assertRaises(FileNotFoundError):
            self.attach()
