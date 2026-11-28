"""Run model-selected absolute joint targets through the robot's position controllers."""
from __future__ import annotations

from functools import cached_property
import json
import math
import sys
import time
import uuid

from ..clients.astra_arm import ArmClientError, MAX_COMMAND_TICKS, MODEL, ROBOHARNESS_COMMANDS, start_arm_thread
from ..contracts import SkillError
from ..records import now
from ..runtime.robot_clock import BASE_SPEED_M_S, TURN_RATE_RAD_S, angle, clock_of
from .carry import transport_grasps
from .hand_servo import HandServo
from ..observations.motor_cameras import transfer_click
from .robot_parameters import RobotParameters, base_joint_goal


def _finite_vector(value, length):
    return isinstance(value, list) and len(value) == length and all(
        type(x) in (int, float) and -sys.float_info.max <= x <= sys.float_info.max for x in value)


def _check_rgb_point(value, *, relative=False):
    fields = {"image_ref", "point"}
    allowed = (fields, fields | {"relative_to_hand"}) if relative else (fields,)
    if (not isinstance(value, dict) or set(value) not in allowed or not isinstance(value["image_ref"], str)
            or not _finite_vector(value["point"], 2) or not all(0 <= x <= 1 for x in value["point"])):
        raise ValueError("Expected a current image and normalized point")
    if value.get("relative_to_hand") not in (None, "left", "right"):
        raise ValueError("Unknown gripper reference")


def _validate_hand_targets(entries):
    if not isinstance(entries, list) or len(entries) > 2:
        raise ValueError("Expected at most one Cartesian target per hand")
    hands = set()
    for entry in entries:
        fields = {"hand", "site", "target", "offset_m"}
        if not isinstance(entry, dict) or set(entry) not in (fields, fields | {"wrist_orientation"}):
            raise ValueError("Invalid Cartesian hand target")
        side, site, target = entry["hand"], entry["site"], entry["target"]
        if side not in ("left", "right") or side in hands:
            raise ValueError("Invalid or repeated hand or hand site")
        if site not in ("grasp_center", "finger1", "finger2"):
            _check_rgb_point(site)
        hands.add(side)
        if not _finite_vector(entry["offset_m"], 3):
            raise ValueError("Hand offsets must be three finite numbers")
        wrist = entry.get("wrist_orientation")
        if isinstance(wrist, dict):
            if set(wrist) != {"delta_base_rad"} or not _finite_vector(wrist["delta_base_rad"], 3) or math.hypot(*wrist["delta_base_rad"]) > math.pi:
                raise ValueError("Expected a base-frame rotation vector of at most pi radians")
        elif wrist not in (None, "hold", "previous") and not (
            _finite_vector(wrist, 4) and math.isclose(math.hypot(*wrist), 1.0, abs_tol=.001)
        ):
            raise ValueError("Expected null, hold, previous, or a unit wrist quaternion [x,y,z,w]")
        if target in ("current", "previous"):
            continue
        _check_rgb_point(target, relative=True)


