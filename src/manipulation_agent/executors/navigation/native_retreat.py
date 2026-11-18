"""Short physical departure from the native map's footprint clearance margin."""
import math

from ...contracts import SkillError
from ..arm_control import base_move_duration
from .gt_navigation import GridMap, NavigationError, plan_start_clearance_exit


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


def drive_clearance_exit(backend, points, max_steps, resolution):
    """Keep the upper-body targets and verify each segment on measured odometry."""
    from ..visual_target import rotate

    before = backend.steps
    distance_travelled = 0.
    dt = backend.og.sim.get_sim_step_dt()
    tolerance = resolution * .15
    for goal in points:
        last_error = math.inf
        while True:
            position, quat = backend.robot.get_position_orientation()
            xy = position[:2].tolist()
            dx, dy = goal[0] - xy[0], goal[1] - xy[1]
            error = math.hypot(dx, dy)
            if error <= tolerance:
                break
            remaining = max_steps - (backend.steps - before)
            if remaining < 1:
                raise SkillError('action_timeout', 'No steps left for the physical base retreat',
                                 changed=backend.steps > before)
            if error >= last_error - .001:
                raise SkillError('navigation_invalid_start', 'Base drive stalled on the local retreat',
                                 changed=backend.steps > before)
            last_error = error
            heading = rotate((1., 0., 0.), quat)
            yaw = math.atan2(heading[1], heading[0])
            c, s = math.cos(yaw), math.sin(yaw)
            delta = {'forward_m': c * dx + s * dy, 'left_m': -s * dx + c * dy, 'yaw_rad': 0.}
            duration = base_move_duration((0., 0., 0.), (dx, dy, 0.), 0.)
            ticks = min(remaining, max(1, math.ceil(duration / dt)))
            backend.joint_arm.move({'targets': [], 'base_delta': delta, 'ticks': ticks})
            measured = backend.robot.get_position_orientation()[0][:2].tolist()
            distance_travelled += math.dist(xy, measured)
    return {'steps': backend.steps - before, 'measured_segment_distance_m': distance_travelled}
