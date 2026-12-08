import base64
import hashlib
import io
import json

import numpy as np
from PIL import Image

from manipulation_agent.agent.navigation_memory import NavigationMemory, VIEWS


def capture(revision, patterns):
    frames = []
    for view, seed in zip(VIEWS, patterns):
        # Large textured patches survive the small per-camera descriptor.
        rng = np.random.default_rng(seed)
        rgb = rng.integers(0, 255, (16, 16, 3), dtype=np.uint8)
        image = Image.fromarray(rgb).resize((128, 128), Image.Resampling.NEAREST)
        stream = io.BytesIO()
        image.save(stream, format='PNG')
        data = stream.getvalue()
        frames.append(dict(view=view, image_ref=f'rgb-{revision}-{view}', data=base64.b64encode(data).decode(),
                           mime_type='image/png', sha256=hashlib.sha256(data).hexdigest(), width=128, height=128))
    return frames


def test_arrival_recall_uses_earlier_arrival_photos_and_requires_several_views(tmp_path):
    from mcp import types
    from manipulation_agent.evidence_server import Feedback, txt

    path = tmp_path / 'memory'
    proxy = Feedback('evidence', path, revisit_memory=True)
    def observe(rev, patterns, *, nav='reached'):
        frames = capture(rev, patterns)
        args = dict(primitive='navigate_to', revision=rev-1,
                    target={'image_ref': f'rgb-{rev-1}-front', 'point': [.4,.5]}) if rev else {}
        raw = dict(ok=True, initialized=True,
                   effect={'primitive':'navigate_to', 'navigation_status':nav},
                   observation={'observation_mode':'rgb_only','revision':rev,
                                'images':[{k:v for k,v in f.items() if k!='data'} for f in frames]})
        result = proxy.receive('act' if rev else 'initialize', args, types.CallToolResult(content=[
            txt(raw), *[types.ImageContent(type='image', data=f['data'], mimeType=f['mime_type']) for f in frames]]))
        return json.loads(result.content[0].text).get('visual_history', {})

    observe(0, [33,34,35,36])
    observe(1, [1,2,3,4])
    observe(2, [21,22,23,24])
    assert 'similar_arrival' not in observe(3, [1,12,13,14])
    proxy = Feedback('evidence', path, revisit_memory=True)
    match = observe(4, [3,4,1,2])['similar_arrival']
    assert match['revision'] == 1
    assert match['image_refs'] == {v:f'rgb-1-{v}' for v in VIEWS}
    assert 'similar_arrival' not in observe(5, [3,4,1,2], nav='incomplete')


def advance(memory, prev, rev, patterns, name='act', *, ok=True):
    frames = capture(rev, patterns)
    args = dict(revision=rev-1, primitive='navigate_to', target=dict(image_ref=prev[0]['image_ref'], point=[.43,.81]))
    memory.observe(name, args, ok, {f['image_ref']:f for f in prev}, frames, rev)
    return frames


def start():
    memory = NavigationMemory()
    frames = capture(0, [1,2,3,4])
    memory.observe('initialize', {}, True, {}, frames, 0)
    note = memory.remember(dict(revision=0, name='Door', area='North', landmarks='Painting above a striped mat'))
    assert note['ok']
    return memory, frames


def test_unmoved_retry_and_quarter_turn_have_no_navigation_edge():
    memory, f = start()
    f = advance(memory, f, 1, [1,2,3,4])
    advance(memory, f, 2, [2,3,4,1])
    assert memory.state['edges'] == []
    assert memory.recall({'query':'place-1'})['route']['status'] == 'same_recorded_viewpoint'
    note = memory.remember(dict(revision=2, name='Mat', landmarks='Stripes at my feet'))
    assert note['place']['image_refs']['front'] == 'rgb-2-front'


