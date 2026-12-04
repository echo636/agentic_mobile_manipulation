"""Exercise the gated planner MCP and real RGB evidence wrapper together."""
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw
from manipulation_agent.agent.subagent_review import (
    AccessReview, FIELDS, OBSERVABLE_PROGRESS_GUIDANCE, PROCESS_WINDOW_GUIDANCE,
    TRANSFER_COST_GUIDANCE, optional_plan_guidance,
)
from manipulation_agent.runtime.elapsed_clock import elapsed_seconds
from manipulation_agent.tools import tool_specs

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback, txt
    from manipulation_agent.planner_server import create_server
    from inspect import signature
    HAS_GATED_REVIEW = 'review' in signature(create_server).parameters
except ModuleNotFoundError:
    HAS_GATED_REVIEW = False



def camera(revision, brightness, secret):
    image = Image.new('RGB', (128, 128), '#555555')
    ImageDraw.Draw(image).rectangle((8, 18, 86, 102), fill=(brightness,) * 3)
    encoded = io.BytesIO()
    image.save(encoded, format='PNG')
    pixels = encoded.getvalue()
    frames, images = [], []
    for view in ('front','back','left','right'):
        frames.append(dict(view=view, image_ref=f'{revision}-{view}', width=128, height=128,
                           mime_type='image/png', sha256=hashlib.sha256(pixels).hexdigest()))
        images.append(types.ImageContent(type='image', mimeType='image/png',
                                         data=base64.b64encode(pixels).decode()))
    body = dict(ok=True, initialized=True, elapsed_robot_seconds=2.5 * revision,
                hand={'state':'holding','source':secret}, evaluator=secret, object_id=secret,
                process_remaining=secret, effect={'hit':secret},
                observation={'revision':revision,'images':frames,'observation_mode':'rgb_only'})
    return types.CallToolResult(content=[txt(body),*images])


class AccessReviewHistory(unittest.TestCase):
    def test_comparison_starts_with_the_opening_after_travel(self):
        from manipulation_agent.agent.work_access_review import WorkAccessReview

        review = WorkAccessReview()
        planner = SimpleNamespace(plan={'nodes': [{'id': 'work', 'work': 'Check supplies'}],
                                        'execution': {'active': 'work'}})
        ops = ('open', 'navigate_to', 'open', 'close', 'open', 'close', 'open',
               'navigate_to', 'open', 'close', 'open', 'close', 'open')
        comparisons = []
        for revision, op in enumerate(ops, 1):
            packet = camera(revision, revision * 10, 'private')
            body = json.loads(packet.content[0].text)
            body['evidence_id'] = str(revision)
            planner.images = packet.content[1:]
            result = review.observe(planner, 'act', {'revision': revision - 1, 'primitive': op}, body)
            if result:
                comparisons.append(result[0])
        self.assertEqual(len(comparisons), 1)
        self.assertEqual(comparisons[0]['earlier_revision'], 3)
        self.assertEqual([r['arguments']['primitive'] for r in comparisons[0]['requests_through_earlier_image']],
                         ['open', 'navigate_to', 'open'])
        self.assertEqual([r['arguments']['revision'] for r in comparisons[0]['intervening_requests']],
                         [3, 4, 5, 6])