def validate_command(command, limits, *, whole_body=False, joints_only=False, native_ik=False):
    """Validate the entire command before updating any setpoint."""
    keys = {"decision", "targets", "ticks"}
    if whole_body:
        keys.add("base_delta")
        if joints_only and isinstance(command, dict) and "arm_ramp_ticks" in command:
            keys.add("arm_ramp_ticks")
        if native_ik:
            keys.add("wrist_poses")
        # Recorded direct-joint commands predate the Cartesian interface.
        if not native_ik and not joints_only and isinstance(command, dict) and "hand_targets" in command:
            keys.add("hand_targets")
    if not isinstance(command, dict) or set(command) != keys:
        raise ValueError("Expected " + ", ".join(sorted(keys)))
    decision, targets, ticks = command["decision"], command["targets"], command["ticks"]
    if type(ticks) is not int or not isinstance(targets, list):
        raise ValueError("Expected an integer tick count and a joint target list")
    ramp_ticks = command.get("arm_ramp_ticks", 0)
    if type(ramp_ticks) is not int or not 0 <= ramp_ticks <= ticks:
        raise ValueError("arm_ramp_ticks must be an integer between zero and ticks")
    hand_targets = command.get("hand_targets", [])
    _validate_hand_targets(hand_targets)
    wrists = command.get("wrist_poses", [])
    if not isinstance(wrists, list) or len(wrists) > 2:
        raise ValueError("Expected at most two wrist poses")
    sides = set()
    for pose in wrists:
        if not isinstance(pose, dict) or set(pose) != {"hand", "position_base_m", "rotation_vector_base_rad"}:
            raise ValueError("Invalid absolute wrist pose")
        hand = pose["hand"]
        if hand not in ("left", "right") or hand in sides:
            raise ValueError("Invalid or repeated wrist")
        if not all(_finite_vector(pose[k], 3) for k in ("position_base_m", "rotation_vector_base_rad")):
            raise ValueError("Expected finite wrist position and axis-angle vectors")
        sides.add(hand)
    if decision in ("done", "blocked"):
        if targets or hand_targets or wrists or ticks != 0 or command.get("base_delta") is not None:
            raise ValueError("A terminal decision takes no movement and zero ticks")
        return
    if decision != "move":
        raise ValueError("Expected move, done, or blocked")
    if not 1 <= ticks <= MAX_COMMAND_TICKS:
        raise ValueError(f"A move requires 1 to {MAX_COMMAND_TICKS} control ticks")
    delta = command.get("base_delta")
    if delta is not None:
        if not isinstance(delta, dict) or set(delta) != {"forward_m", "left_m", "yaw_rad"}:
            raise ValueError("Expected forward_m, left_m and yaw_rad for base displacement")
        if not all(type(v) in (int, float) and -sys.float_info.max <= v <= sys.float_info.max for v in delta.values()):
            raise ValueError("Base displacement must be finite")
        if abs(delta["yaw_rad"]) > math.pi:
            raise ValueError("A relative heading must be within [-pi, pi]")
        if native_ik and (delta["left_m"] or (delta["forward_m"] and delta["yaw_rad"])):
            raise ValueError("Use one straight drive or one turn in place; left_m must be zero")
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
            self.parameters = RobotParameters(backend, {**groups, "base": list(robot.base_joint_names)})
        q = robot.get_joint_positions()
        self.setpoints = {name: float(q[i]) for name, i in self.indices.items()}
        self.native_wrists = None
        if getattr(backend, "astra_native_ik", False):
            from .native_wrist_ik import NativeWristIK
            self.native_wrists = NativeWristIK(robot)
            self.command_limits = {n: self.limits[n] for n in (*robot.trunk_joint_names, *self.fingers)}
        else:
            self.command_limits = self.limits
        self.controller_target = self.action_from_joints(q)[self.action_indices].clone()
        self.trunk_profile = None

    def action_from_joints(self, q, wrist_goals=None):
        if self.native_wrists is None:
            return self.backend.robot.q_to_action(q)
        return self.native_wrists.action(q, self.native_wrists.goals if wrist_goals is None else wrist_goals)

    @cached_property
    def base_limits(self):
        robot = self.backend.robot
        return [(float(robot.joint_lower_limits[i]), float(robot.joint_upper_limits[i]))
                for i in robot.base_control_idx.tolist()]

    def hold(self, action):
        action = action.clone()
        action[self.action_indices] = self.controller_target.to(action)
        if self.trunk_profile is not None:
            step, start, target, duration = self.trunk_profile
            elapsed = (self.backend.steps + 1 - step) * self.backend.og.sim.get_sim_step_dt()
            action[self.backend.robot.controller_action_idx["trunk"]] = start + smoothstep(elapsed / duration) * (target - start)
        return action

    def measure(self):
        if self.parameters is not None:
            state = self.parameters.measure(self.indices, self.setpoints)
            if self.native_wrists is not None:
                state["commanded_wrist_poses"] = {side: pose.tolist() for side, pose in self.native_wrists.goals.items()}
                for side in self.backend.robot.arm_names:
                    for name in self.backend.robot.arm_joint_names[side]:
                        state["joints"][name].pop("setpoint", None)
            return state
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

    def move(self, command, *, servo=None, goals=None, after_base_step=None):
        robot = self.backend.robot
        setpoints = dict(self.setpoints)
        named = {item["joint"] for item in command["targets"]}
        arm_indices = dict(robot.arm_control_idx) if goals else {}
        for side, _ in goals or ():
            names = robot.arm_joint_names[side]
            free = [i for i, name in enumerate(names) if name not in named]
            if not free:
                raise SkillError("arm_invalid_command", "A hand site needs at least one free arm joint")
            arm_indices[side] = robot.arm_control_idx[side][free]
        for item in command["targets"]:
            setpoints[item["joint"]] = item["position"]
        ramp_ticks = command.get("arm_ramp_ticks", 0)
        ramp = {name: (self.indices[name], self.setpoints[name], setpoints[name]) for name in named
                if ramp_ticks and name not in robot.trunk_joint_names and self.setpoints[name] != setpoints[name]}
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
            base_start = list(prev_base)
            dt = self.backend.og.sim.get_sim_step_dt()
            duration = base_move_duration(prev_base, goal, command["ticks"] * dt)
        distance = turn = 0.
        touches = {}
        wrist_goals = None
        wrist_profiles = {}
        if self.native_wrists is not None:
            wrist_goals = self.native_wrists.goals.copy()
            for pose in command.get("wrist_poses", []):
                target = q.new_tensor(pose["position_base_m"] + pose["rotation_vector_base_rad"])
                if not target.isfinite().all() or not target[3:].norm().isfinite():
                    raise SkillError("arm_invalid_command", "Wrist pose exceeds controller precision")
                wrist_goals[pose["hand"]] = target
            if (getattr(self.backend, "astra_sensor_motor", False) and command.get("wrist_poses")
                    and named.intersection(robot.trunk_joint_names) and any(self.parameters.hands_holding().values())):
                from .native_wrist_ik import smooth_wrist_reference
                for pose in command["wrist_poses"]:
                    hand = pose["hand"]
                    wrist_profiles[hand] = smooth_wrist_reference(
                        self.native_wrists.goals[hand], wrist_goals[hand], command["ticks"])
        action = self.action_from_joints(q, wrist_goals)
        self.backend.deadline.check()
        previous = self.controller_target, self.setpoints, self.trunk_profile
        last_executed_target = self.controller_target
        before = self.backend.steps
        if self.parameters is not None and any(setpoints[n] != self.setpoints[n] for n in robot.trunk_joint_names):
            start = robot.get_joint_positions()[robot.trunk_control_idx].clone()
            target = q[robot.trunk_control_idx].clone()
            span = float((target - start).abs().amax())
            if span > 0:
                travel_time = max(1.5 * span / .9, math.sqrt(6 * span / 2.4))
                self.trunk_profile = before, start, target, travel_time
            else:
                self.trunk_profile = None
        self.controller_target, self.setpoints = action[self.action_indices].clone(), setpoints
        try:
            for tick in range(command["ticks"]):
                tick_goals = wrist_goals
                if wrist_profiles:
                    tick_goals = wrist_goals | {hand: poses[tick] for hand, poses in wrist_profiles.items()}
                ramp_positions = {}
                if ramp and tick < ramp_ticks:
                    fraction = smoothstep((tick + 1) / ramp_ticks)
                    for name, (index, start, end) in ramp.items():
                        ramp_positions[name] = end if tick + 1 == ramp_ticks else start + fraction * (end - start)
                        q[index] = ramp_positions[name]
                if track_base:
                    weight = smoothstep((tick + 1) * dt / duration)
                    waypoint = [base_start[i] + weight * (goal[i] - base_start[i]) for i in (0, 1)]
                    waypoint.append(angle(base_start[2] + weight * angle(goal[2] - base_start[2])))
                    q[robot.base_control_idx] = q.new_tensor(waypoint)
                if goals:
                    servo.apply(q, goals, arm_indices=arm_indices)
                    for side, _ in goals:
                        for name in robot.arm_joint_names[side]:
                            self.setpoints[name] = float(q[self.indices[name]])
                if self.parameters is not None or track_base:
                    # The base drive consumes body-relative distances. Reconvert even a
                    # stationary endpoint as the arm, trunk and base respond to contact.
                    action = self.action_from_joints(q, tick_goals)
                    self.controller_target = action[self.action_indices].clone()
                step_before = self.backend.steps
                try:
                    self.backend._step(action)
                    if self.parameters is not None:
                        for name in self.parameters.touching_fingers():
                            contact = touches.setdefault(name, {"first_tick": tick + 1, "ticks": 0})
                            contact.update(last_tick=tick + 1, ticks=contact["ticks"] + 1)
                finally:
                    if tick_goals is not None and self.backend.steps > step_before:
                        self.native_wrists.goals = tick_goals
                    if (ramp or wrist_profiles) and self.backend.steps > step_before:
                        self.setpoints.update(ramp_positions)
                        last_executed_target = self.controller_target
                    if track_base and self.backend.steps > step_before:
                        base = robot.get_joint_positions()[robot.base_control_idx].tolist()
                        distance += math.dist(prev_base[:2], base[:2])
                        turn += abs(angle(base[2] - prev_base[2]))
                        prev_base = base
                        if after_base_step is not None:
                            after_base_step()
        except Exception:
            if self.backend.steps == before:
                self.controller_target, self.setpoints, self.trunk_profile = previous
            elif ramp or wrist_profiles:
                self.controller_target = last_executed_target
            raise
        finally:
            if track_base and (distance or turn):
                clock = clock_of(self.backend)
                if clock is not None:
                    clock.add_motion(distance, distance / BASE_SPEED_M_S + turn / TURN_RATE_RAD_S,
                                     turn_seconds=turn / TURN_RATE_RAD_S)
        feedback = {"finger_contact": touches, "ticks": command["ticks"]} if self.parameters is not None else {}
        if track_base:
            if getattr(self.backend, "astra_sensor_motor", False):
                feedback["base_reference_fraction"] = smoothstep(command["ticks"] * dt / duration)
                feedback["base_reference_ticks"] = math.ceil(duration / dt - 1e-9)
            feedback["base_remaining_m"] = math.dist(prev_base[:2], goal[:2])
            feedback["base_remaining_yaw_rad"] = angle(goal[2] - prev_base[2])
        if wrist_goals is not None:
            feedback["wrist_errors"] = self.native_wrists.feedback()
        if goals:
            servo.previous.update(goals)
            feedback["hand_targets"] = servo.feedback(goals)
        return feedback


