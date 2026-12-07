"""Run the installed model client against a project MCP endpoint using its existing login.

This is a policy under evaluation, not a coding worker. Shell, plugins, other agents,
web, browser and filesystem image tools are disabled. No authentication file is copied.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time
import shutil
import signal
import sys
import itertools
import re
import tomllib
from dataclasses import asdict, replace

_SRC_ROOT = str(Path(__file__).resolve().parents[1] / 'src')
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

from manipulation_agent.task_objective import with_scoring_objective
from manipulation_agent.clients import ClientConfig, get_adapter
from manipulation_agent.clients.events import write_derived_events

from manipulation_agent.tools import tool_specs
from manipulation_agent.tools.intent import PROTOCOL as INTENT_PROTOCOL, LEGACY_PROTOCOL
from manipulation_agent.agent.vision_policy import system_prompt
from manipulation_agent.agent.state_memory import StateMemory
from manipulation_agent.agent.planning_subagent import ACTOR_INSTRUCTION, PLANNER_TOOL, READ_PLAN_TOOL, UPDATE_PLAN_TOOL
from manipulation_agent.records import now, write_json, source_version
from manipulation_agent.reporting.model_trace import export_summaries
from manipulation_agent.transport.mcp_preflight import check_server
from manipulation_agent.runtime.deadline import EpisodeDeadline, validate_execution_clock



CLIENT_TIMEOUT_MARGIN_SECONDS = 300

def rate_limit_error(events):
    """Resume only after the latest terminal provider failure is transient."""
    terminal = last_turn_outcome(events)
    if terminal is None or terminal.get('type') != 'turn.failed':
        return False
    message = str(terminal.get('message') or terminal.get('error') or '')
    if any(marker in message for marker in ('PERMANENT_', '401 Unauthorized', '403 Forbidden',
                                            'refresh token was revoked')):
        return False
    return (bool(re.search(r'\b(?:429 Too Many Requests|(?:status|HTTP) (?:429|500|502|503|504)\b)', message))
            or 'API_KEY_CONCURRENCY_QUEUE_' in message
            or 'selected model is at capacity' in message.lower()
            or 'overloaded' in message.lower()
            or 'rate limit' in message.lower()
            or 'resource_exhausted' in message.lower()
            or 'stream disconnected before completion' in message)


# A turn that completed normally without an accepted
# finish is continued in the same thread with a neutral reminder. Counterpart of tools/finish_guard.py: after a
# deferred finish the model may simply end its turn, which exits the client and leaves the episode open.
NUDGE_PROMPT = ('The episode is still open: your previous turn ended without an accepted finish call, and the '
                'simulator is waiting for your next tool call. Continue the instruction from the current state with '
                'tool calls. Use finish(achieved) when the task is complete, or finish(blocked) when an observed '
                'obstacle prevents all remaining work.')


def _receipt_dicts_in_event(event):
    item = (event.get('item') or {}) if isinstance(event, dict) else {}
    res = item.get('result') if isinstance(item.get('result'), dict) else {}
    out = []
    for block in (res.get('content') or []):
        if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            try:
                val = json.loads(block['text'])
                if isinstance(val, dict):
                    out.append(val)
            except ValueError:
                pass
    return out


def segment_robot_calls(events):
    """Completed step-charging act/look MCP calls in one client segment."""
    count = 0
    for event in events:
        if (event.get('type') != 'item.completed'
                or (event.get('item') or {}).get('type') != 'mcp_tool_call'
                or (event.get('item') or {}).get('tool') not in {'act', 'look'}):
            continue
        receipts = _receipt_dicts_in_event(event)
        if any((r.get('error') or {}).get('action_step_used') is False for r in receipts if isinstance(r.get('error'), dict)):
            continue
        count += 1
    return count


def saw_rolling_handoff_checkpoint(events):
    for event in events:
        if event.get('type') != 'item.completed':
            continue
        for r in _receipt_dicts_in_event(event):
            if (r.get('rolling_handoff') or {}).get('due') is True:
                return True
            if isinstance(r.get('error'), dict) and r['error'].get('code') == 'rolling_handoff_checkpoint':
                return True
    return False


HANDOFF_NOTE_MAX_CHARS = 4000


def last_agent_message(events):
    """The segment's final model-written text, as it appeared in the public transcript."""
    for event in reversed(events):
        item = event.get('item') if isinstance(event, dict) else None
        if (event.get('type') == 'item.completed' and isinstance(item, dict)
                and item.get('type') == 'agent_message' and str(item.get('text') or '').strip()):
            return str(item['text']).strip()[:HANDOFF_NOTE_MAX_CHARS]
    return None


def latest_steps_remaining(events):
    for event in reversed(events):
        if event.get('type') != 'item.completed':
            continue
        for r in _receipt_dicts_in_event(event):
            budget = r.get('execution_budget')
            if isinstance(budget, dict) and isinstance(budget.get('steps_remaining'), int):
                return budget['steps_remaining']
    return None


def rolling_handoff_due(events, *, returncode, finish_received, timed_out, rolling_handoff_steps,
                        rolling_handoff_images=0, thread_robot_calls=0, cleanup_reason=None, handoffs=0, max_handoffs=40):
    """True when the segment or current thread reached its rolling step/image window without finishing."""
    if (rolling_handoff_steps <= 0 and rolling_handoff_images <= 0) or finish_received or timed_out or handoffs >= max_handoffs:
        return False
    if cleanup_reason == 'rolling_handoff_step_limit':
        return True
    seg_calls = segment_robot_calls(events)
    step_hit = rolling_handoff_steps > 0 and max(seg_calls, int(thread_robot_calls)) >= rolling_handoff_steps
    return returncode == 0 and (step_hit or saw_rolling_handoff_checkpoint(events))


def last_turn_outcome(events):
    """Partial usage totals can follow a failed or truncated stream; only count real terminal events."""
    return next((event for event in reversed(events)
                 if event.get('type') in {'error', 'turn.failed', 'turn.completed'}
                 and not (event.get('source') or '').endswith('_partial')), None)


def unfinished_turn_nudge(events, *, returncode, finish_received, timed_out, nudges, max_nudges):
    """True when a normally completed turn left the episode open and a reminder is still allowed.

    `nudges` counts consecutive reminders whose resumed segment made no act/look call.
    """
    return (returncode == 0 and not finish_received and not timed_out
            and (max_nudges == -1 or nudges < max_nudges) and (last_turn_outcome(events) or {}).get('type') == 'turn.completed')


def codex_thread_id(events):
    return next((event.get('thread_id') for event in events
                 if event.get('type') == 'thread.started' and event.get('thread_id')), None)


def session_thread_id(events, client: str):
    if client == 'codex':
        return codex_thread_id(events)
    if client == 'claude':
        return next((event.get('session_id') for event in events
                     if isinstance(event, dict) and event.get('session_id')), None)
    if client == 'agy':
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get('conversation_id'):
                return event['conversation_id']
            su = event.get('step_update') or event.get('result') or {}
            if isinstance(su, dict) and su.get('conversation_id'):
                return su['conversation_id']
    return None


def provider_recovery_mode(events, *, resumes, forks, max_resumes, max_forks):
    """Only the observed unavailable sticky route may fork; auth failures cannot."""
    terminal = last_turn_outcome(events)
    if not terminal or terminal.get('type') != 'turn.failed':
        return None
    message = str(terminal.get('message') or terminal.get('error') or '')
    if (forks < max_forks and 'OPENAI_PERMANENT_STICKY_ACCOUNT_UNAVAILABLE' in message
            and not any(value in message for value in ('401 Unauthorized', '403 Forbidden',
                                                       'refresh token was revoked'))):
        pending = {}
        for event in events:
            item = event.get('item') or {}
            if item.get('type') != 'mcp_tool_call':
                continue
            if event.get('type') == 'item.started':
                pending[item.get('id')] = item
            elif event.get('type') == 'item.completed':
                pending.pop(item.get('id'), None)
        if not pending:
            return 'fork'
        # A visual call may finish after the client loses its response. The
        # bridge queues initialize behind it; old revisions cannot execute an
        # act twice. Recover from current RGB, without replaying the lost call.
        if len(pending) == 1:
            item = next(iter(pending.values()))
            revision = (item.get('arguments') or {}).get('revision')
            if item.get('tool') in {'act', 'look'} and type(revision) is int and revision >= 0:
                return 'fork'
        return None
    if rate_limit_error(events) and (max_resumes == -1 or resumes < max_resumes):
        return 'resume'
    return None