@unittest.skipUnless(HAS_GATED_REVIEW, 'Run against the staged original gated actor and its MCP dependency')
class ReviewContract(unittest.IsolatedAsyncioTestCase):
    def test_inspection_recovers_only_the_time_on_its_own_camera_packet(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'feedback.json'
            feedback = Feedback('evidence', path)
            initial = camera(0, 40, 'private')
            feedback.receive('initialize', {}, initial)
            target = {'revision': 0, 'image_ref': '0-front', 'point': [.4, .5]}
            feedback = Feedback('evidence', path)
            inspected = feedback.inspect(target)
            self.assertEqual(json.loads(inspected.content[0].text)['elapsed_robot_seconds'], 0)
            self.assertEqual([p.data for p in inspected.content if p.type == 'image'][:4],
                             [p.data for p in initial.content if p.type == 'image'])
            planner = PlanningSubagent(instruction='Observe', model='stub', effort='low', request=None,
                                       output=tmp, capabilities='')
            self.addCleanup(planner.events.close)
            planner.observe('inspect_target', target, inspected)
            self.assertEqual(planner.elapsed_robot_seconds, 0)
            for revision, brightness in ((1, 85), (1, 105)):
                packet = camera(revision, brightness, 'private')
                raw = json.loads(packet.content[0].text)
                del raw['elapsed_robot_seconds']
                packet.content[0] = txt(raw)
                if brightness == 105:
                    feedback.receive('initialize', {}, camera(1, 85, 'private'))
                feedback.receive('initialize', {}, packet)
                pending = feedback.inspect({**target, 'revision':revision, 'image_ref':f'{revision}-front'})
                self.assertNotIn('elapsed_robot_seconds', json.loads(pending.content[0].text))
            state = json.loads(path.read_text())
            state.pop('elapsed_robot_seconds')
            path.write_text(json.dumps(state))
            self.assertIsNone(Feedback('evidence', path).elapsed_robot_seconds)
            feedback.invalidate()
            self.assertIsNone(Feedback('evidence', path).observation)

    async def replay(self, use_review, *, changed=False, provider_error=False, secret='private-A',
                     navigation=False, navigation_history=False, alternating=False):
        with tempfile.TemporaryDirectory() as folder:
            policy_calls, actual, receipts, advice = [], [], [], []
            graph = {'nodes':[{'id':'one','work':'Verify storage','after':[]}], 'next':['one'], 'memory':[]}
            def request(payload):
                policy_calls.append(payload)
                answer = graph
                if payload['text']['format']['name'] == 'observation_advice':
                    if provider_error:
                        raise RuntimeError('provider unavailable')
                    answer = dict.fromkeys(payload['text']['format']['schema']['required'], 'A visible distinction')
                return {'output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(answer)}]}]}
            planner=PlanningSubagent(instruction='Locate the requested item.',model='test',effort='low',
                                     request=request,output=folder,capabilities='open, close, look')
            feedback = Feedback('evidence')
            async def motor(name, args):
                i = len(actual)
                actual.append(name)
                intensity = (20 + i * 31) % 255 if changed else (20 if navigation or i % 2 == 0 else 208)
                if alternating:
                    intensity = 20 if i % 2 == 0 else 208
                return feedback.receive(name,args,camera(i,intensity,secret))
            upstream=SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**entry) for entry in tool_specs('basic-skills')])),call_tool=motor)
            review=AccessReview(planner) if use_review else None
            options = {}
            if navigation and use_review:
                from manipulation_agent.agent.navigation_review import NavigationReview
                options['navigation_review'] = (NavigationReview(planner, history=True)
                                                if navigation_history else NavigationReview(planner))
            server=await create_server(upstream,planner,review=review,**options)
            await server.call_tool('initialize',{})
            await server.call_tool('plan_task',{'progress':'Start.'})
            await server.call_tool('update_plan',{'completed':[],'active':'one','progress':'Check access.'})
            before=json.loads(json.dumps(planner.plan))
            for i in range(6):
                args={'revision':i,'primitive':'navigate_to' if navigation else ('open' if i%2==0 else 'close'),
                      'target':{'image_ref':f'{i}-right','point':[.45,.51]}}
                result=await server.call_tool('act',args)
                self.assertFalse(result.isError)
                body=json.loads(result.content[0].text)
                self.assertEqual(body['elapsed_robot_seconds'],(i+1)*2.5)
                self.assertEqual(body['hand']['state'],'unavailable')
                receipts.append(body)
                if any(p.type == 'text' and 'planner_observation_advice' in p.text for p in result.content):
                    advice.append(i+1)
            self.assertEqual(planner.plan,before)
            self.assertTrue(planner.selected_work_ready())
            self.assertEqual(actual,['initialize']+['act']*6)
            self.assertNotIn(secret,json.dumps(policy_calls))
            self.assertEqual(secret in json.dumps(receipts),False)
            if use_review:
                retry=AccessReview(planner)
                self.assertFalse(retry.claim('act',args,receipts[-1]))
                self.assertFalse(retry.claim('act',{'primitive':'close','revision':3},receipts[3]))
            if navigation and use_review:
                retry = NavigationReview(planner, history=True) if navigation_history else NavigationReview(planner)
                self.assertIsNone(retry.claim('act',args,receipts[-1]))
            planner.events.close()
            return policy_calls, receipts, advice

    async def test_repeated_work_compares_first_open_to_current_once(self):
        from manipulation_agent.agent.work_access_review import WorkAccessReview, FIELDS as ACCESS_FIELDS
        with tempfile.TemporaryDirectory() as folder:
            queries = []
            def request(payload):
                queries.append(payload)
                answer = dict.fromkeys(ACCESS_FIELDS, 'Inspect the visible opening')
                return {'output': [{'type': 'message', 'content': [
                    {'type': 'output_text', 'text': json.dumps(answer)}]}]}
            planner = PlanningSubagent(instruction='Inspect the storage.', model='test', effort='low',
                                       request=request, output=folder, capabilities='open, close, look')
            self.addCleanup(planner.events.close)
            planner.plan = {'nodes': [{'id': 'one', 'work': 'Inspect storage', 'after': []}],
                            'execution': {'active': 'one'}, 'version': 1}
            calls = []
            async def motor(name, args):
                calls.append(name)
                packet = camera(len(calls), len(calls) * 10, 'private-contents')
                body = json.loads(packet.content[0].text)
                # Normal public evidence wrapper output, with unmeasured outcomes.
                body = {k: body[k] for k in ('observation', 'elapsed_robot_seconds')}
                body.update(ok=None, outcome='unconfirmed', evidence_id='view-'+str(len(calls)))
                if len(calls) in (1, 2):
                    # Older receipts mark the RPC accepted even when the actuator never started.
                    body.pop('outcome')
                    body.update(ok=True, effect={'status': 'not_executed', 'message': 'Controller did not start.',
                                                 'hit': 'private-contents'})
                elif len(calls) == 3:
                    body['effect'] = {'status': 'incomplete', 'message': 'Destination not reached.'}
                packet.content[0] = txt(body)
                return packet
            upstream = SimpleNamespace(list_tools=AsyncMock(return_value=types.ListToolsResult(
                tools=[types.Tool(**s) for s in tool_specs('basic-skills')])), call_tool=motor)
            server = await create_server(upstream, planner, work_access_review=WorkAccessReview())
            ops = ('open', 'close', 'navigate_to', 'open', 'close', 'open', 'close', 'open', 'close', 'open')
            notes = []
            for i, op in enumerate(ops):
                result = await server.call_tool('act', {'revision': i, 'primitive': op,
                    'target': {'image_ref': f'{i}-front', 'point': [.45, .51]}})
                notes.extend(i + 1 for p in result.content if p.type == 'text' and 'planner_observation_advice' in p.text)
            self.assertEqual(notes, [8])
            self.assertEqual(calls, ['act'] * len(ops))
            query, = queries
            parts = query['input'][0]['content']
            self.assertEqual(sum(p['type'] == 'input_image' for p in parts), 8)
            context = json.loads(parts[0]['text'])
            self.assertEqual(context['earlier_revision'], 4)
            self.assertEqual(context['recent_public_commands'][0]['effect'],
                             {'status': 'not_executed', 'message': 'Controller did not start.'})
            self.assertEqual(context['recent_public_commands'][2]['effect']['status'], 'incomplete')
            self.assertEqual([r['arguments']['primitive'] for r in context['intervening_requests']], list(ops[4:8]))
            self.assertNotIn('private-contents', json.dumps(query))

    async def test_navigation_review_uses_delivered_images_and_adds_no_motor_actions(self):
        if 'navigation_review' not in signature(create_server).parameters:
            self.skipTest('Run on a navigation-review capable staged actor')
        calls, _, advice = await self.replay(True, navigation=True)
        self.assertEqual(advice, [4])
        content = calls[-1]['input'][0]['content']
        context = json.loads(content[0]['text'])
        self.assertEqual(context['similar_navigation_revisions'], [1,2,3,4])
        self.assertEqual(content[2]['type'], 'input_image')
        again, _, _ = await self.replay(True, navigation=True, secret='private-B')
        self.assertEqual(calls, again)
        for enabled, changing in ((False, False), (True, True)):
            other_calls, _, other_advice = await self.replay(enabled, navigation=True, changed=changing)
            self.assertEqual((len(other_calls), other_advice), (1, []))

    async def test_same_work_history_reports_only_matching_navigation_photos(self):
        from manipulation_agent.agent.navigation_review import NavigationReview
        if 'history' not in signature(NavigationReview).parameters:
            self.skipTest('Run on a history-enabled staged actor')
        _, _, consecutive = await self.replay(True, navigation=True, alternating=True)
        self.assertEqual(consecutive, [])
        calls, _, reviews = await self.replay(True, navigation=True, navigation_history=True, alternating=True)
        self.assertEqual(reviews, [4])
        packet = calls[-1]['input'][0]['content']
        self.assertEqual(json.loads(packet[0]['text'])['similar_navigation_revisions'], [2, 4])
        self.assertIn('revision 2', packet[1]['text'])
        self.assertNotIn('private-A', json.dumps(packet))

    def test_alternating_navigation_survives_camera_yaw_and_resets_after_a_work_change(self):
        from manipulation_agent.agent.navigation_review import NavigationReview, VIEWS

        with tempfile.TemporaryDirectory() as tmp:
            planner = SimpleNamespace(output=Path(tmp), plan={'execution': {'active': 'visit'}})
            review = NavigationReview(planner, history=True)
            def sample(n):
                # Each return to a place faces a different quarter of the panorama.
                return {'signatures': {v: [100 * (n % 2) + 24 * ((i + n // 2) % 4) + x % 16
                                           for x in range(256)] for i, v in enumerate(VIEWS)}}
            state = {}
            for rev in range(1, 5):
                state, claim = review.repeated_views(state, rev, sample(rev))
                self.assertIsNone(claim)
            before = dict(state)
            state, claim = review.repeated_views(state, 5, sample(5))
            self.assertEqual(claim[0], [3, 5])
            self.assertTrue(claim[1]['alternating'])
            self.assertIsNone(review.repeated_views(state, 6, sample(6))[1])
            planner.plan['execution']['active'] = 'return'
            self.assertIsNone(review.repeated_views(before, 5, sample(5))[1])
            self.assertIsNone(review.repeated_views(before, 6, sample(6))[1])

    def test_return_to_a_view_reports_the_visible_evidence(self):
        from manipulation_agent.agent.navigation_review import NavigationReview

        calls = []
        def request(payload):
            calls.append(payload)
            return {'output': [{'type': 'message', 'content': [{'type': 'output_text',
                    'text': json.dumps({'visible_cue': 'The same window is visible.'})}]}]}

        with tempfile.TemporaryDirectory() as folder:
            planner = PlanningSubagent(instruction='Find the requested item.', model='test', effort='low',
                                       request=request, output=folder, capabilities='navigate_to, look')
            self.addCleanup(planner.events.close)
            reader = NavigationReview(planner, history=True)
            fb = Feedback('evidence')
            for revision in (3, 5):
                rendered = fb.receive('initialize', {}, camera(revision, 60, 'private-A'))
                planner.observe('initialize', {}, rendered)
                body = json.loads(rendered.content[0].text)
                if revision == 3:
                    anchor = {**reader.sample(body['observation']), 'alternating': True}
            observation = reader.advise(body, ([3, 5], anchor))
            self.assertEqual(observation, {'revision': 5, 'visible_cue': 'The same window is visible.'})
            schema = calls[0]['text']['format']['schema']
            self.assertEqual(schema['required'], ['visible_cue'])
            self.assertEqual(len([p for p in calls[0]['input'][0]['content'] if p['type']=='input_image']), 5)
            self.assertNotIn('private-A', json.dumps(calls[0]))

    async def test_rising_edge_adds_one_tool_free_review_and_no_robot_action(self):
        calls, _, advice=await self.replay(True)
        self.assertEqual(advice,[4])
        self.assertEqual(len(calls),2)
        ctx=json.loads(calls[1]['input'][0]['content'][0]['text'])
        self.assertEqual(ctx['hand_sensor_reading'],'unavailable')
        self.assertEqual(ctx['elapsed_robot_seconds'],10)
        self.assertEqual(ctx['cycle_source_revisions'],[0,1,2,3])
        self.assertEqual(sum(p['type']=='input_image' for p in calls[1]['input'][0]['content']),4)

    async def test_normal_dag_off_preserves_same_motor_and_rgb_evidence(self):
        off,baseline,advice=await self.replay(False)
        _,treatment,_=await self.replay(True)
        self.assertEqual(baseline,treatment)
        self.assertEqual((len(off),advice),(1,[]))

    async def test_changing_pixels_do_not_trigger(self):
        calls,_,advice=await self.replay(True,changed=True)
        self.assertEqual((len(calls),advice),(1,[]))

    async def test_failed_review_retains_plan_and_does_not_reissue_commands(self):
        calls,_,advice=await self.replay(True,provider_error=True)
        self.assertEqual((len(calls),advice),(2,[]))

    async def test_hidden_identity_cannot_change_model_inputs(self):
        first,_,_=await self.replay(True,secret='hidden-A')
        second,_,_=await self.replay(True,secret='hidden-B')
        self.assertEqual(first,second)


class ReviewStateContract(unittest.TestCase):
    def test_transfer_cost_changes_only_the_enabled_planner_guidance(self):
        self.assertEqual(optional_plan_guidance({}), '')
        previous = {'plan_observable_progress': True, 'plan_process_window': True}
        expected = OBSERVABLE_PROGRESS_GUIDANCE + PROCESS_WINDOW_GUIDANCE
        self.assertEqual(optional_plan_guidance(previous), expected)
        self.assertEqual(optional_plan_guidance({**previous, 'plan_transfer_cost': True}),
                         expected + TRANSFER_COST_GUIDANCE)
        self.assertEqual(optional_plan_guidance({'plan_transfer_cost': True}), TRANSFER_COST_GUIDANCE)

    def test_cycle_rearms_after_new_observation_and_survives_reconnect(self):
        with tempfile.TemporaryDirectory() as folder:
            planner=SimpleNamespace(output=Path(folder))
            def claim(i,signal,name='act'):
                body={'ok':True,'evidence_id':str(i),'observation':{'revision':i},
                      'visual_evidence':{'repeated_access':{'revisions':list(range(i-4,i))}} if signal else {}}
                return AccessReview(planner).claim(name,{'revision':i-1,'primitive':'open'},body)
            self.assertTrue(claim(4,True))
            self.assertFalse(claim(4,True))
            self.assertFalse(claim(5,True))
            self.assertFalse(claim(6,False,'look'))
            self.assertTrue(claim(10,True))

    def test_clock_accepts_only_measured_finite_nonnegative_time(self):
        for bad in (False,-1,'15',None,{'remaining':30},float('inf'),float('nan')):
            self.assertIsNone(elapsed_seconds(bad))
        self.assertEqual(elapsed_seconds(0),0)
        self.assertEqual(elapsed_seconds(2.34),2.3)
