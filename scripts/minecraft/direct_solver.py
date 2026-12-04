"""An opt-in MCP tool for the actor to schedule its own public work graph locally."""
import argparse
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from advisor_ordering import COST_MODEL, STRING, array, simulate_orders
from rolling_schedule import ScheduleLedger, extend_spec, schedule_guidance

GUIDANCE = """
Use solve_schedule directly when choosing among competing orders of remaining work.
Submit work and costs from the current task, screen and public receipts. Give short stable
work ids and only necessary prerequisites. active_s uses your time, passive_s continues
after you leave, and a named resource stays occupied across both. after waits for the
parent's result; parents in after_active require only its active phase. Travel between
zones is separate from active_s. Use seconds, a supported {min_s,max_s} range, or null for
unknown costs. Use the returned order in the current scene and revise it if observations
change. If ranking is unresolved, use your judgment or acquire the missing observation.
"""

work_fields = {**COST_MODEL['properties']['work']['items']['properties'], 'after':array(STRING)}
TOOL = dict(name='solve_schedule', description=(
    'Order your remaining work on the local CPU. This call uses no advisor or game action. '
    'Supply the current zone, evidence for costs and one row per work item. '
    'A missing exit means the entry zone; omitted dependencies are empty, passive time is zero '
    'and resource is unrestricted. Unknown transfer times default to null.'),
    inputSchema=dict(type='object', additionalProperties=False,
        properties={**COST_MODEL['properties'], 'work':array(dict(type='object', properties=work_fields,
                    required=['id','entry','active_s'], additionalProperties=False))},
        required=['start_zone','evidence','work']),
    annotations=dict(readOnlyHint=True, destructiveHint=False, openWorldHint=False))


def tool_spec(require_intent=False, policy=None):
    from manipulation_agent.tools.intent import INTENT_SCHEMA
    spec = deepcopy(TOOL)
    if policy:
        extend_spec(spec)
    spec['inputSchema']['properties']['intent'] = deepcopy(INTENT_SCHEMA)
    if require_intent:
        spec['inputSchema']['required'].append('intent')
    return spec


def solve(arguments, *, running=None):
    rows = arguments['work']
    pending = {row['id']:set(row.get('after', ())) for row in rows}
    if len(pending) != len(rows):
        raise ValueError('Work ids must be unique')
    for key, parents in pending.items():
        if not key.strip() or not parents <= (pending.keys() | (running or {}).keys()):
            raise ValueError('Use nonempty work ids and existing parent ids')
    # Give the search a feasible seed even when the actor supplies nodes out of order.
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


@contextmanager
def solver_tools(config, upstream_specs, session):
    from jsonschema import Draft202012Validator
    from manipulation_agent.records import now, write_json
    from planner_proxy import block
    policy = config.get('schedule_policy')
    spec = tool_spec(config.get('require_tool_intent',False), policy)
    validator = Draft202012Validator(spec['inputSchema'])
    output = Path(config['output'])
    output.mkdir(exist_ok=True, parents=True)

    ledger = ScheduleLedger(output.parent, policy) if policy else None
    manual = None
    if config.get('mining_cost_reference'):
        from manipulation_agent.tools.mineexplorer import planning_mining_costs
        manual = json.loads(Path(config['mining_cost_reference']).read_text())
        if 'break_time_source' not in manual:
            raise ValueError('Planning cost reference must include versioned mining-time data')

    async def invoke(name, args):
        if name != TOOL['name']:
            reply = await session.call_tool(name,args)
            if ledger and name in ('initialize','act','point_input','look','observe'):
                ledger.observe(reply)
            return reply
        started = perf_counter()
        error = next(validator.iter_errors(args), None)
        try:
            if error:
                raise ValueError(error.message)
            receipt = ledger.apply(args, solve) if ledger else solve(args)
            if manual is not None and receipt.get('ok'):
                costs = planning_mining_costs(manual, args)
                if costs:
                    receipt = {**receipt, 'public_method_costs': costs}
        except (TypeError, KeyError, ValueError) as exc:
            receipt = dict(ok=False, error=str(exc))
        write_json(output/(uuid4().hex+'.json'), dict(arguments=args, result=receipt, returned_at=now(),
                   tool_seconds=perf_counter()-started))
        return [block(receipt)]
    yield [spec], invoke


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    group=p.add_mutually_exclusive_group(required=True)
    group.add_argument('--config',type=Path)
    group.add_argument('--catalog',action='store_true')
    p.add_argument('--require-tool-intent',action='store_true')
    p.add_argument('--schedule-policy', choices=('initial','rolling'))
    a=p.parse_args()
    if a.catalog:
        print(json.dumps([GUIDANCE + schedule_guidance(a.schedule_policy),tool_spec(a.require_tool_intent,a.schedule_policy)]))
    else:
        from planner_proxy import serve_tools
        asyncio.run(serve_tools(json.loads(a.config.read_text()),solver_tools,'manipulation-with-local-scheduler'))
