import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from manipulation_agent.agent import work_revisits
from test_dag_work_revisits import example, PlanningSubagent


def graph():
    plan = example()
    plan['execution'] = {'active': 'start', 'completed': {}}
    plan['revisits'][0]['handoff_after_request'] = 'toggle_on'
    return plan


def receipt(revision=3, clock=20):
    return dict(ok=True, effect={'status': 'request_processed'},
                observation={'revision': revision}, elapsed_robot_seconds=clock)


class RequestHandoffTests(unittest.TestCase):
    def test_start_receipt_survives_finishing_the_independent_work_early(self):
        plan = graph()
        plan['nodes'] = [node for node in plan['nodes'] if node['id'] != 'elsewhere']
        work_revisits.advance(plan, {'elsewhere'}, set(), 12, 2)
        self.assertIsNone(plan['revisits'][0]['during'])
        updated = work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt())
        self.assertIs(work_revisits.select_requested_work(plan, updated), updated)
        self.assertEqual(updated['execution']['active'], 'start')
        offer, = work_revisits.handoff_context(updated, 30)['request_handoff']
        self.assertEqual(offer['seconds_since_request_reply'], 10)
        self.assertNotIn('independent_ready_work', offer)
        self.assertNotIn('other_ready_work', offer)

    def test_request_selection_requires_an_unambiguous_ready_nomination_with_time_to_leave(self):
        for case in ('ready', 'blocked', 'immediate', 'conflict'):
            with self.subTest(case=case):
                plan = {**graph(), 'version': 4}
                plan['nodes'].append({'id':'tidy', 'work':'Tidy the table', 'after':[]})
                if case == 'blocked':
                    plan['nodes'][1]['after'] = ['tidy']
                elif case == 'immediate':
                    plan['revisits'][0]['first_check_s'] = 0
                elif case == 'conflict':
                    plan['nodes'].append({'id':'check2', 'work':'Inspect again', 'after':['start']})
                    plan['revisits'].append({**plan['revisits'][0], 'check':'check2','during':'tidy'})
                updated = work_revisits.record_handoff(plan, 'act', {'primitive':'toggle_on'}, receipt())
                selected = work_revisits.select_requested_work(plan, updated)
                if case == 'ready':
                    self.assertEqual(selected['next'], ['elsewhere'])
                    self.assertEqual(selected['version'], 5)
                    self.assertEqual(selected['execution']['completed'], {})
                    self.assertEqual(selected['nodes'], plan['nodes'])
                    self.assertIs(work_revisits.select_requested_work(selected, selected), selected)
                else:
                    self.assertIs(selected, updated)

    def test_return_uses_the_saved_note_only_on_a_new_matching_control_receipt(self):
        plan = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt())
        note = {'observed': 'I sent a request', 'remaining': 'Compare the display', 'revision': 2}
        plan['execution']['partial'] = {'start': note}
        latest = {'selected_work':'start', 'primitive':'toggle_on', 'receipt_revision':5}
        plan['pending_control_requests'] = [latest]
        def offer(revision=5):
            return work_revisits.handoff_context(plan, 60, revision)['request_handoff'][0]
        self.assertEqual(offer()['return_to'], 'start')
        note['revision'] = 3
        self.assertNotIn('inspect_on_return', offer(4))
        self.assertNotIn('inspect_on_return', offer(6))
        self.assertNotIn('return_to', offer())
        self.assertEqual(offer()['inspect_on_return']['actor_remaining'], note['remaining'])
        self.assertEqual(offer()['inspect_on_return']['latest_request_revision'], 5)
        plan['execution']['active'] = 'elsewhere'
        self.assertNotIn('inspect_on_return', offer())
        plan['execution']['active'] = 'start'
        latest['primitive'] = 'open'
        self.assertNotIn('inspect_on_return', offer())
        latest.update(primitive='toggle_on', selected_work='elsewhere')
        self.assertNotIn('inspect_on_return', offer())
        self.assertEqual(plan['execution']['completed'], {})

    def test_edit_after_start_separates_the_prior_request_from_active_advice(self):
        plan = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt())
        plan['execution']['active'] = 'check'
        work_revisits.advance(plan, {}, {'check'}, 25, 4)
        self.assertEqual(plan['revisits'], [])
        cue = work_revisits.handoff_context(plan, 27)
        self.assertNotIn('request_handoff', cue)
        row, = cue['before_check_edit']['records']
        self.assertEqual(row['request']['reply_robot_s'], 20)
        self.assertEqual(row['seconds_since_request_reply'], 7)
        self.assertEqual(row['original_completion_range_s'], [60, 90])
        plan['execution']['active'] = 'elsewhere'
        self.assertEqual(work_revisits.handoff_context(plan, 27), {})
        plan['nodes'] = [n for n in plan['nodes'] if n['id'] != 'check']
        work_revisits.advance(plan, {'check'}, set(), 40, 5)
        self.assertNotIn('prior_check_requests', plan)

    def test_check_edit_without_receipt_or_with_reassigned_start_keeps_no_timer(self):
        for had_request, changed in ((False, {'check'}), (True, {'start', 'check'})):
            plan = graph()
            if had_request:
                plan = work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt())
            work_revisits.advance(plan, {}, changed, 25, 4)
            self.assertNotIn('prior_check_requests', plan)

    def test_an_option_requires_a_matching_request_and_ready_independent_work(self):
        plan = graph()
        self.assertIsNone(work_revisits.record_handoff(plan, 'act', {'primitive': 'open'}, receipt()))
        args = {'primitive': 'toggle_on'}
        self.assertIsNone(work_revisits.record_handoff(plan, 'act', args, {**receipt(), 'ok': False}))
        plan['execution']['active'] = 'elsewhere'
        self.assertIsNone(work_revisits.record_handoff(plan, 'act', args, receipt()))
        plan['execution']['active'] = 'start'
        updated = work_revisits.record_handoff(plan, 'act', args, receipt())
        self.assertNotIn('handoff_request', plan['revisits'][0])
        self.assertIsNone(work_revisits.record_handoff(updated, 'act', args, receipt(4, 30)))
        offer, = work_revisits.handoff_context(updated, 32)['request_handoff']
        self.assertEqual(offer['independent_ready_work']['id'], 'elsewhere')
        self.assertEqual((offer['seconds_since_request_reply'], offer['estimated_seconds_until_first_look']), (12, 23))
        updated['nodes'][1]['after'] = ['start']
        self.assertNotIn('independent_ready_work', work_revisits.handoff_context(updated, None)['request_handoff'][0])
        self.assertIsNone(work_revisits.record_handoff(example(), 'act', args, receipt()))

    def test_replan_carries_receipt_only_for_equivalent_start_and_check(self):
        old = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt())
        for change, retained in ((None, True), ('start', False), ('check', False)):
            plan = graph()
            for node in plan['nodes']:
                if node['id'] == change:
                    node['work'] = 'A different operation'
            plan['revisits'][0]['handoff_request'] = {'primitive': 'invented'}
            work_revisits.install(plan, old)
            anchor = plan['revisits'][0].get('handoff_request')
            self.assertEqual(bool(anchor), retained)
            if anchor:
                self.assertEqual(anchor['primitive'], 'toggle_on')

    def test_prior_suggestion_finished_before_start_request(self):
        plan = graph()
        plan['nodes'] = [node for node in plan['nodes'] if node['id'] != 'elsewhere']
        plan['nodes'].append({'id': 'stage', 'work': 'Stage supplies', 'after': []})
        work_revisits.advance(plan, {'elsewhere'}, set(), 10, 2)
        updated = work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt())
        cue, = work_revisits.handoff_context(updated, 20)['request_handoff']
        self.assertNotIn('independent_ready_work', cue)
        self.assertEqual(cue['other_ready_work']['nodes'], [{'id': 'stage', 'work': 'Stage supplies'}])
        updated['execution']['active'] = 'stage'
        self.assertNotIn('other_ready_work', work_revisits.handoff_context(updated, 20)['request_handoff'][0])
        plan['nodes'].pop()
        self.assertIsNone(work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt()))

    def test_ready_prerequisite_of_blocked_suggestion_and_declined_handoff(self):
        plan = graph()
        plan['nodes'][1]['after'] = ['prepare']
        plan['nodes'].extend([{'id': 'prepare', 'work': 'Prepare materials', 'after': ['fetch']},
                              {'id': 'fetch', 'work': 'Get materials', 'after': []},
                              {'id': 'tidy', 'work': 'Put tools away', 'after': []}])
        updated = work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt())
        cue, = work_revisits.handoff_context(updated, 20)['request_handoff']
        self.assertEqual(cue['other_ready_work']['nodes'], [{'id': 'fetch', 'work': 'Get materials'}])
        plan['revisits'][0]['during'] = None
        work_revisits.install(plan, None)
        self.assertIsNone(work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt()))

    def test_default_schema_stays_unchanged(self):
        base = {'properties': {}, 'required': []}
        old = work_revisits.plan_schema(base)
        new = work_revisits.plan_schema(base, request_handoff=True)
        self.assertNotIn('handoff_after_request', old['properties']['revisits']['items']['properties'])
        self.assertIn('handoff_after_request', new['properties']['revisits']['items']['required'])
        self.assertEqual(old, work_revisits.plan_schema(base))


