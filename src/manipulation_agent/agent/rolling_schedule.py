"""Local rolling work scheduler ported from the Minecraft actor-solver."""
from contextlib import contextmanager
import fcntl
import json
import math

from ..records import write_json
from ..runtime.elapsed_clock import elapsed_seconds
from .advisor_ordering import COST_MODEL, NONNEGATIVE, SECONDS, STRING, array, label, obj, simulate_orders
from .schedule_times import bounds

GUIDANCE = """After initialize, call solve_schedule using the current revision and version 0, or resume the schedule returned by initialize. Give one work row per remaining milestone with its id and entry zone. Estimate active_s in robot seconds from the actions and movement within that milestone. Start with a rounded estimate or a plausible {min_s,max_s} range, even before measuring. Estimate travel between milestones separately using default_transfer_s or directional transfers. Use null only when even a rough estimate has no basis. In evidence distinguish estimates from measured times.
Use after for a required completed result. Put a parent also in after_active when only starting it is required. Use passive_s for unattended time and resource for an occupied tool or site. A timing estimate helps decide when to check progress; confirm completion from observations. Use a shared zone label only for places you can identify.
Use next_work or order to choose work. If ranking is unresolved, choose among first_choices from the current view. Use robot tools for the steps within that milestone.
Keep the work graph current as you go. When a public observation confirms a milestone, call solve_schedule with its id in finished before starting the next one. When a process starts, report it in running. If work is blocked, you switch objectives, or a new observation changes the order, call solve_schedule from your current zone and describe the change in evidence. Use elapsed robot time from comparable actions or trips to refine estimates at the next update. Use the latest observation revision and saved schedule version; work=[] keeps all work rows. Send revised rows when their work, dependencies or timing change. Leave uncertain outcomes pending."""


work_fields = {**COST_MODEL['properties']['work']['items']['properties'],
               'active_s': {**SECONDS, 'description': 'Estimated robot seconds for work within this milestone. Use a rounded value or a plausible range.'},
               'after': array(STRING),
               'conditions': array(obj(name=STRING, value=STRING))}
TOOL = dict(name='solve_schedule', description=(
    'Order your remaining work on the local CPU. This call uses no advisor or robot action. '
    'Supply the current zone, a timing basis, and one row per work item initially. '
    'To record progress, send finished or running with work=[] to keep the existing rows. '
    'A missing exit means the entry zone; omitted dependencies are empty, passive time is zero '
    'and resource is unrestricted. Estimate inter-zone travel with default_transfer_s or transfers.'),
    inputSchema=dict(type='object', additionalProperties=False,
        properties={**COST_MODEL['properties'], 'version': NONNEGATIVE, 'revision': NONNEGATIVE,
                    'facts': array(obj(name=STRING, value=STRING)), 'finished': array(STRING), 'withdraw': array(STRING),
                    'running': array(obj(id=STRING, remaining_s=SECONDS, resource={'type':['string','null']})),
                    'work':array(dict(type='object', properties=work_fields,
                    required=['id','entry','active_s'], additionalProperties=False))},
        required=['revision','version','start_zone','evidence','work']),
    annotations=dict(readOnlyHint=False, destructiveHint=False, openWorldHint=False))


def solve(arguments, *, running=None):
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


