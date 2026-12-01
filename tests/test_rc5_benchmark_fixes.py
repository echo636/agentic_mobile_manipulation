"""rc5 (2026-12-01, benchmark side): simulator-free tests of the three fixes.
1. MAS_LOCAL_OPENING_STANCE: local approach of open / place_inside / grasp stands in front of a sideways opening.
2. MAS_ATTACHED_CONTENTS: a part attached to a carried object counts as kept (bulb in a lamp).
3. MAS_TOGGLE_STATE_RECEIPT: toggle receipts say whether the switch changed."""
import sys
from types import ModuleType, SimpleNamespace

import pytest

from manipulation_agent.executors import opening_stance as OS
from manipulation_agent.executors import placement_stable as ST
from manipulation_agent.executors.local_rgb import LocalRGBManipulation


# ---------- 1. local opening stance ----------
def test_local_switch_default_on_and_needs_global(monkeypatch):
    monkeypatch.delenv('MAS_OPENING_STANCE', raising=False); monkeypatch.delenv('MAS_LOCAL_OPENING_STANCE', raising=False)
    assert OS.local_enabled() is True
    monkeypatch.setenv('MAS_LOCAL_OPENING_STANCE', 'off'); assert OS.local_enabled() is False
    monkeypatch.setenv('MAS_LOCAL_OPENING_STANCE', 'on'); monkeypatch.setenv('MAS_OPENING_STANCE', 'off')
    assert OS.local_enabled() is False


def test_in_front_t7_west_cabinet_side_stance():
    # T7 r6 west cabinet: body centre (21.04, 25.25), opening faces +x, front face x = 21.27
    front, normal = [21.27, 25.25], [1.0, 0.0]
    ok, along, lat = OS.in_front((21.58, 24.30), front, normal)          # observed side stance (ladder v4 run)
    assert not ok and along == pytest.approx(0.31) and lat == pytest.approx(0.95)
    assert OS.in_front((22.15, 25.25), front, normal)[0]                 # gate-3 A stance (navigate_to)
    assert OS.in_front((22.17, 25.40), front, normal)[0]                 # a pick_front_cell cell stays in front
    assert not OS.in_front((21.40, 25.25), front, normal)[0]             # too close to the door


def test_pick_front_cell_is_always_in_front():
    front, normal = [0.0, 0.0], [0.0, 1.0]
    pts = [(x / 10, y / 10) for x in range(-15, 16) for y in range(-5, 20)]
    k = OS.pick_front_cell(pts, [0.5] * len(pts), 1.0, front, normal)
    assert k is not None and OS.in_front(pts[k], front, normal)[0]


class _Op(SimpleNamespace):
    pass


class _Backend(LocalRGBManipulation):
    def __init__(self, pose, info):
        self.pose, self.info, self.records = pose, info, []

    def _local_pose(self):
        return self.pose

    def _local_record(self, **data):
        self.records.append(data)


def _ready(monkeypatch, backend, primitive, near, info_calls):
    monkeypatch.setattr(OS, 'opening_info', lambda b, o, p, inside_only=False: (info_calls.append(inside_only), b.info)[1])
    op = _Op(reach_m=1.0)
    point = [backend.pose[0] + (0.5 if near else 3.0), backend.pose[1], 0.8]
    return op, backend._local_ready(primitive, object(), point, op), point


SIDE = {'normal': [1.0, 0.0], 'face_center': [21.27, 25.25], 'body': 'cabinet_west'}


def test_side_stance_within_reach_repositions_once(monkeypatch):
    monkeypatch.delenv('MAS_LOCAL_OPENING_STANCE', raising=False); monkeypatch.delenv('MAS_OPENING_STANCE', raising=False)
    calls = []
    b = _Backend((21.58, 24.30, 1.9), SIDE)
    op, ready, point = _ready(monkeypatch, b, 'open', True, calls)
    assert ready is False and op.opening_front_note['reposition'] is True and calls == [True]
    # after the approach the check is reach only (no loop, no out_of_reach from a missing front cell)
    assert b._local_ready('open', object(), point, op) is True and calls == [True]
    assert b.records and b.records[0]['phase'] == 'opening_front_check'


