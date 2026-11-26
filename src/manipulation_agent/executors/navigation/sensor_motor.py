"""Navigation feedback derived from a clicked sensor pixel and relative drive encoders."""
import math
import numpy as np

from ...contracts import SkillError


def camera_point_in_base(target, frames):
    frame = frames[target["image_ref"]]
    calibration = frame["calibration"]
    width, height = calibration["size_px"]
    u, v = target["point"]
    i, j = round(u * (width - 1)), round(v * (height - 1))
    depth = float(frame["depth_linear"][j, i])
    if not 0 < depth < 30:
        return None
    optical = np.linalg.solve(calibration["K_px"], [i + .5, j + .5, 1.]) * depth
    return np.asarray(calibration["origin_base_m"]) + calibration["optical_to_base_rotation"] @ optical


def yaw_of(base):
    x, y, z, w = base["quaternion_odom_xyzw"]
    return math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z))


def rotate_xy(xy, yaw):
    c, s = math.cos(yaw), math.sin(yaw)
    return np.asarray([c*xy[0] - s*xy[1], s*xy[0] + c*xy[1]])


class MotorNavigationGoal:
    def __init__(self, primitive, start_base, point_base, yaw_degrees):
        self.primitive = primitive
        self.initial_yaw = yaw_of(start_base)
        self.target_yaw = self.initial_yaw + math.radians(yaw_degrees)
        self.target_xy = None
        if point_base is not None:
            self.target_xy = rotate_xy(point_base[:2], self.initial_yaw) + start_base["position_odom_m"][:2]

    def feedback(self, base):
        yaw = yaw_of(base)
        if self.primitive == "look":
            delta = self.target_yaw - yaw
            return {"remaining_turn_rad": math.atan2(math.sin(delta), math.cos(delta))}
        if self.target_xy is None:
            return {"click_range_available": False}
        offset = rotate_xy(self.target_xy - base["position_odom_m"][:2], -yaw)
        return {"clicked_surface_xy_base_m": offset.tolist(),
                "horizontal_range_m": float(np.linalg.norm(offset)),
                "source": "original selected depth pixel and measured relative base odometry"}


def contact_grip(robot, touching):
    """Opposed tactile contacts and a jaw opening above the mechanical stop."""
    q = robot.get_joint_positions()
    closed = robot.joint_lower_limits if robot._grasping_direction == "lower" else robot.joint_upper_limits
    result = {}
    for hand in robot.arm_names:
        fingers = robot.gripper_control_idx[hand]
        aperture = float((q[fingers] - closed[fingers]).abs().sum())
        pads = [link.body_name for link in robot.finger_links[hand]]
        result[hand] = bool(len(pads) >= 2 and all(p in touching for p in pads) and aperture > .001)
    return result


class TravelContactMonitor:
    def __init__(self, parameters, robot):
        self.parameters = parameters
        self.robot = robot
        self.start_step = parameters.backend.steps
        self.initial = self.contacts()

    def contacts(self):
        return self.parameters._contact_names(self.parameters.link_paths, current_only=False)

    def check(self):
        q = self.robot.get_position_orientation()[1]
        up = 1. - 2. * (float(q[0])**2 + float(q[1])**2)
        if up < math.cos(math.radians(12.)):
            raise SkillError("navigation_unstable", "Body tilt exceeds the driving envelope")
        contacts = self.contacts()
        new = contacts - self.initial
        if new:
            raise SkillError("navigation_obstructed", "New tactile contact on robot links " + ", ".join(sorted(new)))
        self.initial.intersection_update(contacts)
