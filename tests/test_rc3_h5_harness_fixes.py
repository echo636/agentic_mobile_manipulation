"""Unit tests for rc3-h5 harness fixes (3 bugs + 2 explicit gaps + default-off invariance).

Strictly CPU-only, zero simulator imports.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from manipulation_agent import mcp_server
from manipulation_agent.agent.place_options import place_catalog, place_instructions
from manipulation_agent.agent.state_memory import (
    PRIVATE_ODOMETRY_KEY,
    STATE_MEMORY_LABEL_KEYS,
    StateMemory,
    state_memory_catalog,
)
from manipulation_agent.clients import base
from manipulation_agent.clients.codex import CodexAdapter
from manipulation_agent.clients.types import ClientConfig, PreparedProject
from manipulation_agent.tools import tool_specs
from manipulation_agent.tools.finish_evidence import FinishEvidence, parse_checklist


def _jpeg(colour=(100, 120, 140)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (64, 64), colour).save(buf, format='JPEG')
    return buf.getvalue()


def _proxy_stubs(rpc_handler, tools=None):
    img = _jpeg()
    sha = hashlib.sha256(img).hexdigest()
    catalog = tools if tools is not None else tool_specs('basic-skills')

    def fetch(url, *a, **k):
        if url.endswith('/healthz'):
            return json.dumps({'ready': True, 'tools': catalog}).encode()
        return img

    def rpc(url, name, arguments, request_id, **kw):
        res = rpc_handler(name, arguments)
        for frame in (res.get('observation') or {}).get('images') or []:
            frame.setdefault('sha256', sha)
            frame.setdefault('mime_type', 'image/jpeg')
        return res

    return fetch, rpc


# ------------------------------------------------------------------ Bug 1
def test_bug1_odometry_reaches_all_three_memories_and_never_leaks(tmp_path):
    """proxy_memory, finish_guard.memory, and finish_evidence.memory all match one container across a 90 deg turn."""
    rev_box = {'rev': -1}
    yaws = [90.0, 90.0, 90.0, 0.0, 0.0, 0.0]  # init, open(front), place_inside(front), look(-90), close(left), look

    def rpc(name, arguments):
        rev_box['rev'] += 1
        rev = rev_box['rev']
        yaw = yaws[min(rev, len(yaws) - 1)]
        frames = [{'view': v, 'image_ref': f'rgb-{rev + 1:05d}-{v}'} for v in ('front', 'back', 'left', 'right')]
        res = {
            'ok': True,
            'observation': {'revision': rev, 'observation_mode': 'rgb_only', 'images': frames},
            'execution_budget': {'steps_remaining': 100 - rev, 'steps_used': rev},
            'robot': {'hand': 'empty'},
            PRIVATE_ODOMETRY_KEY: {'yaw_deg': yaw, 'xy': [1.234, 5.678]},
        }
        if name == 'initialize':
            res['initialized'] = True
        elif name == 'act':
            res['effect'] = {'primitive': arguments['primitive'], 'status': 'completed'}
            if arguments['primitive'] == 'grasp':
                res['robot'] = {'hand': 'holding_item'}
        elif name == 'finish':
            return {'ok': True, 'closed': True, 'agent_outcome': arguments.get('outcome')}
        return res

    fetch, rpc_h = _proxy_stubs(rpc)
    guard_path = tmp_path / 'guard.json'
    ev_path = tmp_path / 'evidence_state.json'
    mem_path = tmp_path / 'proxy_mem.pkl'

    async def run():
        with patch('manipulation_agent.mcp_server.fetch', side_effect=fetch), \
                patch('manipulation_agent.mcp_server.rpc', side_effect=rpc_h):
            server = await mcp_server.create_server(
                'http://127.0.0.1:1',
                state_memory=True,
                finish_guard=True,
                guard_state=str(guard_path),
                finish_evidence=True,
                finish_evidence_dir=str(tmp_path / 'ev'),
                finish_evidence_state=str(ev_path),
                place_memory_state=str(mem_path),
            )
            t = server._tool_manager
            texts = []
            seq = [
                ('initialize', {}),
                ('act', {'primitive': 'open', 'revision': 0, 'target': {'image_ref': 'rgb-00001-front', 'point': [0.5, 0.4]}}),
                ('act', {'primitive': 'place_inside', 'revision': 1, 'target': {'image_ref': 'rgb-00002-front', 'point': [0.5, 0.4]}}),
                ('look', {'revision': 2, 'yaw_degrees': -90}),
                ('act', {'primitive': 'close', 'revision': 3, 'target': {'image_ref': 'rgb-00004-left', 'point': [0.5, 0.45]}}),
            ]
            for name, args in seq:
                out = await t.get_tool(name).fn(**args)
                texts += [c.text for c in out if c.type == 'text']
            return texts

    texts = asyncio.run(run())
    joined = '\n'.join(texts)
    assert PRIVATE_ODOMETRY_KEY not in joined
    assert '1.234' not in joined and '5.678' not in joined

    # All three internal StateMemory copies must agree: 1 container, verified closed!
    guard_state = json.loads(guard_path.read_text())
    guard_containers = guard_state['state_memory_data']['container_states']
    assert len(guard_containers) == 1
    cid = next(iter(guard_containers))
    assert guard_containers[cid]['state'] == 'closed' and guard_containers[cid]['verified_closed'] is True

    ev_state = json.loads(ev_path.read_text())
    ev_containers = ev_state['memory']['container_states']
    assert len(ev_containers) == 1
    assert ev_containers[cid]['state'] == 'closed' and ev_containers[cid]['verified_closed'] is True
    assert ev_state['enclosures'][cid]['placed'] == [2]
    assert ev_state['enclosures'][cid]['closed'] == 4

    from manipulation_agent.agent.place_options import load_memory
    proxy_mem = load_memory(mem_path)
    assert len(proxy_mem.container_states) == 1
    assert proxy_mem.container_states[cid]['state'] == 'closed'


# ------------------------------------------------------------------ Bug 2
def test_bug2_finish_evidence_persists_across_handoff_restart(tmp_path):
    """enclosures, ref_to_revision, rounds, first_checklist and non-visual receipts survive proxy restart."""
    state_file = tmp_path / 'ev_state.json'
    calls = []

    def judge_fn(text, images):
        calls.append((text, len(images)))
        idx = [int(l.split()[1].rstrip(':')) for l in text.splitlines()]
        return {i: ('yes', 'ok') for i in idx}, {'input_tokens': 10, 'output_tokens': 2}, 0.2

    from manipulation_agent.mcp_server import evidence_crops
    ev1 = FinishEvidence(judge=judge_fn, log_dir=tmp_path, crop=evidence_crops, state_path=state_file)
    for prim, rev in (('open', 10), ('place_inside', 11), ('close', 12), ('toggle_off', 13)):
        args = {'primitive': prim, 'target': {'image_ref': f'rgb-{rev:05d}-front', 'point': [0.5, 0.5]}}
        res = {
            'ok': True,
            'effect': {'primitive': prim, 'status': 'completed'},
            'observation': {'revision': rev, 'images': [{'image_ref': f'rgb-{rev + 1:05d}-front'}]},
            'execution_budget': {'steps_remaining': 90 - rev, 'steps_used': rev},
            'robot': {'hand': 'empty'},
        }
        ev1.observe('act', res, args)
    # First finish without checklist -> requests checklist (rounds becomes 1)
    fwd, payload, _ = ev1.on_finish({'outcome': 'achieved', 'reason': 'done'}, lambda r: _jpeg())
    assert not fwd and payload['error']['code'] == 'finish_evidence_required'

    # Simulate rolling handoff restart: brand-new FinishEvidence loading from state_file
    ev2 = FinishEvidence(judge=judge_fn, log_dir=tmp_path, crop=evidence_crops, state_path=state_file)
    assert ev2.rounds == 1
    assert ev2.ref_to_revision['rgb-00012-front'] == 11
    assert ev2.toggle_off_confirmed() is True
    ev2.observe('look', {
        'ok': True,
        'observation': {'revision': 20, 'images': [{'image_ref': 'rgb-00021-front'}]},
        'execution_budget': {'steps_remaining': 60},
        'robot': {'hand': 'empty'},
    })
    reason = (
        'ITEM: item -> enclosure | rgb-00012-front | 0.5, 0.5 | rgb-00021-front | 0.4, 0.5\n'
        'ITEM: hand empty | receipt\n'
        'ITEM: unit toggled off | receipt'
    )
    fwd, payload, _ = ev2.on_finish({'outcome': 'achieved', 'reason': reason}, lambda r: _jpeg())
    assert fwd and payload['finish_evidence']['decision'] == 'accepted'
    # Only the visual enclosure item + closed-now pair went to the visual judge (4 crops); hand & toggle_off did not
    assert len(calls) == 1 and calls[0][1] == 4


def test_bug2_nonvisual_public_receipts_and_relaxed_dropped_items(tmp_path):
    """hand_empty / toggle_off verify against public receipts honestly; reworded/merged items aren't dropped."""
    judge_calls = []

    def judge_fn(text, images):
        judge_calls.append(text)
        idx = [int(l.split()[1].rstrip(':')) for l in text.splitlines()]
        return {i: ('yes', 'ok') for i in idx}, {'input_tokens': 5, 'output_tokens': 1}, 0.1

    from manipulation_agent.mcp_server import evidence_crops
    ev = FinishEvidence(judge=judge_fn, log_dir=tmp_path, crop=evidence_crops)
    ev.observe('act', {
        'ok': True, 'effect': {'primitive': 'grasp', 'status': 'completed'},
        'observation': {'revision': 5, 'images': [{'image_ref': 'rgb-00006-front'}]},
        'execution_budget': {'steps_remaining': 50},
        'robot': {'hand': 'holding_item'},
    }, {'primitive': 'grasp'})
    # Holding an item + never toggled off -> BOTH must be rejected!
    fwd, payload, _ = ev.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: robot hand empty | receipt\n'
        'ITEM: device switched off | none'
    )}, lambda r: _jpeg())
    assert not fwd
    assert 'holding_item' in payload['error']['message']
    assert 'toggle_off' in payload['error']['message']
    assert judge_calls == []

    # Now place item (hand empty) and toggle_off -> both confirmed directly without calling visual judge!
    ev.observe('act', {
        'ok': True, 'effect': {'primitive': 'place_on_top', 'status': 'completed'},
        'observation': {'revision': 6, 'images': [{'image_ref': 'rgb-00007-front'}]},
        'execution_budget': {'steps_remaining': 49},
        'robot': {'hand': 'empty'},
    }, {'primitive': 'place_on_top'})
    ev.observe('act', {
        'ok': True, 'effect': {'primitive': 'toggle_off', 'status': 'completed'},
        'observation': {'revision': 7, 'images': [{'image_ref': 'rgb-00008-front'}]},
        'execution_budget': {'steps_remaining': 48},
        'robot': {'hand': 'empty'},
    }, {'primitive': 'toggle_off'})
    fwd, payload, _ = ev.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: hand is empty | receipt\n'
        'ITEM: device powered off | receipt'
    )}, lambda r: _jpeg())
    assert fwd and payload['finish_evidence']['decision'] == 'accepted'
    assert judge_calls == []

    # Relaxed dropped_items: merging plate 1 + plate 2 -> plates x2 & minor rewording pass; true omission caught
    ev_merge = FinishEvidence(judge=judge_fn, log_dir=tmp_path / 'm', crop=evidence_crops)
    ev_merge.observe('act', {
        'ok': True, 'observation': {'revision': 10, 'images': [{'image_ref': 'rgb-00011-front'}]},
        'execution_budget': {'steps_remaining': 40},
    }, {'primitive': 'place_on_top'})
    # Round 1 has stale image on one item so it gets sent back, setting first_checklist
    fwd, *_ = ev_merge.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: plate 1 -> dining table | rgb-00010-front | 0.3, 0.5\n'
        'ITEM: plate 2 -> dining table | rgb-00011-front | 0.6, 0.5\n'
        'ITEM: cup -> wooden table | rgb-00011-front | 0.8, 0.5'
    )}, lambda r: _jpeg())
    assert not fwd
    # Round 2 merges plates and slightly rewords cup -> accepted (not falsely dropped!)
    fwd, payload, _ = ev_merge.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: plates x2 -> dining table | rgb-00011-front | 0.45, 0.5\n'
        'ITEM: cup on table | rgb-00011-front | 0.8, 0.5'
    )}, lambda r: _jpeg())
    assert fwd and payload['finish_evidence']['decision'] == 'accepted'

    # Truly omitting cup must still be caught as dropped
    ev_drop = FinishEvidence(judge=judge_fn, log_dir=tmp_path / 'd', crop=evidence_crops)
    ev_drop.observe('act', {
        'ok': True, 'observation': {'revision': 10, 'images': [{'image_ref': 'rgb-00011-front'}]},
        'execution_budget': {'steps_remaining': 40},
    }, {'primitive': 'place_on_top'})
    ev_drop.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: plate -> table | rgb-00010-front | 0.3, 0.5\n'
        'ITEM: cup -> sink | rgb-00011-front | 0.8, 0.5'
    )}, lambda r: _jpeg())
    fwd, payload, _ = ev_drop.on_finish({'outcome': 'achieved', 'reason': (
        'ITEM: plate -> table | rgb-00011-front | 0.3, 0.5'
    )}, lambda r: _jpeg())
    assert not fwd and 'missing from this checklist' in payload['error']['message']


