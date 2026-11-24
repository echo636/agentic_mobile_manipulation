"""Site and wrist pose servo for either R1 Pro hand."""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from ..contracts import SkillError

if TYPE_CHECKING:
    from torch import Tensor


def world_frame(body):
    from omnigibson.utils import transform_utils as T
    position, orientation = body.get_position_orientation()
    return position, T.quat2mat(orientation)


def quat_product(a, b):
    """Hamilton product of two xyzw quaternions on the robot tensor's device."""
    import torch
    v = a[3] * b[:3] + b[3] * a[:3] + torch.linalg.cross(a[:3], b[:3])
    return torch.cat((v, (a[3] * b[3] - a[:3].dot(b[:3])).reshape(1)))


def quat_inverse(q):
    return q * q.new_tensor([-1, -1, -1, 1])  # Inputs are unit quaternions.


def rotation_error(target, measured):
    """Shortest world-frame rotation carrying the measured wrist onto the target."""
    import torch
    dq = quat_product(target, quat_inverse(measured))
    dq = torch.where(dq[3] < 0, -dq, dq)
    length = dq[:3].norm()
    return dq[:3] * (2 * torch.atan2(length, dq[3]) / length.clamp_min(torch.finfo(dq.dtype).tiny))


@dataclass(frozen=True)
class HandGoal:
    point: Tensor
    reference_hand: str | None
    wrist_orientation: Tensor | None = None
    site_in_wrist: Tensor | None = None

    @classmethod
    def from_world(cls, robot, point, reference_hand, wrist=None, site_in_wrist=None):
        if reference_hand is None:
            return cls(point, None, wrist, site_in_wrist)
        link = robot.eef_links[reference_hand]
        origin, rotation = world_frame(link)
        if wrist is not None:
            wrist = quat_product(quat_inverse(link.get_position_orientation()[1]), wrist)
        return cls(rotation.T @ (point - origin), reference_hand, wrist, site_in_wrist)

    def world_position(self, robot):
        if self.reference_hand is None:
            return self.point
        origin, rotation = world_frame(robot.eef_links[self.reference_hand])
        return origin + rotation @ self.point

    def world_wrist(self, robot):
        if self.wrist_orientation is None or self.reference_hand is None:
            return self.wrist_orientation
        reference = robot.eef_links[self.reference_hand].get_position_orientation()[1]
        return quat_product(reference, self.wrist_orientation)


def point_jacobian(jacobian, offset):
    """Linear Jacobian at a point offset from the end effector, in the same frame."""
    import torch
    return jacobian[:3] + torch.linalg.cross(jacobian[3:].T, offset.expand_as(jacobian[3:].T)).T


def damped_inverse(jacobian):
    """Damped least-squares map from site displacement to joint increments."""
    import torch
    eye = torch.eye(jacobian.shape[0], device=jacobian.device, dtype=jacobian.dtype)
    return torch.linalg.solve(jacobian @ jacobian.T + .035**2 * eye, jacobian).T


def joint_increment(jacobian, error, joints, lower, upper):
    """Damped position IK with a joint-centering null-space motion near singularities."""
    inverse = damped_inverse(jacobian)
    # Cap both spatial and joint-space lead over the encoders for bounded contact commands.
    advance = error * (.06 / error.norm().clamp_min(.06))
    posture = .06 * ((lower + upper) / 2 - joints)
    posture *= (error.norm() / .05).clamp(max=1)
    delta = inverse @ advance + posture - inverse @ (jacobian @ posture)
    delta *= .15 / delta.abs().amax().clamp_min(.15)
    return (joints + delta).clamp(lower, upper)


class HandSites:
    """Robot-geometry calibration and world positions of the actuator contact sites."""
    def __init__(self, robot):
        self.robot = robot

    @cached_property
    def pad_offsets(self):
        from omnigibson.utils import transform_utils as T
        offsets = {}
        for side in self.robot.arm_names:
            # The R1 grip's local +Z axis points from the palm towards the distal pads.
            forward = T.quat2mat(self.robot.eef_links[side].get_position_orientation()[1])[:, 2]
            for name in self.robot.finger_link_names[side]:
                link = self.robot.links[name]
                vertices = link.collision_boundary_points_local
                if vertices is None or not len(vertices):
                    raise SkillError("arm_geometry_unavailable", "Finger pad calibration is unavailable")
                rotation = T.quat2mat(link.get_position_orientation()[1])
                along = vertices @ (rotation.T @ forward).to(vertices)
                offsets[name] = vertices[along >= along.max() - .002].mean(dim=0)
        return offsets

    def site_position(self, side, site):
        from omnigibson.utils import transform_utils as T
        if site == "grasp_center":
            return self.robot.eef_links[side].get_position_orientation()[0]
        index = 0 if site == "finger1" else 1
        name = self.robot.finger_link_names[side][index]
        origin, orientation = self.robot.links[name].get_position_orientation()
        return origin + T.quat2mat(orientation) @ self.pad_offsets[name].to(origin)

