"""Opt-in public scheduling feedback. No object identities or evaluator input."""
from copy import deepcopy
import math
from statistics import median

from .schedule_times import bounds
from .schedule_clock_review import threshold_interval, whole_elapsed


GUIDANCE = """Represent starting unattended work separately from later hands-on work. If a return frees a resource, give the return row resume=<start id>. If the task specifies a latest return, max_delay_s is the allowed delay from readiness to beginning that return. Use after for additional result dependencies and after_active for start dependencies.
A confirmed activation is timestamped after the operation. To start one planned process at that observation, send just its id in running to use its full passive_s. Use remaining_s for an independent estimate from now, or total_s to correct the original duration. A timer assumes continuous operation. time_to_threshold_s is signed and includes clock rounding. A positive upper endpoint means the planned duration may still be short. Whole-second forecasts remain nominal. A countdown reaches zero only after the threshold interval clears. A stopping action can interrupt at its start, so its own duration need not contribute. Check observable results before reporting finished. Reopen an earlier report with reopen=[id] if the work needs doing again.
If you report a start later, name the unassigned switch_revision only if that switch actually started the work. Its elapsed time is measured from the activation receipt. A plan-to-report comparison includes travel and any intervening work. Revise estimates from comparable observations. Time before departure accounts for direct travel from the named zone, assuming the upper end of a bounded travel estimate. Update the zone when it changes. A planned_prefix covers only work that can proceed without an unknown result. Check those results from observations and update the plan. The delay check estimates a shared slowdown within each return window from prior matched reports. It changes the ranking only. All rankings and timings are estimates."""


def tool(base):
    """Keep the baseline schema and its nested fields immutable."""
    result = deepcopy(base)
    props = result['inputSchema']['properties']
    props['reopen'] = dict(type='array', items={'type': 'string'}, description=(
        'Return interrupted or incorrectly completed work ids to pending. '
        'Report any affected later work separately.'))
    row = props['work']['items']['properties']
    row['resume'] = dict(type='string', description=(
        'Optional parent id. This visit needs the result and releases the parent resource. '
        'Other work can run while that resource is held.'))
    row['max_delay_s'] = dict(type='integer', minimum=0, description=(
        'Optional latest start of this visit in seconds after the resume parent becomes ready.'))
    props['running']['items']['properties']['switch_revision'] = dict(
        type='integer', minimum=0, description=(
            'Optional for a new run. Link it to the latest unassigned confirmed activation '
            'with this revision. Omitting a duration uses the planned passive_s from that edge.'))
    props['running']['description'] = (
        'Report started work. At one confirmed switch-on, omitting time uses the planned passive_s. '
        'A later update without time retains the original clock.')
    return result


def remember_activation(previous, observation):
    # Only the latest edge is an option for a new association. Never infer which
    # appliance a switch belongs to, or reset a clock on a same-revision read.
    edge = previous.get('latest_activation')
    tick = observation['clock']
    if tick is None:
        if edge:
            observation['latest_activation'] = edge
        return
    if observation.get('switch_revision') == observation['revision'] and (
            not edge or edge['revision'] != observation['revision']):
        edge = dict(revision=observation['revision'], clock=tick)
    if edge and edge['clock'] <= tick:
        observation['latest_activation'] = edge


def available_activation(state, obs):
    edge = obs.get('latest_activation')
    if (edge and obs['clock'] is not None and obs['clock'] >= edge['clock']
            and edge['revision'] != state.get('last_bound_switch')):
        return dict(switch_revision=edge['revision'], switch_on_s=edge['clock'],
                    elapsed_s=round(obs['clock'] - edge['clock'], 1))


def remember_interval(previous, observation, primitive):
    """Only consecutive public receipts support an elapsed-to-plan sample."""
    last = previous.get('revision')
    current = observation['revision']
    interrupted = previous.get('last_interruption')
    if (observation['clock'] is None or previous.get('clock') is None or
            observation['clock'] < previous['clock'] or last is None or
            current > last + 1 or (current != last and primitive == 'wait') or
            (current == last and observation['clock'] != previous['clock'])):
        interrupted = current
    if interrupted is not None:
        observation['last_interruption'] = interrupted


def slowdown_tenths(state):
    """Regularize sparse reports with two 2x prior observations.

    The observed ratio covers a milestone and its approach. It measures
    neither primitive speed nor true work completion. Keep nominal estimates
    untouched, including after estimates are edited or the actor changes plans.
    """
    samples = state.get('elapsed_ratios', [])
    return max(10, math.ceil(10 * median([2, 2, *samples])))


