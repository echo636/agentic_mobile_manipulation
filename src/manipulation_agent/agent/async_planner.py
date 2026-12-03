"""Run the advisor request off the robot tool path; the MCP server owns all DAG writes."""
import asyncio
import threading
import time

from .planning_subagent import ACTOR_INSTRUCTION as SYNC_INSTRUCTION
from ..records import now

ACTOR_INSTRUCTION = SYNC_INSTRUCTION.replace(
    'After initialize, use plan_task for a remaining-work DAG, then update_plan to select the work you will execute.',
    'After initialize, request the remaining-work DAG with plan_task. The advisor works in the background. '
    'Continue useful work from your task and current cameras; its answer comes with a subsequent tool reply. '
    'When the DAG arrives, reconcile actions since its source observation and select your next work with update_plan.')


def describe_tool(spec):
    if spec['name'] == 'plan_task':
        return {**spec, 'description': spec['description'] + ' Returns immediately. While a request is pending, asking again after a DAG edit queues a fresh consultation.'}
    if spec['name'] == 'update_plan':
        return {**spec, 'description': spec['description'] + ' While the first consultation runs, you may create nodes and record progress in the same update.'}
    return spec


class AsyncPlanner:
    def __init__(self, planner):
        self.planner = planner
        self.ticket = None
        self.task = None
        self.cancel = threading.Event()
        self.opening_requested = False
        self.closed = False
        self.followup = None

    def _request(self, ticket):
        # The worker receives only the frozen provider payload. It cannot change the graph or command the robot.
        request = self.planner.request
        try:
            cancellable = getattr(request, 'request_cancellable', None)
            answer = cancellable(ticket.payload, self.cancel) if cancellable else request(ticket.payload)
            return answer, None, time.monotonic()
        except Exception as exc:
            return None, exc, time.monotonic()

    def submit(self, progress):
        if self.closed:
            return {'ok': False, 'status': 'closed'}
        if self.task is not None and self.planner.plan is not self.ticket.source_plan:
            # Polls of the same DAG must not displace the actor's reason for replanning.
            if self.followup is None or self.followup[0] is not self.planner.plan:
                self.followup = (self.planner.plan, progress)
            return {'ok': True, 'status': 'queued', 'call_id': self.ticket.call_id,
                    'message': 'Your updated DAG and latest observation will be used when the current consultation finishes.'}
        if self.task is None:
            ticket = self.planner.prepare_consultation(progress)
            if isinstance(ticket, dict):
                return ticket
            self.ticket = ticket
            self.task = asyncio.create_task(asyncio.to_thread(self._request, ticket))
            self.opening_requested = True
        return {'ok': True, 'status': 'pending', 'call_id': self.ticket.call_id,
                'source_revision': self.ticket.revision,
                'message': 'Continue useful work from current observations. The DAG will arrive on a tool reply.'}

    def opening_work_allowed(self):
        return self.opening_requested and self.planner.plan is None and not self.closed

    def note_motor_dispatch(self, tool):
        if self.task is not None and not self.task.done():
            self.planner.events.append({'at': now(), 'kind': 'action_dispatched_during_consultation',
                'call_id': self.ticket.call_id, 'tool': tool,
                'revision': (self.planner.observation or {}).get('revision')})

    def collect(self):
        if self.closed or self.task is None or not self.task.done():
            return None
        ticket = self.ticket
        response, error, finished = self.task.result()
        self.task = self.ticket = None
        actions = self.planner.feedback_count - ticket.feedback_count
        latency = finished - ticket.started
        if error is None:
            result = self.planner.install_consultation(ticket, response, latency)
        else:
            result = self.planner.consultation_error(ticket, error)
        status = result.get('status') or ('ready' if result['ok'] else 'failed')
        metadata = {'status': status, 'call_id': ticket.call_id, 'source_revision': ticket.revision,
                    'current_revision': (self.planner.observation or {}).get('revision'),
                    'actions_since_request': actions}
        self.planner.events.append({'at': now(), 'kind': 'async_plan_delivered', **metadata,
            'provider_seconds': latency, 'delivery_lag_seconds': time.monotonic() - finished})
        if self.followup is not None:
            _, progress = self.followup
            self.followup = None
            metadata['followup'] = self.submit(progress)
        return {**metadata, 'result': result}

    def close(self):
        if not self.closed:
            self.closed = True
            self.cancel.set()
            if self.ticket:
                self.planner.events.append({'at': now(), 'kind': 'async_plan_closed_without_delivery',
                    'call_id': self.ticket.call_id})
