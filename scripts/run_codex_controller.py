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
from contextlib import ExitStack

from manipulation_agent.clients import ClientConfig, get_adapter
from manipulation_agent.clients.events import write_derived_events

from manipulation_agent.tools import tool_specs
from manipulation_agent.agent.vision_policy import system_prompt
from manipulation_agent.agent.planning_subagent import ACTOR_INSTRUCTION, PLANNER_TOOL, UPDATE_PLAN_TOOL, READ_PLAN_TOOL
from manipulation_agent.records import now, write_json, source_version
from manipulation_agent.reporting.model_trace import export_summaries
from manipulation_agent.transport.mcp_preflight import check_server
from manipulation_agent.runtime.deadline import EpisodeDeadline, validate_execution_clock


def rate_limit_error(events):
    """Resume only after the latest terminal provider failure is transient."""
    terminal = next((event for event in reversed(events)
                     if event.get('type') in {'error', 'turn.failed', 'turn.completed'}), None)
    if terminal is None or terminal.get('type') != 'turn.failed':
        return False
    message = str(terminal.get('message') or terminal.get('error') or '')
    if any(marker in message for marker in ('PERMANENT_', '401 Unauthorized', '403 Forbidden',
                                            'refresh token was revoked')):
        return False
    return (bool(re.search(r'\b(?:429 Too Many Requests|(?:status|HTTP) (?:429|500|502|503|504)\b)', message))
            or 'API_KEY_CONCURRENCY_QUEUE_' in message
            or 'selected model is at capacity' in message.lower()
            or 'stream disconnected before completion' in message)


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
    terminal = next((event for event in reversed(events)
                     if event.get('type') in {'error', 'turn.failed', 'turn.completed'}), None)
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


def preflight_server(command, args, expected, output, deadline, *, attempt_timeout=90, include_public_tools=False):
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
                                  timeout=deadline.remaining(attempt_timeout),
                                  include_public_tools=include_public_tools)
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
    with ExitStack() as resources:
        return _run(argv, allow_client=allow_client, resources=resources)


