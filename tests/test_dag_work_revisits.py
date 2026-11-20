import json
from copy import deepcopy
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


@unittest.skipUnless(PlanningSubagent, 'Use stage_original_dag.py to exercise the planner server')
class PublicContract(unittest.IsolatedAsyncioTestCase):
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
