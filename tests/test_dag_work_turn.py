"""The old actor can yield a DAG item without closing the live robot."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock


class DAGWorkTurn(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            from mcp import types
            from manipulation_agent.planner_server import create_server
            from manipulation_agent.agent.planning_subagent import PlanningSubagent
            from test_planning_subagent import rgb_result
        except ImportError:
            self.skipTest('Requires the staged planner and MCP')
        from manipulation_agent.tools import tool_specs
        self.types, self.factory, self.planner_class = types, create_server, PlanningSubagent
        self.frame = rgb_result
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.motor = AsyncMock()
        self.motor.list_tools.return_value.tools = [types.Tool(**s) for s in tool_specs('basic-skills')]
        self.motor.call_tool.return_value = rgb_result(7)
        self.plan = {'version': 2, 'next': ['prep'], 'memory': ['Rack at the side.'],
                     'nodes': [{'id':'prep','work':'Prepare the food','after':[]},
                               {'id':'table','work':'Set the table','after':[]},
                               {'id':'serve','work':'Serve the food','after':['prep','table']}],
                     'execution': {'active':'prep','completed':{}}}
        self.partial = {'id':'prep','observed':'Heating was requested','remaining':'Check food'}

    def planner(self, enabled=True):
        planner = self.planner_class(instruction='Cook and serve',request=None,model='test',effort='low',
                                     output=self.root,capabilities='')
        self.addCleanup(planner.events.close)
        planner.work_boundary_handoff, planner.work_checkpoints = enabled, True
        return planner

    @staticmethod
    def body(result):
        content = result.content if hasattr(result,'content') else result
        return json.loads(content[0].text)

    async def setup_actor(self, enabled=True):
        planner = self.planner(enabled)
        planner.plan = self.plan
        server = await self.factory(self.motor, planner)
        await server.call_tool('initialize', {})
        self.motor.call_tool.reset_mock()
        return planner, server

    async def test_local_handoff_reopens_with_rgb_and_executes_selected_motor(self):
        first, source = await self.setup_actor()
        first.feedback.append({'tool':'act','actor_selected_work':'prep'})
        first.feedback_count = 1
        result = self.body(await source.call_tool('update_plan', {'completed':[], 'active':None, 'partial':[self.partial]}))
        self.assertTrue(result['work_boundary_transfer'])
        self.assertEqual(result['ready'], ['prep','table'])
        old_finish = self.body(await source.call_tool('finish', {'outcome':'aborted','reason':'Prep is uncertain.'}))
        self.assertFalse(old_finish['closed'])
        self.motor.call_tool.assert_not_awaited()

        receiver = self.planner()
        new = await self.factory(self.motor, receiver)
        observation = await new.call_tool('initialize', {})
        self.assertEqual(observation.content[:-1], self.frame(7).content)
        handoff = json.loads(observation.content[-1].text)['saved_work_handoff']
        self.assertEqual(handoff['plan'], first.plan)
        self.assertEqual(handoff['recent_actions'], list(receiver.feedback))
        self.assertEqual(handoff['plan']['execution']['partial']['prep']['remaining'], 'Check food')
        await new.call_tool('update_plan', {'completed':[], 'active':'table'})
        args = {'revision':7, 'yaw_degrees':15}
        self.motor.call_tool.return_value = self.frame(8)
        await new.call_tool('look', args)
        self.motor.call_tool.assert_awaited_with('look', args)
        self.assertEqual(receiver.plan['execution']['active'], 'table')
        self.assertNotIn('prep', receiver.plan['execution']['completed'])

    async def test_repeated_yield_without_a_new_observation_stays_in_the_same_turn(self):
        _, server = await self.setup_actor()
        await server.call_tool('update_plan', {'active':None,'completed':[]})
        receiver = self.planner()
        server = await self.factory(self.motor, receiver)
        await server.call_tool('initialize', {})
        await server.call_tool('update_plan', {'active':'table','completed':[]})
        result = self.body(await server.call_tool('update_plan', {'active':None,'completed':[]}))
        self.assertNotIn('work_boundary_transfer', result)
        await server.call_tool('finish', {'outcome':'blocked','reason':'Base and arm are unavailable.'})
        self.motor.call_tool.assert_awaited_with('finish', {'outcome':'blocked','reason':'Base and arm are unavailable.'})

    async def test_partial_switch_hands_the_selected_node_to_the_next_actor(self):
        first = self.planner()
        first.plan = self.plan
        first.handoff_partial_work = True
        server = await self.factory(self.motor, first)
        await server.call_tool('initialize', {})
        switched = self.body(await server.call_tool('update_plan', {
            'completed': [], 'active': 'table', 'partial': [self.partial]}))
        self.assertTrue(switched['work_boundary_transfer'])
        receiver = self.planner()
        receiver.handoff_partial_work = True
        server = await self.factory(self.motor, receiver)
        observation = await server.call_tool('initialize', {})
        saved = json.loads(observation.content[-1].text)['saved_work_handoff']
        self.assertEqual(saved['plan']['execution']['active'], 'table')
        self.assertIn('Set the table', saved['instruction'])
        self.assertIn('prep', saved['plan']['execution']['partial'])
        self.assertEqual(saved['plan']['version'], switched['version'])
        self.motor.call_tool.reset_mock()
        args = {'revision': 7, 'yaw_degrees': 15}
        self.motor.call_tool.return_value = self.frame(8)
        await server.call_tool('look', args)
        self.motor.call_tool.assert_awaited_once_with('look', args)

    async def test_switching_completed_work_or_updating_another_note_keeps_the_actor(self):
        for extra in ({'completed': [{'id': 'prep', 'evidence': 'Prepared food visible.'}]},
                      {'completed': [], 'partial': [{**self.partial, 'id':'table'}]}):
            with self.subTest(extra=extra):
                planner = self.planner()
                planner.handoff_partial_work = True
                planner.plan = self.plan
                server = await self.factory(self.motor, planner)
                await server.call_tool('initialize', {})
                reply = self.body(await server.call_tool('update_plan', {'active':'table', **extra}))
                self.assertTrue(reply['ok'])
                self.assertNotIn('work_boundary_transfer', reply)

    async def test_explicit_selection_or_missing_independent_work_does_not_transfer(self):
        planner, server = await self.setup_actor()
        accepted = self.body(await server.call_tool('update_plan', {'active':'table','completed':[], 'partial':[self.partial]}))
        self.assertNotIn('work_boundary_transfer', accepted)
        planner.plan['nodes'] = [{'id':'table','work':'Set the table','after':[]}]
        for completed in ([],[{'id':'table','evidence':'All settings seen.'}]):
            result=self.body(await server.call_tool('update_plan',{'active':None,'completed':completed}))
            self.assertNotIn('work_boundary_transfer', result)
        await server.call_tool('finish', {'outcome':'achieved','reason':'All settings seen.'})
        self.motor.call_tool.assert_awaited_with('finish', {'outcome':'achieved','reason':'All settings seen.'})

    async def test_disabled_baseline_and_urgent_stop_during_motion(self):
        planner, old=await self.setup_actor(False)
        result=self.body(await old.call_tool('update_plan',{'active':None,'completed':[], 'progress':'Pause'}))
        self.assertNotIn('work_boundary_transfer',result)
        self.assertFalse((self.root/'work_turn.json').exists())
        planner.work_boundary_handoff=True
        planner.plan=self.plan
        server=await self.factory(self.motor,planner)
        started, release=asyncio.Event(),asyncio.Event()
        async def upstream(name, args):
            if name=='look':
                started.set()
                await release.wait()
            return self.frame(8)
        self.motor.call_tool.side_effect=upstream
        motion=asyncio.create_task(server.call_tool('look',{'revision':7,'yaw_degrees':10}))
        await started.wait()
        await asyncio.wait_for(server.call_tool('finish',{'outcome':'aborted','reason':'Operator stopped the robot.'}),1)
        self.motor.call_tool.assert_awaited_with('finish',{'outcome':'aborted','reason':'Operator stopped the robot.'})
        release.set()
        await motion

    def test_native_runner_yields_without_formal_finish(self):
        from manipulation_agent.clients.base import run_process
        from manipulation_agent.clients.events import successful_finish_event
        from manipulation_agent.clients.types import PreparedProject
        from manipulation_agent.agent.work_handoff import transferred_work_event
        event={'type':'item.completed','item':{'type':'mcp_tool_call','server':'manipulation','tool':'update_plan',
               'result':{'content':[{'type':'text','text':json.dumps({'ok':True,'work_boundary_transfer':True})}]}}}
        self.assertFalse(successful_finish_event(event))
        self.assertTrue(transferred_work_event(event))
        self.assertFalse(transferred_work_event({**event,'type':'item.started'}))
        script='import sys,time;print(sys.argv[1],flush=True);time.sleep(15)'
        result=run_process(PreparedProject([sys.executable,'-c',script,json.dumps(event)],None,''),self.root,4)
        self.assertFalse(result.timed_out)
        self.assertFalse(result.finish_received)
        self.assertEqual(result.cleanup_reason,'dag_work_handoff')
