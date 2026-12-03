"""Episode-local scheduling state derived from actor-visible observations and edits."""
from contextlib import contextmanager
import fcntl
import json
import math

from advisor_ordering import NONNEGATIVE, SECONDS, STRING, array, label, obj
from schedule_times import bounds
from manipulation_agent.records import write_json


def schedule_guidance(policy):
    if not policy:
        return ''
    common = """
After initialize, submit an opening solve_schedule for the whole public work order before
moving, using revision from the latest image and version 0. Use coarse milestones and
stable ids. Uncertain times can be null. Conditions let a row depend on a named fact
matching a value. Record a provisional assumption explicitly in evidence. The long-term
objective and physical verification still govern your actions. An input receipt alone
does not verify a result. You can act on a better observation immediately. If a comparison is
unresolved, first_choices lists possible starts and what they depend on. Use current visual
evidence to choose among them or refine the graph; feasible_order is only one legal example.
"""
    if policy == 'initial':
        return common + 'The solver will retain this opening estimate for reference throughout the episode.\n'
    return common + """
Keep the schedule current when a new public observation changes which work is feasible,
which route pays off, or what is still owed. Call solve_schedule then, with the latest
image revision, last returned version, current zone and evidence for the change. Send
only changed work rows or facts, confirmed finished ids, and already running processes
with their observed remaining time and resource. Use work=[] for an update with no new
rows. Mark completed milestones from evidence, and use facts for conditions that can
change again. Inspect the next feasible work and choose how to execute it. Ordinary
movement between decision points needs no solver call.
"""


def extend_spec(spec):
    schema = spec['inputSchema']
    props = schema['properties']
    props.update(version=NONNEGATIVE, revision=NONNEGATIVE,
                 facts=array(obj(name=STRING, value=STRING)),
                 finished=array(STRING), withdraw=array(STRING),
                 running=array(obj(id=STRING, remaining_s=SECONDS, resource={'type':['string','null']})))
    props['work']['items']['properties']['conditions'] = array(obj(name=STRING, value=STRING))
    schema['required'].extend(['version','revision'])
    spec['description'] += (' Keep stable ids. work upserts complete rows. facts replaces named live values,'
                            ' finished records verified milestones, withdraw removes superseded pending rows.'
                            ' running describes already launched background work. All edits share evidence.')
    spec['annotations']['readOnlyHint'] = False


def residual(value, elapsed):
    low, high = bounds(value)
    if high is not None and low == high:
        return max(0, low-elapsed)
    if value is None:
        return None
    return dict(min_s=max(0, low-elapsed), max_s=None if high is None else max(0, high-elapsed))


class ScheduleLedger:
    def __init__(self, folder, policy):
        self.folder, self.policy = folder, policy
        self.path = folder/'schedule_state.json'
        self.observation = folder/'schedule_observation.json'

    @contextmanager
    def locked(self):
        with (self.folder/'schedule.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def observe(self, reply):
        for part in reply.content:
            if part.type != 'text' or not part.text.startswith('{'):
                continue
            body = json.loads(part.text)
            obs = body.get('observation') or {}
            revision = obs.get('revision')
            if type(revision) != int:
                continue
            clock = (body.get('player') or {}).get('game_seconds')
            if clock is None and isinstance((body.get('game_ticks') or {}).get('elapsed'),int):
                clock = body['game_ticks']['elapsed']/20
            if clock is None:
                clock = (obs.get('capture') or {}).get('sim_time_seconds')
            with self.locked():
                if self.observation.exists():
                    previous = json.loads(self.observation.read_text())
                    if previous['revision'] > revision:
                        return
                    if previous['revision'] == revision and clock is None:
                        clock = previous['clock']
                write_json(self.observation, dict(revision=revision, clock=clock))
            return

    def apply(self, args, solve):
        with self.locked():
            state = json.loads(self.path.read_text()) if self.path.exists() else dict(
                version=0, work={}, facts={}, finished={}, running={}, transfers=[], default_transfer_s=None)
            if not self.observation.exists():
                raise ValueError('Initialize to obtain a public observation first')
            obs = json.loads(self.observation.read_text())
            if state['version'] and self.policy == 'initial':
                return dict(ok=True, status='opening_schedule', version=state['version'],
                            revision=obs['revision'], opening=state['receipt'])
            if args['revision'] != obs['revision'] or args['version'] != state['version']:
                return dict(ok=False, error='Use the current observation and schedule version.',
                            revision=obs['revision'], version=state['version'], latest=state.get('receipt'))
            if not state['version'] and not args['work']:
                raise ValueError('Supply an opening work graph')
            receipt = self.update(state, args, obs, solve)
            state['receipt'] = receipt
            write_json(self.path, state)
            return receipt

    @staticmethod
    def update(state, args, obs, solve):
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