def _run(argv, *, allow_client, resources):
    argv = list(sys.argv[1:] if argv is None else argv)
    probing = allow_client and '--probe' in argv
    from manipulation_agent.agent.experiment_arms import ARMS, controller_defaults
    presets = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    presets.add_argument('--experiment-arm', choices=ARMS, help='Matched DAG and public-memory conditions on the original motor')
    arm = presets.parse_known_args(argv)[0].experiment_arm
    p = argparse.ArgumentParser(parents=[presets])
    if allow_client:
        p.add_argument('--client', choices=['codex', 'claude', 'opencode', 'kimi', 'agy'], default='codex')
        p.add_argument('--probe', action='store_true', help='Report installed CLI capabilities; does not call a model')
    p.add_argument("--model", default='gpt-6.1-sol')
    p.add_argument('--warm-robot-stdio', action='store_true',
                   help='Keep the SDK interpreter warm across preflight and client reconnections')
    p.add_argument('--in-process-robot-stack', action='store_true',
                   help='Share a Python process across the standard memory, RGB feedback and robot MCP servers')
    p.add_argument('--interaction-memory', action='store_true',
                   help='Recall earlier RGB selections and their surrounding views')
    p.add_argument('--vista-visual-memory', action='store_true', help='Index and inspect the RGB actually returned in this episode')
    p.add_argument('--vista-notes', action='store_true', help='Enable persistent actor-authored notes')
    p.add_argument('--state-memory', choices=('off','on'), default='off', help='Summarize public manipulation receipts')
    p.add_argument('--unfinished-turn-nudges', type=int, default=-1,
                   help='Resume a normal text-only turn in the same robot episode. -1 means unlimited.')
    p.add_argument('--rolling-handoff-steps', type=int, default=0)
    p.add_argument('--rolling-handoff-images', type=int, default=0)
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
    p.add_argument('--rgb-reference-review', action='store_true', help='Enable the episode RGB comparison tool parameter.')
    p.add_argument('--agent-profile', choices=['minimal','basic-skills','goal-tree','skills','workflow'], default='skills')
    p.add_argument('--goal-skill',choices=['hierarchical','tree','none'],default='hierarchical')
    p.add_argument('--reasoning-effort', choices=['low','medium','high','xhigh','max','ultra'])
    p.add_argument('--model-provider-profile', help='Use only this provider from the existing Codex config')
    p.add_argument('--model-provider-gateway', help='Optional loopback request queue for this provider')
    p.add_argument('--planner-provider-profile', help='Provider profile for the planning advisor; defaults to the actor profile')
    p.add_argument('--planner-provider-gateway', help='Request gateway for the planning advisor; defaults to the actor gateway')
    p.add_argument('--planner-client', choices=['codex','gemini'], default='codex', help='Protocol used by the independent visual advisor')
    p.add_argument('--schedule-clock-review', action='store_true',
                   help='Compare reported running work with public switch times and planned durations')
    p.add_argument('--schedule-execution-review', action='store_true',
                   help='Use live public schedule feedback and rank resource returns and time windows')
    p.add_argument('--actor-solver', action='store_true', help='Let the actor schedule its own work on the local CPU')
    p.add_argument('--planner-ordering', choices=['default','model','solver'], default='default', help='Compare the advisor and local scheduler on the same cost model')
    p.add_argument('--planner-model', help='Optional independent visual planning model; basic-skills profile only')
    p.add_argument('--async-planner', action='store_true',
                   help='Continue operating the robot while the planning advisor prepares a DAG')
    p.add_argument('--navigation-memory', action='store_true',
                   help='Remember and retrieve visited places and routes from robot RGB')
    p.add_argument('--actor-dag', action='store_true', help='Main actor authors its DAG using the actor-dag skill; no planning model or optimizer')
    p.add_argument('--planner-reasoning-effort', default='xhigh', choices=['low','medium','high','xhigh','max','ultra'])
    p.add_argument('--planner-python', default=sys.executable, help='Controller-side interpreter with the MCP extra')
    p.add_argument('--rate-limit-resumes', '--provider-error-resumes', type=int, default=None,
                   help='Same-session transient provider recovery count; -1 is unbounded (default for unbounded Codex episodes)')
    p.add_argument('--resume-backoff-seconds', type=int, default=90)
    p.add_argument('--permanent-route-forks', type=int, default=0,
                   help='Opt-in native-history forks for an unavailable sticky route; retains the same live robot episode')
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
        p.set_defaults(**controller_defaults(arm))
    args = p.parse_args(argv)
    if arm:
        for key, expected in controller_defaults(arm).items():
            actual = getattr(args, key)
            if key == 'planner_model' and expected and actual:
                continue
            if actual != expected:
                p.error(f'--experiment-arm {arm} conflicts with --{key.replace("_", "-")}')

    client = getattr(args, 'client', 'codex')
    rolling = bool(args.rolling_handoff_steps or args.rolling_handoff_images)
    if args.unfinished_turn_nudges < -1:
        p.error('--unfinished-turn-nudges must be -1 or nonnegative')
    if min(args.rolling_handoff_steps, args.rolling_handoff_images) < 0:
        p.error('Rolling handoff thresholds must be nonnegative')
    if rolling and client not in ('codex','claude','agy'):
        p.error('Rolling handoff requires a client that supports fresh sessions')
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
    if args.select_request_handoff or args.revisit_close_photo:
        args.request_handoff = True
    if args.request_handoff:
        args.work_revisits = args.work_checkpoints = True
    if args.interaction_memory and (not args.vista_visual_memory or args.state_memory != 'on'):
        p.error('--interaction-memory requires --vista-visual-memory and --state-memory on')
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
    if args.warm_robot_stdio and (not args.in_process_robot_stack or client != 'codex'
                                  or args.planner_model or args.actor_dag):
        p.error('--warm-robot-stdio requires Codex and a direct in-process robot stack')
    if args.in_process_robot_stack and (feedback_mode == 'off' or not args.vista_visual_memory
                                        or args.state_memory != 'on'):
        p.error('--in-process-robot-stack requires RGB feedback, --vista-visual-memory and --state-memory on')
    if args.action_continuation:
        args.action_intent = True
    if args.action_intent and feedback_mode == 'off':
        p.error('--action-intent uses the RGB feedback tool interface (--action-feedback sensor_only or evidence)')
    if (args.retain_release_selections or args.earlier_close_views or args.immediate_access_views) and feedback_mode != 'evidence':
        p.error('Interaction history requires RGB evidence feedback')
    if feedback_mode != 'off' and args.agent_profile not in ('minimal', 'basic-skills'):
        p.error('--action-feedback requires minimal or basic-skills')
    if client == 'codex' and args.reasoning_effort is None:args.reasoning_effort='low'
    adapter = get_adapter(client)
    if probing:
        capability = adapter.probe()
        print(json.dumps(asdict(capability)))
        return 0 if capability.status == 'available' else 3
    deadline=(EpisodeDeadline() if args.execution_clock_command_json is not None else
              EpisodeDeadline(args.deadline_unix) if args.deadline_unix is not None else EpisodeDeadline.from_env())
    if args.timeout<0:p.error('--timeout must be nonnegative')
    if args.timeout==0:args.timeout=None
    if args.rate_limit_resumes is None:
        args.rate_limit_resumes = -1 if client == 'codex' and args.timeout is None else 0
    if args.rate_limit_resumes < -1 or args.resume_backoff_seconds < 1:
        p.error('Provider resume count must be -1 or nonnegative and backoff positive')
    if args.rate_limit_resumes and client != 'codex':
        p.error('Rate-limit resume is supported only for Codex')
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
    if args.schedule_clock_review and not args.actor_solver:
        p.error('--schedule-clock-review requires --actor-solver')
    if args.schedule_execution_review and not args.actor_solver:
        p.error('--schedule-execution-review requires --actor-solver')
    if args.actor_solver and (args.planner_model or args.actor_dag):
        p.error('--actor-solver uses the local scheduler as its only planner')
    if args.actor_dag and (args.agent_profile != 'basic-skills' or args.planner_model):
        p.error('--actor-dag requires basic-skills without --planner-model')
    args.output.mkdir(parents=True, exist_ok=False)
    shutil.copytree(Path(__file__).resolve().parents[1] / "src", args.output / "source_snapshot",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    instructions = system_prompt(args.agent_profile, rgb_reference_review=args.rgb_reference_review, goal_skill=args.goal_skill,
                                 inline_tool_help=client == 'agy')
    catalog = tool_specs(args.agent_profile, rgb_reference_review=args.rgb_reference_review)
    planner_config = None
    mcp_env_vars = ()
    if feedback_mode != 'off':
        from manipulation_agent.evidence_server import actor_finish_schema
        catalog = [{**t, 'inputSchema': actor_finish_schema(t['inputSchema'])} if t['name'] == 'finish' else t for t in catalog]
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
        mcp_env_vars = ('PYTHONPATH',)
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
    memory_config = None
    if args.vista_visual_memory or args.vista_notes or args.state_memory == 'on' or rolling or args.actor_solver:
        from manipulation_agent.memory_server import memory_catalog
        from manipulation_agent.agent.vista_harness import vista_instructions
        memory_root = (args.output / 'episode_memory').resolve()
        memory_config = dict(directory=str(memory_root), actor_solver=args.actor_solver,
                             schedule_clock_review=args.schedule_clock_review or args.schedule_execution_review,
                             schedule_execution_review=args.schedule_execution_review,
                             interaction_memory=args.interaction_memory,
                             in_process_robot_stack=args.in_process_robot_stack,
                             filtered_hand=feedback_mode in ('sensor_only', 'evidence'), visual_history=args.vista_visual_memory, notes=args.vista_notes,
                             dag_progress=bool(args.planner_model or args.actor_dag),
                             state_memory=args.state_memory == 'on', rolling_steps=args.rolling_handoff_steps,
                             rolling_images=args.rolling_handoff_images)
        catalog = memory_catalog(catalog, memory_config)
        hint = vista_instructions(visual_memory=args.vista_visual_memory, notes=args.vista_notes,
                                 dag_progress=memory_config['dag_progress'],
                                 solver_progress=args.actor_solver and not args.schedule_execution_review)
        if args.actor_solver:
            from manipulation_agent.agent.rolling_schedule import GUIDANCE
            instructions += '\n' + GUIDANCE + '\n'
            if args.schedule_execution_review:
                from manipulation_agent.agent import schedule_execution
                instructions += schedule_execution.GUIDANCE + '\n'
        if args.interaction_memory:
            from manipulation_agent.agent.interaction_memory import GUIDANCE as interaction_guidance
            instructions += '\n' + interaction_guidance + '\n'
        if hint:
            instructions += '\n' + hint + '\n'
        memory_path = (args.output / 'episode_memory_config.json').resolve()
        write_json(memory_path, dict(**memory_config, upstream_command=args.mcp_command,
                                     upstream_args=json.loads(args.mcp_args_json)))
        args.mcp_command = args.planner_python
        args.mcp_args_json = json.dumps(['-m', 'manipulation_agent.memory_server', '--config', str(memory_path)])
        mcp_env_vars = ('PYTHONPATH',)
    if args.planner_model or args.actor_dag:
        # Codex filters MCP subprocess environments. Forward names, never write credential values.
        mcp_env_vars = ('PYTHONPATH', 'CODEX_HOME', 'MAS_CLIENT_STATE_ROOT', 'no_proxy', 'NO_PROXY')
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
            advisor_continuation=args.advisor_continuation,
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
    endpoint = None
    if args.warm_robot_stdio:
        from manipulation_agent.transport.episode_stdio import EpisodeStdio
        endpoint = EpisodeStdio(resources, args.mcp_command, memory_path)
        args.mcp_args_json = json.dumps(endpoint.args)
    config = ClientConfig(client, args.model, args.instruction, args.mcp_command,
                          json.loads(args.mcp_args_json), args.output, args.timeout,
                          args.agent_profile, args.isolate_client_storage,
                          args.reasoning_effort, args.model_provider_profile, args.model_provider_gateway,
                          mcp_env_vars=mcp_env_vars, tool_catalog=tuple(catalog))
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
    if rolling:
        project.handoff_request = memory_root / 'handoff-request.json'
    command = project.argv
    native_sessions = project.native_sessions
    metadata = {"started_at": now(), "status": "running", "model": args.model,
                "model_reasoning_effort": args.reasoning_effort, "observation_mode": "rgb_only", "action_feedback": feedback_mode,
                "episode_deadline_unix":deadline.unix,"requested_timeout_seconds":args.timeout,
                "agent_profile": args.agent_profile, "goal_skill": args.goal_skill, "action_intent": args.action_intent,
                "action_continuation": args.action_continuation,
                "rgb_reference_review": args.rgb_reference_review, "navigation_memory": args.navigation_memory,
                "host": os.uname().nodename, "controller": client + "_cli", "command": command,
                "instruction": args.instruction, "source": source_version(),
                "client_version": capability.version, "client_capability": asdict(capability)}
    if arm:
        metadata['experiment_arm'] = arm
    if memory_config:
        metadata['episode_memory'] = memory_config
    if planner_config is not None:
        metadata['actor_dag' if args.actor_dag else 'planning_subagent'] = planner_config
    if project.client_storage is not None:
        metadata['client_storage'] = project.client_storage
    metadata['provider_recovery'] = dict(max_resumes=args.rate_limit_resumes,
        max_permanent_route_forks=args.permanent_route_forks,
        backoff_seconds=args.resume_backoff_seconds, gateway=args.model_provider_gateway,
        scope='Same live MCP episode; transient same-thread resumes and explicitly enabled native-history route forks')
    write_json(args.output / "controller.json", metadata)
    def expired_before_policy(stage):
        metadata.update(status='failed',timeout=True,termination_reason='episode_deadline_exceeded',
                        failure_stage=stage,finished_at=now(),formal_finish_observed=False,
                        tools_called=[],task_success=None,exit_code=124,effective_timeout_seconds=0)
        write_json(args.output/'controller.json',metadata)
        return 124
    if deadline.expired:return expired_before_policy('before_mcp_handshake')
    try:
        if endpoint:
            metadata['mcp_stack_pid'] = resources.enter_context(
                endpoint.run(project.mcp_prefix, args.output, deadline.remaining(90)))
        mcp_command=args.mcp_command; mcp_args=json.loads(args.mcp_args_json)
        if native_sessions is not None:
            # Validate the same namespace the model will use, including SSH's
            # access to /dev/null. A host-only handshake misses mount failures.
            prefix=project.mcp_prefix
            mcp_command=prefix[0];mcp_args=prefix[1:]+['--',args.mcp_command,*mcp_args]
        metadata['mcp_preflight']=preflight_server(mcp_command,mcp_args,catalog,
                                                  args.output,deadline,include_public_tools=client == 'agy')
        if client == 'agy':
            from manipulation_agent.clients.agy import write_tool_rules
            write_tool_rules(project.cwd, instructions, [t['name'] for t in catalog],
                             metadata['mcp_preflight'].pop('public_tools'))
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
    process = adapter.run(project, args.output, deadline.remaining(args.timeout), on_start)
    raw_events=args.output/'model_events.jsonl'
    parsed_segment = adapter.parse(raw_events)
    thread_id = session_thread_id(parsed_segment.raw_events, client)
    segment_events = parsed_segment.compat
    idle_resumes = 0
    continuations=[]
    resume_count = fork_count = 0
    finish_seen = process.finish_received or parsed_segment.formal_finish_observed
    for attempt in itertools.count(1):
        remaining=(None if metadata['effective_timeout_seconds'] is None else
                   metadata['effective_timeout_seconds']-(time.monotonic()-policy_started_monotonic))
        mode = provider_recovery_mode(segment_events, resumes=resume_count, forks=fork_count,
            max_resumes=args.rate_limit_resumes, max_forks=args.permanent_route_forks)
        handoff = args.work_boundary_handoff and process.cleanup_reason == 'dag_work_handoff'
        roll_due = rolling and (memory_root / 'handoff-due.json').exists() and (
            process.returncode == 0 or process.cleanup_reason == 'memory_handoff')
        if process.finish_received or finish_seen or process.timed_out or (not thread_id and not roll_due):
            break
        terminal = next((event for event in reversed(segment_events)
                         if event.get('type') in ('turn.completed', 'turn.failed', 'error')), {})
        open_turn = (process.returncode == 0 and terminal.get('type') == 'turn.completed' and
                     not str(terminal.get('source', '')).endswith('_partial') and
                     (args.unfinished_turn_nudges == -1 or idle_resumes < args.unfinished_turn_nudges))
        if roll_due:
            mode = 'memory_handoff'
        elif handoff:
            mode = 'work_handoff'
        elif open_turn:
            mode = 'continue_open_turn'
        elif (process.returncode == 0 or mode is None or
              (remaining is not None and remaining <= args.resume_backoff_seconds+30)):
            break
        else:
            metadata['provider_recovery'].update(state='waiting', next_attempt=attempt, next_mode=mode)
            write_json(args.output/'controller.json',metadata)
            time.sleep(args.resume_backoff_seconds)
        remaining=(None if metadata['effective_timeout_seconds'] is None else
                   metadata['effective_timeout_seconds']-(time.monotonic()-policy_started_monotonic))
        if remaining is not None and remaining <= (0 if handoff or roll_due or open_turn else 30):
            break
        segment_dir=args.output/'continuations'/str(attempt)
        segment_dir.mkdir(parents=True,exist_ok=False)
        resume_prompt=('Continue the same robot task in the same simulator episode. '
                       'A model service error interrupted the previous turn. '
                       'Use the prior conversation and current RGB tool feedback; continue choosing '
                       'actions yourself, then call finish. Do not restart the task or claim success '
                       'without visual evidence.')
        if mode == 'continue_open_turn':
            resume_prompt = ('The robot episode is still open. Continue the unfinished task from the same '
                             'robot state. When finished, call the robot finish tool.')
        if mode == 'fork':
            resume_prompt += (' A previous tool response may have been lost. Do not replay any pending call. '
                              'First call initialize to read the current RGB; '
                              'initialize does not reset or advance the scene. Then continue from that observation.')
        if roll_due:
            resume_work = ('Compare the returned schedule with what you observe. If it is behind, '
                           'call solve_schedule with the missing progress before resuming work.'
                           if args.actor_solver else 'Use any saved notes and DAG to continue.')
            prompt = ('Continue the same robot task in the existing simulator. Initialize for current views and '
                      'available episode memory. ' + resume_work + '\n' + args.instruction)
            for filename in ('handoff-request.json', 'handoff-due.json'):
                (memory_root / filename).unlink(missing_ok=True)
            resume_project = (adapter.prepare_handoff(project, prompt) if client == 'agy'
                              else replace(project, stdin=prompt))
            resume_project.handoff_request = project.handoff_request
        elif handoff:
            # The native thread is new, but its MCP robot and outstanding DAG are the same.
            resume_project = replace(project, stdin=(
                "Continue the running robot episode after a work handoff. "
                "Initialize returns the current cameras, saved work and outstanding observations. "
                "Resume the selected work, or choose a feasible ready item if the selection is open.\n\n"
                + project.stdin
            ))
        else:
            resume_project=(adapter.prepare_fork(project,thread_id,resume_prompt) if mode == 'fork'
                            else adapter.prepare_resume(project,thread_id,resume_prompt))
        resumed=adapter.run(resume_project,segment_dir,remaining,on_start)
        segment_path=segment_dir/'model_events.jsonl'
        segment_parsed = adapter.parse(segment_path)
        segment_events = segment_parsed.compat
        finish_seen = resumed.finish_received or segment_parsed.formal_finish_observed
        with raw_events.open('ab') as combined,segment_path.open('rb') as segment:
            combined.write(segment.read())
        continued_thread = session_thread_id(segment_parsed.raw_events, client)
        continuations.append({'attempt':attempt,'mode':mode,'parent_thread_id':thread_id,
                              'thread_id':continued_thread or thread_id,
                              'returncode':resumed.returncode,'timed_out':resumed.timed_out,
                              'raw_events':str(segment_path.relative_to(args.output))})
        if roll_due:
            metadata.setdefault('memory_handoffs', []).append(continuations[-1])
        elif handoff:
            metadata.setdefault('work_handoffs', []).append(continuations[-1])
        else:
            metadata['provider_recovery'].update(state='resumed', attempts=[x for x in continuations if x['mode'] not in ('memory_handoff', 'work_handoff', 'continue_open_turn')])
        write_json(args.output/'controller.json',metadata)
        process.returncode=resumed.returncode
        process.timed_out=process.timed_out or resumed.timed_out
        process.policy_finished_at_unix=resumed.policy_finished_at_unix
        process.finish_received=resumed.finish_received
        process.cleanup_reason=resumed.cleanup_reason
        process.duration_seconds=time.monotonic()-policy_started_monotonic
        if roll_due:
            thread_id = continued_thread
        elif handoff:
            if not continued_thread or continued_thread == thread_id:
                metadata['work_handoff_error'] = 'Fresh actor thread did not start'
                break
            thread_id = continued_thread
        elif mode == 'continue_open_turn':
            idle_resumes = 0 if any(t in ('act', 'look') for t in segment_parsed.tools_called) else idle_resumes + 1
            thread_id = continued_thread or thread_id
        elif mode == 'fork':
            fork_count += 1
            if not continued_thread or continued_thread == thread_id:
                metadata['provider_recovery']['state']='fork_identity_unconfirmed'
                write_json(args.output/'controller.json',metadata)
                break
            thread_id = continued_thread
        else:
            resume_count += 1
    if continuations:
        metadata['session_continuations'] = continuations
    recovery_attempts = [x for x in continuations if x['mode'] not in ('memory_handoff', 'work_handoff', 'continue_open_turn')]
    if recovery_attempts:
        metadata['rate_limit_continuations']=recovery_attempts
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
                    client_cleanup_status='forced_after_finish' if process.cleanup_reason else 'normal_exit',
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