def test_parse_checklist_supports_receipt():
    items = parse_checklist('ITEM: hand empty | receipt\nITEM: cup -> table | rgb-00005-front | 0.2, 0.3')
    assert len(items) == 2
    assert items[0]['image_ref'] is None and items[0]['receipt_cited'] is True
    assert items[1]['image_ref'] == 'rgb-00005-front' and items[1]['receipt_cited'] is False


# ------------------------------------------------------------------ Bug 3
def test_bug3_mcp_handshake_0event_failures_retried_and_codex_timeout_120(tmp_path, monkeypatch):
    """0-event MCP handshake / init failures retry up to 3 times with backoff; codex startup_timeout_sec is 120."""
    sleeps = []
    orig_sleep = base.time.sleep
    monkeypatch.setattr(base, 'BWRAP_RETRY_WAIT_SECONDS', 2.0)
    monkeypatch.setattr(base.time, 'sleep', lambda s: sleeps.append(s) if s >= 1.0 else orig_sleep(s))

    # Case 1: timed out handshaking with MCP server (0 events) -> retries and succeeds on 3rd try
    count_file = tmp_path / 'cnt1'
    script1 = (
        f'n=$(cat {count_file} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {count_file}; '
        'if [ "$n" -lt 3 ]; then echo "Error: timed out handshaking with MCP server manipulation" >&2; exit 1; fi; '
        'echo \'{"type":"ok"}\'; exit 0'
    )
    res1 = base.run_process(PreparedProject(['sh', '-c', script1], None, None), tmp_path, 30)
    assert res1.returncode == 0
    assert sleeps == [2.0, 4.0]
    retries = json.loads((tmp_path / 'bwrap_retries.json').read_text())
    assert [r['reason'] for r in retries] == ['mcp_handshake_timeout', 'mcp_handshake_timeout']

    # Case 2: required MCP servers failed to initialize (0 events) -> retries up to 3 times (4 total starts)
    out2 = tmp_path / 'case2'
    out2.mkdir()
    sleeps.clear()
    script2 = 'echo "MCP startup failed: required MCP servers failed to initialize" >&2; exit 1'
    res2 = base.run_process(PreparedProject(['sh', '-c', script2], None, None), out2, 30)
    assert res2.returncode == 1
    assert sleeps == [2.0, 4.0, 6.0]
    retries2 = json.loads((out2 / 'bwrap_retries.json').read_text())
    assert len(retries2) == 3 and all(r['reason'] == 'mcp_init_failed' for r in retries2)

    # Case 3: non-empty model_events.jsonl -> NOT retried
    out3 = tmp_path / 'case3'
    out3.mkdir()
    sleeps.clear()
    script3 = 'echo \'{"type":"x"}\'; echo "timed out handshaking with MCP server" >&2; exit 1'
    res3 = base.run_process(PreparedProject(['sh', '-c', script3], None, None), out3, 30)
    assert res3.returncode == 1 and sleeps == [] and not (out3 / 'bwrap_retries.json').exists()

    # Case 4: CodexAdapter sets startup_timeout_sec=120
    out4 = tmp_path / 'codex_proj'
    out4.mkdir()
    cfg = ClientConfig(
        client='codex', model='gpt-6.1-sol', instruction='Do task',
        mcp_command='/usr/bin/python', mcp_args=['-m', 'manipulation_agent.mcp_server'],
        output=out4, timeout=None, agent_profile='minimal', isolate_client_storage=False,
    )
    proj = CodexAdapter().prepare_project(cfg, 'Inst', ['initialize', 'act', 'finish'])
    assert 'mcp_servers.manipulation.startup_timeout_sec=120' in proj.argv


