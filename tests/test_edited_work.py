import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock

from manipulation_agent.agent.edited_work import retain_edits

try:
    from mcp import types
    from manipulation_agent.agent.planning_subagent import PlanningSubagent
    from manipulation_agent.evidence_server import Feedback
    from manipulation_agent.planner_server import create_server
    from test_subagent_review import camera
except ModuleNotFoundError:
    PlanningSubagent = None


class EditTracking(unittest.TestCase):
    def test_retire_removed_and_completed_work_and_ignore_reordering(self):
        old = {'nodes': [{'id': 'a', 'work': 'Pack materials'}, {'id': 'b', 'work': 'Inspect result'}]}
        rewritten = {'id': 'a', 'work': 'Move materials', 'after': []}
        plan = {**old, 'version': 3, 'nodes': [rewritten, old['nodes'][1]]}
        retain_edits(old, plan, [rewritten])
        self.assertEqual(set(plan['method_edits']), {'a'})
        plan['method_edits']['a']['attempted_revision'] = 5
        same = {**plan, 'version': 4}
        retain_edits(plan, same, [{**rewritten, 'after': ['b']}])
        self.assertEqual(same['method_edits']['a']['attempted_revision'], 5)
        retired = {**same, 'nodes': [old['nodes'][1]]}
        retain_edits(same, retired, [])
        self.assertNotIn('method_edits', retired)


@unittest.skipUnless(PlanningSubagent, 'Exercise this path on the staged original DAG')
class EditedWorkContract(unittest.IsolatedAsyncioTestCase):
    async def test_active_edit_gets_one_review_and_actor_keeps_its_choice(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as folder:
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = [types.Tool(name=k, inputSchema={'type':'object'})
                                                          for k in ('act','initialize')]
                f = Feedback('evidence')
                def receive(name, args):
                    rev = args.get('revision', -1) + 1
                    return f.receive(name, args, camera(rev, 70 + rev, 'PRIVATE'))
                upstream.call_tool.side_effect = receive
                answer = {'intermediate_work':'Stage the parcels together', 'reason':'One trip can serve both.'}
                request = Mock(return_value={'output':[{'type':'message','content':[
                    {'type':'output_text','text':json.dumps(answer)}]}]})
                p = PlanningSubagent(instruction='Deliver the parcels', model='test', effort='low',
                                     request=request, output=folder, capabilities='')
                self.addCleanup(p.events.close)
                p.review_edited_work = enabled
                nodes = [{'id':'a','work':'Inspect location','after':[]},
                         {'id':'b','work':'Stage and deliver parcels','after':[]}]
                p.plan = {'version':1,'nodes':nodes,'next':['a'],'memory':[],
                          'execution':{'active':'a','completed':{}}}
                server = await create_server(upstream, p)
                await server.call_tool('initialize', {})
                changed = {**nodes[1], 'work':'Deliver parcels'}
                self.assertTrue(p.update([], 'a', 'Continue inspection',
                                         changes={'upsert':[changed],'remove':[]})['ok'])
                async def act(rev):
                    result = await server.call_tool('act', {'revision':rev,'primitive':'wait','target':None})
                    return [json.loads(x.text) for x in result.content if x.type == 'text' and x.text.startswith('{')]
                await act(0)
                self.assertEqual(request.call_count, 0)
                version = p.update([], 'b', 'Begin delivery')['version']
                parts = await act(1)
                opinions = [r['advisor_method_review'] for r in parts if 'advisor_method_review' in r]
                self.assertEqual(len(opinions), int(enabled))
                self.assertEqual(p.plan['version'], version)
                self.assertEqual(p.plan['nodes'], [nodes[0], changed])
                self.assertEqual(p.plan['execution']['active'], 'b')
                await act(2)
                self.assertEqual(request.call_count, int(enabled))
                self.assertEqual(upstream.call_tool.await_count, 4)
                if enabled:
                    self.assertEqual(opinions[0]['intermediate_work'], answer['intermediate_work'])
                    self.assertNotIn('PRIVATE', json.dumps(request.call_args.args[0]))
                    saved = json.loads((Path(folder)/'plan.json').read_text())
                    self.assertEqual(saved['method_edits']['b']['attempted_revision'], 2)
                    request.side_effect = RuntimeError('provider unavailable')
                    p.update([], 'b', 'Reconsider', changes={'upsert':[nodes[1]],'remove':[]})
                    self.assertFalse(any('advisor_method_review' in r for r in await act(3)))
                    await act(4)
                    self.assertEqual(request.call_count, 2)
