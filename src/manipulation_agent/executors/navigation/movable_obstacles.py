"""Include the current positions of loose scene objects in the native navigation map."""
from copy import copy

from ..carry import navigation_payloads


def loose_objects(backend):
    carried = {backend.robot}
    for load, contents in navigation_payloads(backend):
        carried.add(load)
        carried.update(obj for obj, _ in contents)
    return [obj for obj in backend.env.scene.objects
            if obj not in carried and not obj.fixed_base and not obj.visual_only]


def map_with_movable_objects(backend, floor):
    scene, robot = backend.env.scene, backend.robot
    original = scene.trav_map
    result = copy(original)
    result.floor_map = list(original.floor_map)
    image = original.floor_map[floor].clone()
    result.floor_map[floor] = image
    # Simplification checks segments later. Keep every native A* cell until then.
    result.waypoint_interval = 1
    floor_z = original.floor_heights[floor]
    top = floor_z + float(robot.reset_joint_pos_aabb_extent[2])
    height, width = image.shape
    objects = []
    for obj in loose_objects(backend):
        lo, hi = obj.aabb
        if float(hi[2]) <= floor_z or float(lo[2]) >= top:
            continue
        row0, col0 = original.world_to_map(lo[:2].cpu()).tolist()
        row1, col1 = original.world_to_map(hi[:2].cpu()).tolist()
        row0, col0 = max(0, row0), max(0, col0)
        row1, col1 = min(height, row1 + 1), min(width, col1 + 1)
        if row0 < row1 and col0 < col1:
            image[row0:row1, col0:col1] = 0
            objects.append(obj.name)
    return result, objects
