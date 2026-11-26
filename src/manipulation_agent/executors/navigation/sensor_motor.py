"""Navigation feedback derived from a clicked sensor pixel and relative drive encoders."""
import math
import numpy as np

from ...contracts import SkillError
from ...observations.motor_cameras import click_geometry


def camera_point_in_base(target, frames):
    return click_geometry(target, frames, allow_depth=True)[1]


def yaw_of(base):
    x, y, z, w = base["quaternion_odom_xyzw"]
    return math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z))


class CapturedSurface:
    """A single RGB-D sample, fixed in odometry even if an object moves."""
    def __init__(self, point_base, base):
        from scipy.spatial.transform import Rotation
        self.point_odom = (Rotation.from_quat(base["quaternion_odom_xyzw"]).apply(point_base)
                           + base["position_odom_m"])

    def in_base(self, base):
        from scipy.spatial.transform import Rotation
        return Rotation.from_quat(base["quaternion_odom_xyzw"]).inv().apply(
            self.point_odom - base["position_odom_m"])


class MotorNavigationGoal:
    def __init__(self, primitive, start_base, point_base, yaw_degrees):
        self.primitive = primitive
        self.initial_yaw = yaw_of(start_base)
        self.target_yaw = self.initial_yaw + math.radians(yaw_degrees)
        self.surface = CapturedSurface(point_base, start_base) if point_base is not None else None

    def feedback(self, base):
        yaw = yaw_of(base)
        if self.primitive == "look":
            delta = self.target_yaw - yaw
            return {"remaining_turn_rad": math.atan2(math.sin(delta), math.cos(delta))}
        if self.surface is None:
            return {"click_range_available": False}
        offset = self.surface.in_base(base)[:2]
        return {"clicked_surface_xy_base_m": offset.tolist(),
                "horizontal_range_m": float(np.linalg.norm(offset)),
                "source": "original selected depth pixel and measured relative base odometry"}


def jaw_samples(robot, touching):
    """Measure jaw travel from the stop and opposed anonymous contacts."""
    q = robot.get_joint_positions()
    closed = robot.joint_lower_limits if robot._grasping_direction == "lower" else robot.joint_upper_limits
    result = {}
    for hand in robot.arm_names:
        fingers = robot.gripper_control_idx[hand]
        aperture = float((q[fingers] - closed[fingers]).abs().sum())
        pads = [link.body_name for link in robot.finger_links[hand]]
        result[hand] = aperture, bool(len(pads) >= 2 and all(p in touching for p in pads) and aperture > .001)
    return result


def contact_grip(robot, touching):
    return {hand: opposed for hand, (_, opposed) in jaw_samples(robot, touching).items()}


class GripEvidence:
    """Track uninterrupted opposed contact as the measured wrist rises in the base."""
    def __init__(self):
        self.start_height = None
        self.start_step = None
        self.last_contact_loss = None
        self.max_rise = 0.

    def sample(self, step, aperture, opposed, wrist_height):
        if opposed:
            if self.start_step is None:
                self.start_height = wrist_height
                self.start_step = step
            self.max_rise = max(self.max_rise, wrist_height - self.start_height)
            state = "contact_through_lift" if self.max_rise >= .03 else "contact_only"
        else:
            if self.start_step is not None:
                self.last_contact_loss = step
            self.start_step = self.start_height = None
            self.max_rise = 0.
            state = "no_opposed_contact"
        return {"state": state, "jaw_aperture_m": aperture,
                "contact_start_step": self.start_step, "last_contact_loss_step": self.last_contact_loss,
                "max_wrist_rise_during_contact_m": self.max_rise}


DRIVE_UPRIGHT_COS = math.cos(math.radians(12.))


def supports_wheel(hub, points, normals):
    """All touch normals point up within the drive envelope and meet the wheel underneath."""
    if not points or len(points) != len(normals):
        return False
    for point, normal in zip(points, normals, strict=True):
        below_hub = [a - b for a, b in zip(hub, point, strict=True)]
        for direction in (below_hub, normal):
            length = math.hypot(*direction)
            if not (length > 0 and direction[2] / length >= DRIVE_UPRIGHT_COS):
                return False
    return True


class PalmPressurePatch:
    """Tactile reference measured on a stationary, loaded palm, in its own frame."""
    def __init__(self, grip_start, points, normals, force):
        self.grip_start = grip_start
        self.points = points
        self.normals = normals
        self.force = force

    @classmethod
    def from_samples(cls, grip_start, pad_positions, points, normals, forces):
        if not len(points) or len(points) != len(normals) or len(points) != len(forces):
            return None
        pads = np.asarray(pad_positions, dtype=float)
        points = np.asarray(points, dtype=float)
        normals = np.asarray(normals, dtype=float)
        force = float(np.abs(forces).sum())
        mid = pads.mean(axis=0)
        depth, opening = np.linalg.norm(mid), np.linalg.norm(pads[0] - pads[1])
        if not (np.isfinite(force) and force > 0 and depth > 0 and opening > 0):
            return None
        toward_pads = mid / depth
        # Restrict the reference to the central, inward-facing part of the palm.
        # A side swipe, back-of-hand touch or missing taxel can never establish a reference.
        radial = points - np.outer(points @ toward_pads, toward_pads)
        lengths = np.linalg.norm(normals, axis=1)
        if not (np.all(lengths > 0) and np.all(np.linalg.norm(radial, axis=1) < opening / 4)
                and np.all(np.abs(points @ toward_pads) < depth / 4)):
            return None
        normals = normals / lengths[:, None]
        if not np.all(normals @ -toward_pads >= math.cos(math.radians(15))):
            return None
        return cls(grip_start, points, normals, force)

    def matches(self, current):
        if (current is None or current.grip_start != self.grip_start
                or current.force > self.force + max(.5, .25 * self.force)):
            return False
        separation = np.linalg.norm(current.points[:, None] - self.points, axis=2)
        alignment = current.normals @ self.normals.T
        return bool(np.all(np.any((separation <= .004) & (alignment >= math.cos(math.radians(10))), axis=1)))


class TravelContactMonitor:
    def __init__(self, parameters, robot):
        self.parameters = parameters
        self.robot = robot
        self.start_step = parameters.backend.steps
        self.initial = self.contacts()

    def contacts(self):
        return self.parameters.drive_contact_links()

    def check(self):
        q = self.robot.get_position_orientation()[1]
        up = 1. - 2. * (float(q[0])**2 + float(q[1])**2)
        if up < DRIVE_UPRIGHT_COS:
            raise SkillError("navigation_unstable", "Body tilt exceeds the driving envelope")
        contacts = self.contacts()
        new = contacts - self.initial
        if new:
            raise SkillError("navigation_obstructed", "New tactile contact on robot links " + ", ".join(sorted(new)))
        self.initial.intersection_update(contacts)
