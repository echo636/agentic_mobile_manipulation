"""Actual HTTP transport checks, with a local provider and no model API calls."""
from concurrent.futures import ThreadPoolExecutor
import copy
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from manipulation_agent.provider_gateway import make_server
from manipulation_agent.agent.image_pruning import prune_stale_images, count_images, PLACEHOLDER


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class ProviderGatewayTests(unittest.TestCase):
    def setUp(self):
        proxy = patch.dict(os.environ, {'no_proxy': '127.0.0.1,localhost'})
        proxy.start()
        self.addCleanup(proxy.stop)

    def observation(self, revision):
        return {'type': 'custom_tool_call_output', 'call_id': 'call-'+str(revision),
                'output': [{'type': 'input_text', 'text': 'exact receipt '+str(revision)},
                           *[{'type': 'input_image', 'image_url': 'data:image/jpeg;base64,'+str(revision)+view,
                              'detail': 'original'} for view in ('front', 'back', 'left', 'right')]]}

    def test_camera_closure_invalidates_the_last_image_bearing_item(self):
        initial_call = dict(type='function_call', name='initialize', namespace='mcp__manipulation', call_id='call-1')
        initial = self.observation(1)
        for tool, result in [('finish', {'ok': True, 'closed': True}),
                             ('act', {'ok': False, 'error': {'code': 'observation_unavailable'}}),
                             ('look', {'ok': False, 'error': {'code': 'episode_cancelled'}})]:
            call = dict(type='function_call', name='mcp__manipulation__' + tool, call_id='close')
            output = dict(type='function_call_output', call_id='close',
                          output=[dict(type='input_text', text='Wall time: 0.1 seconds\nOutput:'),
                                  dict(type='input_text', text=json.dumps(result))])
            before = {'input': [initial_call, initial, call, output]}
            payload = copy.deepcopy(before)
            stats = prune_stale_images(payload)
            self.assertEqual(stats, {'image_items': 1, 'kept_images': 0, 'dropped_images': 4})
            self.assertEqual(payload['input'][-1], output)
            recovered = self.observation(2)
            before['input'].extend([dict(initial_call, call_id='call-2'), recovered])
            self.assertEqual(prune_stale_images(before, 2)['kept_images'], 4)
            self.assertEqual(before['input'][-1], recovered)
        foreign = {'input':[initial_call, initial, dict(call, name='finish', namespace='other'), output]}
        self.assertEqual(prune_stale_images(foreign)['kept_images'], 4)

    def test_fixed_placeholders_preserve_prefix_until_previous_latest_images(self):
        payload = {'model': 'unchanged', 'input': [
            {'role': 'user', 'content': 'unchanged task'}, self.observation(1),
            {'type': 'message', 'content': [{'type': 'output_text', 'text': 'exact plan'}]},
            self.observation(2)]}
        before = copy.deepcopy(payload)
        stats = prune_stale_images(before)
        self.assertEqual(stats, {'image_items': 2, 'kept_images': 4, 'dropped_images': 4})
        self.assertEqual(before['input'][-1], payload['input'][-1])
        self.assertEqual(before['input'][1]['output'][0], payload['input'][1]['output'][0])
        self.assertEqual(before['input'][1]['output'][1], {'type': 'input_text', 'text': PLACEHOLDER})
        payload['input'].append(self.observation(3))
        after = copy.deepcopy(payload)
        prune_stale_images(after)
        self.assertEqual(before['input'][:3], after['input'][:3])
        self.assertNotEqual(before['input'][3], after['input'][3])
        self.assertEqual(count_images(after), 4)
        stable = copy.deepcopy(after)
        prune_stale_images(after)
        self.assertEqual(after, stable)
        control = copy.deepcopy(payload)
        prune_stale_images(control, 0)
        self.assertEqual(control, payload)

    def test_pruned_labeled_photos_keep_recall_ids_without_repeating_instructions(self):
        old = self.observation(1)
        receipt, *photos = old['output']
        labels = [{'type': 'input_text', 'text': prefix + view + ', image_ref=rgb-00001-' + view}
                  for prefix, view in zip(['RGB view='] * 3 + ['Historical RGB for comparison only. view='],
                                          ('front', 'back', 'left', 'right'))]
        old['output'] = [receipt, *(part for pair in zip(labels, photos) for part in pair)]
        current = self.observation(2)
        before = copy.deepcopy(current)
        payload = {'input': [old, current]}
        self.assertEqual(prune_stale_images(payload)['dropped_images'], 4)
        self.assertEqual(payload['input'][0]['output'], [receipt, *labels])
        self.assertEqual(payload['input'][1], before)

    def test_successive_requested_photos_share_a_comparison_until_the_robot_moves(self):
        def recall(call_id, ref):
            call = dict(type='function_call', name='initialize', namespace='mcp__manipulation', call_id=call_id)
            now = self.observation(2)
            receipt = dict(initialized=True, observation=dict(revision=2, images=[dict(image_ref='2-front')]),
                           reference_image=dict(image=dict(image_ref=ref)))
            now.update(call_id=call_id)
            now['output'][0]['text'] = json.dumps(receipt)
            now['output'].extend([dict(type='input_text', text=f'Historical RGB for comparison only. view=front, image_ref={ref}'),
                                  dict(type='input_image', image_url=ref)])
            return [call, now]

        first, again, second = recall('a', 'old-left'), recall('b', 'old-left'), recall('c', 'old-front')
        sequence = [self.observation(1), *first, *again, *second]
        payload = {'input': copy.deepcopy(sequence)}
        stats = prune_stale_images(payload)
        self.assertEqual(stats['kept_images'], 6)
        self.assertEqual(count_images(payload['input'][2]), 0)
        self.assertEqual(count_images(payload['input'][4]), 1)
        self.assertEqual(payload['input'][4]['output'][-1], first[-1]['output'][-1])
        self.assertEqual(payload['input'][-1], second[-1])
        # Reapplying pruning, as can occur on retries, keeps both requested photos.
        pruned = copy.deepcopy(payload)
        self.assertEqual(prune_stale_images(payload)['kept_images'], 6)
        self.assertEqual(pruned, payload)
        next_action = {'input': [*sequence, self.observation(3)]}
        self.assertEqual(prune_stale_images(next_action)['kept_images'], 4)
        self.assertEqual(next_action['input'][-1], self.observation(3))

    def test_review_can_keep_the_previous_distinct_observation_without_losing_the_zoom(self):
        def camera(call_id, tool, revision):
            call = dict(type='function_call', name=tool, namespace='mcp__manipulation', call_id=call_id)
            result = dict(self.observation(revision), call_id=call_id)
            receipt, *images = result['output']
            result['output'] = [receipt]
            for view, image in zip(('front', 'back', 'left', 'right'), images):
                result['output'].extend([dict(type='input_text', text=f'RGB view={view}, image_ref={revision}-{view}'), image])
            return [call, result]

        before = camera('before', 'act', 8)
        current = camera('current', 'act', 9)
        review = camera('review', 'inspect_target', 9)
        review[1]['output'].append(dict(type='input_image', image_url='requested zoom'))
        source = {'input': before + current + review}

        def filtered(payload, distinct):
            result = copy.deepcopy(payload)
            stats = prune_stale_images(result, 2, distinct_camera_returns=distinct)
            self.assertEqual(stats['kept_images'], count_images(result))
            return result

        legacy = filtered(source, False)
        self.assertEqual(count_images(legacy['input'][1]), 0)
        candidate = filtered(source, True)
        self.assertEqual(candidate['input'][:2], before)
        self.assertEqual(count_images(candidate['input'][3]), 0)
        self.assertEqual(candidate['input'][-2:], review)
        self.assertEqual(filtered(candidate, True), candidate)
        self.assertEqual(count_images(legacy), count_images(candidate))
        # Different pixels, or a second requested crop, cannot be discarded as a pure repeat.
        for index, change in ((-1, dict(type='input_image', image_url='changed')),
                              (0, dict(type='input_image', image_url='another crop'))):
            changed = copy.deepcopy(source)
            if index == -1:
                changed['input'][3]['output'][-1] = change
            else:
                changed['input'][3]['output'].append(change)
            self.assertEqual(filtered(changed, True), filtered(changed, False))

    def test_requested_approach_retains_only_the_original_selected_views_while_travelling(self):
        def result(tool, revision, args, *, old_ref=None):
            ref = str(revision) + '-front'
            cid = tool + str(revision)
            call = dict(type='function_call', name='mcp__manipulation__' + tool, call_id=cid,
                        arguments=json.dumps(args))
            body = dict(observation=dict(revision=revision, images=[dict(image_ref=ref)]))
            parts = [dict(type='input_text', text='RGB view=front, image_ref=' + ref),
                     dict(type='input_image', image_url=ref)]
            if old_ref:
                body.update(initialized=True, reference_image=dict(image=dict(image_ref=old_ref)))
                parts.extend([dict(type='input_text', text='Historical RGB for comparison only. view=front, image_ref=' + old_ref),
                              dict(type='input_image', image_url=old_ref)])
            return [call, dict(type='function_call_output', call_id=cid,
                               output=[dict(type='input_text', text=json.dumps(body)), *parts])]

        seq = result('initialize', 0, {})
        for n in range(1, 5):
            seq += result('act', n, dict(primitive='navigate_to', target=dict(image_ref=f'{n-1}-front')))
        seq += result('initialize', 4, dict(reference_image_ref='2-front'), old_ref='2-front')
        seq += result('act', 5, dict(primitive='navigate_to', target=dict(image_ref='4-front')))
        payload = dict(input=copy.deepcopy(seq))
        self.assertEqual(prune_stale_images(payload, keep_recalled_approach=True)['kept_images'], 4)
        photos = [p['image_url'] for i in payload['input'] for p in i.get('output', []) if p['type']=='input_image']
        self.assertEqual(photos, ['0-front', '1-front', '2-front', '5-front'])
        again = copy.deepcopy(payload)
        prune_stale_images(again, keep_recalled_approach=True)
        self.assertEqual(again, payload)
        for followup in [result('act', 6, dict(primitive='grasp', target=dict(image_ref='5-front'))),
                         result('initialize', 6, dict(reference_image_ref='missing'), old_ref='unknown')]:
            payload = dict(input=copy.deepcopy(seq + followup))
            prune_stale_images(payload, keep_recalled_approach=True)
            self.assertEqual(sum(count_images(i) for i in payload['input'][:-1]), 0)

    def test_image_pruning_on_actual_http_preserves_current_views_and_response(self):
        seen = []
        response = b'data: {"type":"response.completed","response":{"usage":{"input_tokens":42}}}\n\n'

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(response)

        payload = {'model': 'unchanged', 'input': [self.observation(1), self.observation(2)]}
        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            with serving(make_server(('127.0.0.1', 0), upstream, 1, keep_latest_image_items=1)) as local:
                for path in ('/responses', '/responses/compact'):
                    with urlopen(Request(local+path, json.dumps(payload).encode()), timeout=5) as result:
                        self.assertEqual(result.read(), response)
        self.assertEqual([path for path, _ in seen], ['/responses', '/responses/compact'])
        for _, forwarded in seen:
            self.assertEqual(count_images(forwarded), 4)
            self.assertEqual(forwarded['input'][-1], payload['input'][-1])
            self.assertEqual(forwarded['input'][0]['call_id'], payload['input'][0]['call_id'])

    def test_claude_messages_stream_forwards_native_images_and_keeps_receipt(self):
        seen = []
        image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': 'AQI='}}
        receipt = {'type': 'tool_result', 'tool_use_id': 'camera', 'content': [
            {'type': 'text', 'text': 'receipt'}, {'type': 'text', 'text': 'front image_ref=1'}, image]}
        payload = {'messages': [{'role': 'user', 'content': [receipt]}]}

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'event: message_stop\n\n')

        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            with serving(make_server(('127.0.0.1', 0), upstream, 1, claude_messages=True)) as local:
                for path in ('/v1/messages?beta=true', '/v1/messages/count_tokens'):
                    with urlopen(Request(local + path, json.dumps(payload).encode()), timeout=5) as result:
                        self.assertEqual(result.read(), b'event: message_stop\n\n')
        for path, forwarded in seen:
            self.assertTrue(path.startswith('/v1/messages'))
            content = forwarded['messages'][0]['content']
            self.assertEqual(content[0], dict(receipt, content=receipt['content'][:1]))
            self.assertEqual(content[1:], receipt['content'][1:])

    def test_large_image_history_is_pruned_before_body_limit(self):
        seen = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'ok')

        payload = {'input': [self.observation(1), self.observation(2)]}
        payload['input'][0]['output'][1]['image_url'] += 'a' * 8192
        with patch('manipulation_agent.provider_gateway.MAX_FORWARDED_BYTES', 4096):
            with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
                with serving(make_server(('127.0.0.1', 0), upstream, 1, keep_latest_image_items=1)) as local:
                    for path in ('/responses', '/responses/compact'):
                        with urlopen(Request(local + path, json.dumps(payload).encode()), timeout=5) as result:
                            self.assertEqual(result.read(), b'ok')
                    # Text is never discarded to make an oversized request fit.
                    oversized_text = {'input': [{'role': 'user', 'content': 'x' * 8192}]}
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(Request(local + '/responses', json.dumps(oversized_text).encode()), timeout=5)
                    raised.exception.close()
                    self.assertEqual(raised.exception.code, 413)
        self.assertEqual(len(seen), 2)
        for forwarded in seen:
            self.assertEqual(forwarded['input'][-1], payload['input'][-1])
            self.assertEqual(forwarded['input'][0]['output'][0], payload['input'][0]['output'][0])
            self.assertEqual(count_images(forwarded), 4)

    def test_concurrency_waits_and_retries_without_changing_request_or_stream(self):
        lock = threading.Lock()
        state = dict(active=0, peak=0, calls={}, seen=[])

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                key = json.loads(body)['id']
                with lock:
                    state['active'] += 1
                    state['peak'] = max(state['peak'], state['active'])
                    state['calls'][key] = count = state['calls'].get(key, 0) + 1
                    state['seen'].append((self.path, body, self.headers['Authorization']))
                try:
                    time.sleep(.03)
                    if count == 1:
                        self.send_response(503)
                        self.end_headers()
                        self.wfile.write(b'{"code":"API_KEY_CONCURRENCY_QUEUE_FULL"}')
                    else:
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/event-stream')
                        self.end_headers()
                        self.wfile.write(b'data: ' + body + b'\n\ndata: [DONE]\n\n')
                finally:
                    with lock:
                        state['active'] -= 1

        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            gateway = make_server(('127.0.0.1', 0), upstream+'/v1', 2, retry_base=.001)
            with serving(gateway) as local:
                def request(i):
                    body = json.dumps(dict(id=i, model='unchanged-model', input='unchanged prompt')).encode()
                    response = urlopen(Request(local+'/responses', body,
                        {'Authorization': 'Bearer dummy', 'Content-Type': 'application/json'}), timeout=5)
                    with response:
                        self.assertEqual(response.headers['Content-Type'], 'text/event-stream')
                        self.assertEqual(response.read(), b'data: ' + body + b'\n\ndata: [DONE]\n\n')
                with ThreadPoolExecutor(max_workers=7) as pool:
                    list(pool.map(request, range(7)))
                status = gateway.request_queue.status()
        self.assertEqual(state['peak'], 2)
        self.assertEqual(state['calls'], {i: 2 for i in range(7)})
        self.assertTrue(all(path == '/v1/responses' and auth == 'Bearer dummy'
                            for path, body, auth in state['seen']))
        self.assertEqual(status['completed'], 7)
        self.assertEqual(status['retries'], 7)
        self.assertEqual(status['active'], 0)
        self.assertEqual(status['queued'], 0)

    def test_https_proxy_retries_start_from_the_original_request(self):
        seen = []
        body = b'{"input":[]}'

        def attempt(request, timeout):
            seen.append((request.type, request.host, request.selector, request.data,
                         request.image_pruning['forwarded_bytes']))
            # urllib's ProxyHandler changes the request in place before sending it.
            request.set_proxy('proxy.invalid:8080', 'http')
            if len(seen) < 3:
                raise HTTPError(request.full_url, 429, 'Limited', {}, BytesIO())
            response = BytesIO(b'accepted')
            response.status = 200
            response.headers = {}
            return response

        with patch('manipulation_agent.provider_gateway.build_opener') as factory:
            factory.return_value.open.side_effect = attempt
            gateway = make_server(('127.0.0.1', 0), 'https://provider.invalid/v1',
                                  1, retry_base=.001)
            with serving(gateway) as local:
                with urlopen(Request(local + '/responses', body), timeout=5) as response:
                    self.assertEqual(response.read(), b'accepted')

        self.assertEqual(seen, [('https', 'provider.invalid', '/v1/responses', body, len(body))] * 3)

    def test_nonretryable_auth_failure_is_returned_once(self):
        calls = []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'authentication failed')

        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            gateway = make_server(('127.0.0.1', 0), upstream, 1, retry_base=.001)
            with serving(gateway) as local:
                with self.assertRaises(HTTPError) as raised:
                    urlopen(Request(local+'/responses', b'{}'), timeout=5)
                with raised.exception as response:
                    self.assertEqual(response.code, 401)
                    self.assertEqual(response.read(), b'authentication failed')
        self.assertEqual(calls, ['/responses'])

    def test_persistent_failure_reaches_client_with_original_error(self):
        calls = []
        body = b'{"error":{"code":"OPENAI_PERMANENT_STICKY_ACCOUNT_UNAVAILABLE"}}'

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                calls.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(503)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)

        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            gateway = make_server(('127.0.0.1', 0), upstream, 1, retry_base=.001)
            with serving(gateway) as local:
                with self.assertRaises(HTTPError) as raised:
                    urlopen(Request(local+'/responses', b'{}'), timeout=5)
                with raised.exception as response:
                    self.assertEqual(response.code, 503)
                    self.assertEqual(response.read(), body)
        self.assertEqual(len(calls), 3)
        self.assertEqual(gateway.request_queue.status()['active'], 0)

    def test_upstream_redirect_does_not_redirect_the_client(self):
        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(308)
                self.send_header('Location', 'https://example.invalid/responses')
                self.end_headers()

        with serving(ThreadingHTTPServer(('127.0.0.1', 0), Provider)) as upstream:
            with serving(make_server(('127.0.0.1', 0), upstream, 1)) as local:
                with self.assertRaises(HTTPError) as raised:
                    urlopen(Request(local+'/responses', b'{}'), timeout=5)
                with raised.exception as response:
                    self.assertEqual(response.code, 502)
                    self.assertIsNone(response.headers.get('Location'))
                    self.assertIn(b'Provider upstream redirected request', response.read())


if __name__ == '__main__':
    unittest.main()
