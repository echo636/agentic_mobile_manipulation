import json

from mcp import types

from manipulation_agent.agent.experiment_arms import controller_defaults
from manipulation_agent.agent.rolling_schedule import ScheduleLedger
from manipulation_agent.clients.gemini_planner import gemini_body
from manipulation_agent.agent import planning_subagent, work_revisits, trip_handoff
from manipulation_agent.memory_server import create_server


def test_advisor_sees_field_locations_for_enabled_options():
    schema = trip_handoff.schema(work_revisits.plan_schema(planning_subagent.PLAN_SCHEMA, request_handoff=True))
    payload = dict(instructions='Plan.',input=[dict(content=[])],reasoning=dict(effort='high'),
                   text=dict(format=dict(name='remaining_work',schema=schema)))
    wire = gemini_body(payload)
    instructions = wire['systemInstruction']['parts'][0]['text']
    assert 'nodes[] = id, work, after' in instructions
    assert 'trip_choices[] = node, departure, onward, switch_if' in instructions
    assert 'handoff_after_request' in next(line for line in instructions.splitlines() if line.startswith('revisits[]'))
    assert wire['generationConfig']['responseJsonSchema'] == schema


def test_rolling_schedule_survives_handoff_and_uses_public_clock(tmp_path):
    ledger = ScheduleLedger(tmp_path)
    ledger.observe(dict(observation={'revision':0},elapsed_robot_seconds=0))
    work=[dict(id='prepare',entry='kitchen',active_s=5),dict(id='start',entry='kitchen',active_s=1,passive_s=12),
          dict(id='collect',entry='kitchen',active_s=1,after=['start'])]
    args=dict(start_zone='kitchen',work=work,evidence='Public clock and observed appliance settings',revision=0,version=0)
    initial=ledger.apply(args)
    assert initial['order']==['start','prepare','collect'] and initial['estimated_s']==14
    ledger.observe(dict(observation={'revision':1},elapsed_robot_seconds=1))
    ledger.apply({**args,'work':[],'revision':1,'version':1,'running':[dict(id='start',remaining_s=12,resource='oven')]})
    resumed=ScheduleLedger(tmp_path)
    resumed.observe(dict(observation={'revision':2},elapsed_robot_seconds=6))
    current=resumed.apply({**args,'work':[],'revision':2,'version':2,'finished':['prepare']})
    assert current['order']==['collect'] and current['estimated_s']==8
    assert resumed.current()==current


def test_mcp_solver_and_motor_are_independent(tmp_path):
    import asyncio
    cfg=dict(directory=str(tmp_path),actor_solver=True,visual_history=False,notes=False,state_memory=False,
             rolling_steps=0,rolling_images=0)
    calls=[]
    class Motor:
        async def list_tools(self):
            return types.ListToolsResult(tools=[types.Tool(name=n,inputSchema=dict(type='object',properties={})) for n in ('initialize','act')])
        async def call_tool(self,name,args):
            calls.append(name)
            return types.CallToolResult(content=[types.TextContent(type='text',text=json.dumps(dict(ok=True,observation={'revision':len(calls)},elapsed_robot_seconds=0)))])
    async def invoke():
        server=await create_server(Motor(),cfg)
        assert {x.name for x in await server.list_tools()}=={'initialize','act','solve_schedule'}
        await server.call_tool('initialize',{})
        args=dict(start_zone='desk',work=[dict(id='book',entry='desk',active_s=1,after=['missing'])],evidence='camera',revision=1,version=0)
        response=await server.call_tool('solve_schedule',args)
        assert not json.loads(response.content[0].text)['ok']
        await server.call_tool('act',{})
        assert calls==['initialize','act']
    asyncio.run(invoke())
    assert controller_defaults('solver-memory')['planner_model'] is None
