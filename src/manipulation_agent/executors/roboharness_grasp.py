"""Adapt the RoboHarness RGB-D grasp sampler to the measured, seven-joint stock arm."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.optimize import least_squares
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation

from ._roboharness.grasp_poses import generate_rgbd_filter_poses


def array(value):
    if hasattr(value, "detach"):
        value = value.detach().cpu()
    return np.asarray(value, dtype=np.float64)


def pose_matrix(position, quaternion):
    pose = np.eye(4)
    pose[:3, :3] = Rotation.from_quat(array(quaternion)).as_matrix()
    pose[:3, 3] = array(position)
    return pose


def transform_points(pose, points):
    return np.asarray(points) @ pose[:3, :3].T + pose[:3, 3]


@dataclass
class ArmChain:
    """Serial FK around the current encoders, including the fixed native EEF offset."""
    names: tuple
    q0: np.ndarray
    bounds: np.ndarray
    axes: np.ndarray
    links: np.ndarray
    tool: np.ndarray
    pads: np.ndarray

    @classmethod
    def measure(cls, arm, side, *, include_trunk=False):
        robot = arm.backend.robot
        names = tuple(robot.trunk_joint_names if include_trunk else ()) + tuple(robot.arm_joint_names[side])
        indices = [arm.indices[name] for name in names] if include_trunk else robot.arm_control_idx[side]
        q0 = array(robot.get_joint_positions()[indices])
        base_from_world = np.linalg.inv(pose_matrix(*robot.get_position_orientation()))
        previous = np.eye(4)
        links, axes = [], []
        for name in names:
            joint = arm.parameters.calibration["joints"][name]
            parent = robot.links[joint["parent_link"]]
            pivot = base_from_world @ pose_matrix(*parent.get_position_orientation()) @ pose_matrix(*joint["joint_in_parent"])
            links.append(np.linalg.solve(previous, pivot))
            axes.append(np.eye(3)["XYZ".index(joint["axis_in_joint_frame"])])
            previous = pivot
        eef = base_from_world @ pose_matrix(*robot.eef_links[side].get_position_orientation())
        sites = arm.parameters.hand_sites
        pad_base = transform_points(base_from_world, [array(sites.site_position(side, s)) for s in ("finger1", "finger2")])
        return cls(names, q0, np.array([arm.limits[n] for n in names]).T, np.array(axes),
                   np.array(links), np.linalg.solve(previous, eef), transform_points(np.linalg.inv(eef), pad_base))

    def forward(self, q):
        rotations = Rotation.from_rotvec((q - self.q0)[:, None] * self.axes).as_matrix()
        pose = np.eye(4)
        origins, axes = [], []
        for link, rotation, axis in zip(self.links, rotations, self.axes):
            pose = pose @ link
            origins.append(pose[:3, 3].copy())
            axes.append(pose[:3, :3] @ axis)
            pose[:3, :3] = pose[:3, :3] @ rotation
        end = pose @ self.tool
        linear = np.cross(axes, end[:3, 3] - origins)
        return end, np.vstack((linear.T, np.array(axes).T))

    def solve(self, position, rotation, start):
        # Use two perpendicular tool axes so even a 180-degree wrist error has a nonzero residual.
        target_axes = rotation[:, :2].T
        def residue(q):
            pose, _ = self.forward(q)
            return np.r_[pose[:3, 3] - position, .13 * (pose[:3, :2].T - target_axes).ravel()]

        def jacobian(q):
            pose, jac = self.forward(q)
            angular = jac[3:].T
            return np.vstack((jac[:3], *[.13 * np.cross(angular, axis).T for axis in pose[:3, :2].T]))

        result = least_squares(residue, np.clip(start, *self.bounds), jac=jacobian, bounds=tuple(self.bounds),
                               max_nfev=45, ftol=1e-5, xtol=1e-5, gtol=1e-6)
        pose, _ = self.forward(result.x)
        if np.linalg.norm(pose[:3, 3] - position) > .012:
            return None
        angle = Rotation.from_matrix(rotation.T @ pose[:3, :3]).magnitude()
        return result.x if angle < .15 else None


def observed_surface(frame, anchor):
    """Only measured camera depth contributes occupied samples around the selected point."""
    depth = frame.depth_linear
    k = frame.intrinsics
    y, x = np.mgrid[:k.height:2, :k.width:2]
    z = depth[::2, ::2]
    valid = np.isfinite(z) & (z > .05) & (z < 30)
    z, x, y = z[valid], x[valid], y[valid]
    camera = np.column_stack(((x-k.cx)*z/k.fx, -(y-k.cy)*z/k.fy, -z))
    points = transform_points(frame.camera_to_robot_base, camera)
    return points[np.all(np.abs(points-anchor) < .25, axis=1)]


def plan_grasp(chain, frame, anchor, inset):
    """Sample approach/roll and check visible jaw clearance and pregrasp/final stock-arm IK."""
    anchor = array(anchor)
    eef, _ = chain.forward(chain.q0)
    pad_center = chain.pads.mean(axis=0)
    poses = generate_rgbd_filter_poses(anchor[None], axial_z_m=np.array([pad_center[2]]))
    view = anchor - frame.camera_to_robot_base[:3, 3]
    view /= max(np.linalg.norm(view), 1e-9)
    samples = observed_surface(frame, anchor)
    if not len(samples):
        raise ValueError("No observed surface near the selected point")
    tree = cKDTree(samples)
    # Measure jaw corridors at the current finger opening. Leave the space between the pads free.
    rails = np.concatenate([pad + np.array([0., 0., -1.]) * np.linspace(0, .065, 6)[:, None]
                            for pad in chain.pads])
    candidates = []
    for candidate in poses:
        rotation = candidate["R"]
        approach = rotation[:, 2]
        facing = approach @ view
        if facing < -.05:
            continue
        position = anchor + inset * approach - rotation @ pad_center
        pre = position - .075 * approach
        swept = np.concatenate([rails @ rotation.T + position - back * approach for back in (0., .035, .075)])
        clearance = float(tree.query(swept)[0].min())
        turn = Rotation.from_matrix(rotation.T @ eef[:3, :3]).magnitude()
        rank = (.45*turn + (1-facing) + 100*max(0., .012-clearance))
        candidates.append((rank, rotation, position, pre, clearance))
    tested = 0
    for _, rotation, position, pre, clearance in sorted(candidates, key=lambda c: c[0]):
        tested += 1
        q_pre = chain.solve(pre, rotation, chain.q0)
        if q_pre is None:
            continue
        q_grasp = chain.solve(position, rotation, q_pre)
        if q_grasp is not None:
            return {"candidates": len(poses), "tested": tested, "pre_q": q_pre.tolist(), "final_q": q_grasp.tolist(),
                    "pre_eef_base_m": pre.tolist(), "eef_base_m": position.tolist(),
                    "eef_quaternion_base_xyzw": Rotation.from_matrix(rotation).as_quat().tolist(),
                    "estimated_visible_jaw_clearance_m": clearance}
    raise ValueError("No sampled approach has reachable pregrasp and grasp poses at this base pose")