def smoothstep(phase):
    phase = min(max(phase, 0.), 1.)
    return phase * phase * (3 - 2 * phase)


def base_move_duration(start, goal, requested_seconds):
    """Duration for a smoothstep reference bounded in speed and acceleration."""
    distance = math.dist(start[:2], goal[:2])
    yaw = abs(angle(goal[2] - start[2]))
    return max(requested_seconds, 1.5 * distance / .35, math.sqrt(6 * distance / .8),
               1.5 * yaw / .8, math.sqrt(6 * yaw / 1.6))


def _held_objects(robot):
    return {obj for obj in transport_grasps(robot).values() if obj is not None}


def probe_motor_depth(command, backend):
    from ..observations.motor_cameras import click_geometry
    target = {k: v for k, v in command.items() if k != "decision"}
    _check_rgb_point(target)
    if target["image_ref"] not in {frame["image_ref"] for frame in backend.arm_images}:
        raise ValueError("Use a current head or wrist image_ref")
    _, point = click_geometry(target, backend.current_frames, allow_depth=True)
    return {**target, "surface_base_m": None if point is None else point.tolist()}


def check_wrist_path(command, arm):
    import numpy as np
    from scipy.spatial.transform import Rotation
    from .roboharness_grasp import ArmChain

    poses = command.get("poses")
    include_trunk = command.get("include_trunk", False)
    if (set(command) - {"include_trunk"} != {"decision", "hand", "poses"} or type(include_trunk) is not bool
            or command["hand"] not in ("left", "right")
            or not isinstance(poses, list) or not poses):
        raise ValueError("Select one hand and supply at least one wrist waypoint")
    for pose in poses:
        if (not isinstance(pose, dict) or set(pose) != {"position_base_m", "rotation_vector_base_rad"}
                or not all(_finite_vector(v, 3) and math.hypot(*v) <= np.finfo(np.float32).max for v in pose.values())):
            raise ValueError("Use a finite position and rotation vector in the current base frame")
    chain = ArmChain.measure(arm, command["hand"], include_trunk=include_trunk)
    seed = chain.q0
    solved = []
    for i, pose in enumerate(poses):
        rotation = Rotation.from_rotvec(pose["rotation_vector_base_rad"]).as_matrix()
        seed = chain.solve(pose["position_base_m"], rotation, seed)
        if seed is None:
            return {"solved_waypoints": solved, "first_unsolved_index": i}
        margins = np.minimum(seed - chain.bounds[0], chain.bounds[1] - seed)
        nearest = int(margins.argmin())
        row = {"nearest_limit_joint": chain.names[nearest], "limit_margin_rad": float(margins[nearest])}
        if include_trunk:
            trunk = arm.backend.robot.trunk_joint_names
            row["trunk_targets"] = [{"joint": name, "position": float(q)} for name, q in
                                    zip(trunk, seed[:len(trunk)], strict=True)]
        solved.append(row)
    return {"solved_waypoints": solved, "first_unsolved_index": None}


