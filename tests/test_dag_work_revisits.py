import json
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent import work_revisits

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PLAN_SCHEMA, PlanningSubagent
    from manipulation_agent.planner_server import create_server
except ModuleNotFoundError:
    PlanningSubagent = None


def example():
    return {'nodes': [{'id':'start', 'work':'Set up', 'after':[]},
                      {'id':'elsewhere', 'work':'Move materials', 'after':[]},
                      {'id':'check', 'work':'Inspect material', 'after':['start']}],
            'next':['start','elsewhere'], 'memory':[],
            'revisits':[{'start':'start', 'check':'check', 'during':'elsewhere',
                         'first_check_s':35, 'completion_earliest_s':60, 'completion_latest_s':90,
                         'inspection_evidence':'Compare color with the starting view'}]}


class AdviceTests(unittest.TestCase):
    def test_bad_advice_can_be_discarded_without_losing_other_checks(self):
        plan=example()
        valid=plan['revisits'][0]
        plan['revisits']=[{**valid,'start':'unknown'}, {**valid,'check':'unknown'},
                          {**valid,'during':'bad','first_check_s':True,'completion_earliest_s':120}, valid]
        work_revisits.install(plan,None)
        self.assertEqual(len(plan['revisits']),1)
        self.assertEqual([plan['revisits'][0][k] for k in ('during','first_check_s',
                         'completion_earliest_s','completion_latest_s')], [None]*4)
        self.assertEqual(work_revisits.context(plan,3,1),{})

    def test_clock_is_optional_and_pending_estimates_survive_uncertainty(self):
        plan=example()
        work_revisits.install(plan,None)
        plan.update(execution={'completed':{'start':{}}, 'active':'elsewhere'})
        work_revisits.advance(plan,{'start'},set(),13,5)
        for clock,revision in ((None,6), (float('nan'),6), (6,6), (25,4), (30,None)):
            self.assertIsNone(work_revisits.context(plan,clock,revision)['advisor_revisit_estimates'][0]['robot_s_since_start_report'])
        self.assertEqual(work_revisits.context(plan,25,6)['advisor_revisit_estimates'][0]['robot_s_since_start_report'],12)
        work_revisits.advance(plan,set(),{'start'},30,9)
        self.assertEqual(work_revisits.context(plan,30,9),{})

    def test_multiple_checkpoints_on_separate_clocks_and_edited_side_work(self):
        plan=example()
        other=deepcopy(plan['revisits'][0])
        other.update(start='s2',check='c2')
        plan['nodes'].extend([{'id':'s2','after':[]},{'id':'c2','after':['s2']}])
        plan['revisits'].append(other)
        work_revisits.install(plan,None)
        plan['execution']={'completed':{'start':{},'s2':{}}}
        work_revisits.advance(plan,{'start'},set(),10,2)
        work_revisits.advance(plan,{'s2'},{'elsewhere'},18,3)
        rows=work_revisits.context(plan,30,4)['advisor_revisit_estimates']
        self.assertEqual([(r['robot_s_since_start_report'],r['during']) for r in rows],[(20,None),(12,None)])
        plan['nodes']=[n for n in plan['nodes'] if n['id']!='check']
        work_revisits.advance(plan,{'check'},set(),45,5)
        self.assertEqual(list(plan['reported_revisit_starts']),['s2'])