# ------------------------------------------------------------------ Gap 4
def test_gap4_place_guidance_only_when_enabled(tmp_path):
    """name_here / return_to guidance appears in catalog, server instructions and initialize ONLY when active."""
    assert place_instructions() == ''
    assert 'name_here' in place_instructions(names=True) and 'return_to' not in place_instructions(names=True)
    assert 'return_to' in place_instructions(ret=True) and 'name_here' not in place_instructions(ret=True)
    both = place_instructions(names=True, ret=True)
    assert 'name_here' in both and 'return_to' in both
    for banned in ('fridge', 'kitchen', 'bedroom', 'hotdog', 'tray', 'microwave'):
        assert banned not in both.lower()

    def rpc(name, arguments):
        return {
            'ok': True, 'initialized': True,
            'observation': {'revision': 0, 'observation_mode': 'rgb_only', 'images': [
                {'view': 'front', 'image_ref': 'rgb-00001-front'}]},
        }

    fetch, rpc_h = _proxy_stubs(rpc)

    async def run(on):
        with patch('manipulation_agent.mcp_server.fetch', side_effect=fetch), \
                patch('manipulation_agent.mcp_server.rpc', side_effect=rpc_h):
            opts = {'state_memory': True, 'place_names': True, 'place_return': True} if on else {}
            server = await mcp_server.create_server('http://127.0.0.1:1', **opts)
            init_out = json.loads((await server._tool_manager.get_tool('initialize').fn())[0].text)
            act_tool = server._tool_manager.get_tool('act')
            return server.instructions, init_out, act_tool.description, act_tool.parameters

    off_inst, off_init, off_desc, off_params = asyncio.run(run(False))
    on_inst, on_init, on_desc, on_params = asyncio.run(run(True))
    assert 'name_here' not in off_inst and 'return_to' not in off_inst
    assert 'place_guidance' not in off_init
    assert 'name_here' not in off_params['properties'] and 'place' not in off_params['properties']

    assert 'name_here' in on_inst and 'return_to' in on_inst
    assert on_init.get('place_guidance') == both
    assert 'name_here' in on_desc and 'return_to' in on_desc
    assert 'description' in on_params['properties']['name_here']
    assert 'description' in on_params['properties']['place']


