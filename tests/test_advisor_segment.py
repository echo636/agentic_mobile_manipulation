from importlib.util import find_spec
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from manipulation_agent.agent import advisor_segment


def graph():
    return {
        'nodes': [{'id': 'setup', 'work': 'Set up', 'after': []},
                  {'id': 'start', 'work': 'Start the process', 'after': ['setup']},
                  {'id': 'pack', 'work': 'Pack materials', 'after': []}],
        'next': ['setup', 'start', 'pack'],
        'memory': [],
    }


class SegmentTests(unittest.TestCase):
    def test_unmet_prerequisite_and_old_saved_plan(self):
        plan = graph()
        self.assertEqual(advisor_segment.context(plan), {})
        plan.update(advisor_segment=['start', 'pack'], execution={'active': 'pack'})
        self.assertEqual(advisor_segment.context(plan), {})
        plan['execution']['active'] = 'setup'
        self.assertEqual(advisor_segment.context(plan),
                         {'advisor_continuation': {'after_current_if_completed': 'start'}})

    def test_edits_retire_dependents_and_preserve_independent_work(self):
        current = graph()
        current['advisor_segment'] = list(current['next'])
        for edits, removals, expected in [
            ({'pack': current['nodes'][2]}, [], ['setup', 'start', 'pack']),
            ({'extra': {'id': 'extra', 'work': 'Other work', 'after': []}}, [], ['setup', 'start', 'pack']),
            ({}, ['start'], ['setup', 'pack']),
            ({'setup': {'id': 'setup', 'work': 'Changed work', 'after': []}}, [], ['pack']),
        ]:
            plan = dict(current)
            advisor_segment.revise(plan, current, edits, removals)
            self.assertEqual(plan['advisor_segment'], expected)
        current['nodes'] = [{**node, 'after': []} for node in current['nodes'][1:]]
        plan = dict(current)
        advisor_segment.revise(plan, current, {'setup': graph()['nodes'][0]}, [])
        self.assertEqual(plan['advisor_segment'], [])

    def test_edit_retires_transitive_dependents_even_in_unordered_node_storage(self):
        current = graph()
        current['nodes'].insert(0, {'id': 'inspect', 'work': 'Inspect', 'after': ['start']})
        current['advisor_segment'] = ['setup', 'start', 'pack', 'inspect']
        plan = dict(current)
        advisor_segment.revise(plan, current, {}, ['setup'])
        self.assertEqual(plan['advisor_segment'], ['pack'])
        current['advisor_segment'] = ['pack', 'inspect']
        plan = dict(current)
        advisor_segment.revise(plan, current, {}, ['setup'])
        self.assertEqual(plan['advisor_segment'], ['pack'])

    @unittest.skipUnless(find_spec('manipulation_agent.agent.planning_subagent'), 'Run on the staged original DAG')
    def test_pending_start_is_returned_once_on_updates_and_motor_replies(self):
        from manipulation_agent.agent.planning_subagent import PlanningSubagent
        from manipulation_agent.agent.work_revisits import record_handoff
        from test_request_handoff import graph as revisit_graph, receipt

        with TemporaryDirectory() as directory:
            planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                       request=None, output=directory, capabilities='RGB')
            self.addCleanup(planner.events.close)
            planner.advisor_continuation = planner.request_handoff = planner.work_revisits = True
            plan = dict(revisit_graph(), advisor_segment=['start', 'elsewhere'], version=1)
            self.assertIsNone(record_handoff(plan, 'act', {'primitive': 'toggle_on'}, {'ok': False}))
            planner.plan = plan
            before = planner.update([], 'elsewhere', 'Work nearby')
            unissued = {'after_current_if_completed': 'start'}
            self.assertEqual(before['advisor_continuation'], unissued)
            planner.update([], 'start', 'Request start')
            planner.plan = record_handoff(planner.plan, 'act', {'primitive': 'toggle_on'}, receipt())
            update = planner.update([], 'elsewhere', 'Work nearby while start is unresolved')
            for reply in (update, planner.action_context()):
                self.assertNotIn('advisor_continuation', reply)
                offer, = reply['request_handoff']
                self.assertEqual((offer['return_to'], offer['outstanding_check']), ('start', 'check'))
                self.assertEqual(offer['request']['revision'], 3)
            self.assertEqual(planner.plan['execution']['completed'], {})
            planner.request_handoff = False
            self.assertEqual(planner.action_context()['advisor_continuation'], unissued)
            planner.request_handoff = True
            planner.plan['nodes'] = [n for n in planner.plan['nodes'] if n['id'] != 'check']
            self.assertEqual(planner.action_context()['advisor_continuation'], unissued)

    @unittest.skipUnless(find_spec('manipulation_agent.agent.planning_subagent'), 'Run on the staged original DAG')
    def test_staged_consult_update_and_restart(self):
        from manipulation_agent.agent.planning_subagent import PlanningSubagent
        from test_planning_subagent import response, rgb_result

        for enabled in (False, True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as directory:
                request = Mock(return_value=response(graph()))
                params = dict(instruction='Prepare materials', model='test', effort='low',
                              request=request, output=directory, capabilities='RGB')
                planner = PlanningSubagent(**params)
                self.addCleanup(planner.events.close)
                planner.advisor_continuation = enabled
                planner.observe('initialize', {}, rgb_result(0))
                first = planner.consult('Begin')
                self.assertTrue(first['ok'])
                result = planner.update([], 'pack', 'Work nearby first')
                self.assertEqual(result['next'], ['pack'])
                self.assertEqual('advisor_continuation' in result, enabled)
                if enabled:
                    self.assertEqual(result['advisor_continuation'], {'after_current_if_completed': 'setup'})
                resumed = PlanningSubagent(**params)
                self.addCleanup(resumed.events.close)
                resumed.advisor_continuation = enabled
                self.assertEqual(resumed.action_context().get('advisor_continuation'), result.get('advisor_continuation'))
                self.assertEqual(resumed.plan['execution']['completed'], {})
                done = [{'id': 'pack', 'evidence': 'Materials visible together'}]
                paused = resumed.update(done, None, 'Pause')
                if enabled:
                    self.assertEqual(paused['advisor_continuation'], {'ready_now': 'setup'})
                edits = {'remove': [], 'upsert': [{**graph()['nodes'][0], 'work': 'Use different setup'}]}
                changed = resumed.update([], 'setup', 'Changed setup', changes=edits)
                self.assertNotIn('advisor_continuation', changed)
                resumed.observe('initialize', {}, rgb_result(1))
                request.return_value = response({**graph(), 'next': ['pack', 'setup']})
                fresh = resumed.consult('Plan again')
                self.assertTrue(fresh['ok'])
                self.assertEqual(fresh.get('advisor_segment'), ['pack', 'setup'] if enabled else None)
                self.assertEqual(request.call_count, 2)
