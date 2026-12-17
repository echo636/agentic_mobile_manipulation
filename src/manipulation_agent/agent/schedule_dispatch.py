"""Rank public work graphs with resource handovers and relative return windows.

A label represents one complete prefix, never an action request. The actor can
deviate, change estimates or reopen work without waiting for a recommendation.
"""
from dataclasses import dataclass, field
from typing import NamedTuple

from .advisor_ordering import label
from .schedule_times import bounds


class Visit(NamedTuple):
    id: str
    travel_s: int
    idle_s: int
    starts_in_s: int
    releases_actor_in_s: int
    result_in_s: int
    late_by_s: int


class DelayEnvelope(NamedTuple):
    """Latest individual clocks if one movement or work segment takes twice as long.

    Each component is a separate maximum. Max-plus precedence and resource
    propagation make this exact for a fixed sequence. No two delays are added.
    A return window starts when its parent releases the actor, so a delay of
    the parent itself shifts readiness too and cannot consume that window.
    """
    free: int
    ready: dict
    busy: dict

    def latest_start(self, visit, needs, resource, previous_free):
        return max(self.free + visit.travel_s, previous_free + 2 * visit.travel_s,
                   self.busy.get(resource, 0), *(self.ready[k] for k in needs))

    def advance(self, visit, start, resource):
        active = visit.releases_actor_in_s - visit.starts_in_s
        end = max(start, visit.starts_in_s + active) + active
        done = end + (visit.result_in_s - visit.releases_actor_in_s)
        busy = self.busy if not resource else {**self.busy, resource: done}
        return DelayEnvelope(end, {**self.ready, visit.id: done}, busy)

    def signature(self):
        return (self.free, frozenset((k, v) for k, v in self.ready.items() if v > self.free),
                frozenset((k, v) for k, v in self.busy.items() if v > self.free))


class SharedDelay(NamedTuple):
    """Replay the rest of one return window with a common elapsed-time bias.

    Anchor at the end of the parent's launch. A wait for an already running
    process can absorb extra travel, and a new process launched late passes its
    delay to its dependents. The parent's own result time stays unchanged.
    """
    free: int
    ready: dict
    busy: dict
    factor_tenths: int

    def duration(self, seconds):
        return (self.factor_tenths * seconds + 9) // 10

    def latest_start(self, visit, needs, resource, previous_free):
        return max(self.free + self.duration(visit.travel_s), self.busy.get(resource, 0),
                   *(self.ready[k] for k in needs))

    def advance(self, visit, start, resource):
        end = start + self.duration(visit.releases_actor_in_s - visit.starts_in_s)
        done = end + visit.result_in_s - visit.releases_actor_in_s
        busy = self.busy if not resource else {**self.busy, resource: done}
        return SharedDelay(end, {**self.ready, visit.id: done}, busy, self.factor_tenths)

    def signature(self):
        return DelayEnvelope.signature(self)


@dataclass
class Route:
    free: int
    zone: str
    ready: dict
    busy: dict
    holds: dict
    visits: tuple = ()
    misses: int = 0
    lateness: int = 0
    travel: int = 0
    idle: int = 0

    envelopes: dict = field(default_factory=dict)
    exposed: tuple = ()
    stress_lateness: int = 0

    def makespan(self):
        return max(self.free, max(self.ready.values(), default=0))

    def key(self):
        return (self.misses, self.lateness, len(self.exposed), self.stress_lateness,
                self.makespan(), self.travel, self.idle)

    def signature(self, waiting):
        # Completed results that can no longer delay any successor are equivalent.
        return (self.free, self.zone, frozenset(self.ready),
                frozenset((k, v) for k, v in self.ready.items() if v > self.free or k in waiting),
                frozenset((k, v) for k, v in self.busy.items() if v > self.free),
                frozenset(self.holds.items()),
                frozenset((k, v.signature()) for k, v in self.envelopes.items()))


class UnknownDuration(Exception):
    pass


