from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from manipulation_agent.agent import focused_handoff, work_revisits
from test_request_handoff import graph, receipt, PlanningSubagent


class InspectionBoundaryTests(unittest.TestCase):
    def test_each_check_has_its_own_boundary_and_clock(self):
        plan = graph()
        primary = plan['revisits'][0]
        plan['nodes'].append({'id': 'second', 'work': 'Inspect the other material', 'after': ['start']})
        plan['revisits'].append({**primary, 'check': 'second', 'first_check_s': 10})
        plan = work_revisits.record_handoff(plan, 'act', {'primitive': 'toggle_on'}, receipt())
        plan['execution']['active'] = 'elsewhere'
        plan['revisits'][0]['recheck'] = {'after_work': 'elsewhere'}
        before = deepcopy(plan)
        reply = work_revisits.handoff_context(plan, 31)
        cues = focused_handoff.public_reply(plan, reply, 4)['upcoming_checks']
        self.assertEqual(cues[0], {'check': 'check', 'check_after_work': 'elsewhere'})
        self.assertEqual(cues[1]['inspection'], 'due')
        self.assertEqual(cues[1]['open_prerequisites'], ['start'])
        self.assertEqual(before, plan)
        for changed in (False, True):
            new_plan = deepcopy(plan)
            if changed:
                new_plan['nodes'][1]['work'] = 'Replacement work'
            work_revisits.install(new_plan, plan)
            expected = {'due': True} if changed else {'after_work': 'elsewhere'}
            self.assertEqual(new_plan['revisits'][0]['recheck'], expected)
        new_plan = deepcopy(plan)
        new_plan['nodes'][0]['work'] = 'Different process'
        work_revisits.install(new_plan, plan)
        self.assertNotIn('recheck', new_plan['revisits'][0])
        self.assertNotIn('handoff_request', new_plan['revisits'][0])

    def test_replan_after_intervening_work_preserves_only_the_original_inspection(self):
        old = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt())
        old['execution'] = {'active': 'check', 'completed': {
            n['id']: {'work': n['work']} for n in old['nodes'] if n['id'] != 'check'}}
        old['nodes'] = [dict(old['nodes'][-1], after=[])]
        old['revisits'][0]['recheck'] = {'due': True}
        for primitive, reopen, keep in ((None, False, True), ('toggle_off', False, False),
                                        (None, True, False), ('toggle_on', True, False)):
            with self.subTest(primitive=primitive, reopen=reopen):
                revised = deepcopy(old)
                row = revised['revisits'][0]
                row.update(during=None, handoff_after_request=primitive)
                del row['handoff_request'], row['recheck']
                if reopen:
                    start = revised['execution']['completed'].pop('start')
                    revised['nodes'].append({**start, 'id': 'start', 'after': []})
                work_revisits.install(revised, old)
                retained = revised['revisits'][0]
                self.assertEqual('handoff_request' in retained, keep)
                self.assertEqual('recheck' in retained, keep)
                if keep:
                    self.assertEqual(retained['handoff_request'], old['revisits'][0]['handoff_request'])
                    self.assertEqual(retained['recheck'], {'due': True})

    def test_only_an_unambiguous_completed_boundary_selects_the_due_inspection(self):
        for mode, inline, selected, competing, expected in (
                ('select', False, 'carry', False, 'check'), ('offer', False, 'carry', False, 'carry'),
                ('select', True, 'carry', False, 'carry'), ('select', False, None, False, None),
                ('select', False, 'carry', True, 'carry')):
            with self.subTest(mode=mode, inline=inline, selected=selected, competing=competing):
                previous = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt())
                previous['execution']['active'] = 'elsewhere'
                previous['revisits'][0]['recheck'] = {'after_work': 'elsewhere'}
                plan = deepcopy(previous)
                plan['nodes'] = [{'id': key, 'work': key, 'after': []} for key in ('check', 'carry', 'check2')]
                plan['execution'] = {'active': selected, 'completed': {'elsewhere': {}, 'start': {}}}
                if competing:
                    plan['revisits'].append({**plan['revisits'][0], 'check': 'check2'})
                result = focused_handoff.update_returns(previous, plan, (), set(), inline_motor=inline, mode=mode)
                self.assertEqual(plan['execution']['active'], expected)
                if not competing:
                    self.assertEqual(result['inspection_return']['actor_proposed'], selected)
                    self.assertEqual(result['inspection_return']['selected'], expected)
                self.assertNotIn('check', plan['execution']['completed'])
                self.assertEqual(previous['revisits'][0]['recheck'], {'after_work': 'elsewhere'})

    def test_missing_clock_and_declined_handoff(self):
        plan = work_revisits.record_handoff(graph(), 'act', {'primitive': 'toggle_on'}, receipt(clock=None))
        plan['version'] = 1
        reply = work_revisits.handoff_context(plan, 0)
        self.assertIs(focused_handoff.public_reply(plan, reply, 3), reply)
        plan = work_revisits.select_requested_work(graph(), plan)
        reply = work_revisits.handoff_context(plan, 12)
        cue, = focused_handoff.public_reply(plan, reply, 3)['upcoming_checks']
        self.assertEqual(cue, {'check': 'check', 'look_for': plan['revisits'][0]['inspection_evidence']})


