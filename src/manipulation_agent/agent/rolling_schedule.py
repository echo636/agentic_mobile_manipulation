"""Local rolling work scheduler ported from the Minecraft actor-solver."""
from contextlib import contextmanager
import fcntl
import json
import math

from ..records import write_json
from ..runtime.elapsed_clock import elapsed_seconds
from .advisor_ordering import COST_MODEL, NONNEGATIVE, SECONDS, STRING, array, label, obj, simulate_orders
from .schedule_times import bounds
from . import schedule_clock_review, schedule_execution

GUIDANCE = """After initialize, call solve_schedule using the current revision and version 0, or resume the schedule returned by initialize. Give one work row per remaining milestone with its id and entry zone. Estimate active_s in robot seconds from the actions and movement within that milestone. Start with a rounded estimate or a plausible {min_s,max_s} range, even before measuring. Estimate travel between milestones separately using default_transfer_s or directional transfers. Use null only when even a rough estimate has no basis. In evidence distinguish estimates from measured times.
Use after for a required completed result. Put a parent also in after_active when only starting it is required. Use passive_s for unattended time and resource for an occupied tool or site. A timing estimate helps decide when to check progress; confirm completion from observations. Use a shared zone label only for places you can identify.
Use next_work or order to choose work. If ranking is unresolved, choose among first_choices from the current view. Use robot tools for the steps within that milestone.
When an observation confirms a milestone, record its id in finished before starting the next one. At process start, report it in running. If you are unsure which milestone is running, set identity_pending=true on that id. Inspect the item or continue independent work. Confirm the same id with identity_pending=false, or move the run with running=[{from_id: old_id, id: correct_id}]. Revise affected pending dependencies in the same call. The old milestone returns to pending unless you withdraw it. Omit timing to keep the timer. Use total_s for a revised duration from the first report at start, or remaining_s for time left now.
If work is blocked, you switch objectives, or a new observation changes the order, call solve_schedule from your current zone and describe the change in evidence. Use elapsed robot time from comparable actions or trips to refine estimates at the next update. Use the latest observation revision and saved schedule version; work=[] keeps all work rows. Send revised pending rows when their work, dependencies or timing change."""


work_fields = {**COST_MODEL['properties']['work']['items']['properties'],
               'active_s': {**SECONDS, 'description': 'Estimated robot seconds for work within this milestone. Use a rounded value or a plausible range.'},
               'after': array(STRING),
               'conditions': array(obj(name=STRING, value=STRING))}
running_item = dict(type='object', required=['id'], additionalProperties=False, properties={
    'id': {**STRING, 'description': 'Work id to credit for this process.'},
    'from_id': {**STRING, 'description': 'Move the existing run and its timer from this old work id to id. The old work is pending again unless withdrawn. Supply any new work row and dependency edits in the same call.'},
    'identity_pending': {'type': 'boolean', 'description': 'True to hold dependent work until identification. False to confirm. Moving to a new id confirms that id unless set true again.'},
    'remaining_s': {**SECONDS, 'description': 'Estimated time left at this observation. Omit both times to keep an existing timer.'},
    'total_s': {**SECONDS, 'description': 'Duration since first reporting the process at start. The clock deducts elapsed time. Use remaining_s when first reporting an already-running process.'},
    'resource': {'type': ['string','null'], 'description': 'Occupied resource. Omit to keep the existing resource or use the work row at start.'},
})
TOOL = dict(name='solve_schedule', description=(
    'Order your remaining work on the local CPU. This call uses no advisor or robot action. '
    'Supply the current zone, a timing basis, and one row per work item initially. '
    'To record progress, send finished or running with work=[] to keep the existing rows. '
    'For unclear identity set running[].identity_pending. Use running[].from_id to correct the work id of the same run without restarting it. '
    'A missing exit means the entry zone; omitted dependencies are empty, passive time is zero '
    'and resource is unrestricted. Estimate inter-zone travel with default_transfer_s or transfers.'),
    inputSchema=dict(type='object', additionalProperties=False,
        properties={**COST_MODEL['properties'], 'version': NONNEGATIVE, 'revision': NONNEGATIVE,
                    'facts': array(obj(name=STRING, value=STRING)), 'finished': array(STRING), 'withdraw': array(STRING),
                    'running': array(running_item),
                    'work':array(dict(type='object', properties=work_fields,
                    required=['id','entry','active_s'], additionalProperties=False))},
        required=['revision','version','start_zone','evidence','work']),
    annotations=dict(readOnlyHint=False, destructiveHint=False, openWorldHint=False))