class ScheduleLedger:
    def __init__(self, folder):
        self.folder = folder
        self.path = folder/'schedule_state.json'
        self.observation = folder/'schedule_observation.json'

    @contextmanager
    def locked(self):
        with (self.folder/'schedule.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def observe(self, body):
        revision = (body.get('observation') or {}).get('revision')
        if type(revision) != int:
            return
        clock = elapsed_seconds(body.get('elapsed_robot_seconds'))
        with self.locked():
            if self.observation.exists():
                previous = json.loads(self.observation.read_text())
                if previous['revision'] > revision:
                    return
                if previous['revision'] == revision and clock is None:
                    clock = previous['clock']
            write_json(self.observation, dict(revision=revision, clock=clock))

    def current(self):
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text())['receipt']

    def apply(self, args):
        with self.locked():
            state = json.loads(self.path.read_text()) if self.path.exists() else dict(
                version=0, work={}, facts={}, finished={}, running={}, transfers=[], default_transfer_s=None)
            if not self.observation.exists():
                raise ValueError('Initialize to obtain a public observation first')
            obs = json.loads(self.observation.read_text())
            if args['revision'] != obs['revision'] or args['version'] != state['version']:
                return dict(ok=False, error='Use the current observation and schedule version.',
                            revision=obs['revision'], version=state['version'], latest=state.get('receipt'))
            if not state['version'] and not args['work']:
                raise ValueError('Supply an opening work graph')
            receipt = self.update(state, args, obs)
            state['receipt'] = receipt
            write_json(self.path, state)
            return receipt

    @staticmethod
    def update(state, args, obs):
        proof = dict(revision=obs['revision'], evidence=label(args['evidence']))
        work, finished, running = (state[k] for k in ('work','finished','running'))
        rows = args['work']
        if len({r['id'] for r in rows}) != len(rows):
            raise ValueError('Duplicate work id')
        for row in rows:
            key = label(row['id'])
            if key in finished or key in running:
                raise ValueError('Only pending work can be replaced: '+key)
            work[key] = row
        for key in args.get('withdraw', []):
            if key not in work or key in finished or key in running:
                raise ValueError('Can only withdraw a pending work item: '+key)
            del work[key]
        for fact in args.get('facts', []):
            state['facts'][label(fact['name'])] = dict(value=label(fact['value']), **proof)
        for key in args.get('finished', []):
            if key not in work:
                raise ValueError('Unknown completed work: '+key)
            finished.setdefault(key, proof)
            running.pop(key,None)
        for item in args.get('running', []):
            key = item['id']
            if key not in work or key in finished:
                raise ValueError('In-flight work must be known and unfinished: '+key)
            bounds(item['remaining_s'])
            running[key] = dict(**item, clock=obs['clock'], **proof)
        pending = {k:r for k,r in work.items() if k not in finished and k not in running}
        blocked = set()
        for key, row in pending.items():
            parents = set(row.get('after', []))
            if not parents <= work.keys() or not set(row.get('after_active', [])) <= parents:
                raise ValueError('Invalid parent reference in '+key)
            if any(state['facts'].get(c['name'],{}).get('value') != c['value'] for c in row.get('conditions',[])):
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
                elapsed = max(0, math.floor(obs['clock']-item['clock']))
            underway[key] = dict(resource=item['resource'], remaining_s=residual(item['remaining_s'], elapsed))
        for field in ('transfers','default_transfer_s'):
            if field in args:
                state[field] = args[field]
        receipt = solve(dict(start_zone=args['start_zone'], evidence=args['evidence'], work=active,
                             transfers=state['transfers'], default_transfer_s=state['default_transfer_s']), running=underway)
        previous = state.get('receipt',{})
        previous_next = previous.get('next_work', [])
        next_work = (receipt.get('order') or [])[:1]
        if active and receipt.get('order') is None:
            # The topological seed follows submission order and has no cost advantage.
            # Expose only legal possible starts; in-flight dependencies may imply a wait.
            choices = []
            for row in sorted(active, key=lambda item:item['id']):
                parents = set(row.get('after', []))
                if parents <= underway.keys():
                    choices.append(dict(id=row['id'],entry=row['entry'],
                                        wait_for_result=sorted(parents-set(row.get('after_active', [])))))
            receipt['first_choices'] = choices
            if len(choices) == 1:
                next_work = [choices[0]['id']]
        state['version'] += 1
        state.update(start_zone=args['start_zone'], **proof)
        return dict(**receipt, version=state['version'], revision=obs['revision'], next_work=next_work,
                    previous_next=previous_next, finished=list(finished), running=underway,
                    conditional_wait=sorted(blocked))