def test_front_stance_and_other_cases_unchanged(monkeypatch):
    monkeypatch.delenv('MAS_LOCAL_OPENING_STANCE', raising=False); monkeypatch.delenv('MAS_OPENING_STANCE', raising=False)
    calls = []
    assert _ready(monkeypatch, _Backend((22.15, 25.25, 3.14), SIDE), 'place_inside', True, calls)[1] is True
    assert _ready(monkeypatch, _Backend((21.58, 24.30, 1.9), SIDE), 'close', True, calls)[1] is True        # not local
    assert _ready(monkeypatch, _Backend((21.58, 24.30, 1.9), {'status': 'not_openable'}), 'grasp', True, calls)[1] is True
    assert _ready(monkeypatch, _Backend((21.58, 24.30, 1.9), SIDE), 'grasp', False, calls)[1] is False      # plain reach
    monkeypatch.setenv('MAS_LOCAL_OPENING_STANCE', 'off')
    assert _ready(monkeypatch, _Backend((21.58, 24.30, 1.9), SIDE), 'open', True, calls)[1] is True         # rc4


def test_inside_only_ignores_items_on_top_of_a_drawer_counter():
    class Body:
        name = 'counter'; links = {}
        def __init__(self): self.states = {}
        aabb = ([0, 0, 0], [1, 0.6, 0.9])
    body = Body()
    backend = SimpleNamespace(env=SimpleNamespace(scene=SimpleNamespace(objects=[body])))
    import manipulation_agent.executors.opening_stance as M
    orig = M._openable
    try:
        M._openable = lambda o: o is body
        assert M._container_of_point(backend, None, [0.5, 0.3, 0.91]) is body                     # rc2 rule (margin)
        assert M._container_of_point(backend, None, [0.5, 0.3, 0.91], inside_only=True) is None    # on top
        assert M._container_of_point(backend, None, [0.5, 0.3, 0.50], inside_only=True) is body    # inside
    finally:
        M._openable = orig


# ---------- 2. attached contents ----------
def _patch_states(monkeypatch, with_attached=True):
    og = ModuleType('omnigibson'); st = ModuleType('omnigibson.object_states')
    st.OnTop, st.Inside = 'OnTop', 'Inside'
    if with_attached:
        st.AttachedTo = 'AttachedTo'
    og.object_states = st
    monkeypatch.setitem(sys.modules, 'omnigibson', og)
    monkeypatch.setitem(sys.modules, 'omnigibson.object_states', st)


class _Obj:
    def __init__(self, name, attached_to=()):
        self.name, self._att = name, set(attached_to)
        self.states = {'OnTop': type('S', (), {'get_value': lambda s, o: False})(),
                       'Inside': type('S', (), {'get_value': lambda s, o: False})(),
                       'AttachedTo': type('S', (), {'get_value': lambda s, o: o in self._att})()}

    def get_position_orientation(self):
        return ([0, 0, 1], [0, 0, 0, 1])


def test_bulb_attached_to_lamp_is_kept(monkeypatch):
    _patch_states(monkeypatch)
    monkeypatch.delenv('MAS_ATTACHED_CONTENTS', raising=False)
    lamp = _Obj('lamp'); bulb = _Obj('bulb', attached_to=[lamp])
    before = {'held_standing': False, 'neighbours': [], 'contents': [bulb]}
    assert ST.after_settle(None, lamp, before)['carried_contents_kept'] is True
    parent_side = _Obj('lamp2'); child = _Obj('bulb2'); parent_side._att.add(child)   # attachment stored on the carrier
    assert ST.after_settle(None, parent_side, {**before, 'contents': [child]})['carried_contents_kept'] is True
    bulb._att.clear()                                                                  # detached and fallen off
    assert ST.after_settle(None, lamp, before)['carried_contents_kept'] is False
    bulb._att.add(lamp)
    monkeypatch.setenv('MAS_ATTACHED_CONTENTS', 'off')                                 # rc4 behaviour
    assert ST.after_settle(None, lamp, before)['carried_contents_kept'] is False


