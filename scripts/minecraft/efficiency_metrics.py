"""Measure one completed episode from the harness ledger and independent game records."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re


def records(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


def measure_work(log, start, end):
    """A transition at tick t describes that sampled tick, up to the next transition."""
    states = []
    deliveries = []
    pickups = {}
    for line in log.splitlines():
        match = re.search(r'MC_WORK (\d+) ([01]) (.+)', line)
        if match:
            tick, moving, entries = match.groups()
            furnaces = {}
            for entry in entries.split():
                station, busy, *items = entry.split(':')
                if busy == 'missing':
                    raise ValueError(f'Furnace {station} unavailable at tick {tick}')
                furnaces[station] = (busy == '1', int(items[0]))
            states.append((int(tick), moving == '1', furnaces))
        pickup = re.search(r'MC_FIRST_PICKUP (\d+) (\d+)', line)
        if pickup:
            pickups[pickup[2]] = int(pickup[1])
        match = re.search(r'MC_FIRST_DELIVERY (\d+)', line)
        if match:
            deliveries.append(int(match[1]))
    if not states or states[0][0] > start or len(deliveries) > 1:
        raise ValueError('Incomplete private tick observation')
    if any(b[0] < a[0] for a, b in zip(states, states[1:])):
        raise ValueError('Game ticks out of order')
    busy_ticks = Counter({station: 0 for station in states[0][2]})
    simultaneous = moving_busy = 0
    pickup_during_cooking = {}
    first_active = {}
    for index, (tick, moving, furnaces) in enumerate(states):
        next_tick = states[index+1][0] if index+1 < len(states) else end
        span = min(end,next_tick) - max(start,tick)
        if span <= 0:
            continue
        active = [station for station, (busy, _) in furnaces.items() if busy]
        for station in active:
            first_active.setdefault(station, dict(after_start_ticks=max(tick,start)-start,
                                                 input_item_id=furnaces[station][1]))
            busy_ticks[station] += span
        for station, when in pickups.items():
            if tick <= when < next_tick:
                pickup_during_cooking[station] = bool(active)
        if len(active) > 1:
            simultaneous += span
        if moving and active:
            moving_busy += span
    goal = deliveries[0] if deliveries else None
    return dict(furnace_busy_ticks=dict(busy_ticks), simultaneous_cooking_ticks=simultaneous,
                walking_during_cooking_ticks=moving_busy, first_activity=first_active,
                first_pickup_after_start_ticks={s:t-start for s,t in pickups.items()},
                pickup_during_cooking=pickup_during_cooking,
                ticks_to_first_exact_delivery=goal-start if goal is not None else None,
                ticks_from_delivery_to_final_score=end-goal if goal is not None else None)


def measure(run, server_log):
    verdict = json.loads((run/'game/validation.json').read_text())
    control = json.loads((run/'brain/controller.json').read_text())
    harness = json.loads((run/'harness/run.json').read_text())
    events = list(records(run/'harness/events.jsonl'))
    calls = {e['request_id']: e for e in events if e['kind'] == 'tool_call'}
    receipts = [e for e in events if e['kind'] == 'tool_result']
    intervals = []
    graph_seconds = 0.
    plan_status = Counter()
    first_inventory_tick_s = None
    for event in receipts:
        call = calls[event['request_id']]
        start, end = (datetime.fromisoformat(e['at']).timestamp() for e in (call,event))
        intervals.append((start,end))
        if call['name'] == 'plan_task_graph':
            graph_seconds += end-start
            plan_status[(event['result'].get('plan') or {}).get('status','rejected')] += 1
        player = event['result'].get('player',{})
        if first_inventory_tick_s is None and verdict.get('minimum_items'):
            items = Counter()
            for item in player.get('inventory',[]):
                items[item['name']] += item['count']
            if all(items[k] >= n for k,n in verdict['minimum_items'].items()):
                first_inventory_tick_s = player.get('game_seconds')
    intervals.sort()
    stop = busy = 0.
    for start, end in intervals:
        busy += max(0.,end-max(start,stop))
        stop = max(stop,end)
    usage = Counter()
    for e in records(run/'brain/model_events.jsonl'):
        if e.get('type') == 'turn.completed':
            usage.update(e.get('usage') or {})
    metrics = dict(id=run.name,case=verdict['case'],tier=harness['config']['tier'],
                   passed=verdict['passed'],model=control['model'],source=verdict['source'],
                   elapsed_s=round(verdict['elapsed_s'],2),elapsed_ticks=verdict['elapsed_ticks'],
                   walked_blocks=round(verdict['walked'],2),final_items=verdict.get('final_items',verdict.get('delivery')),
                   agent_steps=harness['agent_steps'],harness_action_count=harness.get('actions'),
                   server_tools=dict(Counter(c['name'] for c in calls.values())),
                   tools_without_receipt=sorted(calls.keys()-{r['request_id'] for r in receipts}),
                   graph_statuses=dict(plan_status),graph_server_seconds=round(graph_seconds,3),all_server_tool_seconds=round(busy,2),
                   handoff_cadence=control['rolling_handoff_steps'],
                   handoffs=sum(c['mode']=='handoff' for c in control.get('rate_limit_continuations',[])),
                   cumulative_reported_token_usage=dict(usage),world_s_at_first_public_inventory_confirmation=first_inventory_tick_s)
    if verdict.get('measure_work'):
        metrics.update(measure_work(server_log.read_text(),verdict['start_tick'],verdict['end_tick']))
        if metrics['passed'] and metrics['ticks_to_first_exact_delivery'] is None:
            raise ValueError('Final successful delivery is missing its private timing evidence')
    return metrics


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('episode', type=Path)
    parser.add_argument('--server-log', type=Path)
    args = parser.parse_args()
    print(json.dumps(measure(args.episode, args.server_log), indent=2))
