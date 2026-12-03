"""Retain public request times for the work that an actor reports as a process start."""
from __future__ import annotations

from .action_outcome import accepted, recorded_request
import json

from ..runtime.elapsed_clock import elapsed_seconds


def clock_field(planner, name, arguments, body, active):
    plan = planner.plan or {}
    if name != 'act' or active not in {r['start'] for r in plan.get('revisits', ())}:
        return {}
    revision = arguments.get('revision')
    after = (body.get('observation') or {}).get('revision')
    clock = elapsed_seconds(body.get('elapsed_robot_seconds'))
    if (type(revision) is not int or after != revision + 1 or clock is None or not accepted(body)
            or not recorded_request(body.get('effect') or {})):
        return {}
    work = next((node['work'] for node in plan['nodes'] if node['id'] == active), None)
    return {'public_start_work_clock': {'work': work, 'robot_s': clock}} if work else {}


def bind_reports(planner, plan, done):
    anchors = plan.get('reported_revisit_starts', {})
    work = {key: plan['execution']['completed'][key]['work'] for key in anchors.keys() & done.keys()}
    if not work:
        return
    summaries = {key: {} for key in work}
    try:
        with (planner.output / 'events.jsonl').open() as source:
            for line in source:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('kind') == 'plan_execution_update':
                    changes = row.get('changes') or {}
                    reset = {r['id'] for r in (*row.get('completed', ()), *changes.get('upsert', ()))}
                    for key in work.keys() & reset.union(changes.get('remove', ())):
                        summaries[key].clear()
                    continue
                clock = row.get('public_start_work_clock')
                key = row.get('actor_selected_work')
                if not clock or key not in work or clock['work'] != work[key]:
                    continue
                if type(anchors[key].get('revision')) is not int or row['revision'] > anchors[key]['revision']:
                    continue
                args = row['arguments']
                stamp = {'revision': row['revision'], 'robot_s': clock['robot_s']}
                if isinstance(args.get('target'), dict):
                    stamp['selected'] = {k: args['target'][k] for k in ('image_ref', 'point')
                                         if k in args['target']}
                bucket = summaries[key].setdefault(args['primitive'], {'first': stamp, 'count': 0})
                if bucket.get('last', {}).get('revision', -1) < stamp['revision']:
                    bucket.update(last=stamp, count=bucket['count'] + 1)
    except OSError:
        return
    for key, summary in summaries.items():
        rows = [{'primitive': op, 'count': data['count'], 'first': data['first'],
                 **({'last': data['last']} if data['count'] > 1 else {})}
                for op, data in summary.items() if data['count']]
        if rows:
            anchors[key]['public_start_work_requests'] = rows


CLOCK_BASIS = ('The report clock starts at the DAG update. The request clocks below are readings '
               'after your commands during that work. Use observations to assess activation, '
               'interruptions, and accumulated processing.')