@unittest.skipUnless(PlanningSubagent, 'Run with the staged original DAG actor')
class StagedReceiptTests(unittest.TestCase):
    def test_optional_selection_is_saved_after_attributing_the_trigger_action(self):
        from manipulation_agent.evidence_server import Feedback
        from test_subagent_review import camera
        with tempfile.TemporaryDirectory() as folder:
            planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                      request=None, output=folder, capabilities='')
            self.addCleanup(planner.events.close)
            planner.work_revisits = planner.request_handoff = planner.select_request_handoff = True
            planner.plan = {**graph(), 'version':4}
            fb = Feedback('evidence')
            planner.observe('initialize', {}, fb.receive('initialize', {}, camera(0, 50, 'PRIVATE')))
            args = {'primitive':'toggle_on','revision':0,'target':{'image_ref':'0-front','point':[.5,.5]}}
            planner.observe('act', args, fb.receive('act', args, camera(1, 55, 'PRIVATE')))
            self.assertEqual(planner.feedback[-1]['actor_selected_work'], 'start')
            self.assertEqual(planner.action_context()['actor_selected_work'], 'elsewhere')
            self.assertEqual(planner.action_context()['selection_source'], 'advisor_request_handoff')
            self.assertEqual(planner.action_context()['request_selection']['receipt_revision'], 1)
            self.assertNotIn('PRIVATE', json.dumps(planner.action_context()))
            self.assertEqual(json.loads((Path(folder)/'plan.json').read_text()), planner.plan)
            planner.update([], 'start', 'Inspect before leaving')
            again = {**args, 'revision':1,'target':{'image_ref':'1-front','point':[.5,.5]}}
            planner.observe('act', again, fb.receive('act', again, camera(2, 60, 'PRIVATE')))
            self.assertEqual(planner.action_context()['actor_selected_work'], 'start')
            self.assertNotIn('request_selection', planner.action_context())

    def test_persist_unconfirmed_handoff_across_selection_and_reconnect(self):
        from manipulation_agent.evidence_server import Feedback
        from test_subagent_review import camera
        with tempfile.TemporaryDirectory() as folder:
            def connect():
                planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                          request=None, output=folder, capabilities='')
                planner.work_revisits = planner.work_checkpoints = planner.request_handoff = True
                planner.track_control_requests = True
                self.addCleanup(planner.events.close)
                return planner
            planner = connect()
            planner.plan = {**graph(), 'version': 1}
            feedback = Feedback('evidence')
            planner.observe('initialize', {}, feedback.receive('initialize', {}, camera(0, 60, 'PRIVATE')))
            args = {'revision': 0, 'primitive': 'toggle_on',
                    'target': {'image_ref': '0-front', 'point': [.5, .5]}}
            planner.observe('act', args, feedback.receive('act', args, camera(1, 60, 'PRIVATE')))
            self.assertEqual(planner.action_context()['request_handoff'][0]['return_to'], 'start')
            self.assertNotIn('PRIVATE', json.dumps(planner.action_context()))
            result = planner.update([], 'elsewhere', 'Start remains uncertain',
                                    partial=[{'id':'start', 'observed':'Request sent', 'remaining':'Inspect the change'}])
            self.assertEqual(result['active'], 'elsewhere')
            self.assertNotIn('start', planner.plan['execution']['completed'])
            saved = deepcopy(result['request_handoff'][0]['request'])
            planner = connect()
            self.assertEqual(planner.action_context()['request_handoff'][0]['request'], saved)
            planner.observe('initialize', {}, feedback.receive('initialize', {}, camera(1, 60, 'PRIVATE')))
            planner.active_work_reminder = True
            self.assertEqual(planner.action_context()['selected_work_description'], 'Move materials')
            resumed = planner.update([{'id':'elsewhere','evidence':'Materials staged'}], 'start', 'Inspect')
            self.assertEqual(resumed['active'], 'start')
            self.assertNotIn('inspect_on_return', resumed['request_handoff'][0])
            self.assertEqual(planner.action_context()['selected_work_description'], 'Set up')
            again = {**args, 'revision': 1, 'target': {'image_ref': '1-front', 'point': [.55,.5]}}
            planner.observe('act', again, feedback.receive('act', again, camera(2, 60, 'PRIVATE')))
            cue = planner.action_context()['request_handoff'][0]['inspect_on_return']
            self.assertEqual(cue['actor_remaining'], 'Inspect the change')
            self.assertEqual(cue['latest_request_revision'], 2)
            self.assertNotIn('selected_work_description', planner.action_context())
            self.assertEqual(planner.action_context()['actor_reported_partial']['observed'], 'Request sent')
            checked = planner.update([{'id':'start','evidence':'Observed the running state'}], 'check', 'Inspect material')
            self.assertEqual(checked['request_handoff'][0]['return_to'], 'check')
            done = planner.update([{'id':'check','evidence':'Observed material ready'}], None, 'Complete')
            self.assertNotIn('request_handoff', done)
            self.assertEqual(json.loads((Path(folder)/'plan.json').read_text()), planner.plan)
