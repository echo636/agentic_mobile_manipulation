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
