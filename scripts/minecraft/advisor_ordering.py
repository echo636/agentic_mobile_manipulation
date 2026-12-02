"""Compare two orderings on one public, advisor-authored single-actor scheduling model."""
from copy import deepcopy
import hashlib
import json
import time


def obj(**fields):
    return dict(type='object', properties=fields, required=list(fields), additionalProperties=False)


def array(item):
    return dict(type='array', items=item)


STRING = {'type': 'string'}
SECONDS = {'type': ['integer', 'null'], 'minimum': 0}
COST_MODEL = obj(
    start_zone=STRING, default_transfer_s=SECONDS, evidence=STRING,
    transfers=array(obj(origin=STRING, destination=STRING, seconds=SECONDS)),
    work=array(obj(id=STRING, entry=STRING, exit=STRING, active_s=SECONDS, passive_s=SECONDS,
                   after_active=array(STRING),
                   resource={'type': ['string', 'null']}, basis=STRING)),
)
INSTRUCTION = """
For this scheduling experiment, give your own efficient complete topological order in next.
Build a reusable cost_model for the same work from the public input. Changing next must
never change an operation's duration or what physically enables it. Only include an after
edge if the child could not achieve its stated outcome without its parent. An efficient
preference belongs solely in next. Record the full unattended duration on the work that
triggers it. A residual duration is appropriate only for a process already underway at the
observed snapshot; never subtract time that a proposed future sequence might cover.
Use integer seconds for estimates and null when a duration or transfer cannot be estimated.
Record the public basis and assumptions, distinguishing observed timings from rough estimates.
Name coarse zones by visible landmarks or explicit hypotheses; start_zone is the current zone.
Each work item uses the one actor for active_s seconds, including internal motion from entry to
exit, then can run unattended for passive_s seconds (zero if none). An after prerequisite
normally requires the parent's result, including passive time. List a parent in after_active
(a subset of after) only when its active phase must have occurred but its result need not be
ready. Work already feasible at the snapshot needs no edge to a future launch. A non-null resource
names an exclusive site or tool locked for this item's active and passive duration. Reuse its name
for conflicting work. For unobserved occupancy or already running processes, state assumptions.
Travel between work items is separate from active_s. Transfers are directional overrides to
default_transfer_s; staying in the same zone costs zero. Never present a location guess as a fact.
Keep speculative estimates in cost_model, not in factual memory or actor instructions.
"""


def seconds(value):
    if type(value) is not int or value < 0:
        raise ValueError('unknown or invalid duration')
    return value


def label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('empty label or evidence')
    return value


