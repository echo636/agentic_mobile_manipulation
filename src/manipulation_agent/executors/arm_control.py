"""Run model-selected absolute joint targets through the robot's position controllers."""
from __future__ import annotations

import json
import math
import sys
import time
import uuid

from ..clients.astra_arm import ArmClientError, MAX_COMMAND_TICKS, MODEL, start_arm_thread
from ..contracts import SkillError
from ..records import now
from ..runtime.robot_clock import BASE_SPEED_M_S, TURN_RATE_RAD_S, angle, clock_of
from .carry import transport_grasps
from .robot_parameters import RobotParameters, base_joint_goal


def validate_command(command, limits, *, whole_body=False):
    """Validate the entire command before updating any setpoint."""
    keys = {"decision", "targets", "ticks"}
    if whole_body:
        keys.add("base_delta")
    if not isinstance(command, dict) or set(command) != keys:
        raise ValueError("Expected " + ", ".join(sorted(keys)))
    decision, targets, ticks = command["decision"], command["targets"], command["ticks"]
    if type(ticks) is not int or not isinstance(targets, list):
        raise ValueError("Expected an integer tick count and a joint target list")
    if decision in ("done", "blocked"):
        if targets or ticks != 0 or command.get("base_delta") is not None:
            raise ValueError("A terminal decision takes no movement and zero ticks")
        return
    if decision != "move" or not 1 <= ticks <= MAX_COMMAND_TICKS:
        raise ValueError("Invalid move or tick count")
    delta = command.get("base_delta")
    if delta is not None:
        if not isinstance(delta, dict) or set(delta) != {"forward_m", "left_m", "yaw_rad"}:
            raise ValueError("Expected forward_m, left_m and yaw_rad for base displacement")
        if not all(type(v) in (int, float) and -sys.float_info.max <= v <= sys.float_info.max for v in delta.values()):
            raise ValueError("Base displacement must be finite")
        if abs(delta["yaw_rad"]) > math.pi:
            raise ValueError("A relative heading must be within [-pi, pi]")
    seen = set()
    for entry in targets:
        if not isinstance(entry, dict) or set(entry) != {"joint", "position"}:
            raise ValueError("Expected a joint and absolute position")
        joint, value = entry["joint"], entry["position"]
        if not isinstance(joint, str) or joint not in limits or joint in seen:
            raise ValueError("Unknown or repeated joint")
        lo, hi = limits[joint]
        if type(value) not in (float, int) or not lo <= value <= hi or not math.isfinite(value):
            raise ValueError("Joint target outside its reported limits")
        seen.add(joint)


class JointArm:
    def __init__(self, backend, *, whole_body=False):
        self.backend = backend
        robot = backend.robot
        self.arm = backend.primitives.arm
        groups, self.indices, self.fingers = {}, {}, set()
        def add(group, names, indices):
            groups[group] = list(names)
            self.indices.update(zip(names, indices.tolist(), strict=True))
        if whole_body:
            add("trunk", robot.trunk_joint_names, robot.trunk_control_idx)
        for arm in (robot.arm_names if whole_body else [self.arm]):
            add("arm_" + arm, robot.arm_joint_names[arm], robot.arm_control_idx[arm])
            add("gripper_" + arm, robot.finger_joint_names[arm], robot.gripper_control_idx[arm])
            self.fingers.update(robot.finger_joint_names[arm])
        self.limits = {name: (float(robot.joint_lower_limits[i]), float(robot.joint_upper_limits[i]))
                       for name, i in self.indices.items()}
        self.action_indices = backend.torch.cat([robot.controller_action_idx[group] for group in groups])
        self.parameters = None
        if whole_body:
            self.base_limits = [(float(robot.joint_lower_limits[i]), float(robot.joint_upper_limits[i]))
                                for i in robot.base_control_idx.tolist()]
            self.parameters = RobotParameters(backend, {**groups, "base": list(robot.base_joint_names)})
        q = robot.get_joint_positions()
        self.setpoints = {name: float(q[i]) for name, i in self.indices.items()}
        self.controller_target = robot.q_to_action(q)[self.action_indices].clone()

    def hold(self, action):
        action = action.clone()
        action[self.action_indices] = self.controller_target.to(action)
        return action

    def measure(self):
        if self.parameters is not None:
            return self.parameters.measure(self.indices, self.setpoints)
        robot = self.backend.robot
        q = robot.get_joint_positions()
        position, rotation = robot.get_relative_eef_pose(self.arm)
        return {"arm": self.arm, "joints": {
            name: {"position": float(q[i]), "setpoint": self.setpoints[name],
                   "range": list(self.limits[name]), "unit": "m" if name in self.fingers else "rad"}
            for name, i in self.indices.items()},
            "eef_position_base_m": position.tolist(), "eef_quaternion_base_xyzw": rotation.tolist(),
            "control_tick_seconds": self.backend.og.sim.get_sim_step_dt(),
            "gripper_closes_toward": robot._grasping_direction + "_joint_limits",
            "gripper_holding": self.backend._get_held() is not None}

    def move(self, command):
        robot = self.backend.robot
        setpoints = dict(self.setpoints)
        for item in command["targets"]:
            setpoints[item["joint"]] = item["position"]
        q = robot.get_joint_positions().clone()
        for joint, value in setpoints.items():
            q[self.indices[joint]] = value
        delta = command.get("base_delta")
        track_base = delta is not None and any(delta.values())
        if track_base:
            prev_base = q[robot.base_control_idx].tolist()
            try:
                goal = base_joint_goal(prev_base, delta, self.base_limits)
            except ValueError as exc:
                raise SkillError("arm_invalid_command", str(exc)) from exc
            q[robot.base_control_idx] = q.new_tensor(goal)
        distance = turn = 0.
        action = robot.q_to_action(q)
        self.backend.deadline.check()
        previous = self.controller_target, self.setpoints
        before = self.backend.steps
        self.controller_target, self.setpoints = action[self.action_indices].clone(), setpoints
        try:
            for tick in range(command["ticks"]):
                # The holonomic position controller takes a displacement from the
                # current pose. Reconvert the single absolute goal on every tick.
                step_before = self.backend.steps
                try:
                    self.backend._step(robot.q_to_action(q) if track_base and tick else action)
                finally:
                    if track_base and self.backend.steps > step_before:
                        base = robot.get_joint_positions()[robot.base_control_idx].tolist()
                        distance += math.dist(prev_base[:2], base[:2])
                        turn += abs(angle(base[2] - prev_base[2]))
                        prev_base = base
        except Exception:
            if self.backend.steps == before:
                self.controller_target, self.setpoints = previous
            raise
        finally:
            if track_base and (distance or turn):
                clock = clock_of(self.backend)
                if clock is not None:
                    clock.add_motion(distance, distance / BASE_SPEED_M_S + turn / TURN_RATE_RAD_S,
                                     turn_seconds=turn / TURN_RATE_RAD_S)