class CommandClockContinuity(unittest.TestCase):
    def test_unreported_control_times_are_public_and_scoped_to_one_start(self):
        timer = work_revisits.PendingStartClock()
        plan = example()
        plan['execution'] = {'active': 'start', 'completed': {}}

        def observe(rev, before, after, primitive, ok=True):
            args = {'revision': rev, 'primitive': primitive}
            reply = {'ok': ok, 'observation': {'revision': rev + 1, 'observation_mode': 'rgb_only'},
                     'elapsed_robot_seconds': after, 'effect': {'status': 'request_processed'},
                     'private_identity': 'hidden', 'active': True}
            timer.observe(plan, 'act', args, reply, rev, before)

        def shown(rev, clock):
            return work_revisits.context(plan, clock, rev, pending_start_clock=timer)['advisor_revisit_estimates'][0]

        observe(1, 10, 20, 'close')
        observe(2, 20, 25, 'toggle_on')
        observe(3, 25, 40, 'toggle_on')
        observe(4, 40, 51, 'grasp')
        row = shown(5, 51)
        self.assertFalse(row['start_reported'])
        self.assertIsNone(row['robot_s_since_start_report'])
        self.assertNotIn('hidden', json.dumps(row))
        self.assertEqual([r['command'] for r in row['control_attempt_times']], ['close', 'toggle_on'])
        self.assertEqual(row['control_attempt_times'][1], {
            'command': 'toggle_on', 'count': 2,
            'first': {'input_revision': 2, 'requested_s_ago': 31, 'reply_s_ago': 26},
            'last': {'input_revision': 3, 'requested_s_ago': 26, 'reply_s_ago': 11}})
        self.assertNotIn('control_attempt_times', shown(6, 51))
        observe(6, 51, 60, 'open')
        self.assertEqual([r['command'] for r in shown(7,60)['control_attempt_times']], ['open'])
        observe(7, 60, 58, 'close')
        self.assertNotIn('control_attempt_times', shown(8, 58))
        observe(8, 58, 83, 'toggle_on', ok=False)
        self.assertNotIn('control_attempt_times', shown(9, 83))
        observe(9, 83, 91, 'close')
        plan['execution']['active'] = 'elsewhere'
        timer.select(plan)
        plan['execution']['active'] = 'start'
        timer.select(plan)
        self.assertNotIn('control_attempt_times', shown(10, 91))

    def test_history_is_bounded_to_observed_commands_and_the_current_start(self):
        timer = work_revisits.RevisitCommandClock()
        def sample(rev, start, end, input_rev=None, ok=True):
            timer.observe('act', {'primitive':'wait','revision':rev if input_rev is None else input_rev},
                          {'ok':ok,'elapsed_robot_seconds':end,
                           'observation':{'observation_mode':'rgb_only','revision':rev+1}}, rev, start)
        anchor = {'revision':0, 'robot_s':0}
        for rev in range(10):
            sample(rev, rev, rev+1)
        self.assertEqual([r['input_revision'] for r in timer.offsets(anchor, 10, 10)], list(range(2,10)))
        self.assertEqual(len(timer.offsets({'revision':8,'robot_s':8}, 10, 10)), 2)
        self.assertEqual(timer.offsets(anchor, 11, 10), [])
        for before, after, input_rev, ok in [(10, None, 10, True), (10,9,10,True),
                                              (10,11,9,True), (10,11,10,False)]:
            sample(10, before, after, input_rev, ok)
            self.assertEqual(timer.offsets(anchor, 10, 10), [])
        sample(11,11,12)
        sample(13,14,15)
        self.assertEqual([r['input_revision'] for r in timer.offsets(anchor, 14, 15)], [13])
        timer.observe('initialize', {}, {}, None, None)
        self.assertEqual(timer.offsets(anchor, 14, 15), [])