def simulate_orders(plan, *, budget=40_000):
    """Branch and bound over legal orders; compare integers without timing tolerances."""
    order = plan['next']
    nodes = {node['id']: set(node['after']) for node in plan['nodes']}
    if len(nodes) != len(plan['nodes']) or len(order) != len(nodes) or set(order) != nodes.keys():
        raise ValueError('next must cover every unique work id')
    seen = set()
    choices = []
    for key in order:
        if not nodes[key] <= seen:
            raise ValueError('model order violates a prerequisite')
        ready = [k for k in order if k not in seen and nodes[k] <= seen]
        if len(ready) > 1:
            choices.append(dict(selected=key, available=ready))
        seen.add(key)
    if not order:
        return {'status': 'empty', 'chosen_order': []}
    model = plan['cost_model']
    work = {row['id']: row for row in model['work']}
    if len(work) != len(model['work']) or work.keys() != nodes.keys():
        raise ValueError('work cost ids differ from the DAG')
    start = label(model['start_zone'])
    label(model['evidence'])
    result_required = {}
    for key, row in work.items():
        after_active = row.get('after_active', [])
        if not isinstance(after_active, list) or not set(after_active) <= nodes[key]:
            raise ValueError('after_active must be a subset of after')
        result_required[key] = nodes[key] - set(after_active)
        label(row['entry'])
        label(row['exit'])
        label(row['basis'])
        seconds(row['active_s'])
        seconds(row['passive_s'])
        if row['resource'] is not None:
            label(row['resource'])
    overrides = {}
    for edge in model['transfers']:
        pair = label(edge['origin']), label(edge['destination'])
        if pair in overrides:
            raise ValueError('duplicate directional transfer')
        overrides[pair] = edge['seconds']
    # Require costs for every potentially compared transfer. Unknown routes do not become free.
    travel = {(a, b): 0 if a == b else seconds(overrides.get((a, b), model['default_transfer_s']))
              for a in {start, *(row['exit'] for row in work.values())}
              for b in {row['entry'] for row in work.values()}}

    def step(key, actor_free, place, finished, occupied):
        row = work[key]
        move = travel[place, row['entry']]
        arrived = actor_free + move
        ready = max((finished[p] for p in result_required[key]), default=0)
        begins = max(arrived, ready, occupied.get(row['resource'], 0))
        released = begins + row['active_s']
        done = released + row['passive_s']
        return dict(id=key, transfer_s=move, wait_s=begins-arrived, start_s=begins,
                    actor_free_s=released, done_s=done)

    def advance(key, item, finished, occupied):
        resource = work[key]['resource']
        return (item['actor_free_s'], work[key]['exit'], {**finished, key:item['done_s']},
                {**occupied, resource:item['done_s']} if resource is not None else occupied)

    def score(sequence):
        state = (0, start, {}, {})
        timeline = []
        for key in sequence:
            item = step(key, *state)
            timeline.append(item)
            state = advance(key, item, *state[2:])
        return dict(order=list(sequence), estimated_s=max(state[2].values()), timeline=timeline)

    model_score = score(order)
    best = model_score
    expanded = 0
    truncated = False
    path = []

    def search(actor_free, place, finished, occupied, active_left):
        nonlocal best, expanded, truncated
        # Either the remaining serial active work or an already-started process may dominate.
        lower_bound = max(actor_free + active_left, max(finished.values(), default=0))
        if lower_bound >= best['estimated_s']:
            return
        if len(path) == len(order):
            best = score(path)
            return
        if expanded >= budget:
            truncated = True
            return
        expanded += 1
        for key in order:
            if key not in finished and nodes[key] <= finished.keys():
                item = step(key, actor_free, place, finished, occupied)
                path.append(key)
                search(*advance(key, item, finished, occupied), active_left-work[key]['active_s'])
                path.pop()
                if truncated:
                    return

    if len(order) <= 32:
        search(0, start, {}, {}, sum(row['active_s'] for row in work.values()))
    else:
        return dict(status='size_limit', model=model_score, model_choice_points=choices)
    return dict(status='budget_limited' if truncated else 'optimal_in_model',
                expanded=expanded, search_budget=budget, model=model_score, solver=best,
                model_choice_points=choices)


class OrderedRequest:
    """Both arms issue byte-equivalent prompts on the same snapshot. Only selected order differs."""
    def __init__(self, request, mode, folder):
        if mode not in ('model', 'solver'):
            raise ValueError('unknown advisor ordering')
        self.request, self.mode, self.folder = request, mode, folder

    def __call__(self, raw):
        payload = deepcopy(raw)
        payload['instructions'] = payload['instructions'].replace(
            'do not output candidate debates or invented numerical costs.',
            'keep candidate debates out of the work DAG.') + INSTRUCTION
        schema = payload['text']['format']['schema']
        schema['properties']['cost_model'] = COST_MODEL
        schema['required'].append('cost_model')
        request_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        (self.folder/'ordering_request.json').write_text(json.dumps(dict(sha256=request_hash,
            instructions=payload['instructions'], schema=schema), indent=2))
        response = self.request(payload)
        parts = [part for msg in response['output'] if msg.get('type') == 'message'
                 for part in msg['content'] if part.get('type') == 'output_text']
        started = time.monotonic()
        plan = json.loads(''.join(part['text'] for part in parts))
        try:
            comparison = simulate_orders(plan)
        except (KeyError, TypeError, ValueError) as exc:
            comparison = {'status': 'unpriced_or_invalid', 'reason': str(exc)}
        chosen = 'solver' if self.mode == 'solver' and 'solver' in comparison else 'model'
        actor_plan = {k: plan[k] for k in ('nodes', 'next', 'memory')}
        if chosen == 'solver':
            actor_plan['next'] = comparison['solver']['order']
        record = dict(request_sha256=request_hash, requested=self.mode, selected=chosen,
                      selected_order=actor_plan['next'], cost_model=plan.get('cost_model'),
                      advisor_order=plan['next'], nodes=plan['nodes'], comparison=comparison,
                      solve_seconds=time.monotonic()-started)
        (self.folder/'ordering.json').write_text(json.dumps(record, indent=2))
        return {**response, 'output': [{'type': 'message', 'content': [
            {'type':'output_text', 'text':json.dumps(actor_plan)}]}]}