def execute_arm_action(backend, primitive, target, max_steps, options):
    arm = backend.joint_arm
    whole_body = getattr(backend, "astra_control_scope", "left-arm") == "whole-body"
    joints_only = getattr(backend, "astra_joints_only", False)
    frames = backend.arm_images
    sensor_motor = getattr(backend, "astra_sensor_motor", False)
    motor_target = bearing = None
    if target is not None:
        motor_target, bearing = transfer_click(target, backend.current_frames, backend.motor_cameras,
                                        allow_depth=whole_body and not joints_only, include_surface=sensor_motor)
    operation = {"primitive": primitive, "target": motor_target, **options}
    if bearing is not None:
        operation["target_bearing"] = bearing
    if whole_body and getattr(backend, "motor_task_goal", None):
        operation["task_goal"] = backend.motor_task_goal
    travel = None
    surface = None
    if sensor_motor and primitive in {"look", "navigate_to"}:
        from .navigation.sensor_motor import MotorNavigationGoal
        point = bearing.get("clicked_surface_at_capture_base_m") if bearing else None
        travel = MotorNavigationGoal(primitive, arm.measure()["base"], point, options.get("yaw_degrees", 0.))
    start_step = backend.steps
    action_id = str(uuid.uuid4())
    thread_id = None
    motor_feedback = {}
    def record(event, **data):
        with (backend.output / "arm_control.jsonl").open("a") as stream:
            stream.write(json.dumps({"at": now(), "action_id": action_id, "thread_id": thread_id,
                "parent_request_id": getattr(backend, "_active_request_id", None),
                "step": backend.steps, "event": event, **data}, allow_nan=False) + "\n")

    record("start", model=MODEL, operation=operation)
    try:
        check_grip = primitive in ("grasp", "release")
        def occupied():
            if sensor_motor:
                return {hand for hand, evidence in arm.parameters.grip_evidence().items()
                        if evidence["state"] != "no_opposed_contact"}
            return _held_objects(backend.robot)
        initial_objects = occupied() if whole_body and check_grip else None
        initial_lift_contacts = ({h for h, v in arm.parameters.hands_holding().items() if v}
                                 if sensor_motor and primitive == "grasp" else set())
        geometry = None
        initial_feedback = None
        thread_options = {"whole_body": whole_body, "joints_only": joints_only}
        native_ik = getattr(backend, "astra_native_ik", False)
        if native_ik:
            thread_options["native_ik"] = True
        if sensor_motor:
            thread_options["sensor_motor"] = True
        if getattr(backend, "astra_roboharness", False):
            from .roboharness_motor import RoboHarnessMotor
            if backend.roboharness_motor is None:
                backend.roboharness_motor = RoboHarnessMotor(arm)
            geometry = backend.roboharness_motor
            geometry.plan = None
            geometry.forget("target")
            if motor_target is not None:
                try:
                    geometry.mark("target", motor_target["image_ref"], motor_target["point"])
                except ValueError as exc:
                    initial_feedback = {"tracker_error": str(exc)}
            thread_options["roboharness"] = True
        with start_arm_thread(backend.deadline, **thread_options) as agent:
            first = True
            servo = None
            feedback = initial_feedback
            while True:
                backend.deadline.check()
                state = arm.measure()
                images = [(f'{f["view"]} {f["image_ref"]}', *backend.image_bytes(f["image_ref"])) for f in frames]
                observation = {"robot": state, "sim_step": backend.steps}
                if sensor_motor and travel is None and bearing and "clicked_surface_at_capture_base_m" in bearing:
                    if first:
                        from .navigation.sensor_motor import CapturedSurface
                        surface = CapturedSurface(bearing["clicked_surface_at_capture_base_m"], state["base"])
                    observation["original_click_in_current_base_m"] = surface.in_base(state["base"]).tolist()
                if travel is not None:
                    observation["navigation"] = travel.feedback(state["base"])
                    observation["navigation"]["travel_posture"] = {
                        "trunk_joints": {n: float(v) for n, v in zip(backend.robot.trunk_joint_names,
                            backend.robot.reset_joint_pos[backend.robot.trunk_control_idx], strict=True)},
                        "unloaded_wrists_base": {h: p.tolist() for h,p in arm.native_wrists.rest_poses.items()},
                    }
                if not whole_body:
                    observation["cameras"] = backend.motor_cameras
                if geometry is not None:
                    observation["visual_points"] = geometry.points()
                if feedback:
                    observation["motion_feedback"] = feedback
                if first:
                    observation["operation"] = operation
                    if whole_body:
                        observation["robot_model"] = dict(arm.parameters.calibration, cameras=backend.motor_cameras)
                        record("robot_model", calibration=observation["robot_model"])
                    first = False
                record("observation", images=[f["image_ref"] for f in frames], robot=state,
                       **({"original_click_in_current_base_m": observation["original_click_in_current_base_m"]}
                          if surface is not None else {}),
                       **({"visual_points": observation["visual_points"]} if geometry is not None else {}),
                       **({"motion_feedback": feedback} if feedback else {}))
                requested_at = time.monotonic()
                try:
                    command = agent.decide(observation, images)
                finally:
                    thread_id = agent.thread_id
                    record("model_turn", pid=agent.pid, seconds=time.monotonic() - requested_at,
                           usage=getattr(agent, "usage", None), provider_retries=getattr(agent, "provider_retries", 0))
                backend.deadline.check()
                if sensor_motor and isinstance(command, dict) and command.get("decision") in ("probe_depth", "check_wrist_path"):
                    depth_query = command["decision"] == "probe_depth"
                    try:
                        feedback = ({"pixel_measurement": probe_motor_depth(command, backend)} if depth_query
                                    else {"wrist_path_estimate": check_wrist_path(command, arm)})
                    except ValueError as exc:
                        feedback = {"rejected_command": str(exc), "motion_executed": False}
                    record("depth_probe" if depth_query else "wrist_path_query", feedback=feedback)
                    continue
                if geometry is not None and isinstance(command, dict) and command.get("decision") in ROBOHARNESS_COMMANDS:
                    tool = command["decision"]
                    record("geometry_request", command=command)
                    at_step = backend.steps
                    try:
                        if set(command) != set(ROBOHARNESS_COMMANDS[tool]["required"]):
                            raise ValueError("Incorrect geometry tool arguments")
                        feedback = geometry.request(command, max_steps - (backend.steps-start_step))
                    except (KeyError, ValueError, TypeError) as exc:
                        feedback = {"error": str(exc)}
                    record("geometry_result", tool=tool, result=feedback)
                    if tool == "exec_plan" and feedback.get("waypoint_measurements"):
                        waypoints = feedback["waypoint_measurements"]
                        last = waypoints[-1]
                        residuals = ("eef_error_m", "eef_angle_error_rad", "max_joint_error_rad")
                        motor_feedback["last_plan"] = {
                            "sim_step": backend.steps, "reached": feedback["reached"],
                            "waypoint": "pregrasp" if len(waypoints) == 1 else "grasp",
                            **{key: last[key] for key in residuals if key in last},
                        }
                        if "hand" in feedback:
                            motor_feedback["last_plan"]["hand"] = feedback["hand"]
                    if backend.steps != at_step:
                        backend.observe()
                        frames = backend.arm_images
                    continue
                try:
                    validate_command(command, arm.command_limits if native_ik else arm.limits, whole_body=whole_body, joints_only=joints_only, native_ik=native_ik)
                except ValueError as exc:
                    if sensor_motor:
                        feedback = {"rejected_command": str(exc), "motion_executed": False}
                        record("invalid_command", reason=str(exc))
                        continue
                    raise SkillError("arm_invalid_command", str(exc)) from exc
                record("command", command=command)
                decision = command["decision"]
                if decision == "blocked":
                    raise SkillError("arm_blocked", "The arm agent reported blocked")
                if decision == "done":
                    if check_grip:
                        if whole_body:
                            holding = occupied()
                            if primitive == "grasp":
                                confirmed = holding > initial_objects
                                if sensor_motor and holding == initial_objects:
                                    # A fresh grasp session can start with the pads already touching.
                                    # Lifting with that hand provides new evidence without adding a hand.
                                    lifted = {h for h, v in arm.parameters.hands_holding().items() if v}
                                    confirmed = lifted > initial_lift_contacts
                            elif target is None:
                                confirmed = not holding
                            else:
                                # The motor identifies the item visually. Native grip feedback
                                # confirms one item was released and all other items retained.
                                confirmed = holding < initial_objects and len(initial_objects - holding) == 1
                        else:
                            confirmed = state["gripper_holding"] == (primitive == "grasp")
                        if not confirmed:
                            if sensor_motor:
                                feedback = {"unconfirmed": "Jaw contact and aperture do not yet confirm the requested change."}
                                record("unconfirmed", hands=sorted(holding))
                                continue
                            raise SkillError("arm_unconfirmed", "Gripper feedback disagrees with completion")
                    if travel is not None and primitive == "look" and abs(travel.feedback(state["base"])["remaining_turn_rad"]) > math.radians(3):
                        feedback = {"unconfirmed": "Measured base rotation has not reached the requested view."}
                        continue
                    record("complete")
                    result = {"primitive": primitive, "implementation": ("astra_roboharness" if geometry is not None else "astra_joint_control"),
                              "steps": backend.steps - start_step, "verification": "motor_agent_report"}
                    if native_ik:
                        result["implementation"] = "astra_native_absolute_wrist_ik"
                    if sensor_motor:
                        result["implementation"] = "astra_physical_sensor_motor"
                        motor_feedback["grip_evidence"] = arm.parameters.grip_evidence()
                        if travel is not None and primitive == "navigate_to":
                            residual = travel.feedback(state["base"]).get("horizontal_range_m")
                            if residual is not None and residual > backend.local_limits.reach_m:
                                result["nav_status"] = "incomplete"
                    if motor_feedback:
                        result["motor_feedback"] = motor_feedback
                    return result
                if command["ticks"] > max_steps - (backend.steps - start_step):
                    raise SkillError("action_timeout", "Insufficient remaining physics steps for this command")
                if command.get("hand_targets"):
                    if servo is None:
                        servo = HandServo(arm)
                    named = {entry["joint"] for entry in command["targets"]}
                    entries = command["hand_targets"]
                    if any(named.issuperset(backend.robot.arm_joint_names[e["hand"]]) for e in entries):
                        feedback = {"error": "Leave at least one arm joint free for each requested hand site"}
                        continue
                    try:
                        goals = servo.resolve(entries)
                    except SkillError as exc:
                        if exc.code not in {"stale_image_ref", "no_surface_at_point", "arm_target_unavailable"}:
                            raise
                        feedback = {"error": str(exc)}
                        continue
                    feedback = arm.move(command, servo=servo, goals=goals)
                elif sensor_motor and any((command.get("base_delta") or {}).values()):
                    from .navigation.sensor_motor import TravelContactMonitor
                    monitor = TravelContactMonitor(arm.parameters, backend.robot)
                    try:
                        feedback = arm.move(command, after_base_step=monitor.check)
                    except SkillError as exc:
                        if exc.code not in {"navigation_obstructed", "navigation_unstable"}:
                            raise
                        feedback = {"motion_stopped": str(exc), "steps_executed": backend.steps - monitor.start_step}
                        motor_feedback["last_drive_stop"] = {"sim_step": backend.steps, "code": exc.code, **feedback}
                        record("drive_stopped", feedback=feedback)
                else:
                    feedback = arm.move(command)
                if whole_body and feedback:
                    fields = ("ticks", "finger_contact", "wrist_errors", "hand_targets", "base_remaining_m", "base_remaining_yaw_rad")
                    motor_feedback["last_move"] = {
                        "sim_step": backend.steps, **{key: feedback[key] for key in fields if key in feedback},
                    }
                backend.observe()
                frames = backend.arm_images
    except ArmClientError as exc:
        record("client_error", detail=str(exc))
        raise SkillError("arm_client_error", "Arm model session unavailable",
                         changed=backend.steps > start_step) from exc
    except SkillError as exc:
        exc.changed |= backend.steps > start_step
        if exc.code in {"arm_blocked", "arm_unconfirmed"} and motor_feedback:
            exc.motor_feedback = motor_feedback
        record("failed", code=exc.code, changed=exc.changed)
        raise