@unittest.skipUnless(PlanningSubagent, 'Use stage_original_dag.py to exercise the planner server')
class PublicContract(unittest.IsolatedAsyncioTestCase):
    async def test_return_to_a_deferred_inspection_at_work_completion(self):
        for mode, expected in ((None, 'transport'), ('offer', 'transport'), ('select', 'check')):
            with self.subTest(mode=mode), TemporaryDirectory() as folder:
                def connect():
                    p = PlanningSubagent(instruction='Arrange materials', model=None, effort=None,
                                         request=None, output=folder, capabilities='')
                    p.work_revisits, p.return_inspection = True, mode
                    self.addCleanup(p.events.close)
                    return p

                p = connect()
                p.plan = {**example(), 'version': 1}
                p.plan['nodes'].append({'id': 'transport', 'work': 'Transport materials', 'after': []})
                p.update([{'id': 'start', 'evidence': 'Issued the start request'}], 'check', 'Inspect')
                left = p.update([], 'setup', 'The observation is inconclusive',
                                changes={'upsert':[{'id':'setup','work':'Stage materials','after':[]}], 'remove':[]})
                self.assertEqual('deferred_inspection' in left, bool(mode))
                p = connect()
                done = [{'id': 'setup', 'evidence': 'Materials now staged'}]
                rejected = p.update(done, 'unknown', 'Select unreachable work')
                self.assertFalse(rejected['ok'])
                self.assertEqual(p.plan['execution']['active'], 'setup')
                motor = AsyncMock()
                motor.list_tools.return_value.tools = []
                server = await create_server(motor, p)
                result = await server.call_tool('update_plan', {'completed': done, 'active': 'transport',
                                                                'progress': 'Staging complete'})
                body = json.loads(result[0].text)
                self.assertEqual(body['active'], expected)
                self.assertEqual(body['next'], [expected])
                self.assertEqual('inspection_return' in body, bool(mode))
                if mode:
                    self.assertEqual(body['inspection_return']['actor_proposed'], 'transport')
                self.assertNotIn('deferred_inspection', p.plan)
                self.assertEqual(set(p.plan['execution']['completed']), {'start', 'setup'})
                self.assertEqual(p.update([], 'transport', 'Select transport')['active'], 'transport')
                motor.call_tool.assert_not_awaited()

    async def test_deferred_return_respects_interruptions_edits_pause_and_inline_motion(self):
        from manipulation_agent.agent.work_handoff import select_for_action
        from jsonschema import Draft202012Validator
        for change in ('edit', 'switch', 'pause', 'inline'):
            with self.subTest(change=change), TemporaryDirectory() as folder:
                p = PlanningSubagent(instruction='Arrange materials', model=None, effort=None,
                                     request=None, output=folder, capabilities='')
                self.addCleanup(p.events.close)
                p.return_inspection, p.work_revisits = 'select', True
                p.plan = {**example(), 'version': 1}
                p.plan['nodes'].append({'id': 'carry', 'work': 'Carry materials', 'after': []})
                p.observation = {'revision': 3}
                p.update([{'id': 'start', 'evidence': 'Issued request'}], 'check', 'Inspect')
                p.update([], 'elsewhere', 'Inspection deferred')
                done = [{'id': 'elsewhere', 'evidence': 'Staging done'}]
                if change == 'edit':
                    p.update([], 'elsewhere', 'Different inspection',
                             changes={'upsert':[{'id':'check','work':'Inspect another item','after':[]}], 'remove':[]})
                    self.assertNotIn('inspection_return', p.update(done, 'carry', 'Carry'))
                elif change == 'switch':
                    p.update([], 'carry', 'Interrupted')
                    self.assertNotIn('inspection_return', p.update(done, 'carry', 'Resume carrying'))
                elif change == 'pause':
                    self.assertIsNone(p.update(done, None, 'Pause')['active'])
                else:
                    args = {'revision': 3, 'primitive': 'look'}
                    result = select_for_action(p, args, {'version':p.plan['version'], 'active':'carry',
                                               'completed':done, 'progress':'Carrying now'}, Draft202012Validator({}))
                    self.assertEqual(result['active'], 'carry')
                    self.assertEqual(result['inspection_return']['check'], 'check')
                self.assertNotIn('deferred_inspection', p.plan)

    async def test_initially_assigned_work_can_be_changed_before_the_first_motion(self):
        from test_planning_subagent import response, rgb_result
        from unittest.mock import Mock
        graph = example()
        graph['next'] = ['elsewhere', 'start']
        with TemporaryDirectory() as folder:
            request = Mock(return_value=response(graph))
            planner = PlanningSubagent(instruction='Prepare materials', model='test', effort='low',
                                       request=request, output=folder, capabilities='public RGB')
            self.addCleanup(planner.events.close)
            planner.work_revisits = planner.show_launch_options = planner.select_launch = True
            upstream = AsyncMock()
            upstream.list_tools.return_value.tools = [types.Tool(name='initialize', inputSchema={'type':'object'})]
            upstream.call_tool.return_value = rgb_result(0)
            server = await create_server(upstream, planner)
            await server.call_tool('initialize', {})
            first = json.loads((await server.call_tool('plan_task', {'progress': 'Initial view'}))[0].text)
            self.assertEqual(first['launch_options']['selected_work'], 'start')
            self.assertTrue(planner.selected_work_ready())
            self.assertEqual(planner.action_context()['actor_selected_work'], 'start')
            self.assertEqual(json.loads((Path(folder)/'plan.json').read_text())['execution']['completed'], {})
            change = await server.call_tool('update_plan', {'completed':[], 'active':'elsewhere','progress':'Nearby work.'})
            self.assertEqual(json.loads(change[0].text)['active'], 'elsewhere')
            again = json.loads((await server.call_tool('plan_task', {'progress':'Reassess here.'}))[0].text)
            self.assertEqual(again['execution']['active'], 'elsewhere')
            self.assertNotIn('launch_options', again)
            upstream.call_tool.assert_awaited_once()

    async def test_control_attempts_show_before_start_report_through_mcp(self):
        from test_subagent_review import camera
        from manipulation_agent.evidence_server import Feedback
        for enabled in (False, True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                motor = AsyncMock()
                motor.list_tools.return_value.tools = [
                    types.Tool(name=name, inputSchema={'type': 'object'}) for name in ('initialize', 'act')]
                feedback = Feedback('evidence')

                def reply(name, args):
                    rev = args.get('revision', -1) + 1
                    return feedback.receive(name, args, camera(rev, 50 + 10 * rev, 'PRIVATE'))

                motor.call_tool.side_effect = reply
                planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                           request=None, output=folder, capabilities='')
                self.addCleanup(planner.events.close)
                planner.work_revisits = True
                planner.plan = {**example(), 'version': 1, 'execution': {'active': 'start', 'completed': {}}}
                if enabled:
                    planner.pending_start_clock = work_revisits.PendingStartClock()
                server = await create_server(motor, planner)
                await server.call_tool('initialize', {})
                result = await server.call_tool('act', {'revision': 0, 'primitive': 'toggle_on',
                                             'target': {'image_ref': '0-front', 'point': [.4, .5]}})
                timing, = json.loads(result.content[-1].text)['plan_execution']['advisor_revisit_estimates']
                self.assertEqual('control_attempt_times' in timing, enabled)
                self.assertIsNone(timing['robot_s_since_start_report'])
                if enabled:
                    self.assertEqual(timing['control_attempt_times'][0]['first']['requested_s_ago'], 2.5)
                update = planner.update([{'id': 'start', 'evidence': 'Issued request'}], 'elsewhere', 'Stage')
                reported = update['advisor_revisit_estimates'][0]
                self.assertTrue(reported['start_reported'])
                self.assertNotIn('control_attempt_times', reported)

    async def test_inspection_uses_request_and_reply_clocks_from_the_motor(self):
        from test_subagent_review import camera
        from manipulation_agent.evidence_server import Feedback
        graph = example()
        graph.update(version=1, execution={'active':'start','completed':{}})
        for enabled in (False, True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                motor = AsyncMock()
                motor.list_tools.return_value.tools = [
                    types.Tool(name='act', inputSchema={'type':'object'}),
                    types.Tool(name='initialize', inputSchema={'type':'object'})]
                feedback = Feedback('evidence')
                def reply(name, args):
                    rev = args.get('revision', -1) + 1
                    return feedback.receive(name, args, camera(rev, 50+rev, 'PRIVATE'))
                motor.call_tool.side_effect = reply
                planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                           request=None, output=folder, capabilities='')
                self.addCleanup(planner.events.close)
                planner.work_revisits = True
                planner.plan = deepcopy(graph)
                if enabled:
                    planner.revisit_command_clock = work_revisits.RevisitCommandClock()
                server = await create_server(motor, planner)
                await server.call_tool('initialize', {})
                await server.call_tool('act', {'revision':0,'primitive':'toggle_on',
                                              'target':{'image_ref':'0-front','point':[.4,.5]}})
                report = planner.update([{'id':'start','evidence':'Issued the command'}], 'elsewhere', 'Stage material')
                self.assertTrue(report['ok'])
                await server.call_tool('act', {'revision':1,'primitive':'wait','target':None})
                self.assertNotIn('recent_command_times_since_start_report', str(planner.action_context()))
                self.assertTrue(planner.update([], 'check', 'Inspect')['ok'])
                result = await server.call_tool('act', {'revision':2, 'primitive':'toggle_off',
                                                       'target':{'image_ref':'2-front','point':[.4,.5]}})
                row, = json.loads(result.content[-1].text)['plan_execution']['advisor_revisit_estimates']
                self.assertEqual(row['robot_s_since_start_report'], 5.0)
                self.assertEqual('recent_command_times_since_start_report' in row, enabled)
                if enabled:
                    self.assertEqual(row['recent_command_times_since_start_report'], [
                        {'command':'wait','input_revision':1,'request_s':0.,'reply_s':2.5},
                        {'command':'toggle_off','input_revision':2,'request_s':2.5,'reply_s':5.}])
                    self.assertNotIn('PRIVATE', str(row))

    async def test_advisor_request_update_motor_reply_reload_and_replan(self):
        for enabled in (False,True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                payloads=[]
                graph=example()
                def request(payload):
                    payloads.append(payload)
                    answer=dict(graph)
                    if not enabled:answer.pop('revisits')
                    return {'output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(answer)}]}]}
                def connect():
                    planner=PlanningSubagent(instruction='Arrange materials',model='test',effort='low',
                                             request=request,output=folder,capabilities='public capabilities')
                    planner.work_revisits=enabled
                    planner.observation={'revision':2}
                    planner.elapsed_robot_seconds=10
                    self.addCleanup(planner.events.close)
                    return planner
                upstream=AsyncMock()
                upstream.list_tools.return_value.tools=[types.Tool(name='look',inputSchema={'type':'object'})]
                upstream.call_tool.return_value=types.CallToolResult(content=[types.TextContent(type='text',text='{"ok":true}')])
                planner=connect()
                server=await create_server(upstream,planner)
                async def call(name,args):
                    result=await server.call_tool(name,args)
                    parts=result.content if hasattr(result,'content') else result
                    return json.loads(parts[-1].text)
                initial=await call('plan_task',{'progress':'Starting'})
                self.assertTrue(initial['ok'])
                schema=payloads[-1]['text']['format']['schema']
                self.assertEqual(schema,work_revisits.plan_schema(PLAN_SCHEMA) if enabled else PLAN_SCHEMA)
                self.assertEqual('revisits' in initial,enabled)
                args={'completed':[{'id':'start','evidence':'Observed change'}],
                      'active':'elsewhere','progress':'Moving'}
                receipt=await call('update_plan',args)
                self.assertTrue(receipt['ok'])
                def check(body,expected):
                    self.assertEqual('advisor_revisit_estimates' in body,enabled)
                    if enabled:
                        hint=body['advisor_revisit_estimates'][0]
                        self.assertEqual(hint['robot_s_since_start_report'],expected)
                        self.assertEqual(hint['during'],'elsewhere')
                check(receipt,0)
                planner=connect()
                planner.observation={'revision':3}
                planner.elapsed_robot_seconds=23
                server=await create_server(upstream,planner)
                check((await call('look',{'revision':3}))['plan_execution'],13)
                graph['nodes']=[graph['nodes'][1],{**graph['nodes'][2],'after':[]}]
                graph['next']=['elsewhere']
                self.assertTrue((await call('plan_task',{'progress':'Resume'}))['ok'])
                check(planner.action_context(),13)
                self.assertTrue((await call('update_plan',{'completed':[{'id':'check','evidence':'Observed'}],
                                                         'active':'elsewhere','progress':'Continuing'}))['ok'])
                self.assertNotIn('advisor_revisit_estimates',planner.action_context())
                upstream.call_tool.assert_awaited_once()


@unittest.skipUnless(PlanningSubagent is not None, 'Requires staged original DAG and MCP')
class DispatchAdviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_selection_persists_through_resume_and_actor_can_override(self):
        from pathlib import Path
        from unittest.mock import Mock
        from manipulation_agent.evidence_server import Feedback
        from manipulation_agent.tools import tool_specs
        from test_subagent_review import camera

        for inline, choice in ((False, 'elsewhere'), (True, 'elsewhere'), (False, 'missing'),
                               (True, 'check'), (False, None)):
            with self.subTest(inline=inline, choice=choice), TemporaryDirectory() as folder:
                graph = example()
                graph.update(version=1, execution={'active': 'start', 'completed': {}})
                (Path(folder) / 'plan.json').write_text(json.dumps(graph))
                answer = {'decision': 'select_ready' if choice else 'reassess', 'node': choice,
                          'first_action': 'Inspect materials.', 'switch_condition': 'When visible.',
                          'reason': 'Use the free hand.'}
                request = Mock(return_value={'output': [{'type': 'message', 'content': [
                    {'type': 'output_text', 'text': json.dumps(answer)}]}]})
                planner = PlanningSubagent(instruction='Arrange materials.', model='advisor', effort='low',
                                           request=request, output=folder, capabilities='')
                self.addCleanup(planner.events.close)
                planner.work_revisits = True
                feedback = Feedback('evidence')
                planner.observe('initialize', {}, feedback.receive('initialize', {}, camera(0, 50, 'PRIVATE')))
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = [types.Tool(**s) for s in tool_specs('basic-skills')]
                upstream.call_tool.return_value = feedback.receive('look', {}, camera(1, 51, 'PRIVATE'))
                server = await create_server(upstream, planner, inline_work_update=inline, dispatch_advice='start-select')
                report = {'completed': [{'id': 'start', 'evidence': 'Start request processed.'}],
                          'active': 'check', 'progress': 'Ready to check.'}
                if inline:
                    result = await server.call_tool('look', {'revision': 0, 'yaw_degrees': 15,
                                                             'work_update': {**report, 'version': 1}})
                    if choice == 'elsewhere':
                        self.assertFalse(json.loads(result.content[0].text)['motor_dispatched'])
                    else:
                        reminder = json.loads(result.content[-1].text)['plan_execution']
                        self.assertEqual(reminder['advisor_dispatch_opinion']['node'], choice)
                else:
                    parts = await server.call_tool('update_plan', report)
                    reply = json.loads(parts[0].text)
                    self.assertEqual(reply['active'], choice if choice == 'elsewhere' else 'check')
                    self.assertEqual(reply.get('advisor_dispatch_opinion', {}).get('decision'),
                                     None if choice == 'missing' else answer['decision'])
                self.assertEqual(upstream.call_tool.await_count, int(inline and choice == 'check'))
                saved = json.loads((Path(folder) / 'plan.json').read_text())
                self.assertEqual(saved, planner.plan)
                self.assertEqual(saved['version'], 3 if choice in ('elsewhere', 'check') else 2)
                self.assertEqual(set(saved['execution']['completed']), {'start'})
                if choice in ('elsewhere', 'check'):
                    self.assertEqual(planner.action_context()['selection_at_start']['actor_proposed'], 'check')
                parts = await server.call_tool('update_plan', {'completed': [], 'active': 'check', 'progress': 'Reselect.'})
                self.assertEqual(json.loads(parts[0].text)['active'], 'check')
                self.assertNotIn('selection_at_start', planner.action_context())
                request.assert_called_once()

    async def test_advice_leaves_accepted_graph_and_control_with_actor(self):
        from pathlib import Path
        from unittest.mock import Mock
        from manipulation_agent.evidence_server import Feedback
        from test_subagent_review import camera

        for mode in (None, 'start', 'pause'):
            with self.subTest(mode=mode), TemporaryDirectory() as folder:
                graph = example()
                graph.update(version=1, execution={'active':'start','completed':{},'progress':'Setting up'})
                work_revisits.install(graph, None)
                (Path(folder)/'plan.json').write_text(json.dumps(graph))
                answer = {'decision':'select_ready', 'node':'elsewhere','first_action':'Move materials',
                          'switch_condition':'Inspect at the next visible change.', 'reason':'Both tasks are ready.'}
                request = Mock(return_value={'output':[{'type':'message','content':[
                    {'type':'output_text','text':json.dumps(answer)}]}]})
                planner = PlanningSubagent(instruction='Arrange materials.', model='advisor', effort='low',
                                          request=request, output=folder, capabilities='Robot RGB')
                self.addCleanup(planner.events.close)
                planner.work_revisits = True
                planner.observe('initialize',{},Feedback('evidence').receive('initialize',{},camera(0,50,'PRIVATE')))
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = []
                server = await create_server(upstream,planner,dispatch_advice=mode)
                tools = {t.name:t for t in await server.list_tools()}
                self.assertEqual('No planner or robot call is made.' in tools['update_plan'].description, mode is None)
                async def update(completed, active):
                    result = await server.call_tool('update_plan',{'completed':completed,'active':active,'progress':'Ready.'})
                    return json.loads(result[0].text)
                started = await update([{'id':'start','evidence':'Start observed'}], 'check')
                self.assertEqual(started['active'],'check')
                self.assertEqual('advisor_dispatch_opinion' in started, mode=='start')
                if mode=='start':
                    self.assertEqual(started['advisor_dispatch_opinion']['node'],'elsewhere')
                    payload = request.call_args.args[0]
                    self.assertNotIn('PRIVATE',json.dumps(payload))
                    choices = payload['text']['format']['schema']['properties']['node']['enum']
                    self.assertEqual(set(choices), {'elsewhere','check',None})
                paused = await update([],None)
                self.assertIsNone(paused['active'])
                self.assertEqual('advisor_dispatch_opinion' in paused, mode=='pause')
                again = await update([],None)
                self.assertNotIn('advisor_dispatch_opinion',again)
                self.assertEqual(request.call_count, int(mode is not None))
                self.assertTrue((await update([], 'elsewhere'))['ok'])
                if mode=='pause':
                    request.side_effect=RuntimeError('unavailable')
                    self.assertNotIn('advisor_dispatch_opinion',await update([],None))
                    self.assertTrue((await update([], 'check'))['ok'])
                upstream.call_tool.assert_not_awaited()


    async def test_review_before_motion_after_waiving_unfinished_prerequisite(self):
        from unittest.mock import Mock
        from manipulation_agent.evidence_server import Feedback
        from test_subagent_review import camera

        for mode in (None, 'prerequisite'):
            with self.subTest(mode=mode), TemporaryDirectory() as folder:
                graph = example()
                graph.update(version=1, execution={'active': 'start', 'completed': {}, 'progress': 'Setting up'})
                (Path(folder)/'plan.json').write_text(json.dumps(graph))
                opinion = {'decision': 'select_ready', 'node': 'elsewhere', 'first_action': 'Move materials',
                           'switch_condition': 'Return after setup.', 'reason': 'Setup remains unfinished.'}
                request = Mock(return_value={'output': [{'type': 'message', 'content': [
                    {'type': 'output_text', 'text': json.dumps(opinion)}]}]})
                planner = PlanningSubagent(instruction='Arrange materials', model='advisor', effort='low',
                                          request=request, output=folder, capabilities='Robot RGB')
                self.addCleanup(planner.events.close)
                planner.work_checkpoints = True
                planner.observe('initialize', {}, Feedback('evidence').receive('initialize', {}, camera(0, 50, 'PRIVATE')))
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = []
                server = await create_server(upstream, planner, dispatch_advice=mode)

                async def update(**extra):
                    args = {'active': 'check', 'completed': [], 'progress': 'Inspect during setup', **extra}
                    parts = await server.call_tool('update_plan', args)
                    return json.loads(parts[0].text)

                self.assertFalse((await update())['ok'])
                edit = {'upsert': [{'id': 'check', 'work': 'Inspect while staging', 'after': []}], 'remove': []}
                partial = [{'id': 'start', 'observed': 'Materials located.', 'remaining': 'Finish setup.'}]
                accepted = await update(changes=edit, partial=partial)
                self.assertTrue(accepted['ok'])
                self.assertEqual(accepted['active'], 'check')
                self.assertEqual('advisor_dispatch_opinion' in accepted, mode == 'prerequisite')
                if mode:
                    self.assertEqual(accepted['advisor_dispatch_opinion']['node'], 'elsewhere')
                    payload = request.call_args.args[0]['input'][0]['content']
                    packet = json.loads(payload[0]['text'])['prerequisite_edit']
                    self.assertEqual(packet['previous_work']['after'], ['start'])
                    self.assertEqual(packet['unfinished_predecessors'][0]['partial']['remaining'], 'Finish setup.')
                    self.assertNotIn('PRIVATE', json.dumps(payload))
                self.assertNotIn('advisor_dispatch_opinion', await update(changes=edit))
                self.assertEqual(request.call_count, int(mode is not None))
                upstream.call_tool.assert_not_awaited()

    def test_completing_or_retiring_a_prerequisite_does_not_trigger_review(self):
        from manipulation_agent.agent.dispatch_advice import released_prerequisites

        old = example()['nodes']
        selected = {**old[-1], 'after': []}
        arguments = {'changes': {'upsert': [selected], 'remove': []}, 'progress': 'Continue'}
        update = {'active': 'check', 'ready': ['check'], 'remaining': [selected]}
        self.assertIsNone(released_prerequisites(old, update, arguments))
        self.assertIsNone(released_prerequisites(old, {**update, 'active': None}, arguments))
        self.assertIsNone(released_prerequisites(old, update, {**arguments, 'changes': None}))


class LaunchOptionsTests(unittest.TestCase):
    def test_initial_assignment_requires_a_proposed_ready_root_and_an_unselected_plan(self):
        graph = example()
        graph['next'] = ['elsewhere']
        result, choices = work_revisits.initial_segment(graph, prioritize_launch=True, select_launch=True)
        self.assertNotIn('execution', result)
        self.assertNotIn('selected_work', choices['launch_options'])
        graph.update(next=['elsewhere', 'start'], execution={'active':'elsewhere', 'completed':{}})
        result, choices = work_revisits.initial_segment(graph, prioritize_launch=True, select_launch=True)
        self.assertEqual(result['execution'], graph['execution'])
        self.assertNotIn('selected_work', choices['launch_options'])

    def test_shared_prerequisites_and_ordered_processes(self):
        plan = example()
        plan['nodes'].extend([{'id': 'fetch', 'after': []}, {'id': 'setup', 'after': ['fetch']},
                              {'id': 'load', 'after': ['setup', 'fetch']},
                              {'id': 'second', 'after': ['check']}, {'id': 'final', 'after': ['second']}])
        plan['nodes'][0]['after'] = ['load']
        plan['revisits'].append(dict(plan['revisits'][0], start='second', check='final', during='fetch'))
        before = deepcopy(plan)
        options = work_revisits.launch_options(plan)['launch_options']
        first, second = options['processes']
        self.assertEqual((first['ready_to_enable_start'], first['prior_process_starts']), (['fetch'], []))
        self.assertEqual((second['ready_to_enable_start'], second['prior_process_starts']), (['fetch'], ['start']))
        self.assertIsNone(second['advisor_suggested_during'])
        self.assertEqual((first['advisor_suggested_during'], options['other_ready']), ('elsewhere', ['elsewhere']))
        self.assertEqual(plan, before)

    def test_no_annotation_without_a_choice_or_a_pending_start(self):
        plan = example()
        self.assertEqual(work_revisits.launch_options({**plan, 'revisits': []}), {})
        plan['nodes'][0]['after'] = ['elsewhere']
        self.assertEqual(work_revisits.launch_options(plan), {})
        plan['nodes'].append({'id': 'extra', 'after': []})
        plan['nodes'][0]['after'].append('extra')
        self.assertEqual(work_revisits.launch_options(plan), {})
        plan['revisits'][0]['start'] = 'previously_completed'
        self.assertEqual(work_revisits.launch_options(plan), {})

    def test_promotes_only_an_existing_ready_member_and_preserves_the_graph(self):
        plan = example()
        plan['next'] = ['elsewhere', 'start', 'check']
        advised, context = work_revisits.initial_segment(plan, prioritize_launch=False)
        promoted, same_context = work_revisits.initial_segment(plan, prioritize_launch=True)
        self.assertEqual(context, same_context)
        self.assertEqual(advised['next'], ['elsewhere', 'start', 'check'])
        self.assertEqual(promoted['next'], ['start', 'elsewhere', 'check'])
        self.assertEqual(promoted['initial_segment_order']['advisor_next'], advised['next'])
        self.assertEqual(advised['nodes'], promoted['nodes'])
        for segment in (['elsewhere'], ['start', 'check']):
            plan['next'] = segment
            self.assertEqual(work_revisits.initial_segment(plan, prioritize_launch=False),
                             work_revisits.initial_segment(plan, prioritize_launch=True))


@unittest.skipUnless(PlanningSubagent, 'Requires the staged original DAG and MCP')
class LaunchOptionsServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_promoted_order_is_persisted_and_actor_can_still_choose_other_work(self):
        from test_planning_subagent import response, rgb_result
        from unittest.mock import Mock
        graph = example()
        graph['next'] = ['elsewhere', 'start']
        with TemporaryDirectory() as folder:
            request = Mock(return_value=response(graph))
            planner = PlanningSubagent(instruction='Prepare the room.', model='test', effort='low',
                                       request=request, output=folder, capabilities='public RGB')
            self.addCleanup(planner.events.close)
            planner.work_revisits = planner.show_launch_options = planner.prioritize_launch = True
            upstream = AsyncMock()
            upstream.list_tools.return_value.tools = [types.Tool(name='initialize', inputSchema={'type':'object'})]
            upstream.call_tool.return_value = rgb_result(0)
            server = await create_server(upstream, planner)
            await server.call_tool('initialize', {})
            result = await server.call_tool('plan_task', {'progress':'Initial view'})
            first = json.loads(result[0].text)
            self.assertEqual(first['next'], ['start', 'elsewhere'])
            self.assertEqual(first['launch_options']['advisor_proposed_segment'], graph['next'])
            saved = json.loads((Path(folder) / 'plan.json').read_text())
            self.assertEqual(saved['next'], first['next'])
            self.assertNotIn('launch_options', saved)
            chosen = await server.call_tool('update_plan', {'active':'elsewhere', 'completed':[], 'progress':'Nearby.'})
            self.assertEqual(json.loads(chosen[0].text)['active'], 'elsewhere')
            request.assert_called_once()
            upstream.call_tool.assert_awaited_once()

    async def test_first_successful_plan_returns_choices_only_to_actor(self):
        from test_planning_subagent import response, rgb_result
        from unittest.mock import Mock
        for enabled in (True, False):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                reply = response(example())
                request = Mock(side_effect=[RuntimeError('retry'), reply, reply])
                planner = PlanningSubagent(instruction='Prepare the room.', model='test', effort='low',
                                           request=request, output=folder, capabilities='public RGB')
                self.addCleanup(planner.events.close)
                planner.work_revisits = True
                planner.show_launch_options = enabled
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = [types.Tool(name='initialize', inputSchema={'type':'object'})]
                upstream.call_tool.return_value = rgb_result(0)
                server = await create_server(upstream, planner)
                await server.call_tool('initialize', {})
                async def consult():
                    result = await server.call_tool('plan_task', {'progress':'Initial view'})
                    return json.loads(result[0].text)
                self.assertFalse((await consult())['ok'])
                first = await consult()
                self.assertTrue(first['ok'])
                self.assertEqual('launch_options' in first, enabled)
                self.assertNotIn('launch_options', planner.plan)
                self.assertNotIn('launch_options', await consult())
                changed = await server.call_tool('update_plan', {'active':'elsewhere','completed':[],'progress':'Nearby.'})
                self.assertTrue(json.loads(changed[0].text)['ok'])
                upstream.call_tool.assert_awaited_once()
                self.assertEqual(request.call_count, 3)