def preflight_server(command, args, expected, output, deadline, *, attempt_timeout=90):
    """Retry one transport timeout before policy start; never issue tool calls.

    Keep each attempt and its stderr. Schema/process failures remain immediate
    failures, and legacy episode deadlines still bound each attempt.
    """
    attempts = []
    for attempt in (1, 2):
        attempt_output = output / 'mcp_preflight_attempts' / str(attempt)
        attempt_output.mkdir(parents=True, exist_ok=False)
        try:
            result = check_server(command, args, expected, attempt_output,
                                  timeout=deadline.remaining(attempt_timeout))
        except TimeoutError:
            if attempt == 2 or deadline.expired:
                raise
        else:
            result['attempts'] = [*attempts, str(attempt_output.relative_to(output))]
            return result
        finally:
            attempts.append(str(attempt_output.relative_to(output)))
            for name in ('mcp_preflight.json', 'mcp_preflight.stderr.log'):
                path = attempt_output / name
                if path.exists():
                    shutil.copyfile(path, output / name)


def main(argv=None, *, allow_client=False):
    argv = list(sys.argv[1:] if argv is None else argv)
    probing = allow_client and '--probe' in argv
    from manipulation_agent.agent.experiment_arms import ARMS, configure_proxy, controller_defaults
    arm_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    arm_parser.add_argument('--experiment-arm', choices=ARMS,
                            help='Matched planning/memory configuration; use the robot camera with RGB reference review')
    arm = arm_parser.parse_known_args(argv)[0].experiment_arm
    p = argparse.ArgumentParser(parents=[arm_parser])
    if allow_client:
        p.add_argument('--client', choices=['codex', 'opencode', 'kimi', 'claude', 'agy'], default='codex')
        p.add_argument('--probe', action='store_true', help='Report installed CLI capabilities; does not call a model')
    p.add_argument("--model", default='gpt-6.1-sol')
    p.add_argument("--instruction", required=not probing)
    p.add_argument("--mcp-command", required=not probing)
    p.add_argument("--mcp-args-json", required=not probing)
    p.add_argument("--output", type=Path, required=not probing)
    p.add_argument("--timeout", type=int, default=900,help='Controller wall timeout; 0 disables it for step-budget episodes')
    timing=p.add_mutually_exclusive_group()
    timing.add_argument('--deadline-unix', type=float,
                        help='Legacy absolute deadline; preserved for existing run configurations')
    timing.add_argument('--execution-clock-command-json',
                        help='Private argv JSON: atomically arm remote execution clock after MCP handshake')
    p.add_argument('--isolate-client-storage', action='store_true',
                   help='Use per-run native sessions and logs without changing HOME, CODEX_HOME or authentication')
    p.add_argument('--agent-profile', choices=['minimal','basic-skills','goal-tree','skills','skills_inline','workflow'], default='skills')
    p.add_argument('--goal-skill',choices=['hierarchical','tree','none'],default='hierarchical')
    p.add_argument('--scheduling-mode', choices=['none','text','program'], default='none',
                   help='Harness option: strategy supplementation mode (default none)')
    p.add_argument('--state-memory', choices=['off','on'], default='off',
                   help='Harness option: enable structured public state memory prompt and handoff tracking (default off)')
    p.add_argument('--rolling-handoff-steps', type=int, default=0,
                   help='Harness option: roll over to a fresh client session with state_memory handoff summary every N act/look steps (0 disables)')
    p.add_argument('--rolling-handoff-images', type=int, default=0,
                   help='Harness option: roll over to a fresh client session after M images sent in one segment (0 disables)')
    p.add_argument('--planning-mode', choices=['off','task_graph'], default='off',
                   help='Harness option: general precondition and cost-aware task graph planner (default off)')
    p.add_argument('--handoff-progress-note', choices=['off','on'], default='off',
                   help='Harness option: at each rolling checkpoint ask the session for a factual handoff note and '
                        'pass it to the next session (default off)')
    p.add_argument('--autonomy-instruction', choices=['off','on'], default='off',
                   help='Harness option: append the autonomous-episode operating instruction to the system prompt')
    p.add_argument('--require-tool-intent',action='store_true',
                   help='Match the simulator public_tool_intent_v1 tool schemas and prompt')
    p.add_argument('--reasoning-effort', choices=['low','medium','high','xhigh','max','ultra'])
    p.add_argument('--model-provider-profile', help='Use only this provider from the existing Codex config')
    p.add_argument('--model-provider-gateway', help='Optional loopback request queue for this provider')
    p.add_argument('--mcp-tool-exposure', choices=['client_default', 'direct'], default='client_default',
                   help='Codex only: direct exposes MCP tools as model functions instead of code-mode exec')
    p.add_argument('--codex-context', choices=['client_default', 'minimal'], default='client_default',
                   help='Codex only: minimal removes Codex base prompt, skills, environment and native tools')
    p.add_argument('--planner-client', choices=['codex','gemini'], default='codex', help='Protocol used by the independent visual advisor')
    p.add_argument('--planner-ordering', choices=['default','model','solver'], default='default', help='Compare the advisor and local scheduler on the same cost model')
    p.add_argument('--planner-model', help='Optional independent visual planning model; basic-skills profile only')
    p.add_argument('--planner-reasoning-effort', default='xhigh', choices=['low','medium','high','xhigh','max','ultra'])
    p.add_argument('--planner-python', default=sys.executable, help='Controller-side interpreter with the MCP extra')
    p.add_argument('--rate-limit-resumes', '--provider-error-resumes', type=int, default=None,
                   help='Same-session transient provider recovery count; -1 is unbounded (default for unbounded Codex episodes)')
    p.add_argument('--resume-backoff-seconds', type=int, default=90)
    p.add_argument('--unfinished-turn-nudges', type=int, default=-1,
                   help='Continue an open Codex, Claude or Agy session after an ordinary text ending. Limits '
                        'consecutive reminders without an act/look call (-1 continues until finish, the default; 0 disables).')
    p.add_argument('--permanent-route-forks', type=int, default=0,
                   help='Opt-in native-history forks for an unavailable sticky route; retains the same live robot episode')
    p.add_argument('--rgb-reference-review', action='store_true', help='Enable the episode RGB comparison tool parameter.')
    p.add_argument('--planner-provider-profile', help='Provider profile for the planning advisor; defaults to the actor profile')
    p.add_argument('--planner-provider-gateway', help='Request gateway for the planning advisor; defaults to the actor gateway')
    p.add_argument('--async-planner', action='store_true',
                   help='Continue operating the robot while the planning advisor prepares a DAG')
    p.add_argument('--navigation-memory', action='store_true',
                   help='Remember and retrieve visited places and routes from robot RGB')
    p.add_argument('--actor-dag', action='store_true', help='Main actor authors its DAG using the actor-dag skill; no planning model or optimizer')
    p.add_argument('--retain-release-selections', action='store_true',
                   help='Retain the pickup and release selection photos when hand occupancy is unmeasured')
    p.add_argument('--earlier-close-views', action='store_true',
                   help='Compare before and after photos from an earlier close during repeated access requests')
    p.add_argument('--immediate-access-views', action='store_true',
                   help='Compare the selected camera before and after each open or close request')
    p.add_argument('--navigation-route-repair', action='store_true', help='Allow the navigation advisor to revise the approach of the selected work')
    p.add_argument('--navigation-recovery-advisor', action='store_true', help='Ask the DAG advisor for a different viewpoint after repeated similar navigation views')
    p.add_argument('--navigation-progress', action='store_true', help='Report repeated navigation with similar surrounding RGB')
    p.add_argument('--automatic-visual-history', action='store_true',
                   help='Attach selection panels and enabled history photos to ordinary replies')
    p.add_argument('--action-feedback', choices=['off', 'sensor_only', 'evidence'], default='off',
                   help='Select the RGB feedback contract for a minimal/basic-skills episode')
    p.add_argument('--action-continuation', action='store_true',
                   help='Carry the actor’s conditional next action across observations of the same motor result')
    p.add_argument('--action-intent', action='store_true',
                   help='Include the actor-authored intended physical result in RGB-feedback act calls')
    p.add_argument('--subagent-review', action='store_true',
                   help='Use time-aware DAG guidance and consult on RGB-confirmed recurrent access')
    p.add_argument('--plan-observable-progress', action='store_true',
                   help='Ask the planner to preserve visual evidence of progress across repeated operations')
    p.add_argument('--plan-process-window', action='store_true',
                   help='Ask the planner to distinguish an inspection from expected process completion')
    p.add_argument('--continue-ready-work', action='store_true',
                   help='At an unassigned documented boundary, hand the next ready item to a fresh actor on the same robot')
    p.add_argument('--plan-trip-handoffs', action='store_true',
                   help='Carry the advisor’s outbound and onward route choices to work selection')
    p.add_argument('--work-access-review', action='store_true',
                   help='Compare the first and current opening after repeated access within the same DAG work')
    p.add_argument('--work-target-history', action='store_true',
                   help='Supply the first target and return views of a repeated operation during DAG consultation')
    p.add_argument('--plan-transfer-cost', action='store_true',
                   help='Ask the planner to compare handling and travel across feasible move orders')
    p.add_argument('--work-checkpoints', action='store_true',
                   help='Keep partial work and its evidence in the subagent DAG')
    p.add_argument('--work-evidence-review', action='store_true',
                   help='Allow an actor-requested second reading of a work-completion claim')
    p.add_argument('--active-work-reminder', action='store_true',
                   help='Include the selected DAG node description in action replies')
    p.add_argument('--retain-work-dependencies', action='store_true',
                   help='Restore prerequisites of remaining work when earlier work is reopened')
    p.add_argument('--handoff-partial-work', action='store_true',
                   help='Resume the already selected work in a fresh actor thread when deferring unfinished work')
    p.add_argument('--work-boundary-handoff', action=argparse.BooleanOptionalAction, default=None,
                   help='Separate deferring a DAG item from ending the episode (default on for the planning subagent)')
    p.add_argument('--inline-work-update', action='store_true',
                   help='Allow an actor-selected DAG handoff inside a single motor call')
    p.add_argument('--return-inspection', choices=('offer', 'select'),
                   help='Offer or select a deferred inspection when its intervening work is completed')
    p.add_argument('--select-launch', action='store_true',
                   help='Select a ready background-start prerequisite from the advisor opening segment')
    p.add_argument('--prioritize-launch', action='store_true',
                   help='Move the first ready launch prerequisite in the advisor opening segment to the front')
    p.add_argument('--show-launch-options', action='store_true',
                   help='Show ready prerequisites of background starts in the first advisor plan')
    p.add_argument('--control-placement-photos', action='store_true',
                   help='Give the advisor the latest observed release photos during a control review')
    p.add_argument('--review-control-sequences', action='store_true',
                   help='Also review longer control sequences when alternative DAG work is ready')
    p.add_argument('--review-repeated-controls', action='store_true',
                   help='Request advice after repeated state-setting commands in similar robot images')
    p.add_argument('--review-edited-work', action='store_true',
                   help='Ask the original advisor about a changed work description at its first action observation')
    p.add_argument('--track-control-requests', action='store_true',
                   help='Keep unresolved public control receipts across changes of work')
    p.add_argument('--pending-start-clock', action='store_true',
                   help='Show the times of control attempts during unfinished DAG start work')
    p.add_argument('--revisit-command-clock', action='store_true',
                   help='Show recent public motor request and reply times during a selected DAG inspection')
    p.add_argument('--start-work-clock', action='store_true',
                   help='Retain the public action timestamps preceding a reported DAG start')
    p.add_argument('--work-place-recall', choices=('index', 'photo', 'review', 'approach'),
                   help='Recall a prior placement selection, or ask the advisor to compare its photo to current views')
    p.add_argument('--dispatch-advice', choices=('start', 'pause', 'start-select', 'prerequisite'),
                   help='Consult at the selected work boundary, including a prerequisite removed by an edit')
    p.add_argument('--review-reopened-work', action='store_true',
                   help='Ask the advisor to compare delivered photos during an active DAG inspection')
    p.add_argument('--navigation-review-history', action='store_true',
                   help='Consult after recurrent four-view observations during the same navigation work')
    p.add_argument('--navigation-review', action='store_true',
                   help='Request observation advice after repeated navigation to visually similar views')
    p.add_argument('--revisit-close-photo', choices=('photo', 'review', 'review-followup'),
                   help='Recall the earlier close-request camera at a scheduled inspection, optionally with an advisor opinion')
    p.add_argument('--advisor-continuation', action='store_true',
                   help="Keep the advisor's proposed next work available after actor selections")
    p.add_argument('--focused-handoff', action='store_true',
                   help='Show the selected work and its pending inspection together on action replies')
    p.add_argument('--select-request-handoff', action='store_true',
                   help='Select the independent ready work named by the advisor after its matching request')
    p.add_argument('--request-handoff', action='store_true',
                   help='Keep an independent work option and return cue after an unconfirmed process request')
    p.add_argument('--work-revisits', action='store_true',
                   help='Keep advisor-estimated revisit windows and independent work visible to the actor')
    p.add_argument('--placement-history', nargs='?', const='on-demand', choices=('on-demand', 'after-grasp'),
                   help='Recall earlier placement photos on inspection, optionally also after grasp requests')
    p.add_argument('--reopen-reference', action='store_true',
                   help='Compare an earlier camera frame when an opening visibly reverses a close')
    p.add_argument('--compare-route-observations', action='store_true', help='Compare earlier departures and arrivals using public robot RGB.')
    p.add_argument('--revisit-memory', action='store_true', help='Recall public requests at similar RGB viewpoints')
    if arm:
        arm_defaults = controller_defaults(arm)
        p.set_defaults(**arm_defaults)
    args = p.parse_args(argv)
    if arm and not probing:
        for key, value in arm_defaults.items():
            if key == 'planner_model' and value and args.planner_model:
                continue  # Different advisors are supported in either DAG arm.
            if getattr(args, key) != value:
                p.error(f'--{key.replace("_", "-")} conflicts with --experiment-arm {arm}')
        try:
            args.mcp_args_json = json.dumps(configure_proxy(arm, json.loads(args.mcp_args_json)))
        except ValueError as exc:
            p.error(str(exc))
    client = getattr(args, 'client', 'codex')
    if client == 'codex' and args.reasoning_effort is None:args.reasoning_effort='low'
    adapter = get_adapter(client)
    if probing:
        capability = adapter.probe()
        print(json.dumps(asdict(capability)))
        return 0 if capability.status == 'available' else 3
    deadline=(EpisodeDeadline() if args.execution_clock_command_json is not None else
              EpisodeDeadline(args.deadline_unix) if args.deadline_unix is not None else EpisodeDeadline.from_env())
    if args.timeout<0:p.error('--timeout must be nonnegative')
    if args.unfinished_turn_nudges < -1:
        p.error('--unfinished-turn-nudges must be -1 or nonnegative')
    subagent_dag = bool(args.planner_model and not args.actor_dag)
    if args.work_boundary_handoff is None:
        args.work_boundary_handoff = subagent_dag and client == 'codex'
    if args.handoff_partial_work and not args.work_boundary_handoff:
        p.error('--handoff-partial-work requires --work-boundary-handoff')
    if args.work_boundary_handoff:
        if not subagent_dag or client != 'codex':
            p.error('--work-boundary-handoff requires the Codex actor and the planning subagent')
        args.work_checkpoints = True
    if args.advisor_continuation and not args.planner_model:
        p.error('--advisor-continuation requires --planner-model')
    if args.focused_handoff:
        args.select_request_handoff = True
    if args.select_request_handoff or args.revisit_close_photo:
        args.request_handoff = True
    if args.request_handoff:
        args.work_revisits = args.work_checkpoints = True
    if args.placement_history and args.action_feedback != 'evidence':
        p.error('--placement-history requires RGB evidence feedback')
    if args.async_planner and not subagent_dag:
        p.error('--async-planner requires --planner-model')
    if args.navigation_memory and args.action_feedback != 'evidence':
        p.error('--navigation-memory requires RGB evidence feedback')
    if args.return_inspection and not args.work_revisits:
        p.error('--return-inspection requires --work-revisits')
    if args.select_launch and not args.work_revisits:
        p.error('--select-launch requires --work-revisits')
    if args.prioritize_launch and not (args.show_launch_options or args.select_launch):
        p.error('--prioritize-launch requires --show-launch-options')
    if args.show_launch_options and not args.work_revisits:
        p.error('--show-launch-options requires --work-revisits')
    if args.control_placement_photos and not args.review_repeated_controls:
        p.error('--control-placement-photos requires --review-repeated-controls')
    if args.review_control_sequences and not args.review_repeated_controls:
        p.error('--review-control-sequences requires --review-repeated-controls')
    if args.review_repeated_controls and not (args.planner_model and args.action_feedback == 'evidence'):
        p.error('--review-repeated-controls requires a planning subagent and RGB evidence feedback')
    if args.review_edited_work and not (args.planner_model and args.action_feedback == 'evidence'):
        p.error('--review-edited-work requires a planning subagent and RGB evidence feedback')
    if args.track_control_requests and not (args.planner_model and args.action_feedback == 'evidence'):
        p.error('--track-control-requests requires a planning subagent and RGB evidence feedback')
    if args.pending_start_clock and not args.work_revisits:
        p.error('--pending-start-clock requires --work-revisits')
    if args.revisit_command_clock and not args.work_revisits:
        p.error('--revisit-command-clock requires --work-revisits')
    if args.start_work_clock and not args.work_revisits:
        p.error('--start-work-clock requires --work-revisits')
    if args.work_place_recall and not (args.planner_model and args.rgb_reference_review and args.action_feedback == 'evidence'):
        p.error('--work-place-recall requires the planning subagent, RGB history and evidence feedback')
    if args.dispatch_advice and (not args.planner_model or args.action_feedback != 'evidence'):
        p.error('--dispatch-advice requires a planning subagent and RGB evidence feedback')
    if args.dispatch_advice in ('start', 'start-select') and not args.work_revisits:
        p.error('--dispatch-advice start and start-select require --work-revisits')
    if args.review_reopened_work and not (args.reopen_reference and args.work_revisits):
        p.error('--review-reopened-work requires --reopen-reference and --work-revisits')
    if (args.navigation_review or args.navigation_review_history) and (not args.planner_model or args.action_feedback != 'evidence'):
        p.error('--navigation-review requires a planning subagent and RGB evidence feedback')
    if args.reopen_reference and (not args.planner_model or not args.rgb_reference_review or args.action_feedback != 'evidence'):
        p.error('--reopen-reference requires an original planning subagent, RGB history and evidence feedback')
    if args.work_revisits and not args.planner_model:
        p.error('--work-revisits requires --planner-model')
    if args.inline_work_update and not args.planner_model:
        p.error('--inline-work-update requires --planner-model')
    if args.retain_work_dependencies and not args.planner_model:
        p.error('--retain-work-dependencies requires --planner-model')
    if args.active_work_reminder and not args.planner_model:
        p.error('--active-work-reminder requires --planner-model')
    if args.work_evidence_review and (not args.planner_model or args.action_feedback != 'evidence'):
        p.error('--work-evidence-review requires --planner-model and --action-feedback evidence')
    if args.work_access_review and (not args.planner_model or args.action_feedback != 'evidence'):
        p.error('--work-access-review requires a planning subagent and evidence feedback')
    if args.work_checkpoints and not args.planner_model:
        p.error('--work-checkpoints requires --planner-model')
    if not args.planner_model and any((args.plan_observable_progress, args.plan_process_window,
                                       args.plan_transfer_cost, args.plan_trip_handoffs, args.continue_ready_work)):
        p.error('Planner guidance requires --planner-model')
    if args.subagent_review and (not args.planner_model or args.action_feedback != 'evidence'):
        p.error('--subagent-review requires --planner-model and --action-feedback evidence')
    if args.navigation_route_repair and not args.navigation_recovery_advisor:
        p.error('--navigation-route-repair requires --navigation-recovery-advisor')
    if args.navigation_recovery_advisor and (not args.navigation_progress or not args.planner_model or args.navigation_review or args.navigation_review_history):
        p.error('--navigation-recovery-advisor requires navigation progress and a DAG advisor, and replaces the older navigation review')
    if args.navigation_progress and args.action_feedback != 'evidence':
        p.error('--navigation-progress requires evidence feedback')
    feedback_mode = args.action_feedback
    if args.action_continuation:
        args.action_intent = True
    if args.action_intent and feedback_mode == 'off':
        p.error('--action-intent uses the RGB feedback tool interface (--action-feedback sensor_only or evidence)')
    if (args.retain_release_selections or args.earlier_close_views or args.immediate_access_views) and feedback_mode != 'evidence':
        p.error('Interaction history requires RGB evidence feedback')
    if feedback_mode != 'off' and args.agent_profile not in ('minimal', 'basic-skills'):
        p.error('--action-feedback requires minimal or basic-skills')
    if args.rolling_handoff_steps < 0:
        p.error('--rolling-handoff-steps must be nonnegative')
    if args.rolling_handoff_images < 0:
        p.error('--rolling-handoff-images must be nonnegative')
    if args.timeout==0:args.timeout=None
    # v10: a client must never cut a tool call the executor is still allowed to run (stall guard + margin).
    from manipulation_agent.executors.local_manipulation import LocalLimits
    from manipulation_agent.runtime.deadline import tool_wait_seconds
    from manipulation_agent.clients.agy import MCP_TOOL_TIMEOUT_SECONDS
    guard = LocalLimits().wall_seconds + CLIENT_TIMEOUT_MARGIN_SECONDS
    client_tool_timeout = (MCP_TOOL_TIMEOUT_SECONDS if client == 'agy' else
                           tool_wait_seconds(args.timeout) if client == 'codex' else None)
    # Wall-bounded episodes (--timeout > 0) are cut by the episode deadline anyway; the rule is for step budgets.
    if args.timeout is None and client_tool_timeout is not None and client_tool_timeout <= guard:
        p.error(f'{client} tool timeout {client_tool_timeout}s must exceed the executor stall guard + margin ({guard}s)')
    if args.rate_limit_resumes is None:
        args.rate_limit_resumes = -1 if client in {'codex', 'claude', 'agy'} and args.timeout is None else 0
    if args.rate_limit_resumes < -1 or args.resume_backoff_seconds < 1:
        p.error('Provider resume count must be -1 or nonnegative and backoff positive')
    if args.rate_limit_resumes and client not in {'codex', 'claude', 'agy'}:
        p.error('Rate-limit resume is supported only for Codex, Claude and Agy')
    if args.permanent_route_forks < 0 or (args.permanent_route_forks and client != 'codex'):
        p.error('Permanent route forks require Codex and a nonnegative count')
    planner_provider = args.planner_provider_profile or args.model_provider_profile
    planner_gateway = args.planner_provider_gateway or args.model_provider_gateway
    if (args.planner_client == 'gemini' or args.planner_ordering != 'default') and not args.planner_model:
        p.error('Advisor client and ordering options require --planner-model')
    if args.planner_client == 'gemini':
        planner_provider = args.planner_provider_profile or 'gemini'
        planner_gateway = args.planner_provider_gateway
        if not os.environ.get('MAS_GEMINI_PLANNER_KEY'):
            p.error('Set MAS_GEMINI_PLANNER_KEY for the Gemini advisor')
    if args.planner_model and (args.agent_profile != 'basic-skills' or not planner_provider or not planner_gateway):
        p.error('The planning subagent requires basic-skills and an explicit provider/gateway')
    if args.actor_dag and (args.agent_profile != 'basic-skills' or args.planner_model):
        p.error('--actor-dag requires basic-skills without --planner-model')
    # Benchmark side (all tiers): the scoring objective travels with the task text,
    # including rolling-handoff prompts that restate args.instruction.
    args.instruction = with_scoring_objective(args.instruction)
    args.output.mkdir(parents=True, exist_ok=False)
    shutil.copytree(Path(__file__).resolve().parents[1] / "src", args.output / "source_snapshot",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    instructions = system_prompt(args.agent_profile, rgb_reference_review=args.rgb_reference_review, goal_skill=args.goal_skill,
                                 require_tool_intent=args.require_tool_intent,
                                 autonomy=args.autonomy_instruction == 'on',
                                 scheduling_mode=args.scheduling_mode,
                                 state_memory=args.state_memory == 'on',
                                 planning_mode=args.planning_mode)
    catalog = tool_specs(args.agent_profile, rgb_reference_review=args.rgb_reference_review, require_intent=args.require_tool_intent,
                         scheduling_mode=args.scheduling_mode,
                         planning_mode=args.planning_mode)
    raw_mcp_args = json.loads(args.mcp_args_json)
    if isinstance(raw_mcp_args, list) and (
        'manipulation_agent.mcp_server' in raw_mcp_args
        or any(str(item).endswith('mcp_server.py') for item in raw_mcp_args)
    ):
        if args.state_memory == 'on' and '--state-memory' not in raw_mcp_args:
            raw_mcp_args = [*raw_mcp_args, '--state-memory', 'on']
        if args.rolling_handoff_steps > 0 and '--rolling-handoff-steps' not in raw_mcp_args:
            raw_mcp_args = [*raw_mcp_args, '--rolling-handoff-steps', str(args.rolling_handoff_steps)]
        if args.rolling_handoff_images > 0 and '--rolling-handoff-images' not in raw_mcp_args:
            raw_mcp_args = [*raw_mcp_args, '--rolling-handoff-images', str(args.rolling_handoff_images)]
        if args.planning_mode == 'task_graph' and '--planning-mode' not in raw_mcp_args:
            raw_mcp_args = [*raw_mcp_args, '--planning-mode', 'task_graph']
        if args.handoff_progress_note == 'on' and '--handoff-progress-note' not in raw_mcp_args:
            raw_mcp_args = [*raw_mcp_args, '--handoff-progress-note', 'on']
        args.mcp_args_json = json.dumps(raw_mcp_args)
        if '--two-step-select' in raw_mcp_args and raw_mcp_args[raw_mcp_args.index('--two-step-select') + 1] == 'on':
            # v12 harness option: the proxy adds the zoom tool and a zoom target for act; the frozen catalog matches.
            from manipulation_agent.tools.zoom_select import two_step_catalog
            catalog = two_step_catalog(catalog)
        # Harness options --place-names / --place-return (2026-11-21): the proxy adds name_here / return_to+place;
        # the frozen catalog matches (same transform, mcp_server.place_catalog), else the schema preflight refuses.
        def _switch_on(flag):
            return flag in raw_mcp_args and raw_mcp_args.index(flag) + 1 < len(raw_mcp_args) \
                and raw_mcp_args[raw_mcp_args.index(flag) + 1] == 'on'
        if _switch_on('--finish-guard') or '--finish-guard=on' in raw_mcp_args:
            from manipulation_agent.tools.finish_guard import finish_guard_catalog
            catalog = finish_guard_catalog(catalog)
        if _switch_on('--state-memory'):
            from manipulation_agent.agent.state_memory import state_memory_catalog
            catalog = state_memory_catalog(catalog, enabled=True)
            if '--place-memory-state' not in raw_mcp_args:
                raw_mcp_args = [*raw_mcp_args, '--place-memory-state',
                                str((args.output / 'proxy_state_memory.pkl').resolve())]
                args.mcp_args_json = json.dumps(raw_mcp_args)
        if _switch_on('--place-names') or _switch_on('--place-return') or _switch_on('--place-travel'):
            from manipulation_agent.agent.place_options import place_catalog, place_instructions
            names_on, ret_on = _switch_on('--place-names'), _switch_on('--place-return')
            catalog = place_catalog(catalog, names=names_on, ret=ret_on)
            place_hint = place_instructions(names=names_on, ret=ret_on, travel=_switch_on('--place-travel'))
            if place_hint:
                instructions += '\n' + place_hint + '\n'
        vista_vm_on = _switch_on('--vista-visual-memory')
        vista_notes_on = _switch_on('--vista-notes')
        vista_po_on = _switch_on('--vista-predict-observe')
        if vista_vm_on or vista_notes_on or vista_po_on:
            from manipulation_agent.agent.vista_harness import vista_catalog, vista_instructions
            catalog = vista_catalog(catalog, visual_memory=vista_vm_on, notes=vista_notes_on)
            vista_hint = vista_instructions(
                visual_memory=vista_vm_on, notes=vista_notes_on, predict_observe=vista_po_on,
                dag_progress=arm == 'dag-memory'
            )
            if vista_hint:
                instructions += '\n' + vista_hint + '\n'
            if (vista_vm_on or vista_notes_on) and '--vista-state-dir' not in raw_mcp_args:
                raw_mcp_args = [*raw_mcp_args, '--vista-state-dir',
                                str((args.output / 'vista_state').resolve())]
                args.mcp_args_json = json.dumps(raw_mcp_args)
    planner_config = None
    mcp_env_vars = ()
    judge_relay_config = None
    # Harness option --finish-evidence (v9): the proxy's evidence judge is a separate, history-free, tool-free call
    # of the SAME model on the SAME provider (codex: one-shot tool-free call; agy: one-shot call whose only tool
    # returns the crops). Other clients get freshness checks only (no judge).
    if isinstance(raw_mcp_args, list) and '--finish-evidence' in raw_mcp_args:
        i = raw_mcp_args.index('--finish-evidence')
        if i + 1 < len(raw_mcp_args) and raw_mcp_args[i + 1] == 'on':
            extra = []
            if '--finish-evidence-state' not in raw_mcp_args:
                extra += ['--finish-evidence-state', str((args.output / 'finish_evidence_state.json').resolve())]
            if '--finish-evidence-dir' not in raw_mcp_args:
                evidence_dir = (args.output / 'finish_evidence').resolve()
                extra += ['--finish-evidence-dir', str(evidence_dir)]
                if client == 'codex' and args.model_provider_profile:
                    provider_path = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
                    provider = tomllib.loads(provider_path.read_text())['model_providers'][args.model_provider_profile]
                    judge_path = (args.output / 'finish_evidence_judge.json').resolve()
                    write_json(judge_path, dict(client='codex', model=args.model, effort=args.reasoning_effort,
                                                provider=args.model_provider_profile,
                                                gateway=args.model_provider_gateway, output=str(evidence_dir / 'judge'),
                                                queue=str(evidence_dir / 'judge_queue')))
                    judge_relay_config = json.loads(judge_path.read_text())
                    extra += ['--finish-evidence-judge', str(judge_path)]
                    # Codex filters MCP subprocess environments. Forward names, never write credential values.
                    mcp_env_vars = ('PYTHONPATH', 'CODEX_HOME', 'MAS_CLIENT_STATE_ROOT', 'no_proxy', 'NO_PROXY',
                                    *([provider['env_key']] if provider.get('env_key') else []))
                elif client == 'agy':
                    judge_path = (args.output / 'finish_evidence_judge.json').resolve()
                    write_json(judge_path, dict(client='agy', model=args.model, effort=args.reasoning_effort,
                                                provider='agy', output=str(evidence_dir / 'judge'),
                                                queue=str(evidence_dir / 'judge_queue')))
                    judge_relay_config = json.loads(judge_path.read_text())
                    extra += ['--finish-evidence-judge', str(judge_path)]
                    mcp_env_vars = ('PYTHONPATH', 'MAS_CLIENT_STATE_ROOT', 'HOME', 'PATH', 'no_proxy', 'NO_PROXY')
            if extra:
                raw_mcp_args = [*raw_mcp_args, *extra]
                args.mcp_args_json = json.dumps(raw_mcp_args)
    if judge_relay_config is not None:
        # v10c: the judge runs here, outside the client's sandbox; the proxy relays requests through files.
        import threading
        from manipulation_agent.tools.finish_evidence import serve_judge_queue
        serve_judge_queue(judge_relay_config, threading.Event())
    if feedback_mode != 'off':
        # The policy proxy narrows finish to these outcomes. Copy the public schema only.
        from copy import deepcopy
        catalog = deepcopy(catalog)
        finish_schema = next(spec['inputSchema'] for spec in catalog if spec['name'] == 'finish')
        finish_schema['properties']['outcome']['enum'] = ['achieved', 'blocked']
        from manipulation_agent.agent.action_evidence import INSPECT_TOOL, SENSOR_INSTRUCTION, EVIDENCE_INSTRUCTION
        if args.action_intent:
            from manipulation_agent.tools.feedback_help import with_action_intent
            catalog = [{**spec, 'inputSchema': with_action_intent(spec['inputSchema'], continuation=args.action_continuation)}
                       if spec['name'] == 'act' else spec for spec in catalog]
        feedback_path = (args.output / 'feedback_config.json').resolve()
        write_json(feedback_path, dict(mode=feedback_mode, action_intent=args.action_intent, action_continuation=args.action_continuation,
                                       navigation_memory=args.navigation_memory, compare_route_observations=args.compare_route_observations, revisit_memory=args.revisit_memory, automatic_visual_history=args.automatic_visual_history,
                                       jpeg_selection_images=args.model_provider_profile == 'yyf',
                                       navigation_progress=args.navigation_progress, reopen_reference=args.reopen_reference,
                                       placement_history=args.placement_history,
                                       state=str(args.output.resolve() / 'feedback_state.json'),
                                       retain_release_selections=args.retain_release_selections,
                                       earlier_close_views=args.earlier_close_views,
                                       immediate_access_views=args.immediate_access_views,
                                       upstream_command=args.mcp_command, upstream_args=json.loads(args.mcp_args_json)))
        args.mcp_command = args.planner_python
        args.mcp_args_json = json.dumps(['-m', 'manipulation_agent.evidence_server', '--config', str(feedback_path)])
        mcp_env_vars = tuple(dict.fromkeys((*mcp_env_vars, 'PYTHONPATH')))
        instructions += SENSOR_INSTRUCTION
        if feedback_mode == 'evidence':
            catalog = [*catalog, INSPECT_TOOL]
            instructions += EVIDENCE_INSTRUCTION
            if args.navigation_memory:
                from manipulation_agent.agent.navigation_memory import NAVIGATION_MEMORY_GUIDANCE, NAVIGATION_MEMORY_TOOLS
                catalog = [*catalog, *NAVIGATION_MEMORY_TOOLS]
                instructions += '\n' + NAVIGATION_MEMORY_GUIDANCE + '\n'
            if args.placement_history and args.automatic_visual_history:
                from manipulation_agent.agent.placement_history import HELP, GRASP_HELP
                instructions += '\n' + HELP + '\n'
                if args.placement_history == 'after-grasp':
                    instructions += GRASP_HELP + '\n'
    if args.planner_model or args.actor_dag:
        # Codex filters MCP subprocess environments. Forward names, never write credential values.
        mcp_env_vars = (*mcp_env_vars, 'PYTHONPATH', 'CODEX_HOME', 'MAS_CLIENT_STATE_ROOT', 'no_proxy', 'NO_PROXY')
        if args.planner_client == 'gemini':
            mcp_env_vars += ('MAS_GEMINI_PLANNER_KEY',)
        elif args.planner_model:
            provider_path = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'config.toml'
            provider = tomllib.loads(provider_path.read_text())['model_providers'][planner_provider]
            if provider.get('env_key'):
                mcp_env_vars += (provider['env_key'],)
            if planner_provider == 'task_chatgpt':
                mcp_env_vars += ('MAS_TASK_RESPONSE_RELAY', 'http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY')
        place_recall = args.work_place_recall
        if place_recall and not args.automatic_visual_history:
            place_recall = 'index'
        planner_config = dict(async_planner=args.async_planner, model=args.planner_model, effort=args.planner_reasoning_effort,
            actor_authored=args.actor_dag, subagent_review=args.subagent_review,
            work_checkpoints=args.work_checkpoints, work_evidence_review=args.work_evidence_review,
            work_boundary_handoff=args.work_boundary_handoff, handoff_partial_work=args.handoff_partial_work,
            active_work_reminder=args.active_work_reminder, retain_work_dependencies=args.retain_work_dependencies,
            inline_work_update=args.inline_work_update, work_revisits=args.work_revisits,
            navigation_recovery_advisor=args.navigation_recovery_advisor,
            navigation_route_repair=args.navigation_route_repair,
            navigation_review=args.navigation_review or args.navigation_review_history,
            navigation_review_history=args.navigation_review_history, review_reopened_work=args.review_reopened_work,
            dispatch_advice=args.dispatch_advice, work_place_recall=place_recall,
            work_target_history=args.work_target_history, work_access_review=args.work_access_review,
            start_work_clock=args.start_work_clock, revisit_command_clock=args.revisit_command_clock,
            pending_start_clock=args.pending_start_clock, track_control_requests=args.track_control_requests,
            show_launch_options=args.show_launch_options or args.select_launch, prioritize_launch=args.prioritize_launch,
            select_launch=args.select_launch, return_inspection=args.return_inspection,
            control_placement_photos=args.control_placement_photos, review_control_sequences=args.review_control_sequences,
            review_edited_work=args.review_edited_work, review_repeated_controls=args.review_repeated_controls,
            request_handoff=args.request_handoff, select_request_handoff=args.select_request_handoff,
            focused_handoff=args.focused_handoff, advisor_continuation=args.advisor_continuation,
            revisit_close_photo=args.revisit_close_photo if args.automatic_visual_history else None,
            plan_observable_progress=args.plan_observable_progress,
            plan_process_window=args.plan_process_window, plan_transfer_cost=args.plan_transfer_cost,
            plan_trip_handoffs=args.plan_trip_handoffs, continue_ready_work=args.continue_ready_work,
            instruction=args.instruction, provider=planner_provider, gateway=planner_gateway,
            planner_client=args.planner_client, ordering=args.planner_ordering,
            upstream_command=args.mcp_command, upstream_args=json.loads(args.mcp_args_json),
            output=str((args.output / 'planner').resolve()))
        planner_path = (args.output / 'planner_config.json').resolve()
        write_json(planner_path, planner_config)
        args.mcp_command = args.planner_python
        args.mcp_args_json = json.dumps(['-m', 'manipulation_agent.planner_server', '--config', str(planner_path)])
        if args.actor_dag:
            skill = Path(__file__).resolve().parents[1] / 'skills/actor-dag/SKILL.md'
            shutil.copyfile(skill, args.output / 'actor_dag_skill.md')
            instructions += '\n\n' + skill.read_text().split('---', 2)[-1].strip() + '\n'
            catalog = [*catalog, READ_PLAN_TOOL, UPDATE_PLAN_TOOL]
        else:
            actor_instruction = ACTOR_INSTRUCTION
            if args.async_planner:
                from manipulation_agent.agent.async_planner import ACTOR_INSTRUCTION as async_instruction
                actor_instruction = async_instruction
            if args.continue_ready_work:
                from manipulation_agent.agent.advisor_segment import COLD_OPENING, HANDOFF_OPENING
                actor_instruction = actor_instruction.replace(COLD_OPENING, HANDOFF_OPENING, 1)
            if args.dispatch_advice:
                from manipulation_agent.agent.dispatch_advice import ACTOR_GUIDANCE as DISPATCH_GUIDANCE
                instructions += actor_instruction.replace('These updates do not call the planner.', DISPATCH_GUIDANCE)
            else:
                instructions += actor_instruction
            if args.continue_ready_work:
                instructions += ("\nWhen you save an unfinished check or complete your current work and leave active empty, "
                                 "ready_work_handoff can assign other independent work to a new turn on the same robot. "
                                 "Use the current cameras for its first action, or select another node if the scene calls for it.\n")
            if args.plan_trip_handoffs:
                from manipulation_agent.agent.trip_handoff import ACTING
                instructions += ACTING
            if args.advisor_continuation:
                instructions += ("\nOn work and action replies, advisor_continuation recalls the advisor's next "
                                 "suggestion. Choose your next work using the current observations.\n")
            if args.work_revisits:
                from manipulation_agent.agent import work_revisits
                if args.focused_handoff:
                    from manipulation_agent.agent.focused_handoff import GUIDANCE
                    instructions += GUIDANCE
                else:
                    instructions += work_revisits.ACTOR_INSTRUCTION
                    if args.request_handoff:
                        instructions += work_revisits.HANDOFF_EXECUTION
                        if args.select_request_handoff:
                            instructions += work_revisits.SELECTION_GUIDANCE
                if args.return_inspection:
                    instructions += work_revisits.RETURN_GUIDANCE
            if args.inline_work_update:
                from manipulation_agent.agent import work_handoff
                instructions += (work_handoff.CHECKPOINT_INSTRUCTION if args.work_checkpoints else work_handoff.ACTOR_INSTRUCTION)
                catalog = [{**spec, 'inputSchema': work_handoff.motor_schema(spec['inputSchema'], work_checkpoints=args.work_checkpoints)}
                           if spec['name'] in ('act', 'look') else spec for spec in catalog]
            if args.subagent_review:
                from manipulation_agent.agent.subagent_review import ACTOR_GUIDANCE
                instructions += ACTOR_GUIDANCE
            if args.work_checkpoints:
                from manipulation_agent.agent import work_checkpoints
                instructions += work_checkpoints.ACTOR_INSTRUCTION
                catalog = [*catalog, PLANNER_TOOL, READ_PLAN_TOOL, work_checkpoints.update_tool(UPDATE_PLAN_TOOL)]
            else:
                catalog = [*catalog, PLANNER_TOOL, UPDATE_PLAN_TOOL]
            if args.track_control_requests:
                from manipulation_agent.agent import control_requests
                instructions += control_requests.GUIDANCE
                if not any(spec['name'] == 'read_plan' for spec in catalog):
                    catalog.append(READ_PLAN_TOOL)
                catalog = [control_requests.update_tool(spec) for spec in catalog]
            if args.work_evidence_review:
                from manipulation_agent.agent import work_evidence
                instructions += work_evidence.ACTOR_GUIDANCE
                catalog.append(work_evidence.REVIEW_TOOL)
    if args.dispatch_advice:
        from manipulation_agent.agent.dispatch_advice import describe_tool
        catalog = [describe_tool(s) for s in catalog]
    if args.work_boundary_handoff:
        from manipulation_agent.agent.work_handoff import BOUNDARY_INSTRUCTION, boundary_tool
        if args.handoff_partial_work:
            instructions = instructions.replace('After initialize, use plan_task for a remaining-work DAG',
                                                'On a new episode with no saved DAG, use plan_task for a remaining-work DAG')
        instructions += BOUNDARY_INSTRUCTION
        catalog = [boundary_tool(spec) if spec['name'] == 'update_plan' else spec for spec in catalog]
    if args.async_planner:
        from manipulation_agent.agent.async_planner import describe_tool as describe_async_tool
        catalog = [describe_async_tool(spec) for spec in catalog]
    config = ClientConfig(client, args.model, args.instruction, args.mcp_command,
                          json.loads(args.mcp_args_json), args.output, args.timeout,
                          args.agent_profile, args.isolate_client_storage,
                          args.reasoning_effort, args.model_provider_profile, args.model_provider_gateway,
                          args.mcp_tool_exposure, args.codex_context, mcp_env_vars=mcp_env_vars, tool_catalog=tuple(catalog))
    capability = adapter.probe()
    if capability.status != 'available':
        write_json(args.output / 'controller.json', {
            'started_at': now(), 'finished_at': now(), 'status': capability.status,
            'controller': client + '_cli', 'client_capability': asdict(capability),
            'model': args.model, 'model_reasoning_effort': args.reasoning_effort,
            'agent_profile': args.agent_profile, 'exit_code': 3,
            'formal_finish_observed': False, 'tools_called': [], 'task_success': None})
        print(json.dumps(asdict(capability)))
        return 3
    try:
        project = adapter.prepare_project(config, instructions, [t['name'] for t in catalog])
    except (ValueError, RuntimeError) as exc:
        write_json(args.output / 'controller.json', {
            'started_at': now(), 'finished_at': now(), 'status': 'unsupported',
            'controller': client + '_cli', 'client_capability': asdict(capability),
            'model': args.model, 'model_reasoning_effort': args.reasoning_effort,
            'agent_profile': args.agent_profile, 'exit_code': 3,
            'failure_stage': 'prepare_project', 'failure_type': type(exc).__name__, 'reason': str(exc),
            'formal_finish_observed': False, 'tools_called': [], 'task_success': None})
        return 3
    command = project.argv
    native_sessions = project.native_sessions
    metadata = {"started_at": now(), "status": "running", "model": args.model,
                "model_reasoning_effort": args.reasoning_effort, "observation_mode": "rgb_only",
                "episode_deadline_unix":deadline.unix,"requested_timeout_seconds":args.timeout,
                "agent_profile": args.agent_profile, "goal_skill": args.goal_skill,
                "require_tool_intent": args.require_tool_intent, "mcp_tool_exposure": args.mcp_tool_exposure,
                "codex_context": args.codex_context,
                "tool_intent_protocol": INTENT_PROTOCOL if args.require_tool_intent else LEGACY_PROTOCOL,
                "host": os.uname().nodename, "controller": client + "_cli", "command": command,
                "instruction": args.instruction, "source": source_version(),
                "client_version": capability.version, "client_capability": asdict(capability)}
    metadata.update(experiment_arm=arm, action_feedback=feedback_mode, rgb_reference_review=args.rgb_reference_review,
                    navigation_memory=args.navigation_memory, action_intent=args.action_intent,
                    action_continuation=args.action_continuation)
    if planner_config is not None:
        metadata['actor_dag' if args.actor_dag else 'planning_subagent'] = planner_config
    if project.client_storage is not None:
        metadata['client_storage'] = project.client_storage
    metadata['provider_recovery'] = dict(max_resumes=args.rate_limit_resumes,
        max_permanent_route_forks=args.permanent_route_forks,
        backoff_seconds=args.resume_backoff_seconds, gateway=args.model_provider_gateway,
        scope='Same live MCP episode; transient same-thread resumes and explicitly enabled native-history route forks')
    metadata['unfinished_turn_nudges'] = args.unfinished_turn_nudges
    metadata['autonomy_instruction'] = args.autonomy_instruction
    metadata['scheduling_mode'] = args.scheduling_mode
    metadata['state_memory'] = args.state_memory
    metadata['rolling_handoff_steps'] = args.rolling_handoff_steps
    metadata['rolling_handoff_images'] = args.rolling_handoff_images
    metadata['planning_mode'] = args.planning_mode
    metadata['handoff_progress_note'] = args.handoff_progress_note
    write_json(args.output / "controller.json", metadata)
    def expired_before_policy(stage):
        metadata.update(status='failed',timeout=True,termination_reason='episode_deadline_exceeded',
                        failure_stage=stage,finished_at=now(),formal_finish_observed=False,
                        tools_called=[],task_success=None,exit_code=124,effective_timeout_seconds=0)
        write_json(args.output/'controller.json',metadata)
        return 124
    if deadline.expired:return expired_before_policy('before_mcp_handshake')
    try:
        mcp_command=args.mcp_command; mcp_args=json.loads(args.mcp_args_json)
        if native_sessions is not None:
            # Validate the same namespace the model will use, including SSH's
            # access to /dev/null. A host-only handshake misses mount failures.
            prefix=project.mcp_prefix
            mcp_command=prefix[0];mcp_args=prefix[1:]+['--',args.mcp_command,*mcp_args]
        metadata['mcp_preflight']=preflight_server(mcp_command,mcp_args,catalog,
                                                  args.output,deadline)
        metadata['mcp_preflight']['inside_client_storage_namespace']=native_sessions is not None
    except Exception as exc:
        if deadline.expired:return expired_before_policy('mcp_handshake')
        metadata.update(status='failed',failure_stage='mcp_handshake',failure_type=type(exc).__name__,
                        finished_at=now(),formal_finish_observed=False,tools_called=[],task_success=None)
        write_json(args.output/'controller.json',metadata)
        return 2
    if deadline.expired:return expired_before_policy('before_model_start')
    if args.execution_clock_command_json is not None:
        try:
            clock_command=json.loads(args.execution_clock_command_json)
            if not isinstance(clock_command,list) or not clock_command or any(not isinstance(v,str) or not v for v in clock_command):
                raise ValueError('Execution clock command must be a nonempty argv array')
            armed=subprocess.run(clock_command,capture_output=True,text=True,timeout=30,check=True)
            clock=validate_execution_clock(json.loads(armed.stdout))
            deadline=EpisodeDeadline(clock['episode_deadline_unix'])
            metadata.update(execution_clock=clock,execution_started_at_unix=clock['execution_started_at_unix'],
                episode_deadline_unix=clock['episode_deadline_unix'],execution_budget_seconds=clock['execution_budget_seconds'],
                timing_origin='model_execution_after_mcp_preflight',startup_excluded_from_execution_budget=True)
        except Exception as exc:
            metadata.update(status='failed',failure_stage='execution_clock',failure_type=type(exc).__name__,
                            finished_at=now(),formal_finish_observed=False,tools_called=[],task_success=None)
            write_json(args.output/'controller.json',metadata)
            return 2
        if deadline.expired:return expired_before_policy('execution_clock_already_expired')
    metadata['effective_timeout_seconds']=deadline.remaining(args.timeout)
    metadata['policy_started_at']=now();write_json(args.output/'controller.json',metadata)
    def on_start(pid):
        metadata['pid'] = pid
        write_json(args.output / 'controller.json', metadata)
    policy_started_monotonic=time.monotonic()
    hard_robot_cap = (args.rolling_handoff_steps + 2) if args.rolling_handoff_steps > 0 else 0
    episode_memory = (StateMemory(output_dir=args.output)
                      if not arm and (args.state_memory == 'on' or args.rolling_handoff_steps > 0 or args.rolling_handoff_images > 0) else None)
    process = adapter.run(project, args.output, deadline.remaining(args.timeout), on_start,
                          max_robot_calls=hard_robot_cap)
    raw_events=args.output/'model_events.jsonl'
    first_parsed=adapter.parse(raw_events)
    process.finish_received = process.finish_received or first_parsed.formal_finish_observed
    thread_id=session_thread_id(first_parsed.raw_events, client)
    segment_events=first_parsed.compat
    if episode_memory is not None:
        episode_memory.ingest_compat_events(segment_events, namespace='segment0')
    continuations=[]
    resume_count = fork_count = nudge_count = handoff_count = 0
    thread_robot_calls = segment_robot_calls(segment_events)
    for attempt in itertools.count(1):
        remaining=(None if metadata['effective_timeout_seconds'] is None else
                   metadata['effective_timeout_seconds']-(time.monotonic()-policy_started_monotonic))
        mode = provider_recovery_mode(segment_events, resumes=resume_count, forks=fork_count,
            max_resumes=args.rate_limit_resumes, max_forks=args.permanent_route_forks)
        if mode is None and client in {'codex', 'claude', 'agy'} and rolling_handoff_due(
                segment_events, returncode=process.returncode, finish_received=process.finish_received,
                timed_out=process.timed_out, rolling_handoff_steps=args.rolling_handoff_steps,
                rolling_handoff_images=args.rolling_handoff_images,
                thread_robot_calls=thread_robot_calls,
                cleanup_reason=process.cleanup_reason, handoffs=handoff_count):
            mode = 'handoff'
        if mode is None and client in {'codex', 'claude', 'agy'} and unfinished_turn_nudge(
                segment_events, returncode=process.returncode, finish_received=process.finish_received,
                timed_out=process.timed_out, nudges=nudge_count, max_nudges=args.unfinished_turn_nudges):
            mode = 'nudge'
        if args.work_boundary_handoff and process.cleanup_reason == 'dag_work_handoff':
            mode = 'work_handoff'
        backoff = 0 if mode in {'nudge', 'handoff', 'work_handoff'} else args.resume_backoff_seconds
        if ((process.returncode == 0 and mode not in {'nudge', 'handoff', 'work_handoff'}) or process.finish_received or process.timed_out or
                (not thread_id and mode != 'handoff') or mode is None or
                (remaining is not None and remaining <= backoff+30)):
            break
        metadata['provider_recovery'].update(state='waiting', next_attempt=attempt, next_mode=mode)
        write_json(args.output/'controller.json',metadata)
        time.sleep(backoff)
        remaining=(None if metadata['effective_timeout_seconds'] is None else
                   metadata['effective_timeout_seconds']-(time.monotonic()-policy_started_monotonic))
        if remaining is not None and remaining <= 30:
            break
        segment_dir=args.output/'continuations'/str(attempt)
        segment_dir.mkdir(parents=True,exist_ok=False)
        if mode == 'work_handoff':
            resume_project = replace(project, stdin='Continue the running robot episode. Read the current DAG and cameras before acting.\n\n' + project.stdin)
        elif mode == 'handoff':
            if arm:
                # initialize restores the episode proxy's public ledger and any saved DAG.
                # Reconstructing another ledger from the transcript could disagree with it,
                # and would inject structured memory into the base and DAG-only arms.
                resume_prompt = (args.instruction + '\nContinue the same live episode. Call initialize({}) '
                                 'for the latest cameras and saved progress. Use visual_history for earlier photos.')
                if args.handoff_progress_note == 'on' and (note := last_agent_message(segment_events)):
                    resume_prompt += '\nPrevious session note: ' + note
            else:
                mem_for_handoff = episode_memory or StateMemory()
                resume_prompt = mem_for_handoff.build_handoff_context(
                    args.instruction,
                    segment_index=handoff_count + 1,
                    steps_remaining=latest_steps_remaining(segment_events),
                    planning_mode=args.planning_mode,
                    progress_note=(last_agent_message(segment_events)
                                   if args.handoff_progress_note == 'on' else None),
                )
            vista_dir = args.output / 'vista_state'
            vista_extra = []
            if (vista_dir / 'vista_notes.json').is_file():
                from manipulation_agent.agent.vista_harness import VistaNotes
                notes_block = VistaNotes(vista_dir / 'vista_notes.json').handoff_block()
                if notes_block:
                    vista_extra.append(notes_block)
            if (vista_dir / 'visual_memory_index.json').is_file():
                from manipulation_agent.agent.vista_harness import VisualMemoryStore
                vm_block = VisualMemoryStore(vista_dir / 'visual_memory_index.json').compact_handoff_index(tail=16)
                if vm_block:
                    vista_extra.append(vm_block)
            if vista_extra:
                resume_prompt = (
                    resume_prompt.replace(
                        'Prior historical RGB frames were dropped to prevent context bloat and single-session image limits.',
                        'Prior historical RGB frames are preserved in lossless external visual memory (not lost); '
                        'call visual_history and inspect_views(question, views) at 0 action cost to inspect any earlier frame.'
                    )
                    + '\n\n' + '\n\n'.join(vista_extra)
                )
            resume_project = adapter.prepare_handoff(project, resume_prompt)
        else:
            stance_note = None
            if mode == 'nudge' and isinstance(raw_mcp_args, list) and '--stance-repeat-state' in raw_mcp_args:
                # v12 --stance-repeat-guard: the nudge gives the same advice as the receipt (change stance or look).
                from manipulation_agent.agent.stance_repeat import active_message
                stance_note = active_message(raw_mcp_args[raw_mcp_args.index('--stance-repeat-state') + 1])
            resume_prompt=(NUDGE_PROMPT + (' ' + stance_note if stance_note else '')) if mode == 'nudge' else (
                           'Continue the same robot task in the same simulator episode. '
                           'A model service error interrupted the previous turn. '
                           'Use the prior conversation and current RGB tool feedback; continue choosing '
                           'actions yourself, then call finish. Do not restart the task or claim success '
                           'without visual evidence.')
            if mode == 'fork':
                resume_prompt += (' A previous tool response may have been lost. Do not replay any pending call. '
                                  'First call initialize to read the current RGB and your task notes; '
                                  'initialize does not reset or advance the scene. Then continue from that observation.')
            resume_project=(adapter.prepare_fork(project,thread_id,resume_prompt) if mode == 'fork'
                            else adapter.prepare_resume(project,thread_id,resume_prompt))
        resumed=adapter.run(resume_project,segment_dir,remaining,on_start,max_robot_calls=hard_robot_cap)
        segment_path=segment_dir/'model_events.jsonl'
        seg_parsed=adapter.parse(segment_path)
        segment_events=seg_parsed.compat
        if episode_memory is not None:
            episode_memory.ingest_compat_events(segment_events, namespace=f'segment{attempt}')
        with raw_events.open('ab') as combined,segment_path.open('rb') as segment:
            combined.write(segment.read())
        continued_thread = session_thread_id(seg_parsed.raw_events, client)
        continuations.append({'attempt':attempt,'mode':mode,'parent_thread_id':thread_id,
                              'thread_id':continued_thread or thread_id,
                              'returncode':resumed.returncode,'timed_out':resumed.timed_out,
                              'raw_events':str(segment_path.relative_to(args.output))})
        metadata['provider_recovery'].update(state='resumed', attempts=continuations)
        write_json(args.output/'controller.json',metadata)
        process.returncode=resumed.returncode
        process.timed_out=process.timed_out or resumed.timed_out
        process.policy_finished_at_unix=resumed.policy_finished_at_unix
        process.finish_received=resumed.finish_received or seg_parsed.formal_finish_observed
        process.cleanup_reason=resumed.cleanup_reason
        process.duration_seconds=time.monotonic()-policy_started_monotonic
        seg_calls_now = segment_robot_calls(segment_events)
        if mode == 'fork':
            fork_count += 1
            thread_robot_calls += seg_calls_now
            if not continued_thread or continued_thread == thread_id:
                metadata['provider_recovery']['state']='fork_identity_unconfirmed'
                write_json(args.output/'controller.json',metadata)
                break
            thread_id = continued_thread
        elif mode == 'work_handoff':
            metadata.setdefault('work_handoffs', []).append(continuations[-1])
            if not continued_thread or continued_thread == thread_id:
                break
            thread_robot_calls = seg_calls_now
            thread_id = continued_thread
        elif mode == 'handoff':
            handoff_count += 1
            thread_robot_calls = seg_calls_now
            if continued_thread:
                thread_id = continued_thread
        elif mode == 'nudge':
            thread_robot_calls += seg_calls_now
            nudge_count = 0 if seg_calls_now else nudge_count + 1
        else:
            thread_robot_calls += seg_calls_now
            resume_count += 1
    if continuations:
        metadata['rate_limit_continuations']=continuations
    policy_finished_at = process.policy_finished_at_unix
    if process.timed_out:
        metadata['timeout'] = True
        metadata['termination_reason'] = ('episode_deadline_exceeded' if deadline.unix is not None
            and policy_finished_at >= deadline.unix else 'controller_timeout')
    metadata['policy_finished_at_unix'] = policy_finished_at
    parsed = adapter.parse(args.output / 'model_events.jsonl')
    write_derived_events(args.output, parsed, client)
    events = parsed.raw_events
    if parsed.invalid_lines:
        metadata['event_decode_errors'] = {'line_numbers': parsed.invalid_lines, 'raw_preserved': True}
    closed = parsed.formal_finish_observed
    calls = parsed.tools_called
    metadata['event_records'] = {'raw': 'model_events.jsonl', 'canonical': 'canonical_events.jsonl',
        'replay': 'model_events.jsonl' if client == 'codex' else 'model_events.compat.jsonl'}
    if deadline.unix is not None and policy_finished_at>=deadline.unix:
        metadata.update(timeout=True,termination_reason='episode_deadline_exceeded')
    logical_complete = closed and not metadata.get('timeout') and (process.returncode == 0 or process.finish_received)
    metadata.update(status="passed" if logical_complete else "failed", exit_code=process.returncode,
                    client_cleanup_reason=process.cleanup_reason,
                    client_cleanup_status=('robot_mcp_unavailable' if process.cleanup_reason == 'robot_mcp_unavailable'
                                           else 'forced_after_finish' if process.cleanup_reason else 'normal_exit'),
                    duration_seconds=process.duration_seconds, finished_at=now(),
                    task_success=None, formal_finish_observed=closed, tools_called=calls,
                    validation_note="Client exit alone does not prove task success; join with simulator run.json")
    try:
        metadata['reasoning_trace']=(export_summaries(args.output,events,metadata['started_at'],metadata['finished_at'],sessions_root=native_sessions) if client == 'codex' else {'status': 'not_collected', 'reason': 'No run-owned provider summary export; raw events preserved'})
    except Exception as exc:
        metadata['reasoning_trace']={'status':'failed','error_type':type(exc).__name__,
                                     'reason':'Run-local summary export failed; raw controller events preserved'}
    write_json(args.output / "controller.json", metadata)
    print(json.dumps({k: metadata[k] for k in ("status", "exit_code", "model", "duration_seconds")}))
    return 0 if logical_complete else process.returncode or (124 if metadata.get('timeout') else 2)


if __name__ == "__main__":
    raise SystemExit(main())
