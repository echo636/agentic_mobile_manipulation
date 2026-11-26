"""Physical R1 Pro motor cameras and calibrated transfer of a planner click."""
from __future__ import annotations

import math

from ..contracts import SkillError


MOTOR_CAMERA_PATHS = {
    "head": "/zed_link/Camera",
    "left_wrist": "/left_realsense_link/Camera",
    "right_wrist": "/right_realsense_link/Camera",
}


def optical_camera(frame, base_position, world_to_base, camera_to_world):
    """Optical coordinates use +X right, +Y down and +Z forward."""
    usd = world_to_base @ camera_to_world.to(world_to_base)
    rotation = usd * usd.new_tensor([1, -1, -1])
    return {"size_px": [frame["width"], frame["height"]], "K_px": frame["intrinsic"].tolist(),
            "origin_base_m": (world_to_base @ (frame["position"].to(base_position) - base_position)).tolist(),
            "optical_to_base_rotation": rotation.tolist()}


def click_geometry(target, frames, *, allow_depth):
    """Unproject one registered pixel in the base frame at exposure time."""
    import numpy as np

    frame = frames.get(target["image_ref"])
    if frame is None:
        raise SkillError("stale_image_ref", "Use a current RGB target")
    source = frame["calibration"]
    w, h = source["size_px"]
    u, v = target["point"]
    i, j = round(u * (w - 1)), round(v * (h - 1))
    origin = np.asarray(source["origin_base_m"])
    ray = np.asarray(source["optical_to_base_rotation"]) @ np.linalg.solve(source["K_px"], [i+.5, j+.5, 1.])
    bearing = {"origin_base_m": origin.tolist(), "unit_direction_base": (ray / np.linalg.norm(ray)).tolist()}
    if not allow_depth:
        return bearing, None
    depth = float(frame["depth_linear"][j, i])
    return bearing, origin + ray * depth if 0 < depth < 30 else None


def transfer_click(target, frames, motor_cameras, *, allow_depth, include_surface=False):
    """Match the clicked surface across views using registered camera depth."""
    import numpy as np

    bearing, point = click_geometry(target, frames, allow_depth=allow_depth)
    if point is None:
        return None, bearing
    if include_surface:
        bearing["clicked_surface_at_capture_base_m"] = point.tolist()
    for camera in motor_cameras.values():
        local = np.asarray(camera["optical_to_base_rotation"]).T @ (point - camera["origin_base_m"])
        z = local[2]
        if z <= 0:
            continue
        u, v = (np.asarray(camera["K_px"]) @ (local / z))[:2] - .5
        w, h = camera["size_px"]
        if 0 <= u <= w-1 and 0 <= v <= h-1:
            ref = camera["image_ref"]
            measured = float(frames[ref]["depth_linear"][round(v), round(u)])
            if math.isclose(measured, z, rel_tol=.01, abs_tol=.015):
                return {"image_ref": ref, "point": [float(u/(w-1)), float(v/(h-1))]}, bearing
    return None, bearing