@unittest.skipUnless(PlanningSubagent, 'Run on the staged original DAG actor')
class FocusedToolReply(unittest.IsolatedAsyncioTestCase):
    async def test_handoff_recheck_restart_override_and_completion_at_public_tools(self):
        from mcp import types
        from manipulation_agent.evidence_server import Feedback
        from manipulation_agent.planner_server import create_server
        from test_subagent_review import camera
        for enabled in (False, True):
            with self.subTest(enabled=enabled), TemporaryDirectory() as directory:
                def connect():
                    planner = PlanningSubagent(instruction='Prepare materials', model=None, effort=None,
                                               request=None, output=directory, capabilities='')
                    planner.work_revisits = planner.request_handoff = planner.select_request_handoff = True
                    planner.work_checkpoints = planner.track_control_requests = True
                    planner.focused_handoff = enabled
                    self.addCleanup(planner.events.close)
                    return planner
                planner = connect()
                planner.plan = {**graph(), 'version': 1}
                planner.plan['nodes'].append({'id': 'other', 'work': 'Carry the load', 'after': []})
                upstream = AsyncMock()
                upstream.list_tools.return_value.tools = [types.Tool(name='act', inputSchema={'type':'object'})]
                server = await create_server(upstream, planner)
                fb = Feedback('evidence')
                planner.observe('initialize', {}, fb.receive('initialize', {}, camera(0, 40, 'private-fixture')))
                args = {'primitive': 'toggle_on', 'revision': 0, 'target': {'image_ref': '0-front', 'point': [.4,.5]}}
                motor_reply = fb.receive('act', args, camera(1, 70, 'private-fixture'))
                upstream.call_tool.return_value = motor_reply
                motor = await server.call_tool('act', args)
                self.assertEqual(motor.content[:-1], motor_reply.content)
                ctx = json.loads(motor.content[-1].text)['plan_execution']
                self.assertNotIn('private-fixture', str(ctx))
                self.assertEqual(ctx['actor_selected_work'], 'elsewhere')
                self.assertEqual('upcoming_checks' in ctx, enabled)
                if enabled:
                    self.assertEqual(ctx['upcoming_checks'], [{'check': 'check', 'estimated_s_until_first_look': 35}])
                    self.assertIn('next_action', ctx)
                    self.assertNotIn('request_handoff', ctx)
                async def update(active, completed=(), partial=()):
                    args = dict(active=active, completed=list(completed), progress='Reporting work', partial=list(partial))
                    response = await server.call_tool('update_plan', args)
                    return json.loads(response[0].text)
                await update('check', [{'id': 'start', 'evidence': 'Observed startup'}])
                note = {'id': 'check', 'observed': 'Still unclear', 'remaining': 'Compare the material again'}
                deferred = await update('elsewhere', partial=[note])
                self.assertEqual('upcoming_checks' in deferred, enabled)
                if enabled:
                    self.assertEqual(deferred['upcoming_checks'], [{'check': 'check', 'check_after_work': 'elsewhere'}])
                planner = connect()
                server = await create_server(upstream, planner)
                self.assertFalse((await update('missing'))['ok'])
                switched = await update('other')
                self.assertEqual(switched['active'], 'other')
                if enabled:
                    self.assertEqual(switched['upcoming_checks'], [
                        {'check': 'check', 'inspection': 'due', 'look_for': note['remaining']}])
                # The actor can override the return or report the inspection complete.
                returned = await update('check')
                self.assertEqual(returned['active'], 'check')
                if enabled:
                    self.assertEqual(returned['selected_work_description'], note['remaining'])
                    self.assertEqual(returned['upcoming_checks'][0]['previously_observed_by_actor'], note['observed'])
                finished = await update('elsewhere', [{'id': 'check', 'evidence': 'Visible change'}])
                self.assertNotIn('upcoming_checks', finished)
                saved = json.loads((Path(directory)/'plan.json').read_text())
                self.assertEqual(saved, planner.plan)
                self.assertEqual(len(saved['pending_control_requests']), 1)
                self.assertEqual(upstream.call_tool.await_count, 1)
