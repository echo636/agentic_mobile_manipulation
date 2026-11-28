"""A fresh native Codex CLI thread per manipulation, resumed for each feedback frame."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from uuid import UUID

from .codex import CodexAdapter
from .events import rate_limit_error, sticky_route_unavailable
from .types import ClientConfig
from ..observations.motor_cameras import MOTOR_CAMERA_PATHS


MODEL = "gpt-6-astra"
INSTRUCTIONS = """Control one simulated robot arm for the assigned operation. The attached RGB views are head, left_wrist and right_wrist.
A parent click gives a bearing in the starting robot base and, when available, a matching motor-view pixel.
Track that target as the arm moves. Read measured joints and the end-effector pose in the
robot base frame (+X forward, +Y left, +Z up). Issue absolute joint position targets by
name, including finger joints for opening and closing. Untargeted joints hold their last
setpoints. A move holds the targets for the specified control ticks. Inspect the next
measurement and RGB before deciding again. Use done when the requested effect is visible
or confirmed by gripper feedback, or blocked if a different base pose is needed or the
operation cannot be achieved. Either terminal decision takes empty targets and zero ticks.
Return one motor command matching the schema. Only this arm operation is delegated."""

_WHOLE_BODY_CONTROL = """Control the R1 Pro for the one manipulation selected by the parent.
The public task_goal gives the context and constraints for your assigned operation.
The only RGB views are head, left_wrist and right_wrist. A parent click gives target_bearing in
the initial robot base. When the selected surface is visible and range matching is available,
operation.target is its normalized pixel in a motor view. The current cameras move with the robot.
When operation.target_reference is held_item, act on the item in the occupied gripper.
The first observation includes robot calibration: named controller groups, native joint
limits and units, URDF kinematics and inertials, and the optical calibration of these cameras.
Read the joint encoders, velocities, efforts, both end-effector poses and Jacobians, finger
positions and grasp feedback after every move. The robot base frame is +X forward, +Y left,
+Z up. Odometry is relative to the starting robot pose. Command either or both arms, their
individual fingers, and the trunk with absolute named joint positions. Unspecified joints hold
their setpoints. For a local base adjustment, base_delta requests one displacement from the
start of this move in forward/left meters and yaw radians. Use null to hold the base."""

_CARTESIAN_CONTROL = """hand_targets positions a grasp_center or an individual distal pad (finger1 or finger2).
A site can also be a current RGB {image_ref, point:[u,v]} on a rigidly held tool or item.
This samples a virtual control point fixed in the wrist frame for this move. Its residual is kinematic.
Choose a hand and site, then give target as a current RGB {image_ref, point:[u,v]} with
normalized coordinates, "current" for a relative movement, or "previous" for that site's last
goal in this operation. offset_m is [forward,left,up] in meters in the starting base frame.
A pixel selects the visible surface. Set its relative_to_hand to null for a fixed spatial goal
or to the other hand to track the selected point in that gripper's moving frame. previous
retains that frame. Reselect a pixel if the surface shifts within the gripper. Both hands can
servo simultaneously. Named joints keep their requested angles while the remaining arm joints
track the selected site. Leave at least one arm joint free for a Cartesian target.
The fingers and trunk take named positions in the same move. distal_pads projects each measured
finger pad into the calibrated RGB views (in_frame_uv), including when occluded.
wrist_orientation accepts null for a free wrist, "hold" to capture its current orientation,
"previous" for the orientation of the last goal for this hand/site, or a unit [x,y,z,w] quaternion in the
base frame at command start. Alternatively {delta_base_rad:[rx,ry,rz]} rotates the measured wrist by
a rotation vector in the starting base axes. Its norm is the angle in radians (up to pi). Orientation tracks the same world or opposite-hand frame as the
site goal. Feedback gives target minus measured site in current base axes (error_base_m) and,
when requested, the remaining wrist axis-angle rotation in those axes (rotation_error_base_rad).
Motion feedback also reports the measured distance to each hand goal, remaining base displacement,
and which fingers touched an external surface, including the first, last and total contact ticks.
The residual measures positioning error. Inspect the next RGB and measurements for the requested effect.
"""

_WHOLE_BODY_EFFECT = """You own hand choice, intermediate grasps and contact throughout
the operation. Use one hand or coordinate both as the observed geometry and requested effect
require. A hand can maintain a supporting grip across moves while the other makes contact.
For release, identify the selected held item in RGB and let it go while retaining other items.
For a release with target_bearing, release only the selected item even if its pixel is unavailable.
A release with neither a pixel nor a bearing releases all held items. Use done when the requested
effect is visible or verified by hand feedback, and blocked when unable to complete it."""
WHOLE_BODY_INSTRUCTIONS = "\n".join((_WHOLE_BODY_CONTROL, _CARTESIAN_CONTROL.rstrip(), _WHOLE_BODY_EFFECT,
    "Terminal decisions take empty targets and hand_targets, null base_delta and zero ticks."))
JOINTS_ONLY_INSTRUCTIONS = "\n".join((_WHOLE_BODY_CONTROL,
    "base.tilt_from_upright_rad measures chassis inclination from gravity vertical. "
    "external_contact_links lists your own links in external contact at the observation, including floor contact. "
    "motion_feedback.finger_contact counts control ticks with any external finger contact during their physics substeps. "
    "distal_pads gives each measured pad position and its translational Jacobian in the base frame. "
    "joint_columns names the axes. in_frame_uv projects the robot pad into each camera from encoders "
    "and camera calibration; an in-frame pad can be occluded. For each pad, arm_delta_rad_per_cm_xyz "
    "has one row per joint in that arm's controller group. Its three columns give local joint increments "
    "for one centimeter forward, left, or up with the trunk and fingers fixed. These are damped "
    "kinematic estimates at the measured pose. Use absolute named joint targets for movement. "
    "arm_ramp_ticks controls the timing of the named arm and finger targets on both hands. "
    "Zero applies them on the first tick. A positive value up to ticks interpolates from their "
    "previous setpoints with a smooth start and stop, then holds them for the remaining ticks. "
    "Use zero for done or blocked.",
    _WHOLE_BODY_EFFECT, "Terminal decisions take empty targets, null base_delta and zero ticks."))

MAX_COMMAND_TICKS = 30
COMMAND_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["decision", "targets", "ticks"],
    "properties": {
        "decision": {"type": "string", "enum": ["move", "done", "blocked"]},
        "targets": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["joint", "position"],
            "properties": {"joint": {"type": "string"}, "position": {"type": "number"}}}},
        "ticks": {"type": "integer", "minimum": 0, "maximum": MAX_COMMAND_TICKS},
    },
}

BASE_DELTA_SCHEMA = {
    "type": ["object", "null"], "additionalProperties": False,
    "required": ["forward_m", "left_m", "yaw_rad"],
    "properties": {name: {"type": "number"} for name in ("forward_m", "left_m", "yaw_rad")},
}
def _vector_schema(size):
    return {"type": "array", "minItems": size, "maxItems": size, "items": {"type": "number"}}


HAND_TARGET_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["hand", "site", "target", "offset_m", "wrist_orientation"],
    "properties": {
        "hand": {"type": "string", "enum": ["left", "right"]},
        "site": {"anyOf": [
            {"type": "string", "enum": ["grasp_center", "finger1", "finger2"]},
            {"type": "object", "additionalProperties": False, "required": ["image_ref", "point"],
             "properties": {"image_ref": {"type": "string"}, "point": _vector_schema(2)}},
        ]},
        "target": {"anyOf": [
            {"type": "string", "enum": ["current", "previous"]},
            {"type": "object", "additionalProperties": False, "required": ["image_ref", "point", "relative_to_hand"],
             "properties": {"image_ref": {"type": "string"}, "point": _vector_schema(2),
                            "relative_to_hand": {"type": ["string", "null"], "enum": ["left", "right", None]}}},
        ]},
        "offset_m": _vector_schema(3),
        "wrist_orientation": {"anyOf": [{"type": "null"}, {"type": "string", "enum": ["hold", "previous"]},
                                       _vector_schema(4),
                                       {"type": "object", "additionalProperties": False, "required": ["delta_base_rad"],
                                        "properties": {"delta_base_rad": _vector_schema(3)}}]},
    },
}
JOINTS_ONLY_SCHEMA = {
    **COMMAND_SCHEMA, "required": [*COMMAND_SCHEMA["required"], "base_delta", "arm_ramp_ticks"],
    "properties": {**COMMAND_SCHEMA["properties"], "base_delta": BASE_DELTA_SCHEMA,
                   "arm_ramp_ticks": {"type": "integer", "minimum": 0, "maximum": MAX_COMMAND_TICKS}},
}
WHOLE_BODY_SCHEMA = {
    **COMMAND_SCHEMA, "required": [*COMMAND_SCHEMA["required"], "base_delta", "hand_targets"],
    "properties": {**COMMAND_SCHEMA["properties"], "base_delta": BASE_DELTA_SCHEMA,
                   "hand_targets": {"type": "array", "maxItems": 2, "items": HAND_TARGET_SCHEMA}},
}


NATIVE_IK_SCHEMA = {
    **COMMAND_SCHEMA, "required": [*COMMAND_SCHEMA["required"], "base_delta", "wrist_poses"],
    "properties": {**COMMAND_SCHEMA["properties"], "base_delta": {"anyOf": [
        {"type": "null"},
        *[{**BASE_DELTA_SCHEMA, "type": "object", "properties": {
            key: {"type": "number"} if key == axis else {"type": "number", "enum": [0]}
            for key in BASE_DELTA_SCHEMA["required"]}} for axis in ("forward_m", "yaw_rad")],
    ]},
        "wrist_poses": {"type": "array", "maxItems": 2, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["hand", "position_base_m", "rotation_vector_base_rad"],
            "properties": {"hand": {"type": "string", "enum": ["left", "right"]},
                           "position_base_m": _vector_schema(3), "rotation_vector_base_rad": _vector_schema(3)}}}},
}
_NATIVE_POSE_INSTRUCTIONS = """Control the R1 Pro for one operation. Inspect head and both wrist RGB images,
the parent's clicked target and bearing, and the measured robot state. Command either or both wrists
in the same move. wrist_poses are absolute end-effector positions in metres and axis-angle rotation
vectors in radians in the current robot base (+X forward, +Y left, +Z up). The vector direction is
the rotation axis and its length the angle. Unmentioned wrists keep their previous base-frame goals.
Read hands for current poses and commanded_wrist_poses for held targets. Named targets control the
torso and individual gripper fingers in native joint units. base_delta is optional relative base
travel from the start of this move. Turn in place with yaw_rad or drive straight forward/backward
with forward_m; left_m is always zero. Native IK follows each wrist target during the requested ticks.
For a navigation request, turn toward a visible free route, then drive facing the direction of
travel. Use the upright travel posture as a reference, keep carried items supported and clear
obstacles with the whole robot. Compare fresh head RGB, measured base motion and contact after
each move. A clicked surface stays anchored at its initially observed range in relative odometry.
When supplied, clicked_surface_at_capture_base_m is the measured surface at the initial exposure.
original_click_in_current_base_m expresses that same historical point after measured base motion.
grip_evidence describes anonymous jaw contacts. contact_only means the two pads currently touch.
contact_through_lift means that contact persisted across a measured wrist rise. Check moving
objects against fresh RGB. last_contact_loss_step records when opposed contact ended.
Inspect pose errors, touch, gripper feedback and fresh RGB before the next command.
"""
NATIVE_IK_INSTRUCTIONS = (_NATIVE_POSE_INSTRUCTIONS +
    "For done or blocked, use empty targets and wrist_poses, null base_delta and zero ticks.\n" +
    _WHOLE_BODY_EFFECT)

ROBOHARNESS_INSTRUCTIONS = WHOLE_BODY_INSTRUCTIONS + """
You can also use the RoboHarness RGB-D tracker and grasp-pose sampler on this stock robot.
Return one command. The current operation's clicked surface is initially tracked as "target" when visible.
track_point labels a point in any current RGB view. Reuse a label to reselect it. visual_points shows
its measured robot-base coordinates and displacement since marking, including across operations.
Only observed points have a current position. You can also use this information for direct motion.
plan_grasp takes a visible label, your choice of free hand and inset_m, positive into the surface
along the approach direction. Open the chosen fingers to the desired aperture before planning.
The sampler checks the stock arm's pregrasp and final IK and estimates visible jaw clearance.
exec_plan executes that plan with measured waypoint feedback, leaving both gripper setpoints unchanged.
Inspect the new image and encoders to decide whether to close, pull or reposition. A plan expires on
movement or new capture. These tools are optional; your joint and hand-site commands remain available.
"""


def _geometry_command(decision, fields):
    return {"type": "object", "additionalProperties": False, "required": ["decision", *fields],
            "properties": {"decision": {"type": "string", "enum": [decision]}, **fields}}


ROBOHARNESS_COMMANDS = {
    "track_point": _geometry_command("track_point", {"label": {"type": "string"}, "image_ref": {"type": "string"},
                                                        "point": _vector_schema(2)}),
    "plan_grasp": _geometry_command("plan_grasp", {"label": {"type": "string"},
                  "hand": {"type": "string", "enum": ["left", "right"]},
                  "inset_m": {"type": "number", "minimum": -.05, "maximum": .08}}),
    "exec_plan": _geometry_command("exec_plan", {"plan_id": {"type": "string"}}),
}
def _workspace_tool_schema(name, command):
    fields = {k: v for k, v in command["properties"].items() if k != "decision"}
    arguments = {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}
    return {"type": "object", "required": [name], "properties": {name: arguments}, "additionalProperties": False}


ROBOHARNESS_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["command"],
                      "properties": {"command": {"anyOf": [WHOLE_BODY_SCHEMA, *[
                          _workspace_tool_schema(k, v) for k, v in ROBOHARNESS_COMMANDS.items()]]}}}


PROBE_DEPTH_SCHEMA = _geometry_command("probe_depth", {"image_ref": {"type": "string"},
                                                      "point": _vector_schema(2)})
WRIST_PATH_SCHEMA = _geometry_command("check_wrist_path", {
    "hand": {"type": "string", "enum": ["left", "right"]},
    "include_trunk": {"type": "boolean"},
    "poses": {"type": "array", "minItems": 1, "items": {
        "type": "object", "additionalProperties": False,
        "required": ["position_base_m", "rotation_vector_base_rad"],
        "properties": {"position_base_m": _vector_schema(3), "rotation_vector_base_rad": _vector_schema(3)}}}})
SENSOR_QUERIES = {"probe_depth": PROBE_DEPTH_SCHEMA, "check_wrist_path": WRIST_PATH_SCHEMA}
SENSOR_MOVE_SCHEMA = {
    **NATIVE_IK_SCHEMA, "properties": {
        **NATIVE_IK_SCHEMA["properties"], "decision": {"type": "string", "enum": ["move"]},
        "ticks": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_TICKS},
    },
}
SENSOR_TERMINALS = ("done", "blocked")
SENSOR_MOTOR_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["command"],
    "properties": {"command": {"anyOf": [
        SENSOR_MOVE_SCHEMA,
        *[_workspace_tool_schema(k, _geometry_command(k, {})) for k in SENSOR_TERMINALS],
        *[_workspace_tool_schema(k, v) for k, v in SENSOR_QUERIES.items()],
    ]}},
}


def unpack_roboharness_command(result, *, allowed=ROBOHARNESS_COMMANDS):
    command = result["command"]
    if "decision" in command:
        return command
    (name, arguments), = command.items()
    if name not in allowed or not isinstance(arguments, dict):
        raise ValueError("Unknown motor command")
    return {**arguments, "decision": name}


def unpack_sensor_command(result):
    command = result["command"]
    for name in SENSOR_TERMINALS:
        if command == {name: {}}:
            return {"decision": name, "targets": [], "wrist_poses": [], "base_delta": None, "ticks": 0}
    return unpack_roboharness_command(result, allowed=SENSOR_QUERIES)


class ArmClientError(RuntimeError):
    """Model client failure without raw provider payloads."""

    def __init__(self, message, *, category="arm_client", exit_code=None):
        super().__init__(message)
        self.category = category
        self.exit_code = exit_code


def motor_error_record(exc):
    """Private diagnostics. Exception messages can contain prompts, URLs or credentials."""
    cause = exc
    while cause is not None and not isinstance(cause, OSError):
        cause = cause.__cause__
    return {
        "error_type": type(exc).__name__,
        "category": getattr(exc, "category", "os_error" if isinstance(cause, OSError) else "motor_service"),
        "errno": cause.errno if cause is not None else None,
        "exit_code": getattr(exc, "exit_code", None),
    }


class _TransientArmError(ArmClientError):
    """The native CLI reported a temporary provider failure."""


PROVIDER_RETRY_DELAYS = (30, 60)


class ArmThread:
    def __init__(self, directory, deadline, *, whole_body=False, joints_only=False, roboharness=False, native_ik=False, sensor_motor=False):
        self.directory = directory
        self.deadline = deadline
        self.thread_id = None
        self.pid = None
        self.usage = None
        self.provider_retries = 0
        self.schema = directory / "command-schema.json"
        schema, instructions = COMMAND_SCHEMA, INSTRUCTIONS
        if whole_body:
            schema, instructions = ((JOINTS_ONLY_SCHEMA, JOINTS_ONLY_INSTRUCTIONS) if joints_only
                                    else (WHOLE_BODY_SCHEMA, WHOLE_BODY_INSTRUCTIONS))
        if native_ik:
            schema, instructions = NATIVE_IK_SCHEMA, NATIVE_IK_INSTRUCTIONS
        self.sensor_motor = sensor_motor
        if sensor_motor:
            schema = SENSOR_MOTOR_SCHEMA
            instructions = (_NATIVE_POSE_INSTRUCTIONS +
                f"A move uses 1 to {MAX_COMMAND_TICKS} control ticks. For done or blocked, "
                "return the matching command with an empty object.\n" + _WHOLE_BODY_EFFECT)
            instructions += (" With probe_depth, select a normalized pixel in a current head or wrist image. "
                             "It returns that pixel's registered surface position in the current base frame. "
                             "While holding a load, a move with both trunk and wrist targets smoothly advances "
                             "each requested wrist pose over its ticks. Unmentioned wrists hold their setpoints. "
                             "check_wrist_path estimates IK at your wrist waypoints in the current base. "
                             "With include_trunk=false it holds the trunk fixed. With true it also returns "
                             "trunk targets for each solved waypoint of the selected hand. The trunk is shared "
                             "by both arms. It reports joint margins at solved waypoints. Neither "
                             "query moves the robot. Collision, contact and load are observed during execution. "
                             "For base moves, base_reference_fraction reports the fraction of the requested "
                             "displacement scheduled in these ticks; base_reference_ticks is the full profile "
                             "duration in ticks. The remaining displacement is measured by odometry.")
        self.roboharness = roboharness
        if roboharness:
            schema, instructions = ROBOHARNESS_SCHEMA, ROBOHARNESS_INSTRUCTIONS
        self.schema.write_text(json.dumps(schema))
        config_file = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
        settings = tomllib.loads(config_file.read_text()) if config_file.exists() else {}
        provider = settings.get("model_provider")
        config = ClientConfig("codex", MODEL, "", sys.executable, [], directory, timeout=None,
                              reasoning_effort=os.environ.get("MAS_ASTRA_MOTOR_EFFORT", "low"),
                              model_provider_profile=provider if provider in settings.get("model_providers", {}) else None)
        self.adapter = CodexAdapter()
        binary = shutil.which("codex") or Path.home() / ".local/bin/codex"
        if not os.access(binary, os.X_OK):
            raise ArmClientError("The simulator worker needs a Codex CLI executable")
        self.binary = str(binary)
        self.project = self.adapter.prepare_project(config, instructions, [])

    def decide(self, observation, images):
        self.provider_retries = 0
        while True:
            try:
                return self._request_command(observation, images)
            except _TransientArmError:
                if not self.thread_id or self.provider_retries == len(PROVIDER_RETRY_DELAYS):
                    raise
                # The simulator has not consumed a command for this observation.
                # Resume this exact thread and reattach the same measured state.
                until = time.monotonic() + PROVIDER_RETRY_DELAYS[self.provider_retries]
                self.provider_retries += 1
                while (remaining := until - time.monotonic()) > 0:
                    self.deadline.check()
                    time.sleep(min(.25, remaining))

    def _request_command(self, observation, images):
        self.deadline.check()
        self.pid = self.usage = None
        if [label.partition(" ")[0] for label, _, _ in images] != list(MOTOR_CAMERA_PATHS):
            raise ArmClientError("Expected head, left_wrist and right_wrist RGB in order")
        prompt = json.dumps({**observation, "attached_rgb_in_order": [label for label, _, _ in images]},
                            allow_nan=False)
        project = (self.adapter.prepare_resume(self.project, self.thread_id, prompt)
                   if self.thread_id else self.project)
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            files = Path(tmp)
            answer = files / "command.json"
            options = ["--output-schema", str(self.schema), "--output-last-message", str(answer),
                       "--disable", "code_mode_host", "-c", "skills.include_instructions=false",
                       "-c", "include_environment_context=false"]
            for i, (_, data, mime) in enumerate(images):
                image = files / (f"view-{i}.png" if mime == "image/png" else f"view-{i}.jpg")
                image.write_bytes(data)
                options += ["--image", str(image)]
            # Resume accepts arguments before its two positional arguments (UUID and prompt).
            offset = -2 if self.thread_id else -1
            command = [self.binary, *project.argv[1:offset], *options, *project.argv[offset:]]
            with (files / "input").open("w+") as stdin, (files / "events").open("w+") as events:
                stdin.write(prompt)
                stdin.seek(0)
                try:
                    proc = subprocess.Popen(command, cwd=project.cwd or self.directory, stdin=stdin,
                        stdout=events, stderr=subprocess.DEVNULL, start_new_session=True)
                except OSError as exc:
                    raise ArmClientError("Could not start the Codex CLI") from exc
                self.pid = proc.pid
                try:
                    while proc.poll() is None:
                        self.deadline.check()
                        try:
                            proc.wait(timeout=.25)
                        except subprocess.TimeoutExpired:
                            pass
                finally:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                events.seek(0)
                terminal = {}
                try:
                    for line in events:
                        event = json.loads(line)
                        if event.get("type") in {"error", "turn.failed", "turn.completed"}:
                            terminal = event
                        if event.get("type") == "thread.started":
                            thread = str(UUID(event["thread_id"]))
                            if self.thread_id and thread != self.thread_id:
                                raise ArmClientError("Codex resumed a different arm thread")
                            self.thread_id = thread
                        elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                            self.usage = {k: v for k, v in event["usage"].items()
                                          if k.endswith("tokens") and type(v) is int}
                except (KeyError, TypeError, ValueError) as exc:
                    raise ArmClientError("Invalid Codex CLI event", category="invalid_event") from exc
                if proc.returncode and terminal.get("type") == "turn.failed":
                    message = str(terminal.get("message") or terminal.get("error") or "")
                    if sticky_route_unavailable(message):
                        raise ArmClientError("Motor model route unavailable", category="provider_sticky_route",
                                             exit_code=proc.returncode)
                    if rate_limit_error([terminal]):
                        raise _TransientArmError("Codex arm turn interrupted by the model service",
                                                 category="provider_transient", exit_code=proc.returncode)
                if proc.returncode or not self.thread_id or not answer.is_file():
                    raise ArmClientError(f"Codex arm turn failed (exit {proc.returncode})",
                                         category="cli_exit" if proc.returncode else "missing_result",
                                         exit_code=proc.returncode)
            try:
                result = json.loads(answer.read_text())
                if self.sensor_motor:
                    return unpack_sensor_command(result)
                return unpack_roboharness_command(result) if self.roboharness else result
            except (ValueError, TypeError, KeyError) as exc:
                raise ArmClientError("Codex returned an invalid motor command", category="invalid_command") from exc


@contextmanager
def start_arm_thread(deadline, *, whole_body=False, joints_only=False, roboharness=False, native_ik=False, sensor_motor=False):
    with tempfile.TemporaryDirectory(prefix="manip-arm-") as directory:
        try:
            agent = ArmThread(Path(directory), deadline, whole_body=whole_body, joints_only=joints_only,
                              roboharness=roboharness, native_ik=native_ik, sensor_motor=sensor_motor)
        except (OSError, ValueError) as exc:
            raise ArmClientError("Could not prepare the Codex arm client") from exc
        yield agent
