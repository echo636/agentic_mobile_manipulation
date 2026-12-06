"""Placement of a carried assembly into model-selected container volumes.

Candidate generation uses private geometry, never task predicates or object IDs.
Official Inside, physical contacts and the caller's payload checks remain the
acceptance criteria. No candidate may change the identity of the selected target.
"""
import itertools
import math
import time

from ..contracts import SkillError


def inset_centers(low, high, extent):
    """Sample the fitting center domain without a fixed clearance requirement.

    A narrow but nonempty domain must reach the physical checks: a fixed inset
    used to reject recorded sandwich/box and magazine/bucket candidates before
    any collision test. Interior fractions avoid starting flush with the volume
    boundary when space exists; they never require extra room to admit a pose.
    """
    lo = [a + e/2 for a, e in zip(low, extent)]
    hi = [a - e/2 for a, e in zip(high, extent)]
    if any(a > b for a, b in zip(lo, hi)):
        return []
    xy = [(x, y) for x, y in itertools.product((.5, .15, .85), repeat=2)]
    return list(dict.fromkeys(
        tuple(a + f*(b-a) for a, b, f in zip(lo, hi, (x, y, z)))
        for x, y in xy for z in (.05, .5, .95)))


def volume_center_domains(low, high, extent):
    """Prefer full-envelope fits without treating annotations as cavity walls.

    Official Inside tests object centers. Its native sampler also falls back
    to the full annotated volume when an inset is empty. These are only pose
    proposals: collision, support and every assembly member's Inside predicate
    must still pass. Interleaving domains reserves work for this fallback even
    when an inset exists but its sampled positions are obstructed.
    """
    preferred = inset_centers(low, high, extent)
    domains = [('inset', preferred)] if preferred else []
    domains.append(('full_volume', inset_centers(low, high, (0., 0., 0.))))
    return domains


def envelope_protrusion(center, extent, low, high, settling_drop=0., floor_tolerance=0.):
    """Rank a resting envelope within a volume; never reject conservative bounds.

    Native Inside can accept an item's center while it rests on a box rim and
    obstructs the lid. Prefer lower interior supports for unladen placements.
    A verified internal support mesh may sit up to 15 mm below the conservative
    fillable visual_aabb floor without protruding out of the container.
    Bounds are only a ranking hint: physical contact and Inside remain required.
    """
    resting = (*center[:2], center[2]-settling_drop)
    return sum(max(0., (lo - (floor_tolerance if axis == 2 else 0.)) - (c - e/2))
               + max(0., c + e/2 - hi)
               for axis, (c, e, lo, hi) in enumerate(zip(resting, extent, low, high)))


def descent_meets_resident(center, extent, drop, bounds):
    """Check if the release envelope can meet existing contents on its way to support."""
    low = [c - e / 2 for c, e in zip(center, extent)]
    high = [c + e / 2 for c, e in zip(center, extent)]
    # Include contact at the resting surface despite rounding in the support ray.
    low[2] -= drop + .001
    return any(all(a <= d and b >= c for a, b, c, d in zip(low, high, lo, hi))
               for lo, hi in bounds)


def a8_level_quat(backend, held, root_quat, torch, *, allow_large_tilt=False):
    """rc1 A8 for place_inside (2026-11-20 21:56): the held object's level pose (pre-grasp roll/pitch, asset upright
    if unknown, held heading kept) as an extra proposal ranked before the in-hand pose. None when the switch
    MAS_PLACE_LEVEL is off, the tilt is under 0.5 deg / over 45 deg (unless allow_large_tilt is True for an unladen
    standing item), or the object has authored resting poses."""
    import os
    authored = [e for e in (getattr(held, 'orientations', None) or {}).values() if e.get('prob', 0) > 0]
    if os.environ.get('MAS_PLACE_LEVEL', 'on') == 'off' or authored:
        return None
    from .surface_geometry import A8_MAX_TILT_DEGREES, level_to_reference
    from . import placement_stable as ST
    import numpy as np
    pregrasp = (getattr(backend, '_pregrasp_orientations', None) or {}).get(id(held))
    reference = pregrasp if pregrasp is not None else [0., 0., 0., 1.]
    unrestricted = bool(allow_large_tilt and pregrasp is not None and ST.tilt_deg(pregrasp) <= ST.STANDING_MAX_DEG)
    max_tilt = None if unrestricted else A8_MAX_TILT_DEGREES
    quat, rotation, _ = level_to_reference(root_quat.detach().cpu().numpy(), reference, maximum_tilt_degrees=max_tilt)
    if np.allclose(rotation, np.eye(3)):
        return None
    return torch.as_tensor(quat, dtype=root_quat.dtype, device=root_quat.device)


