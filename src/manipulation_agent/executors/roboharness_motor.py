"""Observation-only RoboHarness V2 tools for an Astra motor session on the stock R1."""
from __future__ import annotations

import math
from uuid import uuid4

import numpy as np
from scipy.spatial.transform import Rotation

from ..clients.astra_arm import MAX_COMMAND_TICKS
from ..contracts import SkillError
from ._roboharness.dynamic_point_tracker import CameraIntrinsics, DynamicPointTracker, TrackerFrame
from .roboharness_grasp import ArmChain, array, plan_grasp, pose_matrix


def _ramp_ticks(start, end):
    return max(12, math.ceil(1.5 * np.max(np.abs(end - start)) / .05))


class RoboHarnessMotor:
    def __init__(self, arm):
        self.arm = arm
        self.backend = arm.backend
        self.episode = str(uuid4())
        self.trackers = {}
        self.marks = {}
        self.plan = None

    def frame(self, image_ref, view):
        b = self.backend
        source = b.current_frames[image_ref]
        camera = pose_matrix(source["position"], source["orientation"])
        base = pose_matrix(*b.robot.get_position_orientation())
        origin = pose_matrix(*self.arm.parameters.odom_origin)
        k = array(source["intrinsic"])
        # Upstream uses integer pixel centres; Replicator samples at (u+.5, v+.5).
        intrinsics = CameraIntrinsics(source["width"], source["height"], k[0, 0], k[1, 1], k[0, 2]-.5, k[1, 2]-.5)
        return TrackerFrame(source["rgb"], source["depth_linear"].numpy(), intrinsics,
                            np.linalg.solve(base, camera), np.linalg.solve(origin, camera), b.capture_index,
                            b.steps*b.og.sim.get_sim_step_dt(), self.episode, camera_role=view)

    def update(self, images):
        for image in images:
            view = image["view"]
            tracker = self.trackers.get(view)
            if tracker is not None and tracker.current_sequence != self.backend.capture_index:
                tracker.ingest(self.frame(image["image_ref"], view))

    def forget(self, label):
        if label in self.marks:
            view, identifier, _ = self.marks.pop(label)
            self.trackers[view].remove_point(identifier)

    def mark(self, label, image_ref, point):
        if not isinstance(label, str) or not label.strip() or len(label) > 128:
            raise ValueError("Choose a point label of 1 to 128 characters")
        image = next((i for i in self.backend.arm_images if i["image_ref"] == image_ref), None)
        if image is None:
            raise ValueError("Select a pixel from the current capture")
        uv = array(point)
        if uv.shape != (2,) or not np.all(np.isfinite(uv) & (uv >= 0) & (uv <= 1)):
            raise ValueError("Use a normalized image point")
        view = image["view"]
        if view not in self.trackers:
            self.trackers[view] = DynamicPointTracker(camera_role=view)
        tracker = self.trackers[view]
        if tracker.current_sequence != self.backend.capture_index:
            tracker.ingest(self.frame(image_ref, view))
        snapshot = tracker.mark_point(u=uv[0]*1000, v=uv[1]*1000, label=label)
        self.forget(label)
        self.marks[label] = (view, snapshot.track_id, array(snapshot.point_policy_local_m))
        self.plan = None
        return {"marked": label}

    def points(self):
        result = {}
        for label, (view, identifier, origin) in self.marks.items():
            point = self.trackers[view].get_point(identifier)
            item = {"status": point.status, "view": view, "capture": point.observation_sequence}
            if point.status == "observed":
                item.update(position_base_m=point.point_robot_base_m, uv=np.round(np.asarray(point.uv)/1000, 5).tolist(),
                            displacement_from_mark_m=float(np.linalg.norm(array(point.point_policy_local_m)-origin)))
            result[label] = item
        return result

    def plan_grasp(self, label, hand, inset_m):
        self.plan = None
        if label not in self.marks or hand not in self.backend.robot.arm_names:
            raise ValueError("Use an existing visual label and an available hand")
        if type(inset_m) not in (float, int) or not math.isfinite(inset_m) or not -.05 <= inset_m <= .08:
            raise ValueError("inset_m must be between -0.05 and 0.08 m")
        if self.arm.parameters.hands_holding()[hand]:
            raise ValueError("The selected gripper is holding an item")
        view, identifier, _ = self.marks[label]
        mark = self.trackers[view].get_point(identifier)
        if mark.status != "observed" or mark.observation_sequence != self.backend.capture_index:
            raise ValueError("Re-mark the point in a current visible image")
        ref = next(f["image_ref"] for f in self.backend.arm_images if f["view"] == view)
        chain = ArmChain.measure(self.arm, hand)
        plan = plan_grasp(chain, self.frame(ref, view), mark.point_robot_base_m, inset_m)
        self.plan = dict(plan, hand=hand, label=label, step=self.backend.steps, capture=self.backend.capture_index,
                         plan_id=str(uuid4())[:12], names=chain.names)
        return {k: self.plan[k] for k in ("plan_id", "label", "hand", "candidates", "tested",
                                           "pre_eef_base_m", "eef_base_m", "estimated_visible_jaw_clearance_m")}

    def _drive_waypoint(self, names, start, end):
        ticks = _ramp_ticks(start, end)
        breaks = np.linspace(0, ticks, math.ceil(ticks/MAX_COMMAND_TICKS) + 1, dtype=int)
        for lo, hi in zip(breaks, breaks[1:]):
            reference = start + hi/ticks * (end - start)
            targets = [{"joint": n, "position": float(v)} for n, v in zip(names, reference)]
            self.arm.move({"targets": targets, "ticks": int(hi-lo), "arm_ramp_ticks": int(hi-lo)})
        self.arm.move({"targets": [], "ticks": 8})

    def execute(self, plan_id, remaining):
        plan, self.plan = self.plan, None
        if (plan is None or plan["plan_id"] != plan_id or plan["step"] != self.backend.steps
                or plan["capture"] != self.backend.capture_index):
            raise ValueError("Plan expired; plan again in this posture and capture")
        if self.arm.parameters.hands_holding()[plan["hand"]]:
            raise ValueError("The selected gripper is holding an item")
        robot = self.backend.robot
        side = plan["hand"]
        idx = robot.arm_control_idx[side]
        start = array(robot.get_joint_positions()[idx])
        pre, final = array(plan["pre_q"]), array(plan["final_q"])
        if _ramp_ticks(start, pre) + _ramp_ticks(pre, final) + 16 > remaining:
            raise SkillError("action_timeout", "Insufficient remaining physics steps for this plan")
        # Anchor in the capture's frame. Compliance can move the base and trunk during a ramp.
        original_base = pose_matrix(*robot.get_position_orientation())
        started = self.backend.steps
        actual = []
        for reference, position in ((pre, plan["pre_eef_base_m"]), (final, plan["eef_base_m"])):
            goal = original_base @ pose_matrix(position, plan["eef_quaternion_base_xyzw"])
            receipt = {"reached": False}
            actual.append(receipt)
            # Refine while the measured pose converges. A stalled joint returns control to Astra.
            previous_error = None
            while True:
                start = array(robot.get_joint_positions()[idx])
                if self.backend.steps - started + _ramp_ticks(start, reference) + 8 > remaining:
                    receipt["error"] = "Insufficient remaining physics steps for this waypoint"
                    break
                self._drive_waypoint(plan["names"], start, reference)
                target = np.linalg.solve(pose_matrix(*robot.get_position_orientation()), goal)
                measured = pose_matrix(*robot.get_relative_eef_pose(side))
                offset = float(np.linalg.norm(measured[:3, 3] - target[:3, 3]))
                angle = float(Rotation.from_matrix(measured[:3, :3].T @ target[:3, :3]).magnitude())
                lag = float(np.max(np.abs(array(robot.get_joint_positions()[idx]) - reference)))
                receipt.update(eef_error_m=offset, eef_angle_error_rad=angle, max_joint_error_rad=lag,
                               reached=offset <= .035 and angle <= .15 and lag <= .16)
                if receipt["reached"] or lag > .16:
                    break
                scaled_error = max(offset / .035, angle / .15)
                if previous_error is not None and scaled_error >= .9 * previous_error:
                    receipt["error"] = "Waypoint correction stalled in the measured posture"
                    break
                chain = ArmChain.measure(self.arm, side)
                reference = chain.solve(target[:3, 3], target[:3, :3], chain.q0)
                if reference is None:
                    receipt["error"] = "Waypoint no longer reachable in the measured posture"
                    break
                previous_error = scaled_error
                receipt.setdefault("corrections", []).append({"eef_error_m": offset, "eef_angle_error_rad": angle})
            if not receipt["reached"]:
                break
        return {"plan_id": plan_id, "hand": side, "waypoint_measurements": actual, "ticks": self.backend.steps-started,
                "reached": len(actual) == 2 and actual[-1]["reached"]}

    def request(self, command, remaining):
        decision = command["decision"]
        if decision == "track_point":
            return self.mark(command["label"], command["image_ref"], command["point"])
        if decision == "plan_grasp":
            return self.plan_grasp(command["label"], command["hand"], command["inset_m"])
        return self.execute(command["plan_id"], remaining)