class HandServo:
    """The last requested target is local to one motor thread and hand/site pair."""
    def __init__(self, arm):
        self.arm = arm
        self.backend = arm.backend
        self.robot = arm.backend.robot
        self.previous = {}

    def site_position(self, side, site):
        return self.arm.parameters.hand_sites.site_position(side, site)

    def pixel_position(self, target):
        if getattr(self.backend, "stock_motor_cameras", False) and target["image_ref"] not in {
                image["image_ref"] for image in self.backend.arm_images}:
            raise SkillError("stale_image_ref", "Select a pixel from the current motor cameras")
        pixel = {"image_ref": target["image_ref"], "point": target["point"]}
        _, point, _ = self.backend._ground(pixel, require_object=False)
        return point

    def measured_site(self, side, site, goal):
        if goal.site_in_wrist is None:
            return self.site_position(side, site)
        origin, rotation = world_frame(self.robot.eef_links[side])
        return origin + rotation @ goal.site_in_wrist

    def resolve(self, entries):
        """Resolve all targets before issuing the first actuator command."""
        _, base_rotation = world_frame(self.robot)
        goals = {}
        for entry in entries:
            side, site = entry["hand"], entry["site"]
            site_world = site_local = None
            if isinstance(site, dict):
                site_world = self.pixel_position(site)
                origin, rotation = world_frame(self.robot.eef_links[side])
                site_local = rotation.T @ (site_world.to(origin) - origin)
                site = "visual_site"
            key = (side, site)
            target = entry["target"]
            reference = None
            if target == "current":
                point = site_world if site_world is not None else self.site_position(*key)
            elif target == "previous":
                if key not in self.previous:
                    raise SkillError("arm_target_unavailable", "This hand site has no previous Cartesian goal")
                previous = self.previous[key]
                point = previous.world_position(self.robot)
                reference = previous.reference_hand
            else:
                reference = target.get("relative_to_hand")
                if reference == key[0]:
                    raise SkillError("arm_target_unavailable", "Use the opposite gripper as reference or select a fixed point")
                point = self.pixel_position(target)
            goal = point.to(base_rotation) + base_rotation @ base_rotation.new_tensor(entry["offset_m"])
            if not goal.isfinite().all():
                raise SkillError("arm_target_unavailable", "The requested Cartesian goal exceeds the coordinate range")
            wrist = entry.get("wrist_orientation")
            if wrist == "hold":
                wrist = self.robot.eef_links[key[0]].get_position_orientation()[1]
            elif wrist == "previous":
                previous = self.previous.get(key)
                if previous is None or previous.wrist_orientation is None:
                    raise SkillError("arm_target_unavailable", "This hand site has no previous wrist orientation")
                wrist = previous.world_wrist(self.robot)
            elif isinstance(wrist, dict):
                import torch
                rv = base_rotation @ base_rotation.new_tensor(wrist["delta_base_rad"])
                theta = rv.norm()
                delta = torch.cat((rv * (.5 * torch.sinc(theta / (2 * torch.pi))), torch.cos(theta / 2).reshape(1)))
                wrist = quat_product(delta, self.robot.eef_links[side].get_position_orientation()[1])
            elif wrist is not None:
                base_quat = self.robot.get_position_orientation()[1]
                local = base_quat.new_tensor(wrist)
                wrist = quat_product(base_quat, local / local.norm())
            goals[key] = HandGoal.from_world(self.robot, goal, reference, wrist, site_local)
        return goals

    def apply(self, q, goals, *, arm_indices=None):
        """Solve relative and fixed site constraints on the explicitly commanded arms."""
        import torch
        robot = self.robot
        if arm_indices is None:
            arm_indices = robot.arm_control_idx
        measured = robot.get_joint_positions()
        jac = robot.get_relative_jacobian()
        _, base_rotation = world_frame(robot)
        to_base = base_rotation.T
        sides = {side for side, _ in goals}
        coupled = any(goal.reference_hand in sides for goal in goals.values())
        groups = [list(goals)] if coupled else [[key] for key in goals]
        for keys in groups:
            idx = torch.cat([arm_indices[side] for side, _ in keys])
            cols = idx + (jac.shape[-1] - len(measured))
            def jacobian_at(side, point):
                origin = robot.eef_links[side].get_position_orientation()[0]
                row = self.arm.parameters.eef_rows[side]
                return point_jacobian(jac[row][:, cols], to_base @ (point - origin))
            rows, errors = [], []
            for side, site in keys:
                goal = goals[side, site]
                at = self.measured_site(side, site, goal)
                target = goal.world_position(robot)
                linear = jacobian_at(side, at)
                if coupled and goal.reference_hand is not None:
                    # The target also moves with the commanded support wrist. Its
                    # angular Jacobian acts at the selected point's lever arm.
                    linear = linear - jacobian_at(goal.reference_hand, target)
                rows.append(linear)
                errors.append(to_base @ (target - at))
                wrist = goal.world_wrist(robot)
                if wrist is not None:
                    angular = jac[self.arm.parameters.eef_rows[side]][3:, cols]
                    if coupled and goal.reference_hand is not None:
                        angular = angular - jac[self.arm.parameters.eef_rows[goal.reference_hand]][3:, cols]
                    measured_wrist = robot.eef_links[side].get_position_orientation()[1]
                    # Same 13 cm angular lever as the stock-arm grasp IK.
                    rows.append(.13 * angular)
                    errors.append(.13 * (to_base @ rotation_error(wrist, measured_wrist)))
            q[idx] = joint_increment(torch.cat(rows), torch.cat(errors), measured[idx],
                                     robot.joint_lower_limits[idx], robot.joint_upper_limits[idx])

    def feedback(self, goals):
        feedback = []
        _, base_rotation = world_frame(self.robot)
        for (side, site), goal in goals.items():
            error = base_rotation.T @ (goal.world_position(self.robot) - self.measured_site(side, site, goal))
            item = {"hand": side, "site": site, "residual_m": float(error.norm()), "error_base_m": error.tolist()}
            wrist = goal.world_wrist(self.robot)
            if wrist is not None:
                measured = self.robot.eef_links[side].get_position_orientation()[1]
                item["rotation_error_base_rad"] = (base_rotation.T @ rotation_error(wrist, measured)).tolist()
            if goal.reference_hand is not None:
                item["relative_to_hand"] = goal.reference_hand
            feedback.append(item)
        return feedback
