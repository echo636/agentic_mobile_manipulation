"""Selected-surface pose construction from actual collision geometry.

No simulator or task predicates are used here. Geometry is already expressed
in world coordinates, including the object's current orientation and scale.
"""


def upward_surface_points(triangles, maximum=32):
    """Spread proposal rays over real upward faces, including narrow rims."""
    import numpy as np
    faces = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    normals = np.cross(faces[:, 1]-faces[:, 0], faces[:, 2]-faces[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    points = np.unique(faces[(lengths > 1e-10) & (normals[:, 2] > .9*lengths)].mean(axis=1), axis=0)
    if len(points) <= maximum:
        return points
    selected = [int(np.argmax(points[:, 2]))]
    distances = np.sum((points-points[selected[0]])**2, axis=1)
    while len(selected) < maximum:
        index = int(np.argmax(distances))
        selected.append(index)
        distances = np.minimum(distances, np.sum((points-points[index])**2, axis=1))
    return points[selected]


def opening_release_points(low, high, extent):
    """Retain central drops and expose empty corners before stacking higher.

    Thin trays may have no 3D inset but still have ample horizontal area.
    These are only proposals; native opening and overlap queries still apply.
    """
    points = [(low[0]+x*(high[0]-low[0]), low[1]+y*(high[1]-low[1]))
              for x, y in ((.5, .5), (.25, .5), (.75, .5), (.5, .25), (.5, .75))]
    lo = [low[i]+extent[i]/2 for i in (0, 1)]
    hi = [high[i]-extent[i]/2 for i in (0, 1)]
    if all(a <= b for a, b in zip(lo, hi)):
        points.extend((lo[0]+x*(hi[0]-lo[0]), lo[1]+y*(hi[1]-lo[1]))
                      for x in (.5, .25, .75, .05, .95) for y in (.5, .25, .75, .05, .95))
    return list(dict.fromkeys(points))


def single_support_height(triangles):
    """Identify a single horizontal receiving plane, never choose among shelves."""
    import numpy as np
    faces = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    normals = np.cross(faces[:, 1]-faces[:, 0], faces[:, 2]-faces[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    upward = faces[(lengths > 1e-10) & (normals[:, 2] > .9*lengths)]
    if not len(upward) or np.ptp(upward[:, :, 2]) > .01:
        return None
    return float(np.mean(upward[:, :, 2]))


def bottom_anchor(points):
    """Return the center of the lowest collision-geometry patch.

    An elevated handle does not move this anchor toward the edge of a pan.
    This is a landing proposal, not a support/stability certificate: the
    simulator must subsequently test collision and free settling.
    """
    import numpy as np
    points = np.asarray(points, dtype=float)
    if points.ndim != 2 or points.shape[1] != 3 or not len(points) or not np.isfinite(points).all():
        raise ValueError('Placement requires finite, nonempty Nx3 collision geometry')
    minimum = points[:, 2].min()
    band = max(.002, min(.01, float(np.ptp(points[:, 2])) * .05))
    bottom = points[points[:, 2] <= minimum + band]
    anchor = (bottom.min(axis=0) + bottom.max(axis=0)) / 2
    anchor[2] = minimum
    return anchor


def bottom_support_points(points, maximum=17):
    """Probe the lower shape as well as its center, which may lie in a hole.

    Actual lower vertices are spread over the patch by farthest-point sampling.
    A support hit is still only one part of physical settling verification.
    """
    import numpy as np
    points = np.asarray(points, dtype=float)
    anchor = bottom_anchor(points)
    band = max(.002, min(.01, float(np.ptp(points[:, 2])) * .05))
    bottom = np.unique(points[points[:, 2] <= anchor[2] + band], axis=0)
    probes = [anchor]
    distances = np.sum((bottom[:, :2]-anchor[:2])**2, axis=1)
    while len(probes) < maximum and len(bottom):
        index = int(np.argmax(distances))
        if distances[index] < 1e-10:
            break
        probe = bottom[index]
        probes.append(probe)
        distances = np.minimum(distances, np.sum((bottom[:, :2]-probe[:2])**2, axis=1))
    return np.asarray(probes)


def broad_resting_rotation(relative):
    """Level a broad, nearly downward supporting face without turning the load over.

    The convex hull includes support across separate feet. Only a broad near-planar
    patch qualifies, so a curved object or the underside of a handle alone does
    not establish an orientation. The shortest rotation preserves the upper side.
    """
    import numpy as np
    from scipy.spatial import ConvexHull, QhullError
    from scipy.spatial.transform import Rotation

    vertices = np.unique(relative, axis=0)
    try:
        hull = ConvexHull(vertices)
        silhouette_area = ConvexHull(vertices[:, :2]).volume
    except QhullError:
        return None
    faces = vertices[hull.simplices]
    areas = np.linalg.norm(np.cross(faces[:, 1]-faces[:, 0], faces[:, 2]-faces[:, 0]), axis=1) / 2
    normals = hull.equations[:, :3]
    down = np.array([0., 0., -1.])
    nearby = np.flatnonzero(normals @ down >= np.cos(np.deg2rad(20)))
    # Native decomposition can split a shallow base into beveled pieces. The
    # patch that could bear the load spans their near-lowest contact points.
    # Scale the tolerance down on small objects so a sphere's cap stays small.
    band = min(.002, .006 * np.sqrt(silhouette_area))
    if not len(nearby):
        return None
    average = np.average(normals[nearby], axis=0, weights=areas[nearby])
    directions = [down, average / np.linalg.norm(average),
                  *normals[nearby[np.argsort(-areas[nearby])[:12]]]]
    selected, widest = None, .35 * silhouette_area
    for normal in directions:
        distance = vertices @ normal
        patch = vertices[distance >= distance.max() - band, :2]
        if len(patch) < 3:
            continue
        try:
            area = ConvexHull(patch).volume
        except QhullError:
            continue
        if area < widest:
            continue
        if normal is down:
            return Rotation.identity()
        selected, widest = normal, area
    if selected is None:
        return None
    axis = np.cross(selected, down)
    sine = np.linalg.norm(axis)
    if sine < 1e-8:
        return Rotation.identity()
    return Rotation.from_rotvec(axis / sine * np.arctan2(sine, selected @ down))


def footprint_probes(relative, anchor):
    """Sample the interior of the convex support patch formed by real bottom contacts."""
    import numpy as np
    from scipy.spatial import ConvexHull, QhullError
    band = max(.002, min(.01, float(np.ptp(relative[:, 2])) * .05))
    bottom = relative[relative[:, 2] <= anchor[2] + band, :2] - anchor[:2]
    try:
        hull = ConvexHull(bottom)
    except QhullError:
        return np.empty((0, 2))
    fractions = (np.arange(9) + .5) / 9
    grid = bottom.min(axis=0) + np.stack(np.meshgrid(fractions, fractions), axis=-1).reshape(-1, 2) * np.ptp(bottom, axis=0)
    inside = (grid @ hull.equations[:, :2].T + hull.equations[:, 2] <= 1e-9).all(axis=1)
    return grid[inside]


def surface_coverage(probes, supports, triangles):
    """Fraction of lower-patch probes over actual upward faces at each candidate's height."""
    import numpy as np
    supports = np.asarray(supports, dtype=float)
    samples = supports[:, None, :2] + probes
    covered = np.zeros(samples.shape[:2], dtype=bool)
    faces = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    normals = np.cross(faces[:, 1]-faces[:, 0], faces[:, 2]-faces[:, 0])
    nearby = ((faces.max(axis=1)[:, :2] >= samples.min(axis=(0, 1)))
              & (faces.min(axis=1)[:, :2] <= samples.max(axis=(0, 1)))).all(axis=1)
    upward = (normals[:, 2] > 1e-10) & (normals[:, 2] >= .9*np.linalg.norm(normals, axis=1))
    for face, normal in zip(faces[nearby & upward], normals[nearby & upward]):
        a, b, c = face
        delta = samples - a[:2]
        u = (delta[..., 0]*(c[1]-a[1]) - delta[..., 1]*(c[0]-a[0])) / normal[2]
        v = ((b[0]-a[0])*delta[..., 1] - (b[1]-a[1])*delta[..., 0]) / normal[2]
        heights = a[2] - (delta @ normal[:2]) / normal[2]
        covered |= (u >= -1e-7) & (v >= -1e-7) & (u+v <= 1+1e-7) & (abs(heights-supports[:, None, 2]) < .015)
    return covered.mean(axis=1)


def rotated_surface_geometry(points_world, origin, yaw_degrees=None, roll_degrees=None, *,
                             center_footprint=False):
    """Rotate about the root by world-X roll, then world-Z yaw.

    Returns root-relative rotated vertices and their bottom anchor. A null yaw
    preserves the held orientation; this never expands the shape to a square.
    Cloth can center its full footprint instead of aligning a low, curled edge.
    """
    import numpy as np
    points = np.asarray(points_world, dtype=float)
    origin = np.asarray(origin, dtype=float)
    if origin.shape != (3,) or not np.isfinite(origin).all():
        raise ValueError('Placement requires a finite three-dimensional object origin')
    # Validate before subtraction so malformed shapes have a useful error.
    bottom_anchor(points)
    relative = points - origin
    if roll_degrees is not None:
        angle = np.deg2rad(float(roll_degrees))
        if not np.isfinite(angle):
            raise ValueError('Placement roll must be finite')
        cosine, sine = np.cos(angle), np.sin(angle)
        rotation = np.array([[1., 0., 0.], [0., cosine, -sine], [0., sine, cosine]])
        relative = relative @ rotation.T
    if yaw_degrees is not None:
        angle = np.deg2rad(float(yaw_degrees))
        if not np.isfinite(angle):
            raise ValueError('Placement yaw must be finite')
        cosine, sine = np.cos(angle), np.sin(angle)
        rotation = np.array([[cosine, -sine, 0.], [sine, cosine, 0.], [0., 0., 1.]])
        relative = relative @ rotation.T
    anchor = bottom_anchor(relative)
    if center_footprint:
        anchor[:2] = (relative.min(axis=0)[:2] + relative.max(axis=0)[:2]) / 2
    return relative, anchor


def adjacent_support_points(relative, anchor, reference, selected):
    """Propose four separated footprints, accounting for both objects' sizes.

    Returned XY points locate the moving object's bottom anchor. Surface rays
    and subsequent physics still determine whether each proposal is usable.
    """
    import numpy as np
    low, high = relative.min(axis=0), relative.max(axis=0)
    other = np.asarray(reference, dtype=float)
    ref_low, ref_high = other.min(axis=0), other.max(axis=0)
    gap = min(.01, float(np.mean(high-low+ref_high-ref_low)) / 24)
    centered = (ref_low + ref_high - low - high) / 2
    points = []
    for axis in (0, 1):
        for coordinate in (ref_low[axis] - high[axis] - gap,
                           ref_high[axis] - low[axis] + gap):
            root = centered.copy(); root[axis] = coordinate
            points.append((root + anchor)[:2])
    return sorted(points, key=lambda xy: float(np.sum((xy-np.asarray(selected)[:2])**2)))


def native_resting_orientation(current, orientations):
    """Use the nearest authored resting tilt while preserving world heading.

    Missing annotations do not define an upright pose. Keep the current tilt
    in that case: resetting a loaded tray to identity can invert its contents.
    Authored poses are aligned without the native sampler's random yaw.
    """
    import numpy as np
    from scipy.spatial.transform import Rotation
    current = Rotation.from_quat(current)
    poses = [entry['rotation'] for entry in (orientations or {}).values()
             if entry['prob'] > 0]
    if not poses:
        return current.as_quat(), np.eye(3)
    candidates = []
    for pose in poses:
        stable = Rotation.from_quat(pose)
        old_axes, new_axes = current.as_matrix(), stable.as_matrix()
        # Use a shared horizontal axis even if the object's X axis is vertical.
        axis = int(np.argmax(np.minimum(np.linalg.norm(old_axes[:2], axis=0),
                                        np.linalg.norm(new_axes[:2], axis=0))))
        yaw = (np.arctan2(old_axes[1, axis], old_axes[0, axis]) -
               np.arctan2(new_axes[1, axis], new_axes[0, axis]))
        aligned = Rotation.from_rotvec([0., 0., yaw]) * stable
        candidates.append(aligned)
    selected = min(candidates, key=lambda pose: (pose * current.inv()).magnitude())
    return selected.as_quat(), (selected * current.inv()).as_matrix()


# rc1 A8 (2026-11-21 02:01, coordinator): 3 deg was too lax for wide flat carriers -- a 0.54 m tray tilted 1.6-2.8 deg
# already put its lowest-patch anchor on a corner (21.9 cm off, fell, no surface). Constant, no switch.
A8_MIN_TILT_DEGREES = 0.5
A8_MAX_TILT_DEGREES = 45.


def level_to_reference(current, reference, minimum_tilt_degrees=None, maximum_tilt_degrees=A8_MAX_TILT_DEGREES):
    """rc1 A8 (2026-11-20): put a held object down level instead of at its in-hand tilt.

    current, reference: xyzw quaternions (held now; the object's resting pose before it was grasped, or the
    asset's default upright pose when no record exists). Returns (quaternion, rotation, tilt_degrees) where the
    result keeps the held world heading and the reference's roll/pitch; rotation maps current -> result. Tilts
    below minimum_tilt_degrees (A8_MIN_TILT_DEGREES) are left unchanged (identity), as are corrections above
    maximum_tilt_degrees (defaults to A8_MAX_TILT_DEGREES=45 deg so a wrong reference never turns a loaded
    carrier over; callers may pass maximum_tilt_degrees=None for unladen upright single items to avoid a
    deadlock with upright_kept). Before this, objects without authored resting poses were released at their
    in-hand tilt, so the lowest-patch anchor fell on a corner (0.21-0.24 m off the click for trays) and the
    corner landed first.
    """
    import numpy as np
    from scipy.spatial.transform import Rotation
    minimum_tilt_degrees = A8_MIN_TILT_DEGREES if minimum_tilt_degrees is None else minimum_tilt_degrees
    quaternion, rotation = native_resting_orientation(current, {'reference': {'rotation': list(reference), 'prob': 1.}})
    tilt = float(np.degrees(Rotation.from_matrix(rotation).magnitude()))
    if tilt < minimum_tilt_degrees or (maximum_tilt_degrees is not None and tilt > maximum_tilt_degrees):
        return np.asarray(current, dtype=float), np.eye(3), tilt
    return quaternion, rotation, tilt


def overlapping_surface_probes(lower_faces, support_faces, height, maximum=32):
    """Find interior witnesses of overlapping physical faces near a support plane.

    Vertex rays miss contact between a broad bottom face and a narrow box rim.
    Intersect projected triangles instead; the simulator must still ray-check
    each proposed witness against the actual colliders and verify free settling.
    """
    import numpy as np
    lower_faces = np.asarray(lower_faces, dtype=float).reshape(-1, 3, 3)
    support_faces = np.asarray(support_faces, dtype=float).reshape(-1, 3, 3)

    def select(faces, low, high):
        normals = np.cross(faces[:, 1]-faces[:, 0], faces[:, 2]-faces[:, 0])
        length = np.linalg.norm(normals, axis=1)
        keep = (np.isfinite(faces).all(axis=(1, 2)) & (length > 1e-12)
                & (np.abs(normals[:, 2]) >= .9*length)
                & (faces[:, :, 2].max(axis=1) >= low)
                & (faces[:, :, 2].min(axis=1) <= high))
        return faces[keep], normals[keep]

    lower_faces, lower_normals = select(lower_faces, height-.06, height+.065)
    support_faces, support_normals = select(support_faces, height-.05, height+.05)
    if not len(lower_faces) or not len(support_faces):
        return np.empty((0, 3))

    def cross(a, b):
        return a[0]*b[1]-a[1]*b[0]

    def intersect(subject, clip):
        sign = 1. if cross(clip[1]-clip[0], clip[2]-clip[0]) >= 0 else -1.
        polygon = list(subject)
        for a, b in zip(clip, np.roll(clip, -1, axis=0)):
            if not polygon:
                break
            output = []
            previous = polygon[-1]
            before = sign*cross(b-a, previous-a)
            for current in polygon:
                after = sign*cross(b-a, current-a)
                if (before >= 0) != (after >= 0):
                    output.append(previous+(current-previous)*(before/(before-after)))
                if after >= 0:
                    output.append(current)
                previous, before = current, after
            polygon = output
        return np.asarray(polygon)

    support_lo = support_faces[:, :, :2].min(axis=1)
    support_hi = support_faces[:, :, :2].max(axis=1)
    proposals = []
    for face, normal in zip(lower_faces, lower_normals):
        lo, hi = face[:, :2].min(axis=0), face[:, :2].max(axis=0)
        nearby = np.flatnonzero(((support_hi >= lo) & (support_lo <= hi)).all(axis=1))
        for index in nearby:
            support, support_normal = support_faces[index], support_normals[index]
            polygon = intersect(face[:, :2], support[:, :2])
            if len(polygon) < 3:
                continue
            area = abs(sum(cross(a, b) for a, b in zip(polygon, np.roll(polygon, -1, axis=0))))/2
            if area <= 1e-12:
                continue
            xy = polygon.mean(axis=0)
            z = face[0, 2]-np.dot(normal[:2], xy-face[0, :2])/normal[2]
            support_z = support[0, 2]-np.dot(support_normal[:2], xy-support[0, :2])/support_normal[2]
            if -.01 <= z-support_z <= .015 and abs(support_z-height) <= .05:
                proposals.append((area, np.array([*xy, z])))
    points, seen = [], set()
    for _, point in sorted(proposals, key=lambda item: -item[0]):
        key = tuple(np.round(point, 6))
        if key not in seen:
            seen.add(key)
            points.append(point)
            if len(points) >= maximum:
                break
    return np.asarray(points).reshape(-1, 3)