def dispatch(arguments, running, *, signed_ready, width=384, consider_delays=False,
             shared_factor_tenths=None):
    """Optimize missed windows, lateness, makespan, travel and idle time, in that order.

    With consider_delays, break ties in nominal deadline risk by comparing
    misses and lateness with one extra active or travel segment per window.
    With shared_factor_tenths, apply one common slowdown instead of an
    isolated extra segment. Passive durations and reported times stay nominal.
    Bounded ranges use a labelled midpoint estimate. Missing time data falls
    back to the original symbolic solver, without inserting a guessed duration.
    """
    approximate = False

    def seconds(value):
        nonlocal approximate
        low, high = bounds(value)
        if high is None:
            raise UnknownDuration
        approximate |= low != high
        return (low + high + 1) // 2

    work = {label(row['id']): row for row in arguments['work']}
    if not work:
        return None
    parents = {k: set(v.get('after', ())) for k, v in work.items()}
    needs = {k: parents[k] - set(v.get('after_active', ())) for k, v in work.items()}
    returns = {}
    for row in [*work.values(), *arguments.get('deferred', ())]:
        key = row['id']
        parent = row.get('resume')
        if parent is None:
            continue
        if parent in returns:
            raise ValueError('Use one release visit per run: ' + parent)
        returns[parent] = key

    # A rounded activation can leave an uncertain threshold. The resource
    # may need another tick, but that tick never extends a declared deadline.
    def deadline_origin(route, parent):
        return arguments.get('running_deadlines', {}).get(parent, route.ready[parent])

    deadlines = {parent: key for parent, key in returns.items()
                 if consider_delays and key in work and 'max_delay_s' in work[key]}
    if shared_factor_tenths is not None and (
            type(shared_factor_tenths) != int or shared_factor_tenths < 10):
        raise ValueError('A slowdown is expressed in tenths and must be at least 10')

    def window(free, ready, busy):
        if shared_factor_tenths is None:
            return DelayEnvelope(free, ready, busy)
        return SharedDelay(free, ready, busy, shared_factor_tenths)

    transfers = {}
    for edge in arguments.get('transfers', ()):
        pair = label(edge['origin']), label(edge['destination'])
        if pair in transfers:
            raise ValueError('duplicate directional transfer')
        transfers[pair] = edge['seconds']

    def travel(start, end):
        if start == end:
            return 0
        return seconds(transfers.get((start, end), arguments.get('default_transfer_s')))

    def extend(route, key):
        row = work[key]
        resource = row.get('resource')
        resume = row.get('resume')
        if resource and resource in route.holds and route.holds[resource] != key:
            return
        move = travel(route.zone, row['entry'])
        arrival = route.free + move
        start = max(arrival, route.busy.get(resource, 0), *(route.ready[k] for k in needs[key]))
        end = start + seconds(row['active_s'])
        done = end + seconds(row.get('passive_s', 0))
        late = 0
        if 'max_delay_s' in row and resume in route.ready:
            late = max(0, start - deadline_origin(route, resume) - row['max_delay_s'])
        visit = Visit(key, move, start - arrival, start, end, done, late)
        holds = {r: k for r, k in route.holds.items() if k != key}
        busy = route.busy.copy()
        if resource:
            busy[label(resource)] = done
            if key in returns:
                holds[resource] = returns[key]
        ready = {**route.ready, key: done}
        envelopes = {}
        exposed, stress = route.exposed, route.stress_lateness
        for target, envelope in route.envelopes.items():
            latest = envelope.latest_start(visit, needs[key], resource, route.free)
            if key == target:
                # The constraint is on starting the visit, never on completing it.
                delay = latest - deadline_origin(route, resume) - row['max_delay_s']
                if delay > 0:
                    exposed += ((key, delay),)
                    stress += delay
            else:
                envelopes[target] = envelope.advance(visit, latest, resource)
        if key in deadlines:
            envelopes[deadlines[key]] = window(end, ready, busy)
        return Route(end, row.get('exit', row['entry']), ready, busy, holds,
                     (*route.visits, visit), route.misses + int(late > 0), route.lateness + late,
                     route.travel + move, route.idle + start - arrival, envelopes, exposed, stress)

    initial = Route(0, label(arguments['start_zone']), {}, {}, {})
    for key, visit in returns.items():
        if key in running or key not in signed_ready:
            continue
        initial.ready[key] = signed_ready[key]
        resource = arguments.get('resources', {}).get(key)
        if resource:
            initial.holds[resource] = visit
    truncated = False
    try:
        for key, item in running.items():
            ready = signed_ready.get(key)
            if ready is None:
                ready = seconds(item['remaining_s'])
            initial.ready[key] = ready
            resource = item.get('resource')
            if resource is not None:
                if resource in initial.busy:
                    raise ValueError('Two running items claim the same exclusive resource')
                initial.busy[label(resource)] = ready
                if key in returns:
                    initial.holds[resource] = returns[key]

        for parent, target in deadlines.items():
            if parent in initial.ready:
                initial.envelopes[target] = window(0, initial.ready, initial.busy)
        frontier = [initial]
        for _ in range(len(work)):
            layer = {}
            for route in frontier:
                for key in work:
                    if key in route.ready or not parents[key] <= route.ready.keys():
                        continue
                    successor = extend(route, key)
                    if successor is None:
                        continue
                    signature = successor.signature(returns)
                    if signature not in layer or successor.key() < layer[signature].key():
                        layer[signature] = successor
            if not layer:
                # Return the inconsistency to the author. A report cannot lock a robot tool.
                return dict(ok=True, status='review_resource_dependencies', order=None,
                            resource_returns=returns)
            truncated |= len(layer) > width
            frontier = sorted(layer.values(), key=Route.key)[:width]
    except UnknownDuration:
        return None

    winner = min(frontier, key=Route.key)
    status = 'estimated_order' if approximate else 'budget_limited' if truncated else 'optimal_in_model'
    risk = {}
    if deadlines:
        risk['delay_check'] = dict(
            assumption='One travel or active segment doubles per return window. Passive times unchanged.',
            exposed=[dict(id=k, worst_late_by_s=delay) for k, delay in winner.exposed])
        if shared_factor_tenths is not None:
            risk['delay_check'].update(
                assumption='Shared slowdown on travel and active work within each window. Passive times unchanged.',
                factor=shared_factor_tenths / 10)
    return dict(ok=True, status=status, order=[v.id for v in winner.visits],
                estimated_s=winner.makespan(), dispatch=dict(**risk,
                    times='range midpoints' if approximate else 'point estimates',
                    search='beam' if truncated else 'exhaustive after equivalent states',
                    next_visit=winner.visits[0]._asdict(), transfer_s=winner.travel, idle_s=winner.idle,
                    missed_windows=[dict(id=v.id, late_by_s=v.late_by_s) for v in winner.visits if v.late_by_s]))