def register_observation(state, args, obs):
    # One model-reported milestone may coincide with our previous first visit.
    # This interval includes travel, search, mistakes, intervening work and idle
    # time. It cannot identify the cost of a particular primitive or a location.
    prior = state.get('receipt') or {}
    visit = (prior.get('dispatch') or prior.get('prefix_dispatch') or {}).get('next_visit')
    start = state.get('planned_clock')
    if not visit or start is None or obs['clock'] is None or obs['clock'] <= start:
        return
    reported = set(args.get('finished', ())) - state['finished'].keys()
    reported.update(i['id'] for i in args.get('running', ())
                    if i['id'] not in state['running'] and 'from_id' not in i
                    and not i.get('identity_pending'))
    if (reported != {visit['id']} or args.get('reopen') or
            visit['id'] in {r['id'] for r in args['work']}):
        return
    span = round(obs['clock'] - start, 1)
    end = visit['releases_actor_in_s']
    if visit['id'] in args.get('finished', ()):
        end = visit['result_in_s']
        if end is None:
            return
    state['comparison'] = dict(id=visit['id'], planned_revision=prior['revision'],
                               reported_revision=obs['revision'], expected_s=end,
                               elapsed_to_report_s=span, difference_s=round(span - end, 1))

    # A new solve always resets the interval. Never re-use one span or
    # interpret waiting for passive work as a slower manipulation.
    if (end <= 0 or visit['idle_s'] or obs.get('last_interruption', -1) > prior['revision']
            or obs['revision'] <= prior['revision'] or visit['id'] in state['running']
            or any('from_id' in r or r.get('identity_pending') or
                   r.get('switch_revision', obs['revision']) != obs['revision']
                   for r in args.get('running', ()))
            or (visit['id'] in args.get('finished', ()) and
                visit['result_in_s'] != visit['releases_actor_in_s'])):
        return
    state.setdefault('elapsed_ratios', []).append(span / end)


def return_budget(state, clock, parent, ready_at):
    # The last reported zone is the only route origin the model gave us. Show
    # that assumption even after a movement. A zone is never inferred from pose.
    target = parent['entry']
    origin = state['start_zone']
    seconds = 0 if origin == target else next(
        (edge['seconds'] for edge in state.get('transfers', ())
         if edge['origin'] == origin and edge['destination'] == target),
        state.get('default_transfer_s'))
    low, high = bounds(seconds)
    due = round(ready_at + parent['max_delay_s'], 1)
    data = dict(id=parent['id'], latest_start_at_s=due, if_departing_from=origin,
                destination=target, travel_s=seconds)
    if high is not None:
        data['time_before_departure_s'] = math.floor(round(due - clock - high, 1))
    if high != low:
        data['time_before_departure_best_case_s'] = math.floor(round(due - clock - low, 1))
    return data


def prepare(state, args, obs):
    """Translate optional edit shorthand on the private, uncommitted copy."""
    args = deepcopy(args)
    work = state['work']
    register_observation(state, args, obs)
    for key in args.get('reopen', []):
        if key not in work or key in args.get('finished', []):
            raise ValueError('Use a known work id to reopen, distinct from finished: ' + key)
        state['finished'].pop(key, None)
        state['running'].pop(key, None)
        state.get('switch_starts', {}).pop(key, None)
    for row in args['work']:
        after = dict.fromkeys([*row.get('after', []), *row.get('after_active', [])])
        if 'resume' in row:
            parent = row['resume']
            if parent in row.get('after_active', []):
                raise ValueError('A return needs the result, not just the start of ' + parent)
            after[parent] = None
        elif 'max_delay_s' in row:
            raise ValueError('max_delay_s needs a resume parent')
        row['after'] = list(after)
    pending = {r['id']: r for r in args['work']}
    new = [r for r in args.get('running', []) if 'from_id' not in r and r['id'] not in state['running']]
    linked = [r for r in args.get('running', ()) if 'switch_revision' in r]
    if linked:
        edge = available_activation(state, obs)
        if (len(linked) != 1 or linked[0] not in new or not edge
                or type(linked[0]['switch_revision']) is not int
                or linked[0]['switch_revision'] != edge['switch_revision']):
            raise ValueError('Link the latest unassigned activation to one new running id.')
        item, = linked
        if not {'remaining_s', 'total_s'}.intersection(item):
            duration = pending.get(item['id'], work.get(item['id'], {})).get('passive_s')
            if duration is not None and bounds(duration)[1] != 0:
                item['total_s'] = duration
    # Never guess which of several reported starts corresponds to one receipt.
    if (len(new) == 1 and obs.get('switch_revision') == obs['revision']
            and obs['clock'] is not None and state.get('last_bound_switch') != obs['revision']):
        item, = new
        if not {'remaining_s', 'total_s'}.intersection(item):
            duration = pending.get(item['id'], work.get(item['id'], {})).get('passive_s')
            if duration is not None and bounds(duration)[1] != 0:
                item['total_s'] = duration
    return args


