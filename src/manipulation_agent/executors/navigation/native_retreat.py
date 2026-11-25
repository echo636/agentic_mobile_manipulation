"""Short physical departure from the native map's footprint clearance margin."""
import math

from ...contracts import SkillError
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