def solve(arguments, *, running=None, signed_ready=None, shared_factor_tenths=None):
    rows = arguments['work']
    pending = {row['id']:set(row.get('after', ())) for row in rows}
    if len(pending) != len(rows):
        raise ValueError('Work ids must be unique')
    for key, parents in pending.items():
        if not key.strip() or not parents <= (pending.keys() | (running or {}).keys()):
            raise ValueError('Use nonempty work ids and existing parent ids')
    # Seed the search with one legal order, including dependencies already in flight.
    seed = []
    done = set(running or ())
    while pending:
        key = next((key for key, parents in pending.items() if parents <= done), None)
        if key is None:
            raise ValueError('The work graph contains a cycle')
        seed.append(key)
        done.add(key)
        del pending[key]
    if signed_ready is not None:
        from .schedule_dispatch import dispatch, known_prefix
        result = dispatch(arguments, running or {}, signed_ready=signed_ready, consider_delays=True,
                          shared_factor_tenths=shared_factor_tenths)
        if result is not None:
            return result
        if any('resume' in row for row in [*rows, *arguments.get('deferred', ())]):
            return dict(ok=True, status='return_timing_unresolved', order=None,
                        **known_prefix(arguments, running or {}, signed_ready,
                                       shared_factor_tenths=shared_factor_tenths))
    work = [dict(id=r['id'], entry=r['entry'], exit=r.get('exit',r['entry']),
                 active_s=r['active_s'], passive_s=r.get('passive_s',0), resource=r.get('resource'),
                 after_active=r.get('after_active',[]), basis=r.get('basis',arguments['evidence'])) for r in rows]
    model = dict(start_zone=arguments['start_zone'], evidence=arguments['evidence'], work=work,
                 default_transfer_s=arguments.get('default_transfer_s'), transfers=arguments.get('transfers',[]))
    comparison = simulate_orders(dict(nodes=[dict(id=r['id'],after=r.get('after',[])) for r in rows],
                                      next=seed,cost_model=model), running=running)
    candidate = comparison.get('solver')
    receipt = dict(ok=True,status=comparison['status'],order=candidate['order'] if candidate else None)
    if candidate:
        receipt['estimated_s'] = candidate['estimated_s']
        if 'finish_time' in candidate:
            receipt['finish_time'] = candidate['finish_time']
    elif seed:
        receipt['feasible_order'] = seed
    else:
        receipt['order'] = []
    for key in ('time_parameters','unresolved_comparison'):
        if comparison.get(key):
            receipt[key] = comparison[key]
    return receipt


def residual(value, elapsed):
    low, high = bounds(value)
    if high is not None and low == high:
        return max(0, low-elapsed)
    if value is None:
        return None
    return dict(min_s=max(0, low-elapsed), max_s=None if high is None else max(0, high-elapsed))