def remaining(item, clock):
    """Signed seconds to readiness, retaining lateness for relative deadlines."""
    low, high = bounds(item['remaining_s'])
    if clock is None or item['clock'] is None or clock < item['clock']:
        return None
    if high == low:
        return low - whole_elapsed(item['clock'], clock, item['remaining_s'])
    return None


def running_deadlines(state, clock):
    """Keep the original deadline origin even when readiness lies within one tick."""
    result = {}
    if clock is not None:
        for key, item in state['running'].items():
            low, high = bounds(item['remaining_s'])
            if low == high and item['clock'] is not None and item['clock'] <= clock:
                result[key] = low - math.floor(round(clock - item['clock'], 1))
    return result


def projected_ready(state, clock):
    """Keep a reported process and its resource distinct from the return visit."""
    timing = {k: remaining(v, clock) for k, v in state['running'].items()}
    for key, proof in state['finished'].items():
        if key not in state['work']:
            continue
        if clock is not None and proof.get('ready_clock') is not None:
            timing[key] = min(0, math.ceil(round(proof['ready_clock'] - clock, 1)))
        else:
            timing[key] = 0
    return timing


def review(state, obs):
    """A compact view recomputed on observation, independent of plan edits."""
    last = state['receipt']
    order = last.get('order') or last.get('planned_prefix') or []
    view = dict(version=state['version'], planned_at=state['revision'],
                next_planned=order[:1], pending_count=sum(
                    key not in state['finished'] and key not in state['running'] for key in state['work']))
    if activation := available_activation(state, obs):
        view['unassigned_activation'] = activation
    if state.get('comparison') is not None:
        view['last_matched_plan_to_report'] = state['comparison']
    if state.get('planned_clock') is not None and obs['clock'] is not None:
        view['since_plan_s'] = round(obs['clock'] - state['planned_clock'], 1)
    if last.get('unknown_results'):
        view['unknown_results'] = last['unknown_results']
    if last['conditional_wait']:
        view['conditional_wait'] = last['conditional_wait']
    if last.get('first_choices') and not order:
        view['alternatives'] = [item['id'] for item in last['first_choices']]
    running = []
    for key, item in state['running'].items():
        if item.get('identity_pending'):
            running.append(dict(id=key, identity_pending=True))
            continue
        estimate = remaining(item, obs['clock'])
        record = dict(id=key, estimated_ready_in_s=None if estimate is None else max(0, estimate))
        if estimate is not None:
            interval = threshold_interval(item['clock'], obs['clock'], item['remaining_s'])
            record['time_to_threshold_s'] = interval
            record['estimated_ready_at_s'] = round(obs['clock'] + interval['max_s'], 1)
        if estimate is not None and estimate <= 0:
            record['status'] = 'estimated ready, verify result'
        if not any(key in set(row.get('after', ())) - set(row.get('after_active', ()))
                   for name, row in state['work'].items() if name not in state['finished']):
            record['result_followup'] = 'No pending work depends on this result.'
        for name, row in state['work'].items():
            if row.get('resume') != key or name in state['finished'] or name in state['running']:
                continue
            record['return_work'] = name
            if estimate is not None and 'max_delay_s' in row:
                # Return deadlines use the nominal time, never the rounded-up
                # release used to avoid early retrieval. Expose both endpoints.
                duration = bounds(item['remaining_s'])[0]
                nominal = duration - math.floor(round(obs['clock'] - item['clock'], 1))
                record['latest_start_in_s'] = nominal + row['max_delay_s']
                record['time_to_latest_start_s'] = {
                    k: round(v + row['max_delay_s'], 1) for k, v in interval.items()}
        running.append(record)
    if running:
        view['reported_running'] = running
    budgets = []
    if obs['clock'] is not None:
        for key, row in state['work'].items():
            if 'max_delay_s' not in row or key in state['running'] or key in state['finished']:
                continue
            source = row['resume']
            item = state['running'].get(source)
            if item is not None:
                if item.get('identity_pending') or remaining(item, obs['clock']) is None:
                    continue
                ready_at = item['clock'] + bounds(item['remaining_s'])[0]
            else:
                ready_at = state['finished'].get(source, {}).get('ready_clock')
            if ready_at is not None:
                budgets.append(return_budget(state, obs['clock'], row, ready_at))
    if budgets:
        view['return_windows'] = sorted(budgets, key=lambda entry: entry['latest_start_at_s'])
    return view