def test_attached_contents_without_attached_state_module(monkeypatch):
    _patch_states(monkeypatch, with_attached=False)
    lamp = _Obj('lamp'); bulb = _Obj('bulb', attached_to=[lamp])
    assert ST.after_settle(None, lamp, {'held_standing': False, 'neighbours': [], 'contents': [bulb]}
                           )['carried_contents_kept'] is False


# ---------- 3. toggle receipt ----------
def _harness(tmp_path, details):
    from manipulation_agent.observations.mock_rgb import MockRGBBackend
    from manipulation_agent.records import Recorder
    from manipulation_agent.runtime.vision_harness import VisionHarness
    root = tmp_path / 'run'
    backend = MockRGBBackend(root)
    backend.execute_visual = lambda primitive, target, max_steps, **kw: dict(details)
    return VisionHarness(backend, Recorder(root, {'backend': 'mock', 'observation_mode': 'rgb_only'}), profile='minimal')


def _act(h, primitive):
    obs = h.call('initialize', {}, 'initialize')['observation']
    return h.call('act', {'primitive': primitive, 'revision': obs['revision'],
                          'target': {'image_ref': obs['images'][0]['image_ref'], 'point': [.5, .5]}}, 'action')


@pytest.mark.parametrize('primitive,changed,state,text', [
    ('toggle_on', True, 'switched_on', 'now switched on'),
    ('toggle_on', False, 'none', 'already switched on'),
    ('toggle_off', True, 'switched_off', 'now switched off'),
    ('toggle_off', False, 'none', 'already switched off'),
])
def test_toggle_receipt_through_harness(tmp_path, primitive, changed, state, text):
    r = _act(_harness(tmp_path, {'toggle_state_changed': changed,
                                 'local_manipulation': {'repositions': 0, 'primitive_attempts': 1}}), primitive)
    assert r['ok'] and r['effect']['state_change'] == state and text in r['effect']['message']
    assert r['effect']['local_adjustment']['operation_committed'] is True      # wrapper receipt still there


def test_no_toggle_field_no_change(tmp_path):
    r = _act(_harness(tmp_path, {}), 'toggle_on')                              # MAS_TOGGLE_STATE_RECEIPT=off: rc4
    assert r['ok'] and 'state_change' not in r['effect'] and 'message' not in r['effect']
    r = _act(_harness(tmp_path / 'b', {'toggle_state_changed': False}), 'open')  # only toggles
    assert 'state_change' not in r['effect']


def test_local_reposition_marks_front_only_when_within_reach(monkeypatch):
    monkeypatch.delenv('MAS_LOCAL_OPENING_STANCE', raising=False); monkeypatch.delenv('MAS_OPENING_STANCE', raising=False)
    seen = {}

    class B(_Backend):
        steps = 0
        def _navigate(self, target, max_steps, *, for_manipulation=False):
            seen.update(front_only=target.front_only, local=target.local_opening_stance, fm=for_manipulation)
            return {}
    b = B((21.58, 24.30, 1.9), SIDE)
    op = SimpleNamespace(reach_m=1.4, step_limit=100, start_steps=0)
    b._local_reposition('open', object(), [21.04, 25.25, 0.8], op)          # 1.09 m: within reach
    assert seen == {'front_only': True, 'local': True, 'fm': True}
    b._local_reposition('open', object(), [25.0, 25.25, 0.8], op)           # far: rc1 fallback allowed
    assert seen['front_only'] is False
