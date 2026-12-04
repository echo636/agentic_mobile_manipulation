"""The actor can solve its own graph using the public stdio tool, without a planner worker."""
import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts/minecraft'))
from direct_solver import solve


def arguments():
    return dict(start_zone='door', evidence='public rates', work=[
        dict(id='collect',entry='room',after=['start'],active_s=1),
        dict(id='carry',entry='room',active_s=5),
        dict(id='start',entry='room',active_s=1,passive_s=12)])


def test_actor_supplies_dependencies_without_a_ready_made_plan():
    plan=arguments()
    answer=solve(plan)
    assert answer['status']=='robust_optimal_in_model'
    assert answer['order']==['start','carry','collect']
    assert answer['estimated_s'] is None
    assert answer['finish_time']['max_of']==[dict(constant_s=14,coefficients={'t0':1})]
    plan['work'][2]['after']=['collect']
    with pytest.raises(ValueError,match='cycle'):
        solve(plan)
    assert solve(dict(start_zone='a',evidence='done',work=[]))['order']==[]


def test_stdio_routing_and_solver_log(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    upstream = """from mcp.server.fastmcp import FastMCP
m=FastMCP('test',log_level='WARNING')
@m.tool()
def initialize():
    return 'public test observation'
m.run()
"""
    config=tmp_path/'proxy.json'
    logs=tmp_path/'solver'
    config.write_text(json.dumps(dict(upstream_command=sys.executable,upstream_args=['-c',upstream],require_tool_intent=True,output=str(logs))))

    async def exercise():
        params=StdioServerParameters(command=sys.executable, args=['-B',str(ROOT/'scripts/minecraft/direct_solver.py'),
                                    '--config',str(config)], env={**os.environ,'PYTHONPATH':str(ROOT/'src')})
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            assert {t.name for t in (await session.list_tools()).tools}=={'initialize','solve_schedule'}
            observed=await session.call_tool('initialize',{})
            assert observed.content[0].text=='public test observation'
            args={**arguments(),'intent':'Compare the remaining work.'}
            result=await session.call_tool('solve_schedule',args)
            assert json.loads(result.content[0].text)['order']==['start','carry','collect']
            plan=args
            plan['work'][0]['after']=['missing']
            error=await session.call_tool('solve_schedule',plan)
            assert json.loads(error.content[0].text)['ok'] is False
    asyncio.run(exercise())
    assert len(list(logs.glob('*.json')))==2


def test_rolling_revision_resource_and_conditional_repair(tmp_path):
    from rolling_schedule import ScheduleLedger
    from types import SimpleNamespace
    ledger = ScheduleLedger(tmp_path, 'rolling')
    def observe(rev, t):
        ledger.observe(SimpleNamespace(content=[SimpleNamespace(type='text', text=json.dumps(
            dict(observation=dict(revision=rev), player=dict(game_seconds=t))))]))
    def call(v, r, **fields):
        return ledger.apply(dict(version=v,revision=r,start_zone='shop',evidence='visible signal and inventory',
                                 **fields),solve)
    def row(key, **kwargs):
        return dict(id=key, entry='shop',active_s=1, **kwargs)
    observe(0, 5)
    opening = call(0,0, work=[row('start', passive_s=20,resource='oven'),
                              row('old',conditions=[dict(name='color',value='red')]),
                              row('new',conditions=[dict(name='color',value='blue')]),
                              row('collect',after=['start']),row('load',resource='oven'),
                              row('deliver',after=['old'])], facts=[dict(name='color',value='red')])
    assert opening['conditional_wait']==['new']
    observe(4, 13)
    repaired = call(1,4, work=[],facts=[dict(name='color',value='blue')],finished=['new'],
                    running=[dict(id='start',remaining_s=8,resource='oven')])
    assert repaired['conditional_wait']==['deliver','old']
    assert set(repaired['order'])=={'load','collect'} and repaired['estimated_s']==10
    state=ledger.path.read_bytes()
    ledger=ScheduleLedger(tmp_path, 'rolling')
    observe(5, 16.7)
    assert not call(1,4,work=[])['ok']
    with pytest.raises(ValueError):
        call(2,5,work=[row('start')])
    assert state==ledger.path.read_bytes()
    update=call(2,5,work=[row('pack',after=['start'],after_active=['start'])])
    assert update['running']['start']['remaining_s']==5
    assert update['order'][0]=='pack' and update['estimated_s']==7
    assert update['finished']==['new']
    archived=ScheduleLedger(tmp_path, 'initial').apply(dict(revision=5,version=3), solve)
    assert archived['opening']==update


def test_replan_changes_next_at_equal_cost(tmp_path):
    from rolling_schedule import ScheduleLedger
    ledger=ScheduleLedger(tmp_path,'rolling')
    ledger.observation.write_text('{"clock":0,"revision":0}')
    base=dict(start_zone='hub',evidence='public work order',revision=0,version=0)
    facts=lambda v:[dict(name='priority',value=v)]
    work=[dict(id=v,entry='hub',active_s=1,conditions=facts(v)) for v in ('left','right')]
    first=ledger.apply(dict(**base,work=work,facts=facts('left')),solve)
    assert first['next_work']==['left']
    ledger.observation.write_text('{"clock":5,"revision":1}')
    answer=ledger.apply({**base,'revision':1,'version':1,'work':[],'facts':facts('right')},solve)
    assert answer['previous_next']==['left'] and answer['next_work']==['right']


def test_unranked_example_does_not_select_the_first_listed_zone(tmp_path):
    from rolling_schedule import ScheduleLedger
    rows=[dict(id='a',entry='east',active_s=None),dict(id='b',entry='west',active_s=None)]
    for name, work in [('forward',rows),('back',list(reversed(rows)))]:
        folder=tmp_path/name
        folder.mkdir()
        ledger=ScheduleLedger(folder,'rolling')
        ledger.observation.write_text('{"clock":0,"revision":0}')
        answer=ledger.apply(dict(start_zone='spawn',evidence='no measured routes',revision=0,
                                 version=0,work=work),solve)
        assert answer['status']=='ordering_unresolved'
        assert answer['feasible_order']==[row['id'] for row in work]
        assert answer['next_work']==[]
        assert [(r['id'],r['entry']) for r in answer['first_choices']]==[('a','east'),('b','west')]


def test_solver_receipt_can_price_named_methods_without_changing_the_schedule(tmp_path):
    from direct_solver import solver_tools
    catalog=tmp_path/'items.json'
    catalog.write_text(json.dumps(dict(source='public',game_version='test',break_time_source={'source':'public'},
        entries={'stone':{'harvest_tools':['stone_pickaxe'],'break_ticks':{'empty_hand':100,'stone_pickaxe':8}}})))
    plan = {**arguments(), 'evidence':'Stone observed at the work area.'}
    receipts = []
    for use in (False, True):
        cfg = dict(output=str(tmp_path/str(use)))
        if use:
            cfg['mining_cost_reference'] = str(catalog)
        with solver_tools(cfg, [], None) as (_, invoke):
            result = asyncio.run(invoke('solve_schedule', plan))
            receipts.append(json.loads(result[0].text))
    costs = receipts[1].pop('public_method_costs')
    assert costs['blocks']['stone']['options'][0]['ticks_saved_per_block'] == 92
    assert receipts[1] == receipts[0]