def assembly_orientations(held, root_quat, torch, transforms, reference_quat=None, *, allow_reorientation=False,
                          level_quat=None):
    """Preserve vessel openings and payloads; other unladen items may turn.

For payloads, compare local gravity and reject flips or large tilts. Unladen
objects may try asset poses, principal faces or intermediate tilts when metadata is absent; these
are proposals only, with unchanged collision and settling acceptance checks.
"""
    # An empty vessel still needs its carried opening direction. Treating it
    # as a solid item let the fit ranking invert an upright pot into a sink.
    if any(link.is_meta_link and link.meta_link_type in {'fillable', 'openfillable'}
           for link in getattr(held, 'links', {}).values()):
        allow_reorientation = False
    current = transforms.quat2mat(root_quat)
    current_yaw = math.atan2(float(current[1,0]), float(current[0,0]))
    metadata = getattr(held, 'orientations', None)
    options = sorted((metadata or {}).values(), key=lambda value: -value.get('prob', 0))
    if metadata is not None and not options:
        options = [{'rotation':[0.,0.,0.,1.], 'prob':1.}]
    if allow_reorientation:
        # Long objects can lean against a container wall. Flat and upright
        # faces alone miss those stable poses even in an empty bowl. These
        # intermediate tilts are proposals, not an exemption from collision,
        # settling or official containment. Loaded assemblies never use them.
        # Asset resting metadata describes flat-plane support. Container walls
        # can support additional poses even when that metadata is present.
        # Preserve metadata preference without excluding upright/leaning fits.
        options += [{'rotation': transforms.euler2quat(torch.tensor(angles, device=root_quat.device)).tolist(),
                    'prob': 1., 'source': 'unladen_face_proposal'}
                   for angles in ((0.,0.,0.),(math.pi/2,0.,0.),(-math.pi/2,0.,0.),
                                  (0.,math.pi/2,0.),(0.,-math.pi/2,0.),(math.pi,0.,0.)) + tuple(
                       angle for tilt in (math.pi/6, math.pi/4, math.pi/3)
                       for angle in ((tilt,0.,0.),(-tilt,0.,0.),(0.,tilt,0.),(0.,-tilt,0.)))]
    bases = []
    for option in options:
        stable = torch.tensor(option['rotation'], dtype=root_quat.dtype, device=root_quat.device)
        rotation = transforms.quat2mat(stable)
        if not allow_reorientation and float(torch.dot(rotation[2], current[2])) < math.cos(math.radians(45)):
            continue
        angle = current_yaw-math.atan2(float(rotation[1,0]),float(rotation[0,0]))
        yaw = transforms.euler2quat(torch.tensor([0.,0.,angle],device=root_quat.device))
        bases.append((option.get('source','asset_resting_pose'), transforms.quat_multiply(yaw,stable)))
    if level_quat is not None:
        # rc1 A8: the level pose before the in-hand pose; the in-hand pose stays as a later proposal
        bases.append(('a8_level_pose', level_quat))
    bases.append(('carried_pose',root_quat))
    angles=[0.,math.pi/2,math.pi,3*math.pi/2]
    if reference_quat is not None:
        reference=transforms.quat2mat(reference_quat)
        aligned=math.atan2(float(reference[1,0]),float(reference[0,0]))-current_yaw
        angles.extend(aligned+i*math.pi/(4 if allow_reorientation else 2)
                      for i in range(8 if allow_reorientation else 4))
    result = []
    for label, base in bases:
        for angle in angles:
            yaw = transforms.euler2quat(torch.tensor([0.,0.,angle],device=root_quat.device))
            quat = transforms.quat_multiply(yaw,base)
            if any(abs(float(torch.dot(quat,other))) > .99999 for _,other,_ in result):
                continue
            result.append((label,quat,angle))
    return result


def rests_on_resident(resting_center, extent, resident_bounds, *, footprint_share=.2, tolerance=.02):
    """True when the item's footprint would sit over an existing content's top.

    Residents are valid supports (a cookie on a sandwich), but a click on an
    appliance front is higher than its floor, so the 3-D click distance used
    to prefer the top of an earlier mug over free rack space; the stacked mug
    toppled out (C4 dishwasher). People put a dish beside, not on, another
    when there is room. Ordering only: stacking stays available when full.
    """
    half = [e/2 for e in extent]
    bottom = resting_center[2] - half[2]
    footprint = max(extent[0]*extent[1], 1e-12)
    for low, high in resident_bounds:
        if bottom < high[2] - tolerance:
            continue
        overlap = 1.
        for i in (0, 1):
            overlap *= max(0., min(resting_center[i]+half[i], high[i]) - max(resting_center[i]-half[i], low[i]))
        if overlap/footprint > footprint_share:
            return True
    return False


def inward_margin_deficit(center, extent, low, high, approach, *, margin=.10, bucket=.02):
    """Bucketed shortfall of the item's distance from the cavity's near side.

    The near side is the volume face the robot approaches from, i.e. the
    opening of a front-loading appliance. A model clicks the visible exterior,
    so the nearest-to-click proposal sat at the opening edge and slid onto the
    open door (C4 dishwasher mug, oven rack). Like a person pushing a dish in,
    prefer at least ``margin`` of inward clearance, capped at half the free
    depth so shallow containers centre the item instead of hugging the back.
    Ordering only; every physical and Inside check is unchanged.
    """
    if approach is None:
        return 0, None
    ax, ay = approach
    along = lambda x, y: x*ax + y*ay
    near = min(along(a, b) for a in (low[0], high[0]) for b in (low[1], high[1]))
    far = max(along(a, b) for a in (low[0], high[0]) for b in (low[1], high[1]))
    half = (abs(ax)*extent[0] + abs(ay)*extent[1]) / 2
    clearance = along(center[0], center[1]) - half - near
    required = min(margin, max(0., far - near - 2*half) / 2)
    return round(max(0., required - clearance) / bucket), clearance


def approach_direction(backend, volume_center):
    """Horizontal unit vector from the robot base toward the receiving volume."""
    robot = getattr(backend, 'robot', None)
    if robot is None:
        return None
    try:
        base = robot.get_position_orientation()[0]
        dx, dy = float(volume_center[0]) - float(base[0]), float(volume_center[1]) - float(base[1])
    except Exception:
        return None
    norm = math.hypot(dx, dy)
    return (dx/norm, dy/norm) if norm > 1e-6 else None