# ------------------------------------------------------------------ Gap 5
def test_gap5_state_memory_labels_exposed_only_when_on_and_stripped_before_bridge(tmp_path):
    """Optional item_label/target_label appear in act schema when --state-memory on, strip before RPC, render clearly."""
    base_cat = tool_specs('minimal')
    assert state_memory_catalog(base_cat, enabled=False) is base_cat
    on_cat = state_memory_catalog(base_cat, enabled=True)
    act_props = next(s for s in on_cat if s['name'] == 'act')['inputSchema']['properties']
    for k in STATE_MEMORY_LABEL_KEYS:
        assert k in act_props
        assert k not in next(s for s in base_cat if s['name'] == 'act')['inputSchema']['properties']

    forwarded = []
    rev_box = {'rev': 0}

    def rpc(name, arguments):
        forwarded.append((name, dict(arguments)))
        rev_box['rev'] += 1
        rev = rev_box['rev']
        prim = arguments.get('primitive', name)
        return {
            'ok': True,
            'effect': {'primitive': prim, 'status': 'completed'},
            'observation': {'revision': rev, 'observation_mode': 'rgb_only', 'images': [
                {'view': 'front', 'image_ref': f'rgb-{rev + 1:05d}-front'}]},
            'execution_budget': {'steps_used': rev, 'steps_remaining': 100 - rev},
            'robot': {'hand': 'holding_item' if prim == 'grasp' else 'empty'},
        }

    fetch, rpc_h = _proxy_stubs(rpc, tools=tool_specs('minimal'))

    async def run():
        with patch('manipulation_agent.mcp_server.fetch', side_effect=fetch), \
                patch('manipulation_agent.mcp_server.rpc', side_effect=rpc_h):
            off_srv = await mcp_server.create_server('http://127.0.0.1:1', state_memory=False)
            assert 'item_label' not in off_srv._tool_manager.get_tool('act').parameters['properties']

            on_srv = await mcp_server.create_server('http://127.0.0.1:1', state_memory=True)
            act_tool = on_srv._tool_manager.get_tool('act')
            assert 'item_label' in act_tool.parameters['properties']
            assert 'target_label' in act_tool.parameters['properties']

            r1 = json.loads((await act_tool.fn(
                primitive='open', revision=0, target={'image_ref': 'rgb-00001-front', 'point': [0.5, 0.4]},
                target_label='top cabinet',
            ))[0].text)
            r2 = json.loads((await act_tool.fn(
                primitive='grasp', revision=1, target={'image_ref': 'rgb-00002-front', 'point': [0.3, 0.5]},
                item_label='red mug',
            ))[0].text)
            r3 = json.loads((await act_tool.fn(
                primitive='place_inside', revision=2, target={'image_ref': 'rgb-00003-front', 'point': [0.5, 0.4]},
                target_label='top cabinet',
            ))[0].text)
            r4 = json.loads((await act_tool.fn(
                primitive='close', revision=3, target={'image_ref': 'rgb-00004-front', 'point': [0.5, 0.4]},
            ))[0].text)
            return r1, r2, r3, r4

    r1, r2, r3, r4 = asyncio.run(run())
    # Bridge RPC must NEVER receive item_label / target_label
    for _, fargs in forwarded:
        assert 'item_label' not in fargs and 'target_label' not in fargs

    assert 'holding(red mug)' in r2['state_memory']['summary']
    assert r2['state_memory']['hand_holding']['item'] == 'red mug'
    assert 'top cabinet@loc_0[closed, robot placed 1 item(s) inside (red mug); other contents not tracked]' in r4['state_memory']['summary']
    assert 'red mug->inside:top cabinet' in r4['state_memory']['summary']
    assert 'top cabinet' in r4['state_memory']['verified_closed_containers']


