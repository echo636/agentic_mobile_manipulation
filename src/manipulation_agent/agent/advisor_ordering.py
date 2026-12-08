"""Compare two orderings on one public, advisor-authored single-actor scheduling model."""
from copy import deepcopy
from functools import cache
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4

from ..records import write_json

from .schedule_times import ComparisonLimit, TimeDomain, add_duration, bounds


def obj(**fields):
    return dict(type='object', properties=fields, required=list(fields), additionalProperties=False)


def array(item):
    return dict(type='array', items=item)


STRING = {'type': 'string'}
NONNEGATIVE = {'type': 'integer', 'minimum': 0}
SECONDS = {'anyOf': [NONNEGATIVE, {'type': 'null'},
                    obj(min_s=NONNEGATIVE, max_s={'type': ['integer', 'null'], 'minimum': 0})]}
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
Use integer seconds for a point estimate, {min_s, max_s} for a supported range (null upper
bound allowed), or null if unknown. Use the same zone label for the same observed place.
The same directed transfer has one uncertain duration within this snapshot. Different
unmeasured routes are independent. Only give numeric bounds you can justify.
Record the public basis and assumptions, distinguishing observed timings from rough estimates.
Name coarse zones by visible landmarks or explicit hypotheses; start_zone is the current zone.
Each work item uses the one actor for active_s seconds, including internal motion from entry to
exit, then can run unattended for passive_s seconds (zero if none). An after prerequisite
normally requires the parent's result, including passive time. List a parent in cost_model.work[].after_active
(a subset of after) only when its active phase must have occurred but its result need not be
ready. Work already feasible at the snapshot needs no edge to a future launch. A non-null resource
names an exclusive site or tool locked for this item's active and passive duration. Reuse its name
for conflicting work. For unobserved occupancy or already running processes, state assumptions.
Travel between work items is separate from active_s. Transfers are directional overrides to
default_transfer_s; staying in the same zone costs zero. Never present a location guess as a fact.
Keep speculative estimates in cost_model, not in factual memory or actor instructions.
"""


def label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('empty label or evidence')
    return value


def simulate_orders(plan, *, budget=40_000, running=None):
    """Branch and bound over legal orders; prove a schedule no slower across the supplied time ranges."""
    order = plan['next']
    nodes = {node['id']: set(node['after']) for node in plan['nodes']}
    if len(nodes) != len(plan['nodes']) or len(order) != len(nodes) or set(order) != nodes.keys():
        raise ValueError('next must cover every unique work id')
    running = running or {}
    if nodes.keys() & running.keys():
        raise ValueError('An in-flight item cannot be scheduled for launch again')
    seen = set(running)
    choices = []
    for key in order:
        if not nodes[key] <= seen:
            raise ValueError('model order violates a prerequisite')
        ready = [k for k in order if k not in seen and nodes[k] <= seen]
        if len(ready) > 1:
            choices.append(dict(selected=key, available=ready))
        seen.add(key)
    if not order and not running:
        return {'status': 'empty', 'chosen_order': []}
    model = plan['cost_model']
    work = {row['id']: row for row in model['work']}
    if len(work) != len(model['work']) or work.keys() != nodes.keys():
        raise ValueError('work cost ids differ from the DAG')
    start = label(model['start_zone'])
    label(model['evidence'])
    domain = TimeDomain()
    active, passive, active_min = {}, {}, {}
    result_required = {}
    for key, row in work.items():
        after_active = row.get('after_active', [])
        if not isinstance(after_active, list) or not set(after_active) <= nodes[key]:
            raise ValueError('after_active must be a subset of after')
        result_required[key] = nodes[key] - set(after_active)
        label(row['entry'])
        label(row['exit'])
        label(row['basis'])
        active_bounds = bounds(row['active_s'])
        active_min[key] = active_bounds[0]
        active[key] = domain.duration(['active', key], active_bounds)
        passive[key] = domain.duration(['passive', key], bounds(row['passive_s']))
        if row['resource'] is not None:
            label(row['resource'])
    overrides = {}
    for edge in model['transfers']:
        pair = label(edge['origin']), label(edge['destination'])
        if pair in overrides:
            raise ValueError('duplicate directional transfer')
        overrides[pair] = bounds(edge['seconds'])
    default = bounds(model['default_transfer_s'])

    @cache
    def transfer(origin, destination):
        if origin == destination:
            return 0
        return domain.duration(['transfer', origin, destination], overrides.get((origin, destination), default))

    def step(key, actor_free, place, finished, occupied):
        row = work[key]
        move = transfer(place, row['entry'])
        arrived = add_duration(actor_free, move)
        begins = domain.latest(arrived, occupied.get(row['resource'], 0),
                               *(finished[p] for p in sorted(result_required[key])))
        released = add_duration(begins, active[key])
        done = add_duration(released, passive[key])
        wait = begins-arrived if isinstance(begins, int) and isinstance(arrived, int) else None
        if begins == arrived:
            wait = 0
        return dict(id=key, transfer_s=move, wait_s=wait, start_s=begins,
                    actor_free_s=released, done_s=done)

    def advance(key, item, finished, occupied):
        resource = work[key]['resource']
        return (item['actor_free_s'], work[key]['exit'], {**finished, key:item['done_s']},
                {**occupied, resource:item['done_s']} if resource is not None else occupied)

    underway = {}
    occupied_now = {}
    for key, item in running.items():
        remaining = domain.duration(['remaining', key], bounds(item['remaining_s']))
        underway[key] = remaining
        resource = item.get('resource')
        if resource is not None:
            if resource in occupied_now:
                raise ValueError('Two running items claim the same exclusive resource')
            occupied_now[label(resource)] = remaining
    start_state = (0, start, underway, occupied_now)

    def score(sequence):
        state = start_state
        timeline = []
        for key in sequence:
            item = step(key, *state)
            timeline.append(item)
            state = advance(key, item, *state[2:])
        finish = domain.latest(*state[2].values())
        for item in timeline:
            for field, value in list(item.items()):
                if isinstance(value, tuple):
                    item.setdefault('time_expressions', {})[field] = domain.describe(value)
                    item[field] = None
        result = dict(order=list(sequence), estimated_s=finish if isinstance(finish, int) else None,
                      timeline=timeline)
        if not isinstance(finish, int):
            result['finish_time'] = domain.describe(finish)
        return finish, result

    report = dict(model_choice_points=choices, search_budget=budget)
    expanded = 0
    try:
        best_finish, model_score = score(order)
        best_order = order
        report['model'] = model_score
        if len(order) > 32:
            return dict(report, status='size_limit', time_parameters=domain.metadata())

        # A definitely better incumbent preserves the guarantees made against earlier orders.
        # Incomparable orders must be revisited if the incumbent later changes.
        ambiguous = False
        truncated = False
        path = []

        def search(actor_free, place, finished, occupied, active_left, *, verify):
            nonlocal best_order, best_finish, expanded, truncated, ambiguous
            lower = domain.latest(add_duration(actor_free, active_left), *finished.values())
            if domain.no_later(best_finish, lower):
                return True
            if len(path) == len(order):
                if verify:
                    report['unresolved_comparison'] = [
                        dict(order=list(best_order), finish_time=domain.describe(best_finish)),
                        dict(order=list(path), finish_time=domain.describe(lower))]
                    return False
                if domain.no_later(lower, best_finish):
                    best_order, best_finish = list(path), lower
                else:
                    ambiguous = True
                return True
            if expanded >= budget:
                truncated = True
                return False
            expanded += 1
            for key in order:
                if key not in finished and nodes[key] <= finished.keys():
                    item = step(key, actor_free, place, finished, occupied)
                    path.append(key)
                    verified = search(*advance(key, item, finished, occupied),
                                      active_left-active_min[key], verify=verify)
                    path.pop()
                    if not verified:
                        return False
            return True

        initial = (*start_state, sum(active_min.values()))
        search(*initial, verify=False)
        certified = not truncated and (not ambiguous or search(*initial, verify=True))
        if domain.parameters and not certified:
            status = 'uncertainty_budget_limited' if truncated else 'ordering_unresolved'
        else:
            status = 'budget_limited' if truncated else 'optimal_in_model'
            if domain.parameters:
                status = 'robust_optimal_in_model'
            report['solver'] = model_score if best_order == order else score(best_order)[1]
    except ComparisonLimit:
        status = 'uncertainty_budget_limited'
    return dict(report, status=status, expanded=expanded, time_parameters=domain.metadata())


class OrderedRequest:
    """Use the Minecraft ordering model on public robot DAGs while retaining robot-specific plan fields."""

    def __init__(self, request, mode, output):
        if mode not in ('model', 'solver'):
            raise ValueError('Expected model or solver ordering')
        self.request, self.mode, self.output = request, mode, Path(output)

    def __call__(self, payload):
        return self.request_cancellable(payload, None)

    def request_cancellable(self, raw, cancel):
        invoke = getattr(self.request, 'request_cancellable', None)
        if raw['text']['format']['name'] != 'remaining_work':
            return invoke(raw, cancel) if invoke else self.request(raw)
        payload = deepcopy(raw)
        payload['instructions'] += INSTRUCTION
        schema = payload['text']['format']['schema']
        schema['properties']['cost_model'] = COST_MODEL
        schema['required'].append('cost_model')
        response = invoke(payload, cancel) if invoke else self.request(payload)
        started = time.monotonic()
        parts = [p['text'] for m in response['output'] if m['type'] == 'message'
                 for p in m['content'] if p['type'] == 'output_text']
        plan = json.loads(''.join(parts))
        try:
            comparison = simulate_orders(plan)
        except (ValueError, TypeError, KeyError) as exc:
            comparison = dict(status='unpriced_or_invalid', reason=str(exc))
        cost_model = plan.pop('cost_model', None)
        model_order = plan['next']
        selected = 'solver' if self.mode == 'solver' and 'solver' in comparison else 'model'
        if selected == 'solver':
            plan['next'] = comparison['solver']['order']
        path = self.output / 'ordering' / (str(uuid4()) + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, dict(request_sha256=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
                              client_call=response.get('client_call'), requested=self.mode, selected=selected,
                              advisor_order=model_order, selected_order=plan['next'], cost_model=cost_model,
                              nodes=plan['nodes'], comparison=comparison, solve_seconds=time.monotonic()-started))
        return {**response, 'output': [{'type': 'message', 'content': [
            {'type': 'output_text', 'text': json.dumps(plan, ensure_ascii=False)}]}]}