def select_inside_release(backend, held, target, contents, *, point=None, residents=(), exclude_positions=()):
    """Choose one pose from current geometry without moving or simulating bodies."""
    from omnigibson.utils import transform_utils as T
    from .closure_clearance import closed_geometry_overlap, closed_geometry_proposals
    from .particle_payload import particle_bounds
    from .surface_geometry import bottom_anchor

    torch = backend.torch
    root, original_quat = held.get_position_orientation()
    rotation = T.quat2mat(original_quat)
    assembly = [held, *[obj for obj, _ in contents]]
    particles = getattr(backend, '_placement_particle_payload', (None, []))[1]
    held_shape = torch.as_tensor(backend._collision_vertices(held), dtype=root.dtype, device=root.device)
    parts = [held_shape, *[torch.as_tensor(backend._collision_vertices(obj), dtype=root.dtype,
                                        device=root.device) for obj in assembly[1:]]]
    # Include the carried material envelope in pose construction. Reading its
    # bounds once avoids hypothetical particle relocation for every orientation.
    for low, high in particle_bounds(backend.env.scene, particles):
        parts.append(torch.stack([torch.stack([low[i] if bit[i] == 0 else high[i] for i in range(3)])
                                  for bit in itertools.product((0, 1), repeat=3)]))
    shape = (torch.cat(parts) - root) @ rotation
    held_shape = (held_shape - root) @ rotation
    volumes = [link for link in target.links.values() if link.is_meta_link and
               link.meta_link_type in {'fillable', 'openfillable'}]
    loaded = bool(contents or particles)
    resident_bounds = [tuple(end.tolist() for end in obj.aabb) for obj, _, _ in residents]
    orientations = assembly_orientations(held, original_quat, torch, T,
        reference_quat=target.get_position_orientation()[1], allow_reorientation=not loaded,
        level_quat=a8_level_quat(backend, held, original_quat, torch, allow_large_tilt=not loaded))
    closure_geometry = closed_geometry_proposals(backend, target)
    # No body moves during proposal construction. Read receiver geometry once.
    volume_geometry = []
    for volume in volumes:
        vlo, vhi = volume.visual_aabb
        vp, vq = volume.get_position_orientation()
        vr = T.quat2mat(vq)
        cavity = (volume.visual_boundary_points_world - vp) @ vr
        volume_geometry.append((volume, vlo, vhi, vp, vr, cavity.amin(0).tolist(), cavity.amax(0).tolist()))
    approaches = {volume.prim_path: approach_direction(backend, (vlo + vhi) / 2)
                  for volume, vlo, *_ in volume_geometry}
    resident_bounds = [tuple(v.tolist() for v in row[0].aabb) for row in residents]
    proposals = []; seen = set(); ray_cache = {}
    clearance = .025 + .5 * 9.81 * backend.og.sim.get_physics_dt() ** 2

    def check():
        backend.deadline.check()
        local = getattr(backend, '_local_operation', None)
        if local is not None: local.check()

    for label, quat, _ in orientations:
        check()
        rotated = shape @ T.quat2mat(quat).T
        low, high = rotated.amin(0), rotated.amax(0)
        offset, extent = (low + high) / 2, high - low
        bottom = bottom_anchor((held_shape @ T.quat2mat(quat).T).cpu().numpy())
        for volume, vlo, vhi, vp, vr, cavity_low, cavity_high in volume_geometry:
            local_shape = rotated @ vr
            sl, sh = local_shape.amin(0), local_shape.amax(0)
            local_ext = (sh - sl).tolist()
            inset_xy_lo = [cavity_low[i] + local_ext[i] / 2 - 1e-5 for i in (0, 1)]
            inset_xy_hi = [cavity_high[i] - local_ext[i] / 2 + 1e-5 for i in (0, 1)]
            has_inset_xy = all(inset_xy_lo[i] <= inset_xy_hi[i] for i in (0, 1))
            domains = volume_center_domains(cavity_low, cavity_high, local_ext)
            for domain, centers in domains:
                local_centers = root.new_tensor(centers)
                world = (local_centers - (sl + sh) / 2) @ vr.T + vp + offset
                support = backend._inside_support_centers(held, target, volume, world.tolist(),
                    offset, assembly[1:], check, point=point, residents=residents,
                    query_cache=ray_cache, bottom_offset=bottom)
                for kind, candidates in (('support_' + domain, support), (domain, world.tolist())):
                    if not candidates:
                        continue
                    centers = root.new_tensor(candidates)
                    admission = centers.clone()
                    is_support = kind.startswith('support_')
                    if is_support:
                        admission[:, 2] -= clearance
                        # An unladen object may start above the opening and
                        # fall onto the internal support already found.
                        if not loaded: admission[:, 2].clamp_(max=float(vhi[2])-.001)
                    # The native query accepts a batch. Preserve candidate order
                    # without repeating its mesh transforms for each point.
                    for center in centers[volume.check_points_in_volume(admission)]:
                        position = center - offset
                        key = tuple(round(float(v), 5) for v in (*position, *quat))
                        if key in seen: continue
                        seen.add(key)
                        effective_kind = kind
                        if kind == 'support_inset':
                            local_c = (position - vp) @ vr + (sl + sh) / 2
                            if not (has_inset_xy and all(
                                    inset_xy_lo[i] <= float(local_c[i]) <= inset_xy_hi[i] for i in (0, 1))):
                                effective_kind = 'support_full_volume'
                        resting_center = [
                            float(center[0]),
                            float(center[1]),
                            float(center[2]) - (clearance if is_support else 0.),
                        ]
                        protrusion = envelope_protrusion(
                            center.tolist(), extent.tolist(), vlo.tolist(), vhi.tolist(),
                            clearance if is_support else 0.,
                            floor_tolerance=.015 if is_support else 0.,
                        )
                        closed_overlap = round(closed_geometry_overlap(
                            closure_geometry, volume, resting_center, extent.tolist()), 6)
                        # A pose clear at release can still drop onto a movable item.
                        # Among equally fitting supports, prefer space beside existing contents.
                        meets_resident = bool(resident_bounds) and is_support and descent_meets_resident(
                            center.tolist(), extent.tolist(), clearance, resident_bounds)
                        distance = float(torch.linalg.vector_norm(center - point)) if point is not None else float(center[2])
                        domain_rank = {'support_inset': 0, 'support_full_volume': 1, 'inset': 2, 'full_volume': 3}[effective_kind]
                        inward_deficit, inward_clearance = inward_margin_deficit(
                            resting_center, extent.tolist(), vlo.tolist(), vhi.tolist(),
                            approaches[volume.prim_path])
                        stacked = rests_on_resident(resting_center, extent.tolist(), resident_bounds)
                        priority = (
                            round(protrusion, 5),
                            closed_overlap,
                            domain_rank,
                            stacked,
                            meets_resident,
                            inward_deficit,
                            label == 'unladen_face_proposal',
                            distance,
                        )
                        proposals.append((priority, position, quat, center, extent, volume, effective_kind, label,
                                          inward_clearance))
    pose_score = backend._inside_pose_overlap_ranker(held, assembly)
    envelope_score = backend._inside_overlap_ranker(assembly)
    selected = None; best = None; scored = 0; used_tight_clearance = None
    # Bounds order candidates; they do not veto a pose in a hollow receiver.
    # One physical release, below the caller, determines the actual outcome.
    sorted_proposals = sorted(proposals, key=lambda row: row[0])
    for candidate in sorted_proposals:
        check()
        priority, position, quat, center, extent, *_ = candidate
        # rc1 A5: a pose already tried by the placement settle fallback is skipped (within 1 cm).
        if any(float(torch.linalg.norm(position - torch.as_tensor(q, dtype=position.dtype, device=position.device))) < 0.01
               for q in exclude_positions):
            continue
        overlap = (pose_score(position, quat) if pose_score is not None else 0)
        if particles: overlap += envelope_score(center.tolist(), extent.tolist())
        scored += 1
        rank = (overlap, *priority)
        if best is None or rank < best: best, selected = rank, candidate
        if overlap == 0: break
    # rc4 tight-headroom fallback: only when every standard 2.5 cm drop-clearance proposal overlaps
    # (e.g. a 9.9 cm dish placed onto a lower oven/fridge shelf with ~10.5 cm headroom below an upper
    # rack or resident), test the same internal support proposals lowered to 3 mm clearance so the
    # released object does not spawn interpenetrating the shelf or resident directly above it.
    tight_clearance = 0.003
    if best is not None and best[0] > 0 and clearance > tight_clearance + 1e-4:
        drop_delta = clearance - tight_clearance
        for candidate in sorted_proposals:
            check()
            priority, position, quat, center, extent, volume, effective_kind, label, inward_clearance = candidate
            if not effective_kind.startswith('support_'):
                continue
            tight_pos = position.clone()
            tight_pos[2] = tight_pos[2] - drop_delta
            if any(float(torch.linalg.norm(tight_pos - torch.as_tensor(q, dtype=tight_pos.dtype, device=tight_pos.device))) < 0.01
                   for q in exclude_positions):
                continue
            tight_center = center.clone()
            tight_center[2] = tight_center[2] - drop_delta
            overlap = (pose_score(tight_pos, quat) if pose_score is not None else 0)
            if particles: overlap += envelope_score(tight_center.tolist(), extent.tolist())
            scored += 1
            rank = (overlap, *priority)
            if overlap < best[0] or (overlap == best[0] and rank < best):
                best = rank
                selected = (priority, tight_pos, quat, tight_center, extent, volume, effective_kind, label, inward_clearance)
                used_tight_clearance = tight_clearance
            if overlap == 0:
                break
    if selected is None:
        raise SkillError('sampling_error', 'No receiving pose in the selected container')
    _, position, quat, _, _, volume, kind, label, inward_clearance = selected
    return dict(pose=(position, quat), volume=volume.prim_path, domain=kind,
                orientation_source=label, candidates=len(proposals), scored=scored,
                proposal_overlap_score=best[0],
                **({'tight_headroom_clearance_m': used_tight_clearance} if used_tight_clearance is not None else {}),
                inward_clearance_m=None if inward_clearance is None else round(inward_clearance, 4))