def test_gap5_unlabeled_remains_anonymous_and_late_label_merges_container():
    """Without labels, anonymous item_1/container_1 stay byte-compatible; labeling an open container merges it."""
    m = StateMemory()
    m.observe('act', {'primitive': 'open', 'target': {'image_ref': 'rgb-00001-front', 'point': [0.5, 0.4]}}, {
        'ok': True, 'effect': {'primitive': 'open', 'status': 'completed'},
        'observation': {'revision': 1, 'images': []}, 'execution_budget': {'steps_used': 1},
    })
    assert 'container_1' in m.container_states
    # Close with target_label matches existing open container_1 instead of duplicating it
    m.observe('act', {'primitive': 'close', 'target': {'image_ref': 'rgb-00002-front', 'point': [0.5, 0.4]},
                      'target_label': 'upper shelf'}, {
        'ok': True, 'effect': {'primitive': 'close', 'status': 'completed'},
        'observation': {'revision': 2, 'images': []}, 'execution_budget': {'steps_used': 2},
    })
    assert list(m.container_states.keys()) == ['container_1']
    assert m.container_states['container_1']['state'] == 'closed'
    assert 'container_1(upper shelf)' in m.render_memory_summary()


def test_default_off_parameters_and_zero_executors_touch():
    sig = inspect.signature(mcp_server.create_server)
    assert sig.parameters['finish_evidence_state'].default is None
    assert sig.parameters['state_memory'].default is False
    assert sig.parameters['place_names'].default is False
    assert sig.parameters['place_return'].default is False


