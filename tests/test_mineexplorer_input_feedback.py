"""Native input edge semantics and the observation boundary, without a Minecraft process."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types
from unittest.mock import Mock

import pytest


@pytest.fixture
def game(monkeypatch, tmp_path):
    for module, names in [('mc_server', ['MinecraftSim', 'CommandsCallback', 'get_frame']),
                          ('benchmark_gen.milestone_checker', ['MilestoneChecker'])]:
        stub = types.ModuleType(module)
        for name in names:
            setattr(stub, name, Mock())
        monkeypatch.setitem(sys.modules, module, stub)
    path = Path(__file__).resolve().parents[1] / 'scripts/minecraft/mineexplorer_worker.py'
    spec = importlib.util.spec_from_file_location('test_worker', path)
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    g = worker.Game.__new__(worker.Game)
    g.steps = g.revision = 0
    g.output = tmp_path
    g.previous_keys = set()
    g.info = dict(inventory={'PRIVATE': 1})
    g.completed, g.coverage = {}, set()
    g.done = False
    g.checker = Mock()
    g.checker.augment_action_with_queries.side_effect = lambda a, info: a
    g.checker.check.return_value = []
    g.scoreable = set
    g.step = Mock()
    g.capture = lambda: dict(ok=True, revision=g.revision, terminal=g.done or g.steps == worker.LIMIT)
    g.last = g.capture()
    g.save = Mock()
    return g


def act(game, ticks, held=(), taps=(), feedback=True, camera=(0, 0)):
    return game.call(dict(kind='act', keys=list(held), tap_keys=list(taps), camera=list(camera),
                          revision=game.revision, ticks=ticks, input_feedback=feedback))


def test_hold_mode_second_press_requires_a_release_tick(game):
    act(game, 1, held=['use'], feedback=False)
    game.call(dict(kind='initialize'))
    act(game, 1, held=['use'], feedback=False)
    act(game, 1, feedback=False)
    act(game, 1, held=['use'], feedback=False)
    assert [call.args[0]['use'] for call in game.step.call_args_list] == [1, 1, 0, 1]
    assert game.revision == 4


def test_edge_and_modifier_across_calls(game):
    act(game, 2, held=['use'], feedback=False)
    assert [c.args[0]['use'] for c in game.step.call_args_list] == [1, 1]
    game.step.reset_mock()
    with pytest.raises(ValueError, match='3 available ticks'):
        act(game, 2, taps=['use'])
    with pytest.raises(ValueError, match='distinct'):
        act(game, 3, held=['use'], taps=['use'])
    assert game.step.call_count == 0 and game.revision == 1
    reply = act(game, 3, held=['sneak'], taps=['use'], camera=[2, 5])
    actions = [c.args[0] for c in game.step.call_args_list]
    assert [a['use'] for a in actions] == [0, 1, 0]
    assert [a['sneak'] for a in actions] == [1, 1, 1]
    assert [a['camera'] for a in actions] == [[2, 5], [0, 0], [0, 0]]
    assert reply['game_ticks'] == dict(elapsed=5, remaining=1795, limit=1800)
    assert reply['input_receipt']['released']
    assert 'PRIVATE' not in json.dumps(reply)
    game.step.reset_mock()
    act(game, 2, taps=['use'])
    assert [c.args[0]['use'] for c in game.step.call_args_list] == [1, 0]


def test_truncation_read_only_observation_and_terminal(game):
    game.steps = 1799
    with pytest.raises(ValueError, match='2 available ticks'):
        act(game, 3, taps=['inventory'])
    assert 'game_ticks' not in game.call(dict(kind='initialize'))
    assert game.call(dict(kind='initialize', input_feedback=True))['game_ticks']['remaining'] == 1
    assert game.step.call_count == 0
    reply = act(game, 8, held=['forward'])
    assert reply['terminal'] and reply['input_receipt'] == dict(requested_ticks=8, applied_ticks=1)
    assert not act(game, 1)['ok']


def test_early_environment_termination(game):
    game.step.side_effect = lambda action: setattr(game, 'done', True)
    reply = act(game, 3, taps=['use'])
    assert reply['input_receipt'] == dict(requested_ticks=3, applied_ticks=1, tap_keys=['use'],
                                          pressed=True, released=False)


def test_mode_is_opt_in():
    from manipulation_agent.tools.mineexplorer import server
    for enabled in (False, True):
        catalog = asyncio.run(server(input_feedback=enabled).list_tools())
        act_spec = next(t for t in catalog if t.name == 'act')
        assert ('tap_keys' in act_spec.inputSchema['properties']) == enabled


@pytest.mark.parametrize('gui_readback', [False, True])
def test_stdio_to_native_worker(game, tmp_path, gui_readback):
    import base64
    import io
    import os
    import socketserver
    from threading import Thread
    from PIL import Image
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    buf = io.BytesIO()
    Image.new('RGB', (8, 8)).save(buf, 'JPEG')
    jpeg = base64.b64encode(buf.getvalue()).decode()
    game.capture = lambda: dict(ok=True, revision=game.revision, terminal=False, task='test', image=jpeg)
    game.last = game.capture()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            result = game.call(json.loads(self.rfile.readline()))
            self.wfile.write((json.dumps(result) + '\n').encode())

    async def exercise(port):
        src = str(Path(__file__).resolve().parents[1] / 'src')
        cmd = StdioServerParameters(command=sys.executable, args=['-B','-m','manipulation_agent.tools.mineexplorer',
            '--output',str(tmp_path),'--port',str(port),'--input-feedback','--visual-control', *(['--gui-readback'] if gui_readback else [])], env={**os.environ,'PYTHONPATH':src})
        async with stdio_client(cmd) as streams, ClientSession(*streams) as session:
            await session.initialize()
            init = await session.call_tool('initialize', {})
            assert json.loads(init.content[0].text)['game_ticks']['remaining'] == 1800
            assert init.content[1].data == jpeg
            params = dict(intent='interact', revision=0, primitive='player_input', keys=['use'], camera=[0,0], ticks=2)
            await session.call_tool('act', params)
            params.update(revision=1, keys=[], tap_keys=['use'], ticks=3)
            result = await session.call_tool('act', params)
            receipt = json.loads(result.content[0].text)
            assert receipt['input_receipt']['released'] and receipt['game_ticks']['elapsed'] == 5
            assert result.content[1].data == jpeg
            assert 'PRIVATE' not in result.content[0].text
            stale = await session.call_tool('act', params)
            assert not json.loads(stale.content[0].text)['ok']
            point=dict(intent='Hover the visible control',revision=2,target=[6,4],cursor=[4,4],keys=[],ticks=1)
            moved=await session.call_tool('point_input',point)
            feedback=json.loads(moved.content[0].text)
            assert feedback['requested_camera']==pytest.approx([0,0.3])
            assert feedback['revision']==3 and feedback['input_receipt']['applied_ticks']==1
            rejected=await session.call_tool('point_input',point)
            assert not json.loads(rejected.content[0].text)['ok']
            clicked=await session.call_tool('point_input',{**point,'revision':3,'ticks':2,'tap_keys':['attack']})
            final=json.loads(clicked.content[0].text)
            assert final['input_receipt']['applied_ticks']==2
            assert final['revision']==(5 if gui_readback else 4)
            assert final['game_ticks']['elapsed']==(9 if gui_readback else 8)
            if gui_readback:
                assert final['gui_readback']==dict(ok=True,before_revision=4,applied_ticks=1)
            else:
                assert 'gui_readback' not in final

    with socketserver.TCPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(exercise(server.server_address[1]))
        finally:
            server.shutdown()
            thread.join()
    assert [c.args[0]['use'] for c in game.step.call_args_list] == [1,1,0,1,0,0,0,0] + ([0] if gui_readback else [])


def test_pixel_control_uses_native_mouse_and_actor_image():
    from manipulation_agent.tools.mineexplorer import pixel_camera, catalog
    assert pixel_camera(640,360,[284,186],[320,180]) == pytest.approx([0.9,-5.4])
    assert pixel_camera(640,360,[320,180]) == [0,0]
    assert pixel_camera(640,360,[320,0]) == pytest.approx([-35,0])
    assert pixel_camera(640,360,[500,180])[1] > 0
    with pytest.raises(ValueError):
        pixel_camera(640,360,[640,180])
    assert 'point_input' not in {t['name'] for t in catalog(True)}
    assert 'point_input' in {t['name'] for t in catalog(True,True)}


def test_versioned_item_reference_has_no_scene_inputs():
    from manipulation_agent.tools.mineexplorer import catalog, reference_entry
    table=dict(game_version='1.16.5',source='public',entries={'sample_block':{
        'harvest_tools':['example_tool'],'hardness':2,'crafting':[{'count':n} for n in range(6)]}})
    entry=reference_entry(table,'Minecraft:Sample Block',1)
    assert entry['item']=='sample_block' and entry['harvest_tools']==['example_tool']
    assert entry['crafting']==[{'count':4},{'count':5}]
    assert not reference_entry(table,'absent')['ok'] and not reference_entry(table,'sample block',2)['ok']
    assert 'item_reference' in {tool['name'] for tool in catalog(manual=True)}
    assert 'item_reference' not in {tool['name'] for tool in catalog()}


def test_task_reference_uses_longest_public_names_and_retains_task_order():
    from manipulation_agent.tools.mineexplorer import task_reference
    table = dict(source='game manual', game_version='test', entries={
        'brick': {'harvest_tools':['tool']},
        'stone_brick': {'crafting':[{'count':2,'grid':[['stone', None], ['stone','stone']]}]},
        'oak_boat': {'harvest_tools':['axe']},
        'hidden_block': {'harvest_tools':['tool']}})
    notes = task_reference(table, 'Take oak boats, stone bricks, and an oak boat. Check brickwork.')
    assert list(notes['items']) == ['oak_boat', 'stone_brick']
    assert notes['items']['stone_brick']['one_recipe'] == dict(inputs={'stone':3}, yields=2)
    assert task_reference(table, 'Oak. Boat.')['items'] == {}


def test_task_reference_considers_public_materials_mentioned_after_product():
    from manipulation_agent.tools.mineexplorer import task_reference
    table = dict(source='manual', game_version='test', entries={
        'product': {'crafting': [{'ingredients':['a'], 'count':3}, {'ingredients':['b'], 'count':1}]},
        'a': {}, 'b': {}})
    assert task_reference(table, 'Prepare product using b.')['items']['product'] == {
        'recipe_count': 2, 'one_recipe': {'inputs':{'b':1}, 'yields':1}}
    assert task_reference(table, 'Prepare product.')['items']['product'] == {'recipe_count':2}


def test_native_camera_accepts_full_relative_pitch_and_rejects_bad_input_before_step(game):
    for camera in ([168, 0], [-180, 180], [180, -180]):
        act(game, 1, camera=camera)
        assert game.step.call_args.args[0]['camera'] == camera
    count = game.step.call_count
    for camera in ([181, 0], [0, -181], [float('nan'), 0], [True, 0], [0]):
        with pytest.raises(ValueError, match='delta_pitch'):
            act(game, 1, camera=camera)
    with pytest.raises(ValueError, match='Unknown native button: backspace'):
        act(game, 1, taps=['backspace'])
    assert game.step.call_count == count


def test_public_break_costs_are_conditioned_and_only_appear_with_new_catalog():
    from manipulation_agent.tools.mineexplorer import reference_entry, task_reference
    table = dict(source='manual', game_version='test', entries={'sample':{'harvest_tools':['stone_pickaxe'],'hardness':2}})
    assert 'break_time_source' not in task_reference(table, 'Mine sample.')
    table['break_time_source'] = {'conditions':'dry and grounded'}
    table['entries']['sample']['break_ticks'] = {'empty_hand':200, 'stone_pickaxe':15,'diamond_pickaxe':8}
    notes = task_reference(table, 'Mine sample.')
    assert notes['items']['sample']['break_ticks'] == {'empty_hand':200, 'stone_pickaxe':15}
    assert notes['break_time_source'] == table['break_time_source']
    assert reference_entry(table, 'sample')['break_ticks']['diamond_pickaxe'] == 8


def test_planning_mining_costs_use_only_named_blocks_and_distinguish_tool_eligibility():
    from manipulation_agent.tools.mineexplorer import planning_mining_costs
    table = dict(source='manual', game_version='test', break_time_source={'conditions':'dry'},
                 entries={k:{'harvest_tools':['diamond_pickaxe'], 'break_ticks':{
                     'empty_hand':100,'stone_pickaxe':50,'diamond_pickaxe':10}} for k in ('block_a','hidden')})
    result = planning_mining_costs(table, dict(evidence='observed block A', work=[]))
    assert list(result['blocks']) == ['block_a']
    b = result['blocks']['block_a']
    assert not b['empty_hand_meets_harvest_tool_requirement']
    assert b['options'] == [
        dict(tool='stone_pickaxe',break_ticks=50,ticks_saved_per_block=50,meets_harvest_tool_requirement=False),
        dict(tool='diamond_pickaxe',break_ticks=10,ticks_saved_per_block=90,meets_harvest_tool_requirement=True)]
    assert planning_mining_costs(table, dict(evidence='a nearby door', work=[])) is None
