"""The optional finish guard defers early finishes in the MCP proxy and is inert when off."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from manipulation_agent.tools import tool_specs
from manipulation_agent.tools.finish_guard import ATTEMPTS, MAX_DEFERRALS, THRESHOLDS, FinishGuard


def budget(remaining, limit=400):
    return {'scope': 'agent_steps', 'steps_used': limit - remaining, 'steps_remaining': remaining, 'max_steps': limit}


def completed(primitive, remaining):
    return {'ok': True, 'effect': {'primitive': primitive, 'status': 'completed'}, 'execution_budget': budget(remaining)}


def failed(remaining, code='pre_condition_error'):
    return {'ok': False, 'error': {'code': code, 'message': 'x'}, 'execution_budget': budget(remaining)}


ABORT = {'outcome': 'aborted', 'reason': 'Only wiping done; meal preparation and storage were not completed.'}


class FinishGuardRuleTests(unittest.TestCase):
    def guard_after_progress(self):
        guard = FinishGuard()
        guard.observe({'ok': True, 'execution_budget': budget(400)}, 'initialize', {})
        guard.observe(completed('grasp', 399), 'act', {'primitive': 'grasp'})
        guard.observe(completed('wipe', 398), 'act', {'primitive': 'wipe', 'intent': 'Wipe the dining table.'})
        return guard

    def test_no_budget_seen_never_defers(self):
        self.assertIsNone(FinishGuard().deferral(ABORT))

    def test_only_explicit_unbounded_blocked_claims_need_observation(self):
        from manipulation_agent.tools.finish_guard import finish_guard_catalog
        specs = tool_specs('minimal')
        self.assertNotEqual(finish_guard_catalog(specs), specs)
        original = next(s for s in specs if s['name'] == 'finish')['inputSchema']
        guarded = next(s for s in finish_guard_catalog(specs) if s['name'] == 'finish')['inputSchema']
        self.assertNotIn('observed_obstacle', original['properties'])
        self.assertEqual(guarded['required'], original['required'])
        stop = {'outcome': 'blocked', 'reason': 'time'}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            guard = FinishGuard(path)
            guard.observe({'execution_budget': {'scope': 'execution_wall_time_excluding_initialization'}})
            self.assertIsNone(guard.deferral(stop))
            guard.observe({'execution_budget': {'scope': 'unbounded', 'steps_remaining': None}})
            for outcome in ('aborted', 'achieved'):
                self.assertIsNone(guard.deferral({'outcome': outcome, 'reason': 'test'}))
            self.assertIsNotNone(FinishGuard(path).deferral(stop))
            guard.observe({'execution_budget': budget(1)})
            self.assertIsNone(FinishGuard(path).deferral(stop))

    def test_early_abort_is_deferred_with_own_receipts_only(self):
        guard = self.guard_after_progress()
        result = guard.deferral(ABORT)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error']['code'], 'finish_deferred_budget_remaining')
        self.assertIs(result['error']['world_may_have_changed'], False)
        message = result['error']['message']
        self.assertIn('398 act/look steps remain', message)
        self.assertIn('grasp x1, wipe x1', message)
        self.assertIn('- step 1: grasp\n', message)
        self.assertIn('- step 2: wipe: Wipe the dining table.', message)
        self.assertEqual(result['finish_guard'], {'deferred': {'stop': 1}})

    def test_repeat_stop_needs_failed_attempts_in_a_row(self):
        guard = self.guard_after_progress()
        self.assertIsNotNone(guard.deferral(ABORT))
        guard.observe(failed(397), 'act', {'primitive': 'grasp'})
        guard.observe(failed(396), 'act', {'primitive': 'open'})
        again = guard.deferral({'outcome': 'blocked', 'reason': 'still stuck'})
        self.assertIn('state which requirement is still not met', again['error']['message'])
        self.assertNotIn('attempts', again['error']['message'].split('\n')[0])   # nothing to satisfy literally
        for i, (remaining, prim) in enumerate(zip(range(395, 395 - ATTEMPTS, -1), ('grasp', 'open', 'navigate_to'))):
            guard.observe(failed(remaining), 'act', {'primitive': prim, 'target': {'image_ref': 'rgb-00009-front',
                                                                                     'point': [0.2 + 0.3 * i, 0.5]}})
        self.assertIsNone(guard.deferral(ABORT))

    def test_repeat_stop_with_same_primitive_is_deferred_until_diverse_attempt(self):
        guard = self.guard_after_progress()
        self.assertIsNotNone(guard.deferral(ABORT))
        for remaining in range(397, 397 - ATTEMPTS, -1):
            guard.observe(failed(remaining, 'fixed_object'), 'act', {'primitive': 'grasp'})
        same = guard.deferral({'outcome': 'blocked', 'reason': 'grasp failed 3 times'})
        self.assertIsNotNone(same)
        self.assertIn('repeated grasp on the same target', same['error']['message'])
        # After real attempts on different targets that still fail, stop is accepted
        tgt = lambda x: {'image_ref': 'rgb-00009-front', 'point': [x, 0.5]}
        guard.observe(failed(394, 'pre_condition_error'), 'act', {'primitive': 'open', 'target': tgt(0.2)})
        guard.observe(failed(393, 'navigation_unreachable'), 'act', {'primitive': 'navigate_to', 'target': tgt(0.5)})
        guard.observe(failed(392, 'fixed_object'), 'act', {'primitive': 'grasp', 'target': tgt(0.8)})
        self.assertIsNone(guard.deferral({'outcome': 'blocked', 'reason': 'tried open, nav, grasp'}))

    def test_precondition_failures_do_not_release_a_stop(self):
        """2026-11-21: empty-hand / hand-occupied / invalid-argument failures are not attempts on the obstacle."""
        guard = self.guard_after_progress()
        self.assertIsNotNone(guard.deferral(ABORT))
        for i, (remaining, code, prim) in enumerate(zip(range(397, 391, -1),
                ('empty_hand', 'empty_hand', 'hand_occupied', 'robot_surface_selected', 'invalid_arguments', 'empty_hand'),
                ('attach', 'place_inside', 'toggle_on', 'place_inside', 'wipe', 'place_on_top'))):
            guard.observe(failed(remaining, code), 'act', {'primitive': prim, 'target': {'image_ref': 'rgb-00009-front',
                                                                                           'point': [0.1 * i, 0.5]}})
        self.assertEqual(guard.failures_in_row, 0)
        self.assertIsNotNone(guard.deferral(ABORT))

    def test_same_target_and_stance_is_not_a_different_attempt(self):
        guard = self.guard_after_progress()
        self.assertIsNotNone(guard.deferral(ABORT))
        same = {'primitive': 'grasp', 'target': {'image_ref': 'rgb-00009-front', 'point': [0.50, 0.68]}}
        near = {'primitive': 'place_inside', 'target': {'image_ref': 'rgb-00010-front', 'point': [0.52, 0.66]}}
        guard.observe(failed(397, 'nothing_lifted'), 'act', same)
        guard.observe(failed(396, 'nothing_lifted'), 'act', near)
        guard.observe(failed(395, 'nothing_lifted'), 'act', same)
        self.assertIsNotNone(guard.deferral(ABORT))                    # three real failures, one target, one stance
        guard.observe({'ok': True, 'effect': {'primitive': 'navigate_to', 'status': 'completed'},
                       'execution_budget': budget(394)}, 'act', {'primitive': 'navigate_to'})
        guard.observe(failed(393, 'nothing_lifted'), 'act', same)       # same pixel, new stance
        guard.observe(failed(392, 'nothing_lifted'), 'act', near)
        guard.observe(failed(391, 'nothing_lifted'), 'act', same)
        from manipulation_agent.tools.finish_guard import _hashable_key
        self.assertEqual(len({_hashable_key(k) for k in guard.failed_keys_in_row}), 1)   # one target per stance

    def test_stop_deferral_cap_is_two_and_recorded(self):
        """2026-11-21 (coordinator 11:57): blocked and aborted together are deferred at most twice."""
        from manipulation_agent.tools.finish_guard import MAX_DEFERRALS
        self.assertEqual(MAX_DEFERRALS['stop'], 2)
        with tempfile.TemporaryDirectory() as directory:
            guard = FinishGuard(Path(directory) / 'g.json')
            guard.observe(completed('grasp', 399), 'act', {})
            self.assertIsNotNone(guard.deferral(ABORT))
            self.assertIsNotNone(guard.deferral({'outcome': 'blocked', 'reason': 'x'}))
            self.assertIsNone(guard.deferral(ABORT))
            saved = json.loads((Path(directory) / 'g.json').read_text())
            self.assertEqual(saved['max_deferrals']['stop'], 2)
            self.assertIn('empty_hand', saved['precondition_codes'])

    def test_completed_act_restarts_the_failure_count(self):
        guard = self.guard_after_progress()
        guard.deferral(ABORT)
        guard.observe(failed(397), 'act', {})
        guard.observe(failed(396), 'act', {})
        guard.observe(completed('open', 395), 'act', {})
        guard.observe(failed(394), 'act', {})
        self.assertIsNotNone(guard.deferral(ABORT))

    def test_rejection_that_used_no_step_is_not_an_attempt(self):
        guard = self.guard_after_progress()
        guard.deferral(ABORT)
        for _ in range(ATTEMPTS + 2):
            guard.observe(failed(398, 'stale_revision'), 'act', {})
        self.assertEqual(guard.failures_in_row, 0)
        self.assertIsNotNone(guard.deferral(ABORT))

    def test_stop_deferrals_are_capped(self):
        guard = self.guard_after_progress()
        for _ in range(MAX_DEFERRALS['stop']):
            self.assertIsNotNone(guard.deferral(ABORT))
        self.assertIsNone(guard.deferral(ABORT))

    def test_low_budget_accepts_immediately(self):
        guard = FinishGuard()
        guard.observe(completed('grasp', THRESHOLDS['aborted'] - 1), 'act', {})
        self.assertIsNone(guard.deferral(ABORT))
        guard.observe(completed('grasp', THRESHOLDS['achieved'] - 1), 'act', {})
        self.assertIsNone(guard.deferral({'outcome': 'achieved', 'reason': 'done'}))

    def test_achieved_is_deferred_once_then_needs_one_fresh_call(self):
        guard = self.guard_after_progress()
        done = {'outcome': 'achieved', 'reason': 'done'}
        self.assertIn('Verify the instruction against fresh RGB', guard.deferral(done)['error']['message'])
        self.assertIn('no look or act followed', guard.deferral(done)['error']['message'])
        self.assertIsNone(guard.deferral(done))  # capped at two
        guard = self.guard_after_progress()
        guard.deferral(done)
        guard.observe({'ok': True, 'effect': {'primitive': 'look', 'status': 'completed'},
                       'execution_budget': budget(397)}, 'look', {})
        self.assertIsNone(guard.deferral(done))

    def test_state_and_history_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'guard.json'
            guard = FinishGuard(path)
            guard.observe(completed('grasp', 399), 'act', {})
            guard.deferral(ABORT)
            resumed = FinishGuard(path)
            self.assertEqual(resumed.deferrals, {'stop': 1})
            self.assertEqual(resumed.completed, [(1, 'grasp', '', None)])
            self.assertIn('state which requirement is still not met', resumed.deferral(ABORT)['error']['message'])
            resumed.observe({'ok': True, 'closed': True}, 'finish', ABORT)
            history = json.loads(path.read_text())['history']
            self.assertEqual([item['decision'] for item in history], ['deferred', 'deferred', 'accepted'])
            self.assertEqual(history[0]['outcome'], 'aborted')
            self.assertEqual(history[0]['steps_remaining'], 399)


class AutonomyInstructionTests(unittest.TestCase):
    """The prompt counterpart is appended only on request and leaves every default prompt unchanged."""

    def test_off_by_default_and_appended_for_every_profile(self):
        from manipulation_agent.agent.vision_policy import AUTONOMY_INSTRUCTION, system_prompt
        for profile in ('minimal', 'basic-skills', 'goal-tree', 'skills', 'skills_inline', 'workflow'):
            with self.subTest(profile=profile):
                base = system_prompt(profile)
                self.assertNotIn('nobody reads your messages', base)
                self.assertEqual(system_prompt(profile, autonomy=True), base + AUTONOMY_INSTRUCTION)
        intent = system_prompt('skills', require_tool_intent=True, autonomy=True)
        self.assertEqual(intent.count(AUTONOMY_INSTRUCTION), 1)

    def test_text_states_operating_facts_only(self):
        from manipulation_agent.agent.vision_policy import AUTONOMY_INSTRUCTION
        for word in ('first', 'batch', 'order', 'efficient', 'tray', 'route'):
            self.assertNotIn(word, AUTONOMY_INSTRUCTION.lower())


class UnfinishedTurnNudgeTests(unittest.TestCase):
    """The controller counterpart: a turn that ends without an accepted finish is continued, when enabled."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            'controller_nudge_test', Path(__file__).parents[1] / 'scripts/run_codex_controller.py')
        cls.controller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.controller)

    def test_nudge_only_for_a_normal_open_turn_and_only_when_enabled(self):
        nudge = self.controller.unfinished_turn_nudge
        done = [{'type': 'turn.started'}, {'type': 'turn.completed'}]
        state = dict(returncode=0, finish_received=False, timed_out=False, nudges=0, max_nudges=2)
        self.assertTrue(nudge(done, **state))
        self.assertFalse(nudge(done, **{**state, 'max_nudges': 0}))  # explicit historical baseline
        self.assertFalse(nudge(done, **{**state, 'finish_received': True}))
        self.assertFalse(nudge(done, **{**state, 'timed_out': True}))
        self.assertFalse(nudge(done, **{**state, 'returncode': 1}))
        self.assertFalse(nudge(done, **{**state, 'nudges': 2}))
        self.assertFalse(nudge([{'type': 'turn.failed', 'error': {'message': 'x'}}], **state))
        self.assertFalse(nudge([{'type': 'turn.started'}], **state))

    def test_only_act_and_look_count_as_robot_calls(self):
        call = lambda tool, kind='item.completed': {'type': kind, 'item': {'type': 'mcp_tool_call', 'tool': tool}}
        events = [call('act'), call('look'), call('task_notes'), call('finish'), call('act', 'item.started')]
        self.assertEqual(self.controller.segment_robot_calls(events), 2)

    def test_unbounded_continuation_after_repeated_claude_text_results(self):
        from manipulation_agent.clients.events import parse_events
        message = {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Working on it.'}],
                                                    'usage': {'output_tokens': 3}}}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'events.jsonl'
            for ending, eligible in (({'type': 'result', 'subtype': 'success', 'is_error': False}, True),
                                     ({'type': 'result', 'is_error': True, 'result': 'unavailable'}, False),
                                     (None, False)):
                records = [message, ending] if ending else [message]
                path.write_text(''.join(json.dumps(event) + '\n' for event in records))
                events = parse_events(path, 'claude').compat
                for count in (0, 1, 6):
                    self.assertEqual(self.controller.unfinished_turn_nudge(events, returncode=0, timed_out=False,
                                     finish_received=False, nudges=count, max_nudges=-1), eligible)