def test_controller_and_proxy_catalog_match_across_switch_combinations():
    """Preflight schema check requires exact schema identity between controller catalog and mcp_server tools."""
    from manipulation_agent.tools.zoom_select import two_step_catalog

    base_tools = tool_specs('basic-skills')
    fetch, rpc_h = _proxy_stubs(lambda name, args: {'ok': True}, tools=base_tools)

    async def proxy_schemas(**opts):
        with patch('manipulation_agent.mcp_server.fetch', side_effect=fetch), \
                patch('manipulation_agent.mcp_server.rpc', side_effect=rpc_h):
            srv = await mcp_server.create_server('http://127.0.0.1:1', **opts)
            return {t.name: t.parameters for t in srv._tool_manager.list_tools()}

    combos = [
        {},
        {'state_memory': True},
        {'state_memory': True, 'place_names': True, 'place_return': True},
        {'state_memory': True, 'place_names': True, 'place_return': True, 'two_step_select': True},
    ]
    for opts in combos:
        expected = base_tools
        if opts.get('two_step_select'):
            expected = two_step_catalog(expected)
        if opts.get('state_memory'):
            expected = state_memory_catalog(expected, enabled=True)
        if opts.get('place_names') or opts.get('place_return'):
            expected = place_catalog(expected, names=bool(opts.get('place_names')), ret=bool(opts.get('place_return')))
        wanted = {s['name']: s['inputSchema'] for s in expected}
        found = asyncio.run(proxy_schemas(**opts))
        assert found == wanted, opts

