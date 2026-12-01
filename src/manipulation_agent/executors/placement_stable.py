"""rc2 MAS_PLACE_STABLE_CHECK (2026-11-22, benchmark side, coordinator 10:59 II): a placement counts as placed only
when the item is still standing (if it was standing), its carried contents are still on it, and it has come to rest.

Split out of MAS_PLACE_TRANSACTIONAL (which from now on only decides whether a failed release is rolled back).
Why: TEA_TRACE_20261122 -- a tea bottle released 3 cm inside a tray edge fell over and lay still on the tray; every
existing check passed (it is on the tray, supported, at rest), so the receipt was `passed` 6/6. And `settled` never
counted (placement.py: residual motion was diagnostic only), so an item still rolling also passed.

When the switch is on, three post-release checks join the support check; the rc1 A5 settle fallback (same pose + up
to 2 nearby candidates) treats them like any other failed check:
  - upright_kept: an item that was standing when it was picked up (tilt <= 15 deg at its pre-grasp rest pose) must not
    end tilted > 45 deg; movable items standing on / in the target before the release must not end > 45 deg.
  - carried_contents_kept: when a carrier is put down, every carried item is still OnTop / Inside the carrier.
    rc5 (2026-12-01, MAS_ATTACHED_CONTENTS, default on): a part attached to the carrier (AttachedTo, either direction:
    a bulb fitted into a lamp) also counts as kept. Before: T3 r9 -- a lamp carried with its bulb attached was
    rejected on every release (only carried_contents_kept failed; the bulb is attached, not OnTop / Inside), neon
    ctrl/v3 4 and 6 rejections in a row, then the lamp was dropped and toppled. Off = rc4.
  - settled counts: after the normal settling, up to EXTRA_SETTLE_STEPS more simulation steps run while the measured
    pose window (RestingMotionWindow, 0.25 s, <= 2 mm, <= 2 deg) is not stable; still not stable = failed.
    Extra steps do not change robot time (the robot clock only notes that physics ran).
Independent of MAS_PLACE_TRANSACTIONAL: stable check alone -> a failed release ends as result_unconfirmed (the item
stays where it fell, the receipt says so); both on -> the release is rolled back and the receipt is not_placed.
On (default in rc2); off restores the 1d19707 behaviour.
"""
import math
import os

STANDING_MAX_DEG = 15.
FALLEN_MIN_DEG = 45.
EXTRA_SETTLE_STEPS = 100
FLAT_MAX_HEIGHT_M = 0.10
FLAT_MAX_ASPECT = 0.30
_CLOTH_CATEGORIES = frozenset({'rag', 'cloth', 'towel', 'dishtowel'})


def _is_cloth(obj):
    return (
        getattr(obj, 'category', None) in _CLOTH_CATEGORIES
        or getattr(obj, 'prim_type', None) == 1
        or hasattr(getattr(obj, 'root_link', None), 'compute_particle_positions')
    )


def _upright_meaningful(obj):
    """Whether keeping an object upright is physically meaningful (excludes cloth and thin/flat tools)."""
    if obj is None or _is_cloth(obj):
        return False
    try:
        lo, hi = obj.aabb
        hx = abs(float(hi[0]) - float(lo[0]))
        hy = abs(float(hi[1]) - float(lo[1]))
        hz = abs(float(hi[2]) - float(lo[2]))
    except Exception:
        return True
    horiz = max(hx, hy)
    if horiz > 0. and hz < FLAT_MAX_HEIGHT_M and (hz / horiz) < FLAT_MAX_ASPECT:
        return False
    return True


def enabled():
    return os.environ.get('MAS_PLACE_STABLE_CHECK', 'on') == 'on'


def tilt_deg(q):
    x, y, z, w = (float(v) for v in q)
    upz = 1 - 2 * (x * x + y * y)
    return math.degrees(math.acos(max(-1., min(1., upz))))


def extra_settle_steps():
    return EXTRA_SETTLE_STEPS if enabled() else 0


def settled_counts():
    """Whether the `settled` check is part of the pass decision (it is diagnostic only when off)."""
    return enabled()


