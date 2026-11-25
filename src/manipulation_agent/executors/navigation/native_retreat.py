"""Short physical departure from the native map's footprint clearance margin."""
import math
from collections import deque

from ...contracts import SkillError
from ...runtime.robot_clock import simplify
from .gt_navigation import GridMap, NavigationError, plan_start_clearance_exit


def remember_base_position(backend):
    """Keep a short, spatially sampled trail in world coordinates across motor calls."""
    trail = getattr(backend, '_base_trail', None)
    if trail is None:
        backend._base_trail = trail = deque(maxlen=160)
    xyz = backend.robot.get_position_orientation()[0].tolist()
    distance = math.dist(trail[-1], xyz) if trail else math.inf
    if distance > .25:
        trail.clear()  # Discontinuous observations cannot certify a return path.
    if distance >= .05:
        trail.append(xyz)


def physical_exit(trav, occupancy, position, trail, radius):
    """Propose a local path for the physical drive when raster clearance fails."""
    import numpy as np

    start = position[:2].cpu()
    path = [start.tolist()]
    for xyz in reversed(trail):
        if math.dist(path[-1], xyz[:2]) > .25 or abs(xyz[2] - float(position[2])) > .2:
            break
        path.append(xyz[:2])
        r, c = trav.world_to_map(start.new_tensor(xyz[:2])).tolist()
        if not (0 <= r < occupancy.shape[0] and 0 <= c < occupancy.shape[1]):
            break
        if occupancy[r, c]:
            # Suppress odometry jitter but retain measured bends. Finish inside
            # the exit cell so that small tracking errors still allow reconnection.
            path.append(trav.map_to_world(start.new_tensor([r+.5, c+.5])).tolist())
            return simplify(path, tolerance=.4*trav.map_resolution)[1:], 'measured_return_path'

    # An initial pose or external displacement can leave no usable trail.
    # Test a short connection to nearby known floor using the same physical drive.
    r, c = trav.world_to_map(start).tolist()
    span = math.ceil(2*radius/trav.map_resolution)
    r0, c0 = max(0, r-span), max(0, c-span)
    cells = np.argwhere(occupancy[r0:r+span+1, c0:c+span+1]) + (r0, c0)
    if len(cells):
        points = trav.map_to_world(start.new_tensor(cells) + .5)
        nearest = points[(points-start).norm(dim=1).argmin()].tolist()
        if math.dist(path[0], nearest) <= 2*radius:
            return [nearest], 'nearby_floor_probe'
    raise SkillError('navigation_unreachable', 'No local connection to mapped floor found')


def clearance_exit(raw, eroded, position, resolution, radius, check_cancelled):
    """Plan on raw floor, monotonically reducing overlap of the native erosion kernel."""
    import cv2
    import numpy as np

    height, width = eroded.shape
    # OG floors are centred at world zero. GridMap samples cell centres.
    origin = ((.5 - width / 2) * resolution, (.5 - height / 2) * resolution)
    grid = GridMap(width, height, resolution, origin, eroded.astype('uint8').tobytes())
    kernel_width = math.ceil(radius / resolution)
    blocked = (raw == 0).astype('float32')
    overlap = cv2.boxFilter(blocked, -1, (kernel_width, kernel_width), normalize=False)
    try:
        _, plan, _ = plan_start_clearance_exit(
            grid, np.ravel(raw), overlap.ravel(), position, radius=radius,
            check_cancelled=check_cancelled)
    except NavigationError as exc:
        raise SkillError(exc.code, str(exc)) from exc
    # Only combine collinear grid edges. Keep the initial sub-cell connection.
    points = []
    direction = None
    for start, end in zip(plan.points, plan.points[1:]):
        step = tuple(round((v - u) / resolution, 6) for u, v in zip(start, end))
        if step == direction:
            points[-1] = end
        else:
            points.append(end)
        direction = step
    return points
