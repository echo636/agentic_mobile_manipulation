"""Compare actor estimates with an independent stopwatch on public receipts.

The association is an estimate. A confirmed switch alone says nothing about
which work is in progress, automatic stops, contents, or task completion.
"""
import math

from ..runtime.elapsed_clock import CLOCK_DECIMALS, CLOCK_UNITS_PER_SECOND, elapsed_interval
from .schedule_times import bounds


def switch_revision(body, previous, revision):
    """Keep a confirmed edge across a same-revision initialize/reconnect."""
    effect = body.get('effect') or {}
    if (body.get('ok') is True and effect.get('primitive') == 'toggle_on'
            and effect.get('status') == 'completed'
            and effect.get('verification') == 'switch_state_after_step'):
        return revision
    if previous.get('revision') == revision:
        return previous.get('switch_revision')
    return None


def update_starts(state, args, obs, previous_running):
    """Associate a single *new* running id with this observation's switch.

    Never bind a delayed report, identity change or multiple concurrent starts
    to an arbitrary switch. Keep the original clock through estimate edits.
    """
    starts = state.setdefault('switch_starts', {})
    updates = args.get('running', [])
    moves = {r['id']: r['from_id'] for r in updates if 'from_id' in r}
    active = state['running']
    retained = {k: starts[moves.get(k, k)] for k in active if moves.get(k, k) in starts}
    new = active.keys() - previous_running - moves.keys()
    if (len(new) == 1 and obs.get('clock') is not None
            and obs.get('switch_revision') == obs['revision']
            and state.get('last_bound_switch') != obs['revision']):
        state['last_bound_switch'] = obs['revision']
        retained[next(iter(new))] = dict(revision=obs['revision'], clock=obs['clock'])
    state['switch_starts'] = retained


def threshold_interval(start, clock, duration):
    """Signed time until a declared duration. Negative values mean past it."""
    low, high = bounds(duration)
    least, most = elapsed_interval(start, clock)
    return dict(min_s=round(low - most, CLOCK_DECIMALS),
                max_s=None if high is None else round(high - least, CLOCK_DECIMALS))


def whole_elapsed(start, clock, duration):
    """Preserve nominal integer estimates but never cross an uncertain threshold.

    Rounding *every* positive estimate up by a tick inflates whole-second
    schedules and silently relaxes return deadlines. Check the interval at
    each transition to ready. Show fractional bounds separately.
    """
    low, high = bounds(duration)
    least, _ = elapsed_interval(start, clock)
    nominal = math.floor(round(clock - start, CLOCK_DECIMALS))
    if any(limit is not None and least < limit <= nominal for limit in (low, high)):
        return math.floor(least)
    return nominal


def review(state, clock):
    """Compute a separate time estimate from actor-supplied passive durations."""
    if clock is None:
        return None
    timers = []
    intervals = {}
    for key, start in state.get('switch_starts', {}).items():
        if key not in state['running'] or clock < start['clock'] or state['running'][key].get('identity_pending'):
            continue
        duration = state['work'][key].get('passive_s')
        try:
            low, high = bounds(duration)
        except ValueError:
            # An unranked work row can lack a usable estimate.
            continue
        if not low and not high:
            continue
        elapsed = round(clock - start['clock'], CLOCK_DECIMALS)
        interval = threshold_interval(start['clock'], clock, duration)
        intervals[key] = interval
        age = whole_elapsed(start['clock'], clock, duration)
        left = max(0, low - age)
        if low != high:
            left = dict(min_s=left, max_s=None if high is None else max(0, high - age))
        timers.append(dict(id=key, switch_revision=start['revision'], switch_on_s=start['clock'],
                           elapsed_s=elapsed, planned_s=duration, estimated_remaining_s=left))
    if timers:
        return dict(basis='Assuming work began at the switch-on receipt and ran continuously. '
                          'Uses planned durations. For that switch, operation starts after turning on and ends before turning off. '
                          'Time to threshold includes rounding at both readings. Positive means time still needed. '
                          'Elapsed time alone cannot verify completion.', timers=timers,
                    clock_resolution_s=1 / CLOCK_UNITS_PER_SECOND, time_to_threshold_s=intervals)
