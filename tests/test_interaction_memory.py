"""Exercise the opt-in feature at the boundary between public observations and the actor."""
import asyncio
import base64
import hashlib
import io
import json
from types import SimpleNamespace

from PIL import Image
import pytest

from manipulation_agent.memory_server import EpisodeMemory, memory_catalog, create_server
from manipulation_agent.agent.interaction_memory import VIEWS


def options(path, **kwargs):
    return dict(dict(directory=str(path), visual_history=True, state_memory=True, rolling_steps=0,
                     rolling_images=0, notes=False, interaction_memory=True), **kwargs)


def snapshot(rev, **fields):
    parts, images = [], []
    for i, view in enumerate(VIEWS):
        b = io.BytesIO()
        Image.new('RGB', (160, 120), (rev * 30, i * 60, 100)).save(b, format='JPEG')
        raw = b.getvalue()
        parts.append(SimpleNamespace(type='image', data=base64.b64encode(raw).decode()))
        images.append(dict(view=view, image_ref=f'r{rev}-{view}', sha256=hashlib.sha256(raw).hexdigest()))
    body = dict(ok=True, observation=dict(revision=rev, images=images))
    body.update(fields)
    return body, parts


def act(rev, label='Alpha', view='front', point=(0, 1)):
    return dict(primitive='grasp', revision=rev, item_label=label,
                target=dict(image_ref=f'r{rev}-{view}', point=list(point)))


def begin(tmp_path, **opts):
    m = EpisodeMemory(options(tmp_path, **opts))
    assert m.record('initialize', {}, *snapshot(0, initialized=True)) == []
    return m


def test_explicit_opt_in_and_read_only(tmp_path):
    catalog = memory_catalog([], options(tmp_path, interaction_memory=False))
    assert all(s['name'] != 'recall_interaction' for s in catalog)
    memory = begin(tmp_path, interaction_memory=False)
    assert not memory.record('act', act(0), *snapshot(1))
    assert not (tmp_path / 'interactions.json').exists()
    for flag in ('visual_history', 'state_memory'):
        with pytest.raises(ValueError):
            memory_catalog([], options(tmp_path, **{flag: False}))
    for solver in (False, True):
        tools = memory_catalog([], options(tmp_path, actor_solver=solver, schedule_execution_review=solver))
        history, = [t for t in tools if t['name'] == 'recall_interaction']
        assert history['annotations']['readOnlyHint']


def test_repeated_label_recalls_first_selection_across_restart(tmp_path):
    memory = begin(tmp_path)
    args = act(0, view='back')
    args['target']['private'] = 'NEVER'
    assert not memory.record('act', args, *snapshot(1, private='NEVER', effect=dict(private='NEVER')))
    assert not memory.record('act', act(1, 'alpha two'), *snapshot(2))
    memory = EpisodeMemory(options(tmp_path))
    body, parts = snapshot(3)
    (caption, jpeg), = memory.record('act', act(2, '  ALPHA '), body, parts)
    assert 'Historical selection' in caption and 'RGB view=' not in caption
    old = body['interaction_history']
    assert old['reason'] == 'earliest_same_grasp_label'
    assert old['selection'] == dict(before_revision=0, revision=1, primitive='grasp',
                                    item_label='Alpha', point=[0, 1], image_ref='r0-back',
                                    view='back', views={v: f'r0-{v}' for v in VIEWS})
    assert 'NEVER' not in (tmp_path / 'interactions.json').read_text()
    panel = Image.open(io.BytesIO(jpeg))
    assert panel.format == 'JPEG'
    # Selected BACK, its crop, RIGHT and LEFT all come from revision 0.
    for xy, level in [((200, 180), 120), ((600, 180), 120), ((200, 660), 60), ((600, 660), 180)]:
        r, g, b = panel.getpixel(xy)
        assert r < 5 and abs(g - level) < 4 and abs(b - 100) < 4
    assert memory.images == 5 and len(memory.gallery.latest_refs) == 4
    assert all(x.startswith('r3-') for x in memory.gallery.latest_refs)
    assert len(list(tmp_path.glob('frame-*'))) == 16
    preview, images = asyncio.run(memory.recall('recall_interaction', dict(label='alpha')))
    assert [q['revision'] for q in preview['index']] == [1, 3]
    assert images[0][1] == jpeg
    assert memory.images == 6 and memory.steps == 1
    info, images = asyncio.run(memory.recall('recall_interaction', dict(revision=3)))
    assert info['interaction_history']['selection']['image_ref'] == 'r2-front'
    listing, images = asyncio.run(memory.recall('recall_interaction', {}))
    assert len(listing['index']) == 3 and not images
    assert not memory.interactions.query(revision=8)[1]
    assert not memory.interactions.query(label='  ')[0]['index']
    assert not begin(tmp_path / 'separate').interactions.rows