def test_connected_route_tracks_authentic_selection_and_direction():
    memory, f = start()
    f = advance(memory, f, 1, [11,12,13,14])
    f = advance(memory, f, 2, [21,22,23,24])
    note = memory.remember(dict(revision=2, name='Door', area='South', landmarks='Two side windows'))
    assert note['place']['id'] != 'place-1'
    saved = json.loads(json.dumps(memory.state))
    memory = NavigationMemory(saved)
    reverse = memory.recall({'query':'place-1'})['route']
    assert reverse['total_hops'] == 2
    assert reverse['first_hops'][0]['direction'] == 'reverse_of_recorded_request'
    assert 'historical_selection' not in reverse['first_hops'][0]
    assert reverse['first_hops'][0]['toward_earlier_views']['front'] == 'rgb-1-front'
    memory.disconnect()
    frames = capture(4, [2,3,4,1])
    memory.observe('initialize', {}, True, {}, frames, 4)
    route = memory.recall({'query':'place-2'})['route']
    assert route['localization'] == 'visual_match_to_earlier_panorama'
    assert route['first_hops'][0]['historical_selection'] == dict(image_ref='rgb-0-front',view='front',point=[.43,.81])
    assert memory.recall({'query':'Door'})['total'] == 2


def test_ambiguous_corridor_and_continuity_gaps_never_merge_places():
    memory, f = start()
    f = advance(memory, f, 1, [10,11,12,13])
    memory.remember(dict(revision=1,name='Cabinet',landmarks='Two handles'))
    memory.disconnect()
    f = advance(memory, f, 3, [1,2,3,4], name='initialize')
    memory.disconnect()
    advance(memory, f, 4, [1,2,3,4], name='initialize')
    assert memory.recall({'query':'place-2'})['route']['status'] == 'ambiguous_viewpoint'
    assert len(memory.state['edges']) == 1
    memory.disconnect()
    f = capture(7,[1,41,42,43])
    memory.observe('initialize',{},True,{},f,7)
    assert memory.recall({'query':'place-1'})['route']['status'] == 'no_connected_route'
    advance(memory, f, 8, [7,8,9,10], ok=False)
    assert len(memory.state['edges']) == 1
    assert not memory.remember(dict(revision=5,name='X',landmarks='Out of date'))['ok']


def test_feedback_round_trip_and_default_off(tmp_path):
    from mcp import types
    from manipulation_agent.evidence_server import Feedback, txt
    frames = capture(0, [1,2,3,4])
    meta = [{k:v for k,v in f.items() if k!='data'} for f in frames]
    result = types.CallToolResult(content=[
        txt({'ok':True,'initialized':True,'private_pose':[99,98],'observation':dict(
            revision=0,observation_mode='rgb_only',images=meta)}),
        *[types.ImageContent(type='image',mimeType=f['mime_type'],data=f['data']) for f in frames]])
    baseline, treatment = Feedback('evidence'), Feedback('evidence',tmp_path/'state.json',navigation_memory=True)
    original = baseline.receive('initialize',{},result)
    enabled = treatment.receive('initialize',{},result)
    assert original.content == enabled.content and baseline.places is None
    assert len([p for p in enabled.content if p.type=='image']) == 4
    assert treatment.places.remember(dict(name='Hall',landmarks='Tile',revision=0))['ok']
    treatment.persist()
    resumed = Feedback('evidence',tmp_path/'state.json',navigation_memory=True)
    assert resumed.places.recall({'query':'Tile'})['total']==1
    assert 'private_pose' not in (tmp_path/'state.json').read_text()
    resumed.invalidate()
    assert resumed.places.recall({'query':'place-1'})['route']['status']=='current_camera_required'


def test_orb_localization_checks_multiple_cameras_and_an_ambiguous_runner_up():
    from manipulation_agent.agent.navigation_memory import local_features, recognized_view
    target = local_features(capture(0, [1, 2, 3, 4]))
    rotated = local_features(capture(15, [2, 3, 4, 1]))
    same_door = local_features(capture(11, [1, 28, 33, 34]))
    assert recognized_view(rotated, [(1, target), (2, same_door)]) == (1, False)
    assert recognized_view(rotated, [(1, target), (2, target)]) == (None, True)
    assert recognized_view(target, [(2, same_door)]) == (None, False)