def _standing_neighbours(backend, held, target, payload):
    """Movable objects resting on / in the target before the release and standing (tilt <= 15 deg)."""
    from omnigibson.object_states import Inside, OnTop
    skip = {id(held), id(target), id(backend.robot), *[id(o) for o in payload]}
    out = []
    try:
        tlo, thi = [[float(v) for v in a] for a in target.aabb]
    except Exception:
        return out
    accept_inside = getattr(backend, 'released_inside', None)
    for obj in backend.env.scene.objects:
        if id(obj) in skip or getattr(obj, 'fixed_base', False) or not _upright_meaningful(obj):
            continue
        try:
            lo, hi = [[float(v) for v in a] for a in obj.aabb]
        except Exception:
            continue
        cx, cy = (lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2
        if not (tlo[0] <= cx <= thi[0] and tlo[1] <= cy <= thi[1] and lo[2] >= tlo[2] - .02 and lo[2] <= thi[2] + .05):
            continue
        try:
            on = (OnTop in obj.states and obj.states[OnTop].get_value(target)) or \
                 (Inside in obj.states and obj.states[Inside].get_value(target)) or \
                 (callable(accept_inside) and bool(accept_inside(obj, target)))
        except Exception:
            on = False
        if on and tilt_deg(obj.get_position_orientation()[1]) <= STANDING_MAX_DEG:
            out.append(obj)
    return out


def _clone_vec(v):
    """Copy a pose vector (torch tensor, ndarray, list or tuple) so physics steps cannot mutate it in place."""
    if hasattr(v, 'detach') and hasattr(v, 'clone'):
        return v.detach().clone()
    if hasattr(v, 'clone'):
        return v.clone()
    if hasattr(v, 'copy'):
        return v.copy()
    return tuple(v)


def before_release(backend, held, target, contents):
    """What must still hold after the release; read before the item leaves the hand. None when off."""
    if not enabled():
        return None
    payload = [obj for obj, _ in contents]
    ref = (getattr(backend, '_pregrasp_orientations', None) or {}).get(id(held))
    neighbours = _standing_neighbours(backend, held, target, payload)
    neighbour_poses = []
    neighbour_aabbs = []
    for obj in neighbours:
        pos, ori = obj.get_position_orientation()
        neighbour_poses.append((obj, (_clone_vec(pos), _clone_vec(ori))))
        try:
            lo, hi = obj.aabb
            lo_t = (float(lo[0]), float(lo[1]), float(lo[2]))
            hi_t = (float(hi[0]), float(hi[1]), float(hi[2]))
            if all(lo_t[i] <= hi_t[i] for i in range(3)):
                neighbour_aabbs.append((lo_t, hi_t))
        except Exception:
            pass
    return {'held_standing': _upright_meaningful(held) and ref is not None and tilt_deg(ref) <= STANDING_MAX_DEG,
            'neighbours': neighbours,
            'neighbour_poses': neighbour_poses,
            'neighbour_aabbs': neighbour_aabbs,
            'contents': payload}


def restored_neighbour_aabbs(before):
    """Pre-release world AABBs of standing neighbours restored during A5 retry; empty tuple when off."""
    if before is None:
        return ()
    return tuple(before.get('neighbour_aabbs', ()))


def restore_neighbours(before, backend=None):
    """Put standing neighbours back at their pre-release poses (with zero velocity) before an A5 retry."""
    if before is None:
        return
    for obj, (pos, ori) in before.get('neighbour_poses', ()):
        obj.set_position_orientation(_clone_vec(pos), _clone_vec(ori))
        if hasattr(obj, 'keep_still'):
            obj.keep_still()


def evaluate(held_tilt, neighbour_tilts, contents_on_carrier, before):
    """Pure check: dict of extra check -> bool (empty when the switch was off)."""
    if before is None:
        return {}
    checks = {'upright_kept': (not before['held_standing'] or held_tilt <= FALLEN_MIN_DEG)
                              and all(t <= FALLEN_MIN_DEG for t in neighbour_tilts)}
    if before['contents']:
        checks['carried_contents_kept'] = all(contents_on_carrier)
    return checks


def upright_failures(held, before):
    """Private diagnostic list of objects tilted > FALLEN_MIN_DEG; never enters model-visible receipts."""
    if before is None:
        return []
    out = []
    if before.get('held_standing') and held is not None:
        t = tilt_deg(held.get_position_orientation()[1])
        if t > FALLEN_MIN_DEG:
            out.append({'name': getattr(held, 'name', str(held)), 'role': 'held', 'tilt_deg': round(t, 2)})
    for obj in before.get('neighbours', ()):
        t = tilt_deg(obj.get_position_orientation()[1])
        if t > FALLEN_MIN_DEG:
            out.append({'name': getattr(obj, 'name', str(obj)), 'role': 'neighbour', 'tilt_deg': round(t, 2)})
    return out


def attached_contents_enabled():
    return os.environ.get('MAS_ATTACHED_CONTENTS', 'on') == 'on'


def _directly_supported_on(obj, support, OnTop, Inside, AttachedTo=None):
    try:
        states = getattr(obj, 'states', None) or {}
        if (OnTop in states and states[OnTop].get_value(support)) or \
                (Inside in states and states[Inside].get_value(support)):
            return True
        if AttachedTo is not None:
            sup_states = getattr(support, 'states', None) or {}
            return bool((AttachedTo in states and states[AttachedTo].get_value(support)) or
                        (AttachedTo in sup_states and sup_states[AttachedTo].get_value(obj)))
        return False
    except Exception:
        return False


def _carried_contents_supported(held, contents, OnTop, Inside, AttachedTo=None):
    """Transitive OnTop/Inside reachability from `held` across `contents` (e.g. apple -> plate -> tray).

    OmniGibson's OnTop predicate is non-transitive, so checking only direct OnTop(obj, held) falsely fails
    multi-layer stacks carried on a tray. Only items detached from the entire support chain rooted at `held`
    return False.
    """
    if not contents:
        return []
    supported_ids = {id(held)}
    frontier = [held]
    remaining = list(contents)
    while frontier and remaining:
        next_frontier = []
        still_remaining = []
        for obj in remaining:
            if any(_directly_supported_on(obj, sup, OnTop, Inside, AttachedTo) for sup in frontier):
                supported_ids.add(id(obj))
                next_frontier.append(obj)
            else:
                still_remaining.append(obj)
        frontier = next_frontier
        remaining = still_remaining
    return [id(obj) in supported_ids for obj in contents]


def after_settle(backend, held, before):
    if before is None:
        return {}
    from omnigibson.object_states import Inside, OnTop
    attached = None
    if attached_contents_enabled():
        import omnigibson.object_states as _og_states
        attached = getattr(_og_states, 'AttachedTo', None)
    return evaluate(tilt_deg(held.get_position_orientation()[1]),
                    [tilt_deg(o.get_position_orientation()[1]) for o in before['neighbours']],
                    _carried_contents_supported(held, before['contents'], OnTop, Inside, attached), before)


def passes(checks):
    """The pass decision over a place_on_top check dict: `settled` counts only when the switch is on."""
    return all(v for k, v in checks.items() if k != 'settled' or settled_counts())


RESIDENT_MAX_DISP_M = 0.12


def _vec3(v):
    try:
        return (float(v[0]), float(v[1]), float(v[2]))
    except Exception:
        return (0.0, 0.0, 0.0)


def resident_snapshot(backend, target, residents):
    """rc4 generic resident guard: snapshot ALL movable pre-existing items inside `target` before `place_inside`,
    including flat items (baking dishes, plates) that `_upright_meaningful` skips. None when switch off or empty."""
    if not enabled() or not residents:
        return None
    entries = []
    aabbs = []
    seen = set()
    for row in residents:
        obj = row[0] if isinstance(row, (tuple, list)) else row
        if obj is None or id(obj) in seen or getattr(obj, 'fixed_base', False):
            continue
        seen.add(id(obj))
        try:
            pos, ori = obj.get_position_orientation()
            pre_pos = _clone_vec(pos)
            pre_ori = _clone_vec(ori)
            pre_tilt = tilt_deg(pre_ori)
        except Exception:
            continue
        entries.append((obj, (pre_pos, pre_ori), _vec3(pre_pos), pre_tilt))
        try:
            lo, hi = obj.aabb
            lo_t = (float(lo[0]), float(lo[1]), float(lo[2]))
            hi_t = (float(hi[0]), float(hi[1]), float(hi[2]))
            if all(lo_t[i] <= hi_t[i] for i in range(3)):
                aabbs.append((lo_t, hi_t))
        except Exception:
            pass
    if not entries:
        return None
    return {'entries': entries, 'aabbs': aabbs}


def restored_resident_aabbs(snapshot):
    if snapshot is None:
        return ()
    return tuple(snapshot.get('aabbs', ()))


def restore_residents(snapshot):
    """Restore all pre-existing container residents to their pre-release pose with zero velocity before A5 retry."""
    if snapshot is None:
        return
    for obj, (pos, ori), _, _ in snapshot.get('entries', ()):
        obj.set_position_orientation(_clone_vec(pos), _clone_vec(ori))
        if hasattr(obj, 'keep_still'):
            obj.keep_still()


def check_residents(backend, target, snapshot, *, max_disp_m=RESIDENT_MAX_DISP_M):
    """Verify every pre-existing container resident stayed inside `target`, did not displace > `max_disp_m`,
    and did not tip > `FALLEN_MIN_DEG` relative to its pre-release tilt."""
    if snapshot is None:
        return True, []
    try:
        from omnigibson.object_states import Inside
    except Exception:
        Inside = None
    accept_inside = getattr(backend, 'released_inside', None)
    failures = []
    for obj, _, pre_xyz, pre_tilt in snapshot.get('entries', ()):
        try:
            cur_pos, cur_ori = obj.get_position_orientation()
            cur_xyz = _vec3(cur_pos)
            disp_m = math.sqrt(sum((cur_xyz[i] - pre_xyz[i]) ** 2 for i in range(3)))
            tilt_delta = abs(tilt_deg(cur_ori) - pre_tilt)
        except Exception:
            failures.append({'name': getattr(obj, 'name', str(obj)), 'error': 'pose_unavailable'})
            continue
        still_inside = False
        try:
            states = getattr(obj, 'states', None) or {}
            if Inside is not None and Inside in states and states[Inside].get_value(target):
                still_inside = True
            elif callable(accept_inside) and bool(accept_inside(obj, target)):
                still_inside = True
        except Exception:
            still_inside = False
        if (not still_inside) or (disp_m > max_disp_m) or (tilt_delta > FALLEN_MIN_DEG):
            failures.append({
                'name': getattr(obj, 'name', str(obj)),
                'still_inside': still_inside,
                'disp_m': round(disp_m, 4),
                'tilt_delta_deg': round(tilt_delta, 2),
            })
    return (len(failures) == 0), failures