def running_update(item, previous, row, clock, proof):
    if 'remaining_s' in item and 'total_s' in item:
        raise ValueError('Use either total_s since first registration or remaining_s from now.')
    if previous is None:
        if 'remaining_s' not in item and 'total_s' not in item:
            raise ValueError('Supply remaining_s or total_s when first reporting a running process.')
        updated = dict(started_clock=clock, resource=row.get('resource'))
    else:
        updated = previous.copy()
    if 'total_s' in item:
        # Older ledgers stored only the last remaining-time estimate's clock.
        if previous is not None and (updated.get('started_clock') is None or clock is None):
            raise ValueError('The start or current robot clock is unavailable. Supply remaining_s from now.')
        duration = item['total_s']
        bounds(duration)
        updated.update(clock=updated['started_clock'], remaining_s=duration)
    elif 'remaining_s' in item:
        duration = item['remaining_s']
        bounds(duration)
        updated.update(clock=clock, remaining_s=duration)
    if 'resource' in item:
        updated['resource'] = item['resource']
    if 'from_id' in item or 'identity_pending' in item:
        updated['identity_pending'] = item.get('identity_pending', False)
    updated.update(id=item['id'], **proof)
    return updated


class ScheduleLedger:
    def __init__(self, folder, *, clock_review=False, execution_review=False):
        self.execution_review = execution_review
        self.clock_review = clock_review or execution_review
        self.folder = folder
        self.path = folder/'schedule_state.json'
        self.observation = folder/'schedule_observation.json'

    @contextmanager
    def locked(self):
        with (self.folder/'schedule.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def observe(self, body, *, primitive=None):
        revision = (body.get('observation') or {}).get('revision')
        if type(revision) != int:
            return
        clock = elapsed_seconds(body.get('elapsed_robot_seconds'))
        with self.locked():
            previous = {}
            if self.observation.exists():
                previous = json.loads(self.observation.read_text())
                if previous['revision'] > revision:
                    return
                if previous['revision'] == revision and clock is None:
                    clock = previous['clock']
            observation = dict(revision=revision, clock=clock)
            if self.clock_review:
                edge = schedule_clock_review.switch_revision(body, previous, revision)
                if edge is not None:
                    observation['switch_revision'] = edge
                if self.execution_review:
                    schedule_execution.remember_activation(previous, observation)
                    schedule_execution.remember_interval(previous, observation, primitive)
                if self.path.exists():
                    state = json.loads(self.path.read_text())
                    if review := schedule_clock_review.review(state, clock):
                        body['schedule_clock'] = review
                    if self.execution_review:
                        body['schedule_review'] = schedule_execution.review(state, observation)
            write_json(self.observation, observation)

    def current(self):
        if not self.path.exists():
            return None
        state = json.loads(self.path.read_text())
        receipt = state['receipt']
        if self.clock_review:
            obs = json.loads(self.observation.read_text()) if self.observation.exists() else {'clock': None}
            if review := schedule_clock_review.review(state, obs['clock']):
                receipt['schedule_clock'] = review
            if self.execution_review:
                receipt['schedule_review'] = schedule_execution.review(state, obs)
                # A reconnect must not label an old remaining-time estimate as live.
                for key, item in state['running'].items():
                    if obs['clock'] is not None and item['clock'] is not None:
                        if obs['clock'] >= item['clock']:
                            age = schedule_clock_review.whole_elapsed(
                                item['clock'], obs['clock'], item['remaining_s'])
                            receipt['running'][key]['remaining_s'] = residual(item['remaining_s'], age)
        return receipt

    def apply(self, args):
        with self.locked():
            state = json.loads(self.path.read_text()) if self.path.exists() else dict(
                version=0, work={}, facts={}, finished={}, running={}, transfers=[], default_transfer_s=None)
            if not self.observation.exists():
                raise ValueError('Initialize to obtain a public observation first')
            obs = json.loads(self.observation.read_text())
            if args['revision'] != obs['revision'] or args['version'] != state['version']:
                return dict(ok=False, error='Use the current observation and schedule version.',
                            revision=obs['revision'], version=state['version'],
                            latest=self.current() if self.execution_review else state.get('receipt'))
            if not state['version'] and not args['work']:
                raise ValueError('Supply an opening work graph')
            if self.execution_review:
                args = schedule_execution.prepare(state, args, obs)
            previous_running = set(state['running']) if self.clock_review else None
            receipt = self.update(state, args, obs, execution_review=self.execution_review)
            # Store only the solve response. Stopwatch readings are per observation.
            state['receipt'] = receipt.copy()
            if self.clock_review:
                schedule_clock_review.update_starts(state, args, obs, previous_running)
                if self.execution_review:
                    state['planned_clock'] = obs['clock']
                    for item in args.get('running', ()):
                        if 'switch_revision' in item:
                            state['switch_starts'][item['id']] = obs['latest_activation']
                            state['last_bound_switch'] = item['switch_revision']
                if review := schedule_clock_review.review(state, obs['clock']):
                    receipt['schedule_clock'] = review
                if self.execution_review:
                    receipt['schedule_review'] = schedule_execution.review(state, obs)
            else:
                state.pop('switch_starts', None)
                state.pop('last_bound_switch', None)
            write_json(self.path, state)
            return receipt

    @staticmethod
    def update(state, args, obs, *, execution_review=False):
        proof = dict(revision=obs['revision'], evidence=label(args['evidence']))
        work, finished, running = (state[k] for k in ('work','finished','running'))
        rows = args['work']
        if len({r['id'] for r in rows}) != len(rows):
            raise ValueError('Duplicate work id')
        updates = args.get('running', [])
        targets = {item['id'] for item in updates}
        if len(targets) != len(updates):
            raise ValueError('Supply one running update per work id.')
        # Move only the in-flight observation. Dependencies continue to refer to the
        # logical work ids, so a later result is credited to the correct successors.
        moved = {}
        for item in updates:
            if 'from_id' in item:
                source, target = item['from_id'], item['id']
                if source not in running or source in targets or target in running or target in finished:
                    raise ValueError('from_id must be a distinct running id and the destination must be pending or new.')
                moved[target] = running.pop(source)
        for row in rows:
            key = label(row['id'])
            if key in running:
                raise ValueError('Use running to update timing or identity, or from_id to move the run: '+key)
            if key in finished:
                raise ValueError('Only pending work can be replaced: '+key)
            work[key] = row
        for key in args.get('withdraw', []):
            if key in running:
                raise ValueError('To withdraw running work, first move its run with running[].from_id in the same call: '+key)
            if key not in work or key in finished:
                raise ValueError('Can only withdraw a pending work item: '+key)
            del work[key]
        for fact in args.get('facts', []):
            state['facts'][label(fact['name'])] = dict(value=label(fact['value']), **proof)
        for item in updates:
            key = item['id']
            if key not in work or key in finished:
                raise ValueError('In-flight work must be known and unfinished: '+key)
            previous_run = moved.get(key, running.get(key))
            if previous_run is None and key in args.get('finished', []):
                raise ValueError('A newly reported run cannot also be finished in the same update: '+key)
            running[key] = running_update(item, previous_run, work[key], obs['clock'], proof)
            if execution_review and 'switch_revision' in item:
                start = obs['latest_activation']['clock']
                running[key]['started_clock'] = start
                if 'total_s' in item:
                    running[key]['clock'] = start
        for key in args.get('finished', []):
            if key not in work:
                raise ValueError('Unknown completed work: '+key)
            if running.get(key, {}).get('identity_pending'):
                raise ValueError('Confirm the running identity before finishing this work: '+key)
            completion = proof.copy()
            if execution_review and key in running:
                run = running[key]
                lo, hi = bounds(run['remaining_s'])
                if lo == hi and run['clock'] is not None:
                    completion['ready_clock'] = run['clock'] + lo
            finished.setdefault(key, completion)
            running.pop(key,None)
        pending = {k:r for k,r in work.items() if k not in finished and k not in running}
        unidentified = {key for key, item in running.items() if item.get('identity_pending')}
        blocked = set()
        for key, row in pending.items():
            parents = set(row.get('after', []))
            if not parents <= work.keys() or not set(row.get('after_active', [])) <= parents:
                raise ValueError('Invalid parent reference in '+key)
            if parents & unidentified or any(state['facts'].get(c['name'],{}).get('value') != c['value'] for c in row.get('conditions',[])):
                blocked.add(key)
        while True:
            count = len(blocked)
            blocked.update(k for k,r in pending.items() if blocked.intersection(r.get('after',[])))
            if len(blocked) == count:
                break
        active = []
        for key, row in pending.items():
            if key not in blocked:
                active.append({**row, **{field:[p for p in row.get(field,[]) if p not in finished]
                                        for field in ('after','after_active')}})
        underway = {}
        for key, item in running.items():
            elapsed = 0
            if obs['clock'] is not None and item['clock'] is not None:
                if execution_review and obs['clock'] >= item['clock']:
                    elapsed = schedule_clock_review.whole_elapsed(
                        item['clock'], obs['clock'], item['remaining_s'])
                else:
                    elapsed = max(0, math.floor(round(obs['clock'] - item['clock'], 1)))
            underway[key] = dict(resource=item['resource'], remaining_s=residual(item['remaining_s'], elapsed))
            if key in unidentified:
                underway[key]['identity_pending'] = True
        for field in ('transfers','default_transfer_s'):
            if field in args:
                state[field] = args[field]
        signed = schedule_execution.projected_ready(state, obs['clock']) if execution_review else None
        resources = {k: r.get('resource') for k, r in work.items()} if execution_review else {}
        receipt = solve(dict(start_zone=args['start_zone'], evidence=args['evidence'], work=active,
                             running_deadlines=(schedule_execution.running_deadlines(state, obs['clock'])
                                                if execution_review else {}),
                             resources=resources, deferred=[pending[k] for k in sorted(blocked)],
                             transfers=state['transfers'], default_transfer_s=state['default_transfer_s']),
                        running=underway, signed_ready=signed,
                        shared_factor_tenths=(schedule_execution.slowdown_tenths(state)
                                              if execution_review else None))
        details = receipt.get('dispatch') or receipt.get('prefix_dispatch') or {}
        if execution_review and 'delay_check' in details:
            details['delay_check'].update(
                matched_samples=len(state.get('elapsed_ratios', [])),
                basis='Median elapsed/forecast of matching first visits without waits, with two 2x prior samples.')
        previous = state.get('receipt',{})
        previous_next = previous.get('next_work', [])
        next_work = (receipt.get('order') or [])[:1]
        if active and receipt.get('order') is None and receipt['status'] != 'review_resource_dependencies':
            # The topological seed follows submission order and has no cost advantage.
            # Expose only legal possible starts; in-flight dependencies may imply a wait.
            choices = []
            held = {}
            if execution_review:
                for visit in pending.values():
                    source = visit.get('resume')
                    if source in finished or source in underway:
                        resource = underway.get(source, work[source]).get('resource')
                        if resource:
                            held[resource] = visit['id']
            for row in sorted(active, key=lambda item:item['id']):
                parents = set(row.get('after', []))
                if held.get(row.get('resource'), row['id']) != row['id']:
                    continue
                if parents <= underway.keys():
                    choices.append(dict(id=row['id'],entry=row['entry'],
                                        wait_for_result=sorted(parents-set(row.get('after_active', [])))))
            receipt['first_choices'] = choices
            if receipt.get('planned_prefix'):
                next_work = receipt['planned_prefix'][:1]
            elif len(choices) == 1:
                next_work = [choices[0]['id']]
        state['version'] += 1
        state.update(start_zone=args['start_zone'], **proof)
        return dict(**receipt, version=state['version'], revision=obs['revision'], next_work=next_work,
                    previous_next=previous_next, finished=list(finished), running=underway,
                    conditional_wait=sorted(blocked))