def _held_objects(robot):
    return {obj for obj in transport_grasps(robot).values() if obj is not None}


def execute_arm_action(backend, primitive, target, max_steps, options):
    arm = backend.joint_arm
    whole_body = getattr(backend, "astra_control_scope", "left-arm") == "whole-body"
    frames = backend.arm_images
    if target is not None and target["image_ref"] not in {frame["image_ref"] for frame in frames}:
        raise SkillError("stale_image_ref", "Use a current RGB target")
    operation = {"primitive": primitive, "target": target, **options}
    start_step = backend.steps
    action_id = str(uuid.uuid4())
    thread_id = None
    def record(event, **data):
        with (backend.output / "arm_control.jsonl").open("a") as stream:
            stream.write(json.dumps({"at": now(), "action_id": action_id, "thread_id": thread_id,
                "parent_request_id": getattr(backend, "_active_request_id", None),
                "step": backend.steps, "event": event, **data}, allow_nan=False) + "\n")

    record("start", model=MODEL, operation=operation)
    try:
        check_grip = primitive in ("grasp", "release")
        initial_objects = _held_objects(backend.robot) if whole_body and check_grip else None
        with start_arm_thread(backend.deadline, whole_body=whole_body) as agent:
            first = True
            while True:
                backend.deadline.check()
                state = arm.measure()
                images = [(f'{f["view"]} {f["image_ref"]}', *backend.image_bytes(f["image_ref"])) for f in frames]
                observation = {"robot": state, "sim_step": backend.steps}
                if first:
                    observation["operation"] = operation
                    if whole_body:
                        observation["robot_model"] = arm.parameters.calibration
                        record("robot_model", calibration=observation["robot_model"])
                    first = False
                record("observation", images=[f["image_ref"] for f in frames], robot=state)
                requested_at = time.monotonic()
                try:
                    command = agent.decide(observation, images)
                finally:
                    thread_id = agent.thread_id
                    record("model_turn", pid=agent.pid, seconds=time.monotonic() - requested_at,
                           usage=getattr(agent, "usage", None), provider_retries=getattr(agent, "provider_retries", 0))
                backend.deadline.check()
                try:
                    validate_command(command, arm.limits, whole_body=whole_body)
                except ValueError as exc:
                    raise SkillError("arm_invalid_command", str(exc)) from exc
                record("command", command=command)
                decision = command["decision"]
                if decision == "blocked":
                    raise SkillError("arm_blocked", "The arm agent reported blocked")
                if decision == "done":
                    if check_grip:
                        if whole_body:
                            holding = _held_objects(backend.robot)
                            if primitive == "grasp":
                                confirmed = holding > initial_objects
                            elif target is None:
                                confirmed = not holding
                            else:
                                # The motor identifies the item visually. Native grip feedback
                                # confirms one item was released and all other items retained.
                                confirmed = holding < initial_objects and len(initial_objects - holding) == 1
                        else:
                            confirmed = state["gripper_holding"] == (primitive == "grasp")
                        if not confirmed:
                            raise SkillError("arm_unconfirmed", "Gripper feedback disagrees with completion")
                    record("complete")
                    return {"primitive": primitive, "implementation": "astra_joint_control",
                            "steps": backend.steps - start_step, "verification": "motor_agent_report"}
                if command["ticks"] > max_steps - (backend.steps - start_step):
                    raise SkillError("action_timeout", "Insufficient remaining physics steps for this command")
                arm.move(command)
                frames = backend.observe()["images"]
    except ArmClientError as exc:
        record("client_error", detail=str(exc))
        raise SkillError("arm_client_error", "Arm model session unavailable",
                         changed=backend.steps > start_step) from exc
    except SkillError as exc:
        exc.changed |= backend.steps > start_step
        record("failed", code=exc.code, changed=exc.changed)
        raise