def closure_preference_available(backend):
    """Keep a verified Inside result instead of spending its commit allowance.

    Closing is a preference of Inside, not its postcondition. Reserve the
    worst next trial (two half-second settles, a .75-second resting check,
    contact steps and closure preview) before exploring another pose. The
    real action still performs its ordinary free settling and verification
    under a separate finite commit-step allowance.
    Cancellation and the operation's hard limits remain unchanged.
    """
    local = getattr(backend, '_local_operation', None)
    if local is None:
        return True
    remaining = (local.limits.max_sampling_steps -
                 (backend.sampling_physics_steps-local.start_sampling))
    reserve = math.ceil(2./backend.og.sim.get_physics_dt())+10
    return remaining > reserve and local.step_limit-(backend.steps-local.start_steps) > 50


def sample_assembly_inside(backend, held, target, contents, *, point=None, residents=(),
                           max_candidates=108, max_seconds=None, open_fallback=None,
                           orientation_phase='all'):
    """Search all selected-container volumes and nearby supported orientations.

Unlike sampling root origins uniformly, bounds refer to the whole assembly
center. Insets are preferred proposals, not mandatory full-mesh containment.
Payload orientations preserve local gravity. Unladen objects may rest on a side.
Rejected candidate poses never become committed actions or task evidence.
"""
    from omnigibson.object_states import Inside, Open
    from omnigibson.utils import transform_utils as T
    from omnigibson.utils.usd_utils import RigidContactAPI
    from .particle_payload import particle_bounds, verify_particles
    from .particle_payload import snapshot_particle_state, particle_state_unchanged, restore_particle_state
    from .placement import scene_object_identities
    torch, sim = backend.torch, backend.og.sim
    start = time.monotonic()
    initial_particles = snapshot_particle_state(sim)
    initial = sim.dump_state(serialized=False)
    initial_objects = scene_object_identities(sim)
    root_pos, root_quat = (v.clone() for v in held.get_position_orientation())
    target_pos, target_quat = (v.clone() for v in target.get_position_orientation())
    was_open = bool(target.states[Open].get_value()) if Open in target.states else None
    assembly = [held, *[obj for obj, _ in contents]]
    particles = getattr(backend, '_placement_particle_payload', (None, []))[1]
    volumes = [link for link in target.links.values() if link.is_meta_link and
               link.meta_link_type in {'fillable', 'openfillable'}]
    volume_poses={link.prim_path:tuple(v.clone() for v in link.get_position_orientation()) for link in volumes}
    if point is not None:
        def distance(link):
            lo, hi = link.visual_aabb
            nearest = torch.maximum(lo, torch.minimum(point.to(lo.device), hi))
            return float(torch.linalg.norm(nearest-point.to(lo.device)))
        volumes.sort(key=distance)
    counts = {}
    domain_attempts = {}
    empty_insets = 0
    attempted = 0
    dirty = False
    accepted = False
    identity_changed = False

    def restore(state=initial, particle_state=initial_particles):
        nonlocal identity_changed
        if scene_object_identities(sim) != initial_objects or not particle_state_unchanged(initial_particles):
            identity_changed = True
            raise SkillError('target_changed', 'Scene identities changed during assembly sampling', changed=True)
        sim.load_state(state, serialized=False)
        restore_particle_state(particle_state)

    # The native sampler may already have found a stable, valid Inside pose.
    # Carry that result into the optional search rather than losing it when
    # another sampler reaches the enclosing operation's work limit.
    open_only = open_fallback

    def accept_open_only():
        nonlocal accepted
        if open_only is None:
            return False
        restore(open_only['state'], open_only['particles'])
        accepted = True
        backend._placement_record({'status':'inside_candidate_accepted', 'held':held.name,
            'target':target.name, **open_only['candidate'],
            'closure_clearance':'open_only_fallback',
            'note':'Inside is valid; closing may require rearranging contents'})
        return True

    def check(*, admission=True):
        backend.deadline.check(changed=dirty)
        if open_only is not None and not closure_preference_available(backend):
            raise SkillError('placement_preference_exhausted',
                             'Retain verified Inside pose before optional closure search consumes commit work',
                             changed=dirty)
        # Finite geometry preparation must produce at least one real trial.
        # The shared operation/cancellation guard still bounds preparation;
        # charging its wall time against the first trial produced zero-attempt
        # placement failures on loaded scenes.
        if admission and max_seconds is not None and attempted and time.monotonic()-start > max_seconds:
            raise SkillError('sampling_budget_exhausted', 'Assembly volume search exhausted its work budget', changed=dirty)

    def reject(reason, candidate, **details):
        counts[reason] = counts.get(reason, 0)+1
        backend._placement_record({'status': 'inside_candidate_rejected', 'stage': reason,
                                   'held': held.name, 'target': target.name, **candidate, **details})

    try:
        from .closure_clearance import closed_geometry_proposals, closed_geometry_overlap
        closure_geometry=closed_geometry_proposals(backend,target)
        backend._placement_record({'status':'inside_sampling_started', 'held':held.name, 'target':target.name,
                                   'held_pose':[root_pos.cpu().tolist(),root_quat.cpu().tolist()],
                                   'held_joints':held.get_joint_positions().cpu().tolist() if getattr(held,'n_joints',0) else [],
                                   'volumes':[link.prim_path for link in volumes]})
        # Compute envelopes once for each nearby resting/carried orientation. Merely
        # computing candidates must not step physics or load the whole scene.
        groups = []; extents = {}; support_query_cache={}
        resident_bounds=[tuple(v.cpu().tolist() for v in obj.aabb) for obj,_,_ in residents]
        payload_locked = bool(contents or getattr(backend,'_placement_particle_payload',(None,[]))[1])
        # Proposal geometry is a rigid transform of the same held assembly.
        # Reading live USD/Fabric bounds after every hypothetical setter was
        # consuming the entire work allowance before even one physical trial.
        # Read it once, then rotate vertices without modifying the simulator.
        root_rotation=T.quat2mat(root_quat)
        shape_parts=[]; held_parts=[]
        for obj in assembly:
            for link in getattr(obj,'links',{}).values():
                if link.is_meta_link:continue
                points=(link.compute_particle_positions() if hasattr(link,'compute_particle_positions')
                        else link.collision_boundary_points_world)
                if points is None or not len(points):continue
                local=(points-root_pos)@root_rotation
                shape_parts.append(local)
                if obj is held:held_parts.append(local)
        shape=torch.cat(shape_parts) if shape_parts else None
        held_shape=torch.cat(held_parts) if held_parts else None
        volume_geometry={}
        for volume in volumes:
            lo,hi=volume.visual_aabb
            vp,vq=volume_poses[volume.prim_path]
            rotation=T.quat2mat(vq)
            points=getattr(volume,'visual_boundary_points_world',None)
            local_volume=(points-vp)@rotation if points is not None else None
            volume_geometry[volume.prim_path]=(lo,hi,vp,rotation,local_volume)
        orientations = assembly_orientations(
            held,root_quat,torch,T,reference_quat=target_quat,allow_reorientation=not payload_locked,
            level_quat=a8_level_quat(backend, held, root_quat, torch, allow_large_tilt=not payload_locked))
        if orientation_phase not in {'all', 'resting', 'additional'}:
            raise ValueError('Unknown placement orientation phase')
        if orientation_phase != 'all':
            orientations = [row for row in orientations
                            if (row[0] == 'unladen_face_proposal') == (orientation_phase == 'additional')]
        for orientation_source, quat, angle in orientations:
            check()
            bottom_offset=None
            if shape is not None and held_shape is not None and not particles:
                rotation=T.quat2mat(quat)
                vertices=shape@rotation.T+root_pos
                low,high=vertices.amin(dim=0),vertices.amax(dim=0)
                from .surface_geometry import bottom_anchor
                bottom_offset=bottom_anchor((held_shape@rotation.T).cpu().numpy())
            else:
                # Retain live bounds for geometry-less adapters and particle
                # payloads, whose extent is not captured by rigid meshes.
                held.set_position_orientation(root_pos, quat)
                backend._relocate_contents(held, contents)
                bounds = [obj.aabb for obj in assembly]
                if particles:
                    bounds.extend(particle_bounds(backend.env.scene, particles))
                low = torch.stack([a for a, _ in bounds]).amin(dim=0)
                high = torch.stack([b for _, b in bounds]).amax(dim=0)
                vertices=None
            center_offset = (low+high)/2-root_pos
            extent = (high-low).cpu().tolist()
            extents[tuple(quat.cpu().tolist())]=extent
            for volume in volumes:
                lo,hi,vp,rotation,local_volume=volume_geometry[volume.prim_path]
                if vertices is not None and local_volume is not None:
                    # A rotated rectangular cavity is not its world AABB.
                    # Fit the oriented object in the volume's own coordinates,
                    # then express proposals as world AABB centers for Inside.
                    local_shape=(vertices-root_pos)@rotation
                    local_lo,local_hi=local_volume.amin(dim=0),local_volume.amax(dim=0)
                    shape_lo,shape_hi=local_shape.amin(dim=0),local_shape.amax(dim=0)
                    local_middle=(shape_lo+shape_hi)/2
                    domains=[]
                    for label,centers in volume_center_domains(local_lo.cpu().tolist(),local_hi.cpu().tolist(),
                                                               (shape_hi-shape_lo).cpu().tolist()):
                        local_centers=torch.tensor(centers,dtype=root_pos.dtype,device=root_pos.device)
                        world=(local_centers-local_middle)@rotation.T+vp+center_offset
                        domains.append((label,[tuple(row) for row in world.cpu().tolist()]))
                else:
                    domains = volume_center_domains(lo.cpu().tolist(), hi.cpu().tolist(), extent)
                if domains[0][0] != 'inset':
                    empty_insets += 1
                    backend._placement_record({'status':'inside_inset_unavailable',
                        'reason':'assembly_extent_exceeds_volume', 'held':held.name, 'target':target.name,
                        'volume':volume.prim_path, 'yaw_radians':angle, 'extent':extent,
                        'volume_extent':(hi-lo).cpu().tolist(), 'fallback':'full_volume'})
                for domain, centers in domains:
                    support=getattr(backend,'_inside_support_centers',None)
                    if support is not None:
                        supported=support(held,target,volume,centers,center_offset,assembly[1:],check,
                                          point=point,query_cache=support_query_cache,
                                          **({'bottom_offset':bottom_offset} if bottom_offset is not None else {}),
                                          **({'residents':residents} if residents else {}))
                        if supported:
                            # Reject impossible support projections before they
                            # consume the physical-candidate allowance. In the
                            # archived tea-bottle run 87/108 trials never even
                            # reached physics because their centers were out.
                            points=torch.tensor(supported,dtype=root_pos.dtype,device=root_pos.device)
                            points[:,2]-=.025+.5*9.81*sim.get_physics_dt()**2
                            if not payload_locked:
                                # Admit release above the opening, preserving
                                # its XY test and all post-settling checks.
                                points[:,2].clamp_(max=float(hi[2])-.001)
                            valid=volume.check_points_in_volume(points).cpu().tolist()
                            supported=[center for center,keep in zip(supported,valid) if keep]
                        if supported:
                            groups.append([(volume,center,center_offset.clone(),quat.clone(),angle,
                                            orientation_source,'support_'+domain) for center in supported])
                    groups.append([(volume, center, center_offset.clone(), quat.clone(), angle,
                                    orientation_source, domain) for center in centers])
        held.set_position_orientation(root_pos, root_quat)
        backend._relocate_contents(held, contents)
        def closed_overlap(candidate):
            # Support proposals start above their resting surface. The
            # release clearance itself need not fit under a closed lid.
            center=list(candidate[1])
            if candidate[-1].startswith('support_'):
                center[2]-=.025+.5*9.81*sim.get_physics_dt()**2
            return round(closed_geometry_overlap(closure_geometry,candidate[0],center,
                extents[tuple(candidate[3].cpu().tolist())]),6)
        if payload_locked:
            # Spread early work across positions as well as orientations. Repeating
            # many yaws at one occupied center can exhaust the time budget before
            # trying empty space beside an existing item. Keep each height triplet
            # together so a thick container bottom does not starve higher poses.
            diversified=[]
            for index,group in enumerate(groups):
                if not group:continue
                offset=(index*3)%len(group)
                shifted=group[offset:]+group[:offset]
                diversified.append([shifted[i:i+3] for i in range(0,len(shifted),3)])
            candidates=(c for layer in itertools.zip_longest(*diversified)
                        for chunk in layer if chunk is not None for c in chunk)
        else:
            # Give every supported orientation one actual support proposal before
            # spending trials on arbitrary heights. A three-height coarse-volume
            # block per orientation used to exhaust 108 trials before useful side
            # poses reached physics. Preserve click order for loaded assemblies.
            supported=[group for group in groups if group and group[0][-1].startswith('support_')]
            other=[group for group in groups if group and not group[0][-1].startswith('support_')]
            # In occupied containers, rotating repeatedly at one blocked center
            # spends the whole budget without testing the remaining space. Rank
            # resident overlap only as a heuristic (AABBs are not rejection
            # certificates), then distribute ties over different positions.
            def occupancy(candidate):
                _,center,_,quat,*_=candidate
                extent=extents[tuple(quat.cpu().tolist())]
                volume=max(math.prod(extent),1e-12)
                return sum(math.prod(max(0.,min(c+e/2,b)-max(c-e/2,a))
                                     for c,e,a,b in zip(center,extent,lo,hi))
                           for lo,hi in resident_bounds)/volume
            def location(candidate):return tuple(round(float(v)/.02) for v in candidate[1][:2])
            def top_height(candidate):
                return float(candidate[1][2])+.5*extents[tuple(candidate[3].cpu().tolist())][2]
            volume_bounds={v.prim_path:tuple(a.cpu().tolist() for a in v.visual_aabb) for v in volumes}
            settling_drop=.025+.5*9.81*sim.get_physics_dt()**2
            def priority(c):
                # A free support above existing contents can protrude while
                # satisfying Inside. Try it before lower poses that overlap
                # those contents; neither heuristic replaces native checks.
                return (closed_overlap(c), round(occupancy(c),6), round(envelope_protrusion(c[1], extents[tuple(c[3].cpu().tolist())], *volume_bounds[c[0].prim_path], settling_drop, .015), 6), top_height(c) if was_open is True else 0.)
            families={}
            for group in supported:
                for candidate in group:
                    up=tuple(round(float(v),3) for v in T.quat2mat(candidate[3])[2])
                    families.setdefault(up,{}).setdefault(location(candidate),[]).append(candidate)
            streams=[]
            for index,positions in enumerate(families.values()):
                check()
                buckets=[sorted(group,key=priority) for group in positions.values()]
                buckets.sort(key=lambda group:priority(group[0]))
                offset=index%len(buckets);buckets=buckets[offset:]+buckets[:offset]
                streams.append(iter(c for layer in itertools.zip_longest(*buckets) for c in layer if c is not None))
            # Cover resting faces AND positions. A low flat pose may hit a
            # divider everywhere while an upright pose fits its compartment.
            support_rounds=(c for layer in itertools.zip_longest(*streams) for c in layer if c is not None)
            chunks=[[group[i:i+3] for i in range(0,len(group),3)] for group in other if group]
            tail=(c for layer in itertools.zip_longest(*chunks)
                  for chunk in layer if chunk is not None for c in chunk)
            candidates=itertools.chain(support_rounds,tail)
        selected_height=float(point[2]) if payload_locked and point is not None else None
        if selected_height is not None:
            # Broad annotations can span several shelves behind separate doors.
            # Position/orientation diversification must not put a lower shelf
            # ahead of the selected upper region. Keep all fallback proposals.
            candidates=sorted(candidates,key=lambda c:abs(c[1][2]-selected_height))
        ranker=getattr(backend,'_inside_overlap_ranker',None)
        pose_factory=getattr(backend,'_inside_pose_overlap_ranker',None)
        pose_score=pose_factory(held,assembly) if pose_factory is not None else None
        if ranker is not None:
            score=ranker(assembly)
            ranking = {'scored': 0, 'clear': 0, 'deferred': 0,
                       'strategy': 'clear_poses_before_overlap_fallback' if pose_score is not None
                                   else 'bounded_window'}
            def ranked_windows(source):
                # Piece-box overlap is conservative: retain every proposal.
                # Spend cheap queries across the finite geometry generator
                # before exhausting physics on the first overlapping window.
                # Loaded assemblies need the same spatial coverage as empty
                # objects; preserving payload orientation does not change this.
                deferred=[]
                while window:=list(itertools.islice(source,128 if pose_score is not None and was_open is True else 64)):
                    check()
                    ranked=[]
                    for c in window:
                        check()
                        overlap=pose_score([float(v-o) for v,o in zip(c[1],c[2])],c[3]) if pose_score is not None else score(c[1],extents[tuple(c[3].cpu().tolist())])
                        priority=(overlap,)
                        if selected_height is not None:
                            priority+=(abs(c[1][2]-selected_height),)
                        if was_open is True and closure_geometry is not None:
                            # Loaded cookware needs door clearance too. Use
                            # the existing geometry score, without extra trials.
                            priority+=(closed_overlap(c),)
                            if not payload_locked:
                                priority+=(round(top_height(c)/.01),round(occupancy(c),6))
                        ranking['scored']+=1
                        ranking['clear']+=int(not overlap)
                        if pose_score is not None and overlap:
                            deferred.append(c);ranking['deferred']+=1
                        else:ranked.append((priority,c))
                    yield from (c for _,c in sorted(ranked,key=lambda pair:pair[0]))
                # Enclosure hits can cover a hollow container's usable space.
                # Preserve the support/face/position schedule for real physics
                # trials; sorting all deferrals by height starves those supports
                # behind many equivalent poses intersecting the container bottom.
                yield from deferred
            candidates=ranked_windows(iter(candidates))
        generation_seconds=time.monotonic()-start
        seen=set();locations=set();duplicates=0
        for volume, center, offset, quat, angle, orientation_source, domain in candidates:
            check()
            # Inset and full-volume support projections often produce exactly
            # the same pose. One physics trial suffices; do not charge it twice.
            q=quat.cpu().tolist()
            if next((x for x in reversed(q) if abs(x)>1e-8),1.)<0:q=[-x for x in q]
            key=(volume.prim_path,*(round(float(c-o),5) for c,o in zip(center,offset)),
                 *(round(float(v),5) for v in q))
            if key in seen:
                duplicates+=1;continue
            seen.add(key)
            if attempted >= max_candidates: break
            attempted += 1
            locations.add(tuple(round(float(v),4) for v in center[:2]))
            domain_attempts[domain] = domain_attempts.get(domain, 0)+1
            candidate = {'candidate': attempted, 'volume': volume.prim_path, 'center': center,
                         'center_domain':domain,
                         'yaw_radians': angle,'orientation_source':orientation_source,'orientation':quat.cpu().tolist()}
            center = torch.tensor(center, dtype=root_pos.dtype, device=root_pos.device)
            admission_center = center.clone()
            if domain.startswith('support_'):
                admission_center[2] -= .025+.5*9.81*sim.get_physics_dt()**2
                if not payload_locked:
                    admission_center[2].clamp_(max=float(volume.visual_aabb[1][2])-.001)
            if not bool(volume.check_points_in_volume(admission_center.unsqueeze(0)).item()):
                reject('outside_fillable_volume', candidate)
                continue
            if dirty:
                restore()
            dirty = True
            held.set_position_orientation(center-offset, quat)
            held.keep_still()
            backend._relocate_contents(held, contents)
            sim.step_physics()
            def contact():
                return RigidContactAPI.is_in_contact(scene_idx=held.scene.idx, query_set=[held],
                                                     with_set=None, ignore_set=None, current_only=True)
            if contact():
                geometry = backend._placement_contact_report(held, assembly[1:])
                if not geometry['admissible']:
                    reject('initial_collision', candidate, contact_geometry=geometry)
                    continue
                backend._placement_record({'status':'initial_contact_admitted',
                    'held':held.name,'target':target.name,**candidate,'contact_geometry':geometry})
            limit = max(1, int(.5/sim.get_physics_dt()))
            for _ in range(limit):
                # Admission time bounds additional proposals, not the outcome
                # of an already admitted trial. On a busy simulator a valid
                # first pose used to be rolled back mid-settle at 30 seconds.
                # These loops remain bounded in physics steps; cancellation
                # and the enclosing operation's work limits still apply.
                check(admission=False); sim.step_physics()
                if contact(): break
            # RigidContactAPI cannot report support from physical particles.
            # A rigid-only contact is not required: native Inside and the
            # measured free-settling check below still decide acceptance.
            for _ in range(5):
                check(admission=False); sim.step_physics()
            for _ in range(limit):
                if float(torch.linalg.norm(held.get_linear_velocity())) <= .001: break
                check(admission=False); sim.step_physics()
            pos, orn = target.get_position_orientation()
            if float(torch.linalg.norm(pos-target_pos)) > .05 or float(T.get_orientation_diff_in_radian(orn,target_quat)) > math.radians(10):
                reject('container_moved', candidate)
                continue
            # A passive lid may settle while the box's usable interior stays
            # still. Reject motion of the selected volume (e.g. a sliding
            # drawer), not unrelated articulated joints elsewhere on the asset.
            volume_pos,volume_quat=volume.get_position_orientation()
            before_pos,before_quat=volume_poses[volume.prim_path]
            if float(torch.linalg.norm(volume_pos-before_pos))>.05 or \
                    float(T.get_orientation_diff_in_radian(volume_quat,before_quat))>math.radians(10):
                reject('container_volume_moved',candidate)
                continue
            if was_open is True and not target.states[Open].get_value():
                reject('container_closed_during_sampling',candidate)
                continue
            if not held.states[Inside].get_value(target):
                low, high = held.aabb
                actual_center = (low + high) / 2
                reject('official_inside_false', candidate,
                    settled_pose=[v.cpu().tolist() for v in held.get_position_orientation()],
                    settled_aabb=[low.cpu().tolist(), high.cpu().tolist()],
                    center_in_selected_volume=bool(volume.check_points_in_volume(actual_center.unsqueeze(0)).item()),
                    uncached_inside=bool(held.states[Inside]._get_value(target)),
                    linear_velocity=held.get_linear_velocity().cpu().tolist(),
                    physics_time_index=sim.current_time_step_index)
                continue
            if any(not obj.states[Inside].get_value(target) for obj in assembly[1:]):
                reject('payload_outside_destination', candidate)
                continue
            resting_check=getattr(backend,'_inside_resting_check',None)
            if resting_check is not None and not resting_check(held,target,contents,residents=residents):
                reject('unstable_after_release',candidate)
                continue
            if particles:
                # Contents stay with their vessel. A pot inside a shallow sink
                # may hold food above the sink's fill annotation.
                try:
                    verify_particles(backend.env.scene, particles)
                except SkillError as exc:
                    if exc.code != 'postcondition_error':
                        raise
                    reject('particle_payload_postcondition', candidate, error=str(exc))
                    continue
            from .closure_clearance import check_closure_clearance
            closure = check_closure_clearance(backend, target, assembly)
            if not closure['clear']:
                # A lid-compatible placement is preferable, but Inside does
                # not promise that an oversized object allows the lid to close.
                # Keep a physically valid open placement if no better one is
                # found within the existing bounded search.
                if open_only is None:
                    open_only={'state':sim.dump_state(serialized=False),
                               'particles':snapshot_particle_state(sim), 'candidate':candidate}
                reject('closed_articulation_collision', candidate, closure=closure)
                continue
            accepted = True
            backend._placement_record({'status':'inside_candidate_accepted', 'held':held.name,
                                       'target':target.name, **candidate})
            return True
        return accept_open_only()
    except SkillError as exc:
        identity_changed = identity_changed or exc.code == 'target_changed'
        exhausted = exc.code in {'sampling_budget_exhausted', 'placement_preference_exhausted'} or (
            exc.code == 'local_adjustment_exhausted' and exc.stage == 'local_work_budget')
        if exhausted and open_only is not None:
            backend.deadline.check(changed=True)
            backend._placement_record({'status':'inside_closure_preference_stopped',
                'held':held.name, 'target':target.name, 'reason':exc.code,
                'retained_verified_inside':True})
            return accept_open_only()
        raise
    finally:
        try:
            if not accepted and not identity_changed:
                if dirty:
                    restore()
                else:
                    held.set_position_orientation(root_pos, root_quat)
                    backend._relocate_contents(held, contents)
        finally:
            backend._placement_record({'status':'inside_sampling_summary', 'method':'assembly_volume_search',
                                       'candidate_limit':max_candidates, 'admission_seconds':max_seconds,
                                       'budget_basis':'bounded_candidates_and_shared_operation_work',
                                       'accepted':accepted, 'attempted':attempted, 'rejections':counts,
                                       'empty_insets':empty_insets, 'domain_attempts':domain_attempts,
                                       'unique_xy_attempted':len(locations) if 'locations' in locals() else 0,
                                       'duplicate_poses_skipped':duplicates if 'duplicates' in locals() else 0,
                                       'generation_seconds':generation_seconds if 'generation_seconds' in locals() else None,
                                       'overlap_ranking':ranking if 'ranking' in locals() else None,
                                        'seconds':time.monotonic()-start, 'held':held.name, 'target':target.name,
                                       'identity_changed':identity_changed})
