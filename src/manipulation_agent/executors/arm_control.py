"""Run model-selected absolute joint targets through the robot's position controllers."""
from __future__ import annotations

import json
import math
import time
import uuid

from ..clients.astra_arm import ArmClientError, MAX_COMMAND_TICKS, MODEL, start_arm_thread
from ..contracts import SkillError
from ..records import now


def validate_command(command, limits):
    """Validate the entire command before updating any setpoint."""
    if not isinstance(command, dict) or set(command) != {"decision", "targets", "ticks"}:
        raise ValueError("Expected decision, targets and ticks")
    decision, targets, ticks = command["decision"], command["targets"], command["ticks"]
    if type(ticks) is not int or not isinstance(targets, list):
        raise ValueError("Expected an integer tick count and a joint target list")
    if decision in ("done", "blocked"):
        if targets or ticks != 0:
            raise ValueError("A terminal decision takes empty targets and zero ticks")
        return
    if decision != "move" or not 1 <= ticks <= MAX_COMMAND_TICKS:
        raise ValueError("Invalid move or tick count")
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
    def __init__(self, backend):
        self.backend = backend
        robot = backend.robot
        self.arm = backend.primitives.arm
        self.indices = dict(zip(
            [*robot.arm_joint_names[self.arm], *robot.finger_joint_names[self.arm]],
            [*robot.arm_control_idx[self.arm].tolist(), *robot.gripper_control_idx[self.arm].tolist()],
            strict=True))
        self.fingers = set(robot.finger_joint_names[self.arm])
        self.limits = {name: (float(robot.joint_lower_limits[i]), float(robot.joint_upper_limits[i]))
                       for name, i in self.indices.items()}
        self.action_indices = backend.torch.cat([robot.controller_action_idx["arm_" + self.arm],
                                                 robot.controller_action_idx["gripper_" + self.arm]])
        q = robot.get_joint_positions()
        self.setpoints = {name: float(q[i]) for name, i in self.indices.items()}
        self.controller_target = robot.q_to_action(q)[self.action_indices].clone()

    def hold(self, action):
        action = action.clone()
        action[self.action_indices] = self.controller_target.to(action)
        return action

    def measure(self):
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
        action = robot.q_to_action(q)
        self.backend.deadline.check()
        previous = self.controller_target, self.setpoints
        before = self.backend.steps
        self.controller_target, self.setpoints = action[self.action_indices].clone(), setpoints
        try:
            for _ in range(command["ticks"]):
                self.backend._step(action)
        except Exception:
            if self.backend.steps == before:
                self.controller_target, self.setpoints = previous
            raise


def execute_arm_action(backend, primitive, target, max_steps, options):
    arm = backend.joint_arm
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
        with start_arm_thread(backend.deadline) as agent:
            first = True
            while True:
                backend.deadline.check()
                state = arm.measure()
                images = [(f'{f["view"]} {f["image_ref"]}', *backend.image_bytes(f["image_ref"])) for f in frames]
                observation = {"robot": state, "sim_step": backend.steps}
                if first:
                    observation["operation"] = operation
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
                    validate_command(command, arm.limits)
                except ValueError as exc:
                    raise SkillError("arm_invalid_command", str(exc)) from exc
                record("command", command=command)
                decision = command["decision"]
                if decision == "blocked":
                    raise SkillError("arm_blocked", "The arm agent reported blocked")
                if decision == "done":
                    if primitive in ("grasp", "release") and state["gripper_holding"] != (primitive == "grasp"):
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