@unittest.skipUnless(importlib.util.find_spec('mcp'), 'Requires MCP SDK')
class MCPFinishGuardTests(unittest.IsolatedAsyncioTestCase):
    async def serve(self, calls, *, motor=None, **options):
        from manipulation_agent.mcp_server import create_server

        def rpc(url, name, arguments, request_id, **kwargs):
            calls.append(name)
            if motor is not None:
                return motor(name, arguments)
            if name == 'finish':
                return {'ok': True, 'closed': True, 'agent_outcome': arguments.get('outcome')}
            return completed('grasp', 399)
        health = json.dumps({'ready': True, 'tools': tool_specs('minimal')}).encode()
        self.patches = [patch('manipulation_agent.mcp_server.fetch', return_value=health),
                        patch('manipulation_agent.mcp_server.rpc', side_effect=rpc)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        server = await create_server('http://127.0.0.1:1', **options)
        return lambda name, **arguments: server._tool_manager.get_tool(name).fn(**arguments)

    async def test_guard_off_is_the_default_and_passes_finish_through(self):
        calls = []
        tool = await self.serve(calls)
        await tool('act', primitive='grasp')
        result = json.loads((await tool('finish', **ABORT))[0].text)
        self.assertTrue(result['closed'])
        self.assertEqual(calls, ['act', 'finish'])

    async def test_guard_on_defers_before_the_bridge_and_leaves_the_catalog_unchanged(self):
        calls = []
        tool = await self.serve(calls, finish_guard=True)
        await tool('act', primitive='grasp')
        result = json.loads((await tool('finish', **ABORT))[0].text)
        self.assertEqual(result['error']['code'], 'finish_deferred_budget_remaining')
        self.assertEqual(calls, ['act'])  # the deferred finish never reached the bridge

    async def test_unbounded_decline_survives_public_feedback_and_keeps_motor_available(self):
        from mcp import types
        from manipulation_agent.evidence_server import Feedback
        from manipulation_agent.clients.events import successful_finish_event

        calls = []
        def motor(name, args):
            if name == 'finish':
                self.assertEqual(set(args), {'outcome', 'reason'})
                return {'ok': True, 'closed': True}
            return {'ok': True, 'initialized': True, 'execution_budget': {'scope': 'unbounded'}}

        tool = await self.serve(calls, motor=motor, finish_guard=True)
        init = json.loads((await tool('initialize'))[0].text)
        self.assertIn('no step limit or deadline', init['episode_budget_note'])
        stop = {'outcome': 'blocked', 'reason': 'This is taking too long.'}

        async def feedback(args):
            raw = types.CallToolResult(content=await tool('finish', **args))
            public = Feedback('evidence').receive('finish', args, raw)
            native = {'type': 'user', 'message': {'content': [
                {'type': 'tool_result', 'content': [{'type': 'text', 'text': public.content[0].text}]}]}}
            body = json.loads(public.content[0].text)
            self.assertEqual(successful_finish_event(native), body['closed'])
            return body

        for extra in ({}, {'observed_obstacle': ' ', 'remaining_alternatives': 'I looked around'}):
            body = await feedback({**stop, **extra})
            self.assertFalse(body['closed'])
            self.assertIn('Continue any remaining work', body['error']['message'])
        await tool('look', revision=0, yaw_degrees=90)
        self.assertEqual(calls, ['initialize', 'look'])
        confirmed = await feedback({'outcome': 'blocked', 'reason': 'The only entrance is sealed.',
                                    'observed_obstacle': 'Both sides of the entrance are visibly boarded up.',
                                    'remaining_alternatives': 'Every remaining item is behind it. The other passage is a dead end.'})
        self.assertTrue(confirmed['closed'])
        self.assertEqual(calls, ['initialize', 'look', 'finish'])

    async def test_guard_deferred_reply_strips_wall_clock_keys(self):
        calls = []
        tool = await self.serve(calls, finish_guard=True)
        await tool('act', primitive='grasp')
        with patch.object(FinishGuard, 'deferral', return_value={
            'ok': False,
            'tool_seconds': 1.23,
            'error': {'code': 'finish_deferred_budget_remaining', 'world_may_have_changed': False,
                      'message': 'keep trying', 'sim_step': 42},
        }):
            result = json.loads((await tool('finish', **ABORT))[0].text)
        self.assertEqual(result['error']['code'], 'finish_deferred_budget_remaining')
        self.assertNotIn('tool_seconds', result)
        self.assertNotIn('sim_step', result['error'])


if __name__ == '__main__': unittest.main()