@pytest.mark.parametrize('args,rev,change', [
    (act(0), 1, {'ok': False}),
    (act(0), 1, {'error': {'action_step_used': False}}),
    (act(0), 1, {'outcome': 'failed'}),
    (act(0), 1, {'hand': {'state': 'empty'}}),
    (act(0), 1, {'effect': {'local_adjustment': {'operation_committed': False}}}),
    (act(0), 1, {'effect': {'primitive': 'open'}}),
    (act(0), 2, {}),
    (act(1), 2, {}),
    (act(0, view='fabricated'), 1, {}),
    (act(0, point=(1.01, 0)), 1, {}),
    (dict(act(0), primitive='navigate_to'), 1, {}),
])
def test_no_stale_or_uncommitted_selection(tmp_path, args, rev, change):
    memory = begin(tmp_path)
    assert not memory.record('act', args, *snapshot(rev, **change))
    assert not memory.interactions.rows


def test_requested_reference_and_missing_source(tmp_path):
    memory = begin(tmp_path)
    args = dict(act(0, label=None, view='left'), primitive='close', target_label='Cabinet')
    memory.record('act', args, *snapshot(1))
    memory.record('look', {'revision': 1}, *snapshot(2))
    current = set(memory.gallery.latest_refs)
    assert memory.interactions.query(label='CABINET')[1]
    def reference(ref, request='r0-left'):
        body, parts = snapshot(2, initialized=True, reference_image=dict(image=dict(image_ref=ref)))
        panels = memory.record('initialize', {'reference_image_ref': request}, body, parts)
        return body, panels
    assert not reference('r0-front')[1]
    assert not reference('r0-front', 'r0-front')[1]
    assert reference('r0-left')[1]
    assert len(memory.gallery.records) == 3 and memory.gallery.latest_refs == current
    memory.image_path('r0-left').unlink()
    body, panels = reference('r0-left')
    assert not panels and body['interaction_history']['panel_available'] is False
    assert body['ok'] and memory.gallery.latest_refs == current


def test_io_failure_preserves_successful_action(tmp_path, monkeypatch):
    memory = begin(tmp_path)
    def fail(*a, **kw):
        raise OSError('disk failure')
    monkeypatch.setattr('manipulation_agent.agent.interaction_memory.write_json', fail)
    body, parts = snapshot(1, effect={'status': 'completed'})
    assert not memory.record('act', act(0), body, parts)
    assert body['ok'] and body['effect']['status'] == 'completed'
    assert memory.gallery.records[-1]['revision'] == 1


def test_live_mcp_wrapper_preserves_camera_order_and_labels_stay_local(tmp_path):
    from mcp import types
    class Upstream:
        def __init__(self):
            self.calls = []
        async def list_tools(self):
            return SimpleNamespace(tools=[types.Tool(name=n, description=n, inputSchema={
                'type': 'object', 'properties': {}}) for n in ('initialize', 'act')])
        async def call_tool(self, name, args):
            self.calls.append((name, args))
            body, parts = snapshot(len(self.calls) - 1)
            content = [types.TextContent(type='text', text=json.dumps(body))]
            for p in parts:
                content.append(types.ImageContent(type='image', mimeType='image/jpeg', data=p.data))
            return types.CallToolResult(content=content)
    async def run():
        stub = Upstream()
        server = await create_server(stub, options(tmp_path))
        async def call(name, args):
            return await server._tool_manager.get_tool(name).fn(**args)
        await call('initialize', {})
        await call('act', act(0))
        response = await call('act', act(1))
        assert all('item_label' not in args for _, args in stub.calls)
        assert [p.type for p in response.content] == ['text'] + ['image'] * 4 + ['text', 'image']
        assert [p.data for p in response.content[1:5]] == [p.data for p in snapshot(2)[1]]
        old = await call('recall_interaction', {'revision': 1})
        assert old.content[-1].data == response.content[-1].data
        assert len(stub.calls) == 3
    asyncio.run(run())
