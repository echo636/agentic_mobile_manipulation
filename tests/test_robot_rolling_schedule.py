import json

import pytest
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
        catalog = {tool.name: tool for tool in await server.list_tools()}
        assert set(catalog) == {'initialize','act','solve_schedule'}
        running_fields = catalog['solve_schedule'].inputSchema['properties']['running']['items']['properties']
        assert {'identity_pending', 'from_id', 'total_s'} <= running_fields.keys()
        await server.call_tool('initialize',{})
        args=dict(start_zone='desk',work=[dict(id='book',entry='desk',active_s=1,after=['missing'])],evidence='camera',revision=1,version=0)
        response=await server.call_tool('solve_schedule',args)
        assert not json.loads(response.content[0].text)['ok']
        await server.call_tool('act',{})
        assert calls==['initialize','act']
    asyncio.run(invoke())
    assert controller_defaults('solver-memory')['planner_model'] is None


@pytest.fixture
def active_process(tmp_path):
    ledger = ScheduleLedger(tmp_path)
    ledger.observe(dict(observation={'revision': 1}, elapsed_robot_seconds=100))
    work = [dict(id=name, entry='room', active_s=1, **extra) for name, extra in (
        ('first', {'resource': 'machine'}), ('second', {'resource': 'machine'}),
        ('use first', {'after': ['first']}), ('use second', {'after': ['second']}),
        ('inspect first', {'after': ['first'], 'after_active': ['first']}),
        ('deliver', {'after': ['use first']}), ('set table', {}),
    )]
    args = dict(start_zone='room', evidence='Public observation', revision=1, version=0, work=work)
    ledger.apply({**args, 'running': [dict(id='first', resource='machine', remaining_s=120)]})
    ledger.observe(dict(observation={'revision': 2}, elapsed_robot_seconds=130))
    return ledger, {**args, 'revision': 2, 'version': 1, 'work': []}


def test_running_identity_and_timer_survive_handoff(active_process):
    ledger, args = active_process
    uncertain = ledger.apply({**args, 'running': [dict(id='first', identity_pending=True)]})
    assert uncertain['running']['first'] == dict(resource='machine', remaining_s=90, identity_pending=True)
    assert set(uncertain['conditional_wait']) == {'use first', 'inspect first', 'deliver'}
    assert 'set table' in uncertain['order']
    disk = ledger.path.read_bytes()
    with pytest.raises(ValueError, match='Confirm'):
        ledger.apply({**args, 'version': 2, 'finished': ['first']})
    assert ledger.path.read_bytes() == disk

    ledger = ScheduleLedger(ledger.folder)
    assert ledger.current() == uncertain
    # An intervening estimate is time left NOW. It must not move the original start.
    updated = ledger.apply({**args, 'version': 2, 'running': [dict(id='first', remaining_s=80)]})
    assert updated['running']['first']['identity_pending']
    ledger.observe(dict(observation={'revision': 3}, elapsed_robot_seconds=160))
    corrected = ledger.apply({**args, 'version': 3, 'revision': 3, 'running': [
        dict(from_id='first', id='second', total_s={'min_s': 140, 'max_s': 160})]})
    assert corrected['running'] == {'second': dict(resource='machine', remaining_s={'min_s': 80, 'max_s': 100})}
    assert not corrected['conditional_wait']
    assert not corrected['finished']
    assert 'first' in corrected['order'] and 'second' not in corrected['order']
    assert json.loads(ledger.path.read_text())['work']['use second']['after'] == ['second']


def test_corrected_run_can_finish_or_switch_back(active_process):
    ledger, args = active_process
    corrections = [dict(from_id='first', id='second', total_s=360)]
    assert ledger.apply({**args, 'running': corrections})['running']['second']['remaining_s'] == 330
    ledger.observe(dict(observation={'revision': 3}, elapsed_robot_seconds=450))
    due = ledger.apply({**args, 'version': 2, 'revision': 3, 'running': [
        dict(from_id='second', id='first', total_s=120, identity_pending=True)]})
    assert due['running']['first']['remaining_s'] == 0
    assert due['finished'] == []
    ready = ledger.apply({**args, 'version': 3, 'revision': 3, 'finished': ['first'],
                          'running': [dict(id='first', identity_pending=False)]})
    assert ready['finished'] == ['first'] and not ready['running']
    assert 'second' in ready['order'] and not ready['conditional_wait']


def test_correct_running_updates_graph_atomically_and_retries_safely(active_process):
    ledger, args = active_process
    move = dict(id='new', from_id='first')
    corrected_work = [dict(id='new', entry='room', active_s=1),
                      dict(id='use first', entry='room', active_s=1, after=['new']),
                      dict(id='inspect first', entry='room', active_s=1, after=['new'], after_active=['new'])]
    edit = {**args, 'running': [move], 'work': corrected_work, 'withdraw': ['first']}
    before = ledger.path.read_bytes()
    for invalid in ({'work': corrected_work[:1]},
                    {'running': [move, dict(id='second', from_id='first')]},
                    {'running': [{**move, 'remaining_s': 10, 'total_s': 30}]},
                    {'running': [{**move, 'from_id': 'absent'}]}):
        with pytest.raises(ValueError):
            ledger.apply({**edit, **invalid})
        assert ledger.path.read_bytes() == before
    result = ledger.apply(edit)
    assert result['running'] == {'new': dict(resource='machine', remaining_s=90)}
    assert not result['finished'] and 'first' not in result['order']
    assert not ledger.apply(edit)['ok'] and ledger.current() == result


def test_legacy_timer_with_unknown_start_can_be_reassigned(active_process):
    ledger, args = active_process
    state = json.loads(ledger.path.read_text())
    del state['running']['first']['started_clock']
    ledger.path.write_text(json.dumps(state))
    move = dict(from_id='first', id='second')
    with pytest.raises(ValueError, match='remaining_s from now'):
        ledger.apply({**args, 'running': [{**move, 'total_s': 360}]})
    moved = ledger.apply({**args, 'running': [move]})
    assert moved['running'] == {'second': dict(resource='machine', remaining_s=90)}
    updated = ledger.apply({**args, 'version': 2, 'running': [dict(id='second', remaining_s=35)]})
    assert updated['running']['second']['remaining_s'] == 35


def test_successor_waits_for_corrected_timer_and_other_resource_keeps_its_clock(active_process):
    ledger, args = active_process
    other = dict(id='other run', entry='room', active_s=1, resource='other machine')
    ledger.apply({**args, 'work': [other], 'running': [dict(id='other run', remaining_s=60)]})
    ledger.observe(dict(observation={'revision': 3}, elapsed_robot_seconds=140))
    result = ledger.apply({**args, 'revision': 3, 'version': 2,
                           'withdraw': ['first', 'use first', 'inspect first', 'deliver', 'set table'],
                           'running': [dict(from_id='first', id='second', total_s=360)]})
    assert result['order'] == ['use second']
    assert result['running']['other run'] == dict(resource='other machine', remaining_s=50)
    assert result['running']['second']['remaining_s'] == 320
    assert result['estimated_s'] == 321  # Wait for this process, then one second of work.