def known_prefix(arguments, running, signed_ready, *, shared_factor_tenths=None):
    """Rank work that can finish its active part without an unknown result.

    This is a projection, not a duration imputation. An unknown trigger ends
    the actor's involvement at launch. Its result is absent from the reduced
    graph. Its return, use of its resource and every dependent stay visible
    for a subsequent observation. No full-episode estimate is returned.
    """
    rows = {row['id']: row for row in arguments['work']}
    uncertain = {k for k, r in rows.items() if bounds(r.get('passive_s', 0))[1] is None}
    existing = {k for k, r in running.items()
                if signed_ready.get(k) is None and bounds(r['remaining_s'])[1] is None}
    unknown = uncertain | existing
    if not unknown:
        return {}
    parents = {k: set(row.get('after', ())) for k, row in rows.items()}
    # A resource can be used by an ancestor *before* an uncertain launch.
    # Work with an ambiguous placement relative to it is left for re-planning.
    blocked = set()
    for key in unknown:
        resource = (rows[key] if key in rows else running[key]).get('resource')
        if not resource:
            continue
        prior = set()
        todo = list(parents.get(key, ()))
        while todo:
            source = todo.pop()
            if source not in prior:
                prior.add(source)
                todo.extend(parents.get(source, ()))
        blocked.update(k for k, row in rows.items() if k != key and k not in prior
                       and row.get('resource') == resource)
    for key, row in rows.items():
        if (parents[key] - set(row.get('after_active', ()))) & unknown:
            blocked.add(key)
    unranked = set(blocked)
    while blocked:
        blocked = {k for k, deps in parents.items() if k not in unranked and deps & blocked}
        unranked.update(blocked)
    jobs = []
    for key, row in rows.items():
        if key in unranked:
            continue
        step = {**row}
        if key in uncertain:
            step.pop('passive_s')
        for field in ('after', 'after_active'):
            step[field] = [k for k in row.get(field, ()) if k not in existing]
        jobs.append(step)
    result = dict(unknown_results=sorted(unknown), outside_prefix=sorted(unranked))
    if not jobs:
        return result
    # All original holds for known parents must remain in effect, including
    # those whose release is now outside the prefix.
    deferred = [*arguments.get('deferred', ()), *(rows[k] for k in sorted(unranked))]
    plan = dispatch({**arguments, 'work': jobs, 'deferred': deferred},
                    {k: v for k, v in running.items() if k not in existing},
                    signed_ready={k: t for k, t in signed_ready.items() if k not in existing},
                    consider_delays=True, shared_factor_tenths=shared_factor_tenths)
    if plan and plan.get('order'):
        visit = plan['dispatch']['next_visit']
        if visit['id'] in uncertain:
            visit['result_in_s'] = None
        result.update(planned_prefix=plan['order'], prefix_dispatch=plan['dispatch'])
    return result
