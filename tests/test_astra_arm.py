from contextlib import contextmanager
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from manipulation_agent.clients import astra_arm
from manipulation_agent.clients.astra_arm import ArmClientError
from manipulation_agent.clients.types import PreparedProject
from manipulation_agent.contracts import Budget
from manipulation_agent.executors import arm_control
from manipulation_agent.executors.omnigibson_rgb import RGBBackend
from manipulation_agent.observations.motor_cameras import MOTOR_CAMERA_PATHS, transfer_click
from manipulation_agent.observations.mock_rgb import MockRGBBackend
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.deadline import EpisodeDeadline
from manipulation_agent.runtime.vision_harness import VisionHarness


def move(position=.2, ticks=2):
    return {"decision": "move", "targets": [{"joint": "elbow", "position": position}], "ticks": ticks}


DONE = {"decision": "done", "targets": [], "ticks": 0}


@pytest.mark.parametrize("command", [
    move(float("nan")), move(float("inf")), move(True), move(2), move(ticks=0), move(ticks=31),
    {**move(), "targets": move()["targets"] * 2},
    {**move(), "targets": [{"joint": "base", "position": .1}]}, {**DONE, "ticks": 1},
    {**move(), "object": "secret"}, {"decision": "blocked", "targets": None, "ticks": 0},
])
def test_atomic_command_validation(command):
    with pytest.raises(ValueError):
        arm_control.validate_command(command, {"elbow": (-1, 1)})


class MotorFixture(MockRGBBackend):
    stock_motor_cameras = True
    arm_executor = "astra"
    astra_control_scope = "left-arm"

    def __init__(self, output):
        super().__init__(output)
        self.deadline = EpisodeDeadline()
        self.position = 0.
        self.joint_arm = SimpleNamespace(limits={"elbow": (-1, 1)}, move=self.move,
            measure=lambda: {"elbow": self.position, "gripper_holding": False})
        self._ground = Mock(side_effect=AssertionError("symbolic grounding reached"))

    def observe(self):
        obs = super().observe()
        import numpy as np
        self.arm_images = []
        self.motor_cameras = {}
        self.current_frames = {}
        calibration = {"origin_base_m": [0, 0, 0], "size_px": [96, 64],
                       "K_px": [[60, 0, 48], [0, 60, 32], [0, 0, 1]],
                       "optical_to_base_rotation": np.eye(3).tolist()}
        depth = np.ones((64, 96))
        for image in obs["images"]:
            self.current_frames[image["image_ref"]] = {"calibration": calibration, "depth_linear": depth}
        for view in MOTOR_CAMERA_PATHS:
            ref = f"motor-{self.capture}-{view}"
            self.arm_images.append(dict(obs["images"][0], image_ref=ref, view=view))
            self.images[ref] = self.images[obs["images"][0]["image_ref"]]
            self.motor_cameras[view] = dict(calibration, image_ref=ref)
            self.current_frames[ref] = {"depth_linear": depth}
        return obs

    def move(self, command):
        self.position = command["targets"][0]["position"]
        self.steps += command["ticks"]

    def execute_visual(self, primitive, target, max_steps, **kwargs):
        return RGBBackend._execute_visual(self, primitive, target, max_steps, **kwargs)


def scripted_agents(monkeypatch, scripts):
    sessions = []
    @contextmanager
    def start(deadline, *, whole_body=False, joints_only=False, roboharness=False):
        turns = []
        sequence = iter(scripts[len(sessions)])
        sessions.append(turns)
        def decide(obs, images):
            turns.append((obs, images))
            result = next(sequence)
            if isinstance(result, Exception):
                raise result
            return result
        yield SimpleNamespace(thread_id=str(len(sessions)), pid=1, decide=decide)
    monkeypatch.setattr(arm_control, "start_arm_thread", start)
    return sessions


def harness(tmp_path, backend_type=MotorFixture, instruction=None):
    output = tmp_path / "episode"
    recorder = Recorder(output, {"backend": "mock", "instruction": instruction})
    return VisionHarness(backend_type(output), recorder, Budget(wall_seconds=None),
                         profile="minimal", unbounded_episode=True)


class TwoHandFixture(MotorFixture):
    astra_control_scope = "whole-body"

    def __init__(self, output):
        super().__init__(output)
        self.items = {"left": "first", "right": None}
        self.robot = SimpleNamespace(_ag_obj_in_hand=self.items, _ag_release_counter=dict.fromkeys(self.items))
        self.joint_arm.parameters = SimpleNamespace(
            calibration={"model": "r1pro"}, hands_holding=lambda: {k: v is not None for k, v in self.items.items()})
        self.joint_arm.limits = {joint: (0, 1) for joint in [*self.items, "right_wrist"]}
        self.joint_arm.measure = lambda: {
            "hands": {k: {"holding": v is not None} for k, v in self.items.items()},
            "gripper_holding": any(self.items.values())}

    def move(self, command):
        for item in command["targets"]:
            joint = item["joint"]
            if joint == "right_wrist":
                self.on = bool(item["position"] and self.items["left"])
            else:
                self.items[joint] = joint + "_item" if item["position"] else None
        self.steps += command["ticks"]


def whole_body_move(**joints):
    return {"decision": "move", "ticks": 2, "base_delta": None,
            "targets": [{"joint": joint, "position": position} for joint, position in joints.items()]}


def visual_action(h, primitive, key, *, release_all=False):
    target = None if release_all else {"image_ref": h.snapshot["images"][0]["image_ref"], "point": [.5, .5]}
    return h.call("act", {"primitive": primitive, "target": target, "revision": h.revision}, key)


def test_motor_assigns_both_hands_within_one_parent_action(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.items["left"] = None
    initial_ref = h.snapshot["images"][0]["image_ref"]
    sessions = scripted_agents(monkeypatch, [[whole_body_move(left=1), whole_body_move(right_wrist=1),
                                              {**DONE, "base_delta": None}]])
    result = visual_action(h, "toggle_on", "press")
    assert result["ok"] and h.backend.on and result["robot"]["hands_holding"] == {"left": True, "right": False}
    (turns,) = sessions
    assert len(turns) == 3
    op = turns[0][0]["operation"]
    assert op["primitive"] == "toggle_on" and op["target"]["image_ref"].endswith("-head")
    assert "target_bearing" in op and initial_ref not in json.dumps(turns[0][0])
    assert [obs["robot"]["hands"]["left"]["holding"] for obs, _ in turns] == [False, True, True]
    assert len({images[0][0] for _, images in turns}) == 3
    h.backend._ground.assert_not_called()


def test_new_sensor_session_can_finish_lifting_a_previously_contacted_item(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    backend, arm = h.backend, h.backend.joint_arm
    backend.astra_native_ik = backend.astra_sensor_motor = True
    evidence = {"left": {"state": "contact_only"}, "right": {"state": "no_opposed_contact"}}
    arm.parameters.grip_evidence = lambda: evidence
    arm.parameters.hands_holding = lambda: {hand: v["state"] == "contact_through_lift" for hand, v in evidence.items()}
    arm.command_limits = arm.limits
    arm.measure = lambda: {"base": {"position_odom_m": [0, 0, 0], "quaternion_odom_xyzw": [0, 0, 0, 1]}}
    def lift(command):
        evidence["left"] = {"state": "contact_through_lift"}
        backend.steps += command["ticks"]
    arm.move = lift
    done = {**DONE, "base_delta": None, "wrist_poses": []}
    commands = iter([done, {**whole_body_move(), "wrist_poses": []}, done])
    observations = []
    @contextmanager
    def thread(deadline, **options):
        assert options["sensor_motor"]
        def decide(obs, images):
            observations.append(obs)
            return next(commands)
        yield SimpleNamespace(decide=decide, thread_id="fixture", pid=1)
    monkeypatch.setattr(arm_control, "start_arm_thread", thread)
    result = visual_action(h, "grasp", "secure-in-contact")
    assert result["ok"] and result["robot"]["hands_holding"]["left"]
    assert "unconfirmed" in observations[1]["motion_feedback"]


def test_manipulation_base_adjustment_reports_new_chassis_contact(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    backend, arm = h.backend, h.backend.joint_arm
    backend.astra_native_ik = backend.astra_sensor_motor = True
    arm.command_limits = arm.limits
    arm.parameters.backend = backend
    arm.parameters.grip_evidence = lambda: {hand: {"state": "no_opposed_contact"} for hand in backend.items}
    arm.parameters.drive_contact_links = lambda: {"chassis"} if backend.steps else set()
    backend.robot.get_position_orientation = lambda: ([0, 0, 0], [0, 0, 0, 1])
    arm.measure = lambda: {"base": {"position_odom_m": [0, 0, 0], "quaternion_odom_xyzw": [0, 0, 0, 1]}}

    def drive(command, *, after_base_step=None):
        for _ in range(command["ticks"]):
            backend.steps += 1
            if after_base_step is not None:
                after_base_step()
    arm.move = drive
    observations = []
    commands = iter([
        {**whole_body_move(), "wrist_poses": [], "base_delta": {"forward_m": .05, "left_m": 0, "yaw_rad": 0}},
        {**DONE, "decision": "blocked", "base_delta": None, "wrist_poses": []},
    ])

    @contextmanager
    def thread(deadline, **options):
        def decide(obs, images):
            observations.append(obs)
            return next(commands)
        yield SimpleNamespace(decide=decide, thread_id="fixture", pid=1)
    monkeypatch.setattr(arm_control, "start_arm_thread", thread)
    result = visual_action(h, "toggle_on", "drive-during-press")
    assert result["error"]["code"] == "arm_blocked"
    feedback = observations[1]["motion_feedback"]
    assert feedback["steps_executed"] == 1 and "chassis" in feedback["motion_stopped"]
    assert result["error"]["motor_feedback"]["last_drive_stop"] == {
        "sim_step": 1, "code": "navigation_obstructed", **feedback}


def test_public_two_hand_grasp_and_selective_release(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    done = {**DONE, "base_delta": None}
    sessions = scripted_agents(monkeypatch, [
        [whole_body_move(right=1), done], [whole_body_move(right=0), done], [done],
        [whole_body_move(right=1), done], [whole_body_move(left=0, right=0), done],
        [whole_body_move(left=1, right=1), done], [whole_body_move(left=0, right=0), done]])
    assert h.initialize()["robot"]["hands_holding"] == {"left": True, "right": False}
    assert "hand" not in h.catalog["act"]["inputSchema"]["properties"]
    rejected = h.call("act", {"primitive": "release", "target": None, "revision": h.revision, "hand": "left"}, "old")
    assert rejected["error"]["code"] == "invalid_arguments" and not sessions
    assert visual_action(h, "grasp", "pick")["robot"]["hands_holding"] == {"left": True, "right": True}
    first, feedback = sessions[0]
    assert "hand" not in first[0]["operation"] and first[0]["robot_model"]["model"] == "r1pro"
    assert not first[0]["robot"]["hands"]["right"]["holding"] and feedback[0]["robot"]["hands"]["right"]["holding"]
    assert "robot_model" not in feedback[0] and len(feedback[1]) == 3
    placed = visual_action(h, "release", "drop-one")
    assert placed["ok"] and placed["robot"]["hands_holding"] == {"left": True, "right": False}
    assert visual_action(h, "grasp", "already-held")["error"]["code"] == "arm_unconfirmed"
    assert visual_action(h, "grasp", "re-grasp")["ok"]
    wrong_release = visual_action(h, "release", "dropped-both")
    assert wrong_release["error"]["code"] == "arm_unconfirmed"
    assert wrong_release["robot"]["hands_holding"] == {"left": False, "right": False}
    assert visual_action(h, "grasp", "pick-again")["ok"]
    assert visual_action(h, "release", "drop-all", release_all=True)["ok"]
    assert len(sessions) == 7
    h.backend._ground.assert_not_called()


def test_release_one_shared_item_checks_that_both_grippers_let_go(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.items["right"] = h.backend.items["left"]
    done = {**DONE, "base_delta": None}
    scripted_agents(monkeypatch, [[whole_body_move(right=0), done], [whole_body_move(left=0), done]])
    assert visual_action(h, "release", "still-held")["error"]["code"] == "arm_unconfirmed"
    assert visual_action(h, "release", "let-go")["ok"]


def test_single_arm_release_still_takes_a_null_target(tmp_path, monkeypatch):
    h = harness(tmp_path)
    sessions = scripted_agents(monkeypatch, [])
    assert visual_action(h, "release", "wrong-target")["error"]["code"] == "invalid_target"
    assert not sessions


@pytest.mark.parametrize("primitive,side", [
    ("open", "right"), ("close", "left"), ("toggle_on", "left"), ("toggle_off", "right"),
])
def test_act_on_a_single_held_item_without_a_pixel(tmp_path, monkeypatch, primitive, side):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.items.update(left=None, right=None)
    h.backend.items[side] = "private_object"
    sessions = scripted_agents(monkeypatch, [[{**DONE, "base_delta": None}]])
    args = {"primitive": primitive, "target": None, "revision": h.revision}
    result = h.call("act", args, "held")
    assert result["ok"] and result["effect"]["status"] == "reported_complete"
    assert h.call("act", args, "held") == result
    assert len(sessions) == 1
    first = sessions[0][0][0]
    assert first["operation"] == {"primitive": primitive, "target": None, "target_reference": "held_item"}
    assert "private_object" not in json.dumps(first)
    h.backend._ground.assert_not_called()


@pytest.mark.parametrize("backend_type,grips,primitive", [
    (TwoHandFixture, (None, None), "open"), (TwoHandFixture, ("a", "b"), "toggle_on"),
    (TwoHandFixture, ("a", None), "place_inside"), (MotorFixture, None, "toggle_on"),
])
def test_null_target_requires_an_unambiguous_held_item_and_operation(tmp_path, monkeypatch, backend_type, grips, primitive):
    h = harness(tmp_path, backend_type)
    if grips is not None:
        h.backend.items.update(zip(("left", "right"), grips))
    sessions = scripted_agents(monkeypatch, [])
    revision = h.revision
    result = h.call("act", {"primitive": primitive, "target": None, "revision": revision}, "missing")
    assert result["error"]["code"] == "invalid_target"
    assert not sessions and h.revision == revision and h.backend.steps == 0


@pytest.mark.parametrize("decision", ["done", "blocked"])
def test_roboharness_returns_measured_motion_and_preserves_self_report(tmp_path, monkeypatch, decision):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.astra_roboharness = True
    geometry = Mock()
    h.backend.roboharness_motor = geometry
    geometry.points.return_value = {}
    def execute(command, remaining):
        h.backend.steps += 5
        return {"hand": "right", "reached": False, "waypoint_measurements": [
            {"eef_error_m": .24, "max_joint_error_rad": 1.2, "private_name": "hidden"}]}
    geometry.request.side_effect = execute
    def move_with_feedback(command):
        h.backend.move(command)
        return {"ticks": 2, "finger_contact": {}, "hand_targets": [
            {"hand": "right", "site": "finger2", "residual_m": .019}], "unused": "hidden"}
    h.backend.joint_arm.move = move_with_feedback
    terminal = {**DONE, "base_delta": None, "decision": decision}
    scripted_agents(monkeypatch, [[{"decision": "exec_plan", "plan_id": "p"}, whole_body_move(), terminal],
                                  [{**DONE, "base_delta": None}]])
    result = visual_action(h, "open", "first")
    if decision == "done":
        assert result["ok"]
        receipt = result["effect"]
        assert (receipt["status"], receipt["verification"]) == ("reported_complete", "motor_agent_report")
    else:
        receipt = result["error"]
        assert receipt["code"] == "arm_blocked" and receipt["world_may_have_changed"]
    assert receipt["motor_feedback"] == {
        "last_plan": {"sim_step": 5, "hand": "right", "reached": False, "waypoint": "pregrasp",
                      "eef_error_m": .24, "max_joint_error_rad": 1.2},
        "last_move": {"sim_step": 7, "ticks": 2, "finger_contact": {},
                      "hand_targets": [{"hand": "right", "site": "finger2", "residual_m": .019}]}}
    assert "hidden" not in json.dumps(receipt)
    assert "motor_feedback" not in visual_action(h, "open", "fresh")["effect"]


def test_rate_limited_feedback_resumes_same_thread_without_repeating_motion(tmp_path, monkeypatch):
    h = harness(tmp_path)
    thread = "cb733f4f-db90-44b4-a954-eb53543a9783"
    monkeypatch.setattr(astra_arm, "PROVIDER_RETRY_DELAYS", (0,))
    monkeypatch.setattr(astra_arm.shutil, "which", lambda name: sys.executable)
    monkeypatch.setattr(astra_arm.CodexAdapter, "prepare_project",
                        lambda *args: PreparedProject(["codex", "exec", "-"], tmp_path, ""))
    calls = []

    def invoke(argv, *, stdin, stdout, **kwargs):
        calls.append((argv, json.load(stdin)))
        print(json.dumps({"type": "thread.started", "thread_id": thread}), file=stdout)
        if len(calls) == 2:
            print(json.dumps({"type": "turn.failed", "error": {"message": "HTTP 429 Too Many Requests"}}),
                  file=stdout)
            code = 1
        else:
            answer = Path(argv[argv.index("--output-last-message") + 1])
            answer.write_text(json.dumps(move() if len(calls) == 1 else DONE))
            print(json.dumps({"type": "turn.completed"}), file=stdout)
            code = 0
        return SimpleNamespace(pid=1, poll=lambda: code, returncode=code)

    monkeypatch.setattr(astra_arm.subprocess, "Popen", invoke)
    target = {"image_ref": h.snapshot["images"][0]["image_ref"], "point": [.4, .6]}
    result = h.call("act", {"primitive": "open", "target": target, "revision": h.revision}, "retry")
    assert result["ok"] and h.backend.steps == 2
    assert len(calls) == 3 and calls[1][1] == calls[2][1]
    assert all(argv[-2:] == [thread, "-"] and argv[1:3] == ["exec", "resume"] for argv, _ in calls[1:])
    rows = [json.loads(line) for line in (h.backend.output / "arm_control.jsonl").read_text().splitlines()]
    assert [r["provider_retries"] for r in rows if r["event"] == "model_turn"] == [0, 1]


def test_public_act_fresh_session_feedback_and_idempotency(tmp_path, monkeypatch):
    h = harness(tmp_path)
    assert "joint-control agent" in h.initialize()["control"]["manipulation"]
    assert "within arm reach" in h.catalog["act"]["description"]
    sessions = scripted_agents(monkeypatch, [[move(), DONE], [DONE]])
    target = {"image_ref": h.snapshot["images"][0]["image_ref"], "point": [.4, .6]}
    args = {"primitive": "open", "target": target, "revision": h.revision}
    result = h.call("act", args, "first")
    assert result["ok"] and result["effect"]["verification"] == "motor_agent_report"
    assert h.call("act", args, "first") == result
    assert not h.call("act", args, "stale")["ok"]
    assert len(sessions) == 1
    a, b = sessions[0]
    assert a[0]["operation"]["target"] is None and "target_bearing" in a[0]["operation"] and "operation" not in b[0]
    assert a[0]["robot"]["elbow"] == 0 and b[0]["robot"]["elbow"] == .2
    assert len(a[1]) == len(b[1]) == 3 and a[1][0][0] != b[1][0][0]
    assert all(data.startswith(b"\x89PNG") for _, data, _ in a[1])
    assert h.call("act", {"primitive": "release", "target": None, "revision": h.revision}, "second")["ok"]
    assert sessions[1][0][0]["operation"] == {"primitive": "release", "target": None}
    rows = [json.loads(s) for s in (h.backend.output / "arm_control.jsonl").read_text().splitlines()]
    assert [r["thread_id"] for r in rows if r["event"] == "complete"] == ["1", "2"]
    h.backend._ground.assert_not_called()


@pytest.mark.parametrize("decision,code,changed", [
    ([move(), ArmClientError("unavailable")], "arm_client_error", True),
    ([move(2.)], "arm_invalid_command", False),
    ([{"decision": "blocked", "targets": [], "ticks": 0}], "arm_blocked", False),
    ([DONE], "arm_unconfirmed", False),
])
def test_motor_failures_preserve_physics_and_return_new_rgb(tmp_path, monkeypatch, decision, code, changed):
    h = harness(tmp_path)
    scripted_agents(monkeypatch, [decision])
    target = {"image_ref": h.snapshot["images"][0]["image_ref"], "point": [.4, .6]}
    r = h.call("act", {"primitive": "grasp", "target": target, "revision": h.revision}, "act")
    assert not r["ok"] and r["error"]["code"] == code
    assert r["error"]["world_may_have_changed"] is changed
    assert h.backend.steps == (2 if changed else 0)
    assert r["observation"]["images"][0]["image_ref"] != target["image_ref"]
    h.backend._ground.assert_not_called()


def test_position_targets_use_controller_mapping_and_latch_fingers_during_wait():
    torch = pytest.importorskip("torch")
    q = torch.tensor([.3, .1, .02])
    # Action order differs from the robot DOF order; the base is unrelated to the arm.
    robot = SimpleNamespace(arm_joint_names={"left": ["elbow"]}, finger_joint_names={"left": ["finger"]},
        arm_control_idx={"left": torch.tensor([1])}, gripper_control_idx={"left": torch.tensor([2])},
        controller_action_idx={"arm_left": torch.tensor([2]), "gripper_left": torch.tensor([0])},
        joint_lower_limits=torch.tensor([-1., -1., 0.]), joint_upper_limits=torch.tensor([1., 1., .04]),
        get_joint_positions=lambda: q, q_to_action=lambda values: values[[2, 0, 1]])
    b = SimpleNamespace(robot=robot, primitives=SimpleNamespace(arm="left"), torch=torch, steps=0,
                        deadline=EpisodeDeadline(), _step=Mock())
    arm = arm_control.JointArm(b)
    arm.move({"targets": [{"joint": "finger", "position": .035}], "ticks": 3})
    assert b._step.call_count == 3
    torch.testing.assert_close(q, torch.tensor([.3, .1, .02]))
    torch.testing.assert_close(arm.hold(torch.tensor([0., .8, 0.])), torch.tensor([.035, .8, .1]))
    b._step.side_effect = RuntimeError("before physics")
    with pytest.raises(RuntimeError):
        arm.move({"targets": [{"joint": "elbow", "position": .6}], "ticks": 1})
    assert arm.setpoints["elbow"] == pytest.approx(.1)


def whole_body_drives():
    torch = pytest.importorskip("torch")
    # Joint and action vectors deliberately have different orders.
    q = torch.tensor([0., 0., 0., .1, -.2, .04, .3, .04])
    order = [5, 6, 0, 1, 2, 3, 4, 7]
    calls = []
    def q_to_action(target):
        command = target[order].clone()
        command[2:5] -= q[:3]
        return command

    robot = SimpleNamespace(arm_names=["left","right"], arm_joint_names={"left":["L"],"right":["R"]},
        finger_joint_names={"left":["LF"],"right":["RF"]}, trunk_joint_names=["T"], base_joint_names=["X","Y","W"],
        arm_control_idx={"left":torch.tensor([4]),"right":torch.tensor([6])},
        gripper_control_idx={"left":torch.tensor([5]),"right":torch.tensor([7])},
        trunk_control_idx=torch.tensor([3]),base_control_idx=torch.tensor([0,1,2]),
        controller_action_idx={k:torch.tensor(v) for k,v in {"base":[2,3,4],"trunk":[5],"arm_left":[6],
            "arm_right":[1],"gripper_left":[0],"gripper_right":[7]}.items()},
        joint_lower_limits=torch.full((8,),-2.),joint_upper_limits=torch.full((8,),2.),get_joint_positions=lambda:q,
        q_to_action=q_to_action,get_position_orientation=lambda:(torch.zeros(3),torch.tensor([0.,0.,0.,1.])))
    be = SimpleNamespace(robot=robot,primitives=SimpleNamespace(arm="left"),torch=torch,steps=0,deadline=EpisodeDeadline(),
                         og=SimpleNamespace(sim=SimpleNamespace(get_sim_step_dt=lambda: 1/30)))
    arm = arm_control.JointArm(be,whole_body=True)
    arm.parameters.touching_fingers = lambda: {"LF"} if be.steps in (2,3) else set()
    def step(command):
        action = arm.hold(command)
        calls.append(action.tolist())
        q[:3] += action[2:5]
        q[3:] = action[[5,6,0,1,7]]
        be.steps += 1
    be._step = step
    return be, arm, q, calls


def test_whole_body_moves_each_controller_and_does_not_repeat_a_base_delta():
    torch = pytest.importorskip("torch")
    be, arm, q, calls = whole_body_drives()
    step = be._step
    command = {"decision":"move","targets":[{"joint":"T","position":.2},{"joint":"R","position":-.2},
               {"joint":"RF","position":.01}],"ticks":30,"base_delta":{"forward_m":.1,"left_m":.05,"yaw_rad":.02}}
    arm_control.validate_command(command,arm.limits,whole_body=True)
    feedback = arm.move(command)
    torch.testing.assert_close(q,torch.tensor([.1,.05,.02,.2,-.2,.04,-.2,.01]))
    assert len(calls) == 30 and 0 < calls[0][2] < calls[1][2] < .01
    assert feedback["base_remaining_m"] < 1e-6
    assert feedback["finger_contact"] == {"LF": {"first_tick": 2, "last_tick": 3, "ticks": 2}}
    assert be.robot_clock.travel_m == pytest.approx((.1**2 + .05**2)**.5)
    # The next navigate/look can command the base while these upper-body joint targets hold.
    request = torch.zeros(8)
    request[2] = .4
    assert arm.hold(request)[2].item() == pytest.approx(.4)
    before = q.clone()
    with pytest.raises(Exception,match="Base target outside"):
        arm.move({**command,"base_delta":{"forward_m":10,"left_m":0,"yaw_rad":0}})
    torch.testing.assert_close(q,before)
    def step_then_fail(action):
        step(action)
        raise RuntimeError("after physics")
    be._step = step_then_fail
    charged = be.robot_clock.travel_m
    with pytest.raises(RuntimeError, match="after physics"):
        arm.move(command)
    assert be.robot_clock.travel_m - charged == pytest.approx(math.dist(q[:2].tolist(), before[:2].tolist()))


def test_sensor_motor_reports_short_and_full_base_profiles():
    be, arm, q, calls = whole_body_drives()
    be.astra_sensor_motor = True
    base_delta = {"forward_m": 0, "left_m": 0, "yaw_rad": .6}
    result = arm.move({"targets": [], "ticks": 10, "base_delta": base_delta})
    assert result["base_reference_ticks"] == 45
    assert result["base_reference_fraction"] == pytest.approx(arm_control.smoothstep(10 / 45))
    assert q[2].item() == pytest.approx(.6 * result["base_reference_fraction"])
    assert len(calls) == 10
    result = arm.move({"targets": [], "ticks": 30, "base_delta": {**base_delta, "yaw_rad": -.05}})
    assert result["base_reference_fraction"] == 1
    assert result["base_reference_ticks"] == 30
    assert result["base_remaining_yaw_rad"] == pytest.approx(0, abs=1e-6)


def test_motor_error_diagnostics_exclude_provider_and_os_messages():
    error = ArmClientError("private provider payload", category="cli_exit", exit_code=1)
    error.__cause__ = OSError(28, "private filesystem path")
    assert astra_arm.motor_error_record(error) == {
        "error_type": "ArmClientError", "category": "cli_exit", "exit_code": 1, "errno": 28}
    assert astra_arm.motor_error_record(OSError(28, "private path"))["category"] == "os_error"


def test_timed_joint_targets_share_phase_and_hold_untargeted_fingers():
    _, arm, _, calls = whole_body_drives()
    cmd = {"decision": "move", "targets": [{"joint": "L", "position": .8}, {"joint": "R", "position": -.7},
                                           {"joint": "RF", "position": .02}],
           "arm_ramp_ticks": 4, "ticks": 6, "base_delta": None}
    arm_control.validate_command(cmd, arm.limits, whole_body=True, joints_only=True)
    arm.move(cmd)
    for phase, action in zip((.15625, .5, .84375, 1, 1, 1), calls, strict=True):
        assert [action[i] for i in (6, 1, 7, 0)] == pytest.approx(
            [-.2 + phase, .3 - phase, .04 - .02 * phase, .04], abs=1e-6)
    for invalid in (-1, True, 7):
        with pytest.raises(ValueError, match="arm_ramp_ticks"):
            arm_control.validate_command({**cmd, "arm_ramp_ticks": invalid}, arm.limits, whole_body=True, joints_only=True)
    with pytest.raises(ValueError):
        arm_control.validate_command(cmd, arm.limits, whole_body=True)


@pytest.mark.parametrize("after_physics", [False, True])
def test_interrupted_ramp_retains_last_executed_reference(after_physics):
    backend, arm, _, calls = whole_body_drives()
    step = backend._step
    def fail_second(action):
        if not calls:
            return step(action)
        if after_physics:
            step(action)
        raise RuntimeError("interrupted")
    backend._step = fail_second
    with pytest.raises(RuntimeError, match="interrupted"):
        arm.move({"targets": [{"joint": "R", "position": -.7}], "arm_ramp_ticks": 4, "ticks": 6})
    assert arm.setpoints["R"] == pytest.approx(calls[-1][1], abs=1e-6)
    backend._step = step
    arm.move({"targets": [], "ticks": 1})
    assert calls[-1] == pytest.approx(calls[-2])


def test_whole_body_command_is_atomic_and_urdf_contains_only_robot_calibration(tmp_path):
    from manipulation_agent.executors.robot_parameters import base_joint_goal, urdf_description
    delta = {"forward_m":.1,"left_m":.02,"yaw_rad":.1}
    assert base_joint_goal([1.,2.,math.pi/2],delta,[(-5,5)]*3) == pytest.approx([.98,2.1,math.pi/2+.1])
    for malformed in ({"forward_m":1}, {**delta,"yaw_rad":4}, {**delta,"left_m":True},
                      {**delta,"forward_m":float("nan")}):
        with pytest.raises(ValueError):
            arm_control.validate_command({**move(),"base_delta":malformed},{"elbow":(-1,1)},whole_body=True)
    with pytest.raises(ValueError):
        arm_control.validate_command({**DONE,"base_delta":delta},{},whole_body=True)
    with pytest.raises(ValueError):
        arm_control.validate_command({**move(),"base_delta":delta},{"elbow":(-1,1)})
    p = tmp_path/"robot.urdf"
    p.write_text('<robot name="r"><link name="arm"><visual><geometry><mesh filename="/private/model"/></geometry></visual></link>'
                 '<joint name="j" type="revolute"><parent link="base"/><child link="arm"/><origin xyz="0 0 .12"/>'
                 '<axis xyz="0 1 0"/></joint></robot>')
    spec = urdf_description(p)
    assert spec["joints"]["j"]["xyz_m"] == [0.,0.,.12] and spec["joints"]["j"]["axis"] == [0.,1.,0.]
    assert "/private" not in json.dumps(spec)


def test_navigation_includes_both_held_loads_and_each_content_once():
    from manipulation_agent.executors.carry import navigation_payloads
    backend = SimpleNamespace(astra_control_scope="whole-body",
        robot=SimpleNamespace(_ag_obj_in_hand={"left": "tray", "right": "cup"},
                              _ag_release_counter={"left": None, "right": None}),
        _contents_for=lambda obj: {
            "tray": [("block", 1), ("cup", 2)], "cup": [("bead", 3), ("block", 4)]}[obj])
    assert navigation_payloads(backend) == [("tray", [("block", 1)]), ("cup", [("bead", 3)])]


@pytest.mark.parametrize("left,releasing,carried", [
    ("tray", None, ["tray", "cup"]), ("cup", None, ["cup"]), ("tray", 0, ["cup"]),
    ("cup", 0, ["cup"])])
def test_base_transfer_carries_active_objects_once_and_preserves_native_hand_state(left, releasing, carried):
    from manipulation_agent.executors.carry import ControlledCarry
    hands = {"left": left, "right": "cup"}
    robot = SimpleNamespace(_ag_obj_in_hand=hands, _ag_release_counter={"left": releasing, "right": None})
    backend = SimpleNamespace(robot=robot, astra_control_scope="whole-body")
    transported = []
    def transfer(position, orientation):
        transported.extend(obj for obj in robot._ag_obj_in_hand.values() if obj is not None)
        raise RuntimeError("after base update")
    robot.set_position_orientation = transfer
    with pytest.raises(RuntimeError, match="after base update"):
        ControlledCarry._set_robot_and_held_pose(backend, None, None)
    assert transported == carried and robot._ag_obj_in_hand is hands


def test_cartesian_target_validation_and_singular_kinematics():
    from manipulation_agent.executors.hand_servo import point_jacobian, joint_increment
    torch = pytest.importorskip("torch")
    hand = {"hand": "left", "site": "finger1", "target": {"image_ref": "frame", "point": [.5, 0]},
            "offset_m": [0, 0, -.01]}
    cmd = {**whole_body_move(), "hand_targets": [hand, {**hand, "hand": "right", "target": "current"}]}
    arm_control.validate_command(cmd, {}, whole_body=True)
    for bad in ([hand, hand], [{**hand, "offset_m": [1, 2, float("nan")]}], [{**hand, "site": "invalid"}],
                [{**hand, "target": {"image_ref": "frame", "point": [.5, 1.01]}}]):
        with pytest.raises(ValueError):
            arm_control.validate_command({**cmd, "hand_targets": bad}, {}, whole_body=True)
    with pytest.raises(ValueError):
        arm_control.validate_command({**cmd, "ticks": 0, "decision": "done"}, {}, whole_body=True)
    # Rotation around +Z moves a pad offset along +X towards +Y.
    jac = torch.zeros(6, 2)
    jac[5, 0], jac[0, 1] = 1., 1.
    pad = point_jacobian(jac, torch.tensor([.1, 0., 0.]))
    torch.testing.assert_close(pad, torch.tensor([[0., 1.], [.1, 0.], [0., 0.]]))
    delta = joint_increment(pad, torch.tensor([0., .1, 0.]), torch.zeros(2), -torch.ones(2), torch.ones(2))
    assert 0 < delta[0] <= .151 and delta[1] == 0
    blocked = joint_increment(pad, torch.tensor([0., 0., 1.]), torch.zeros(2), -torch.ones(2), torch.ones(2))
    assert blocked.isfinite().all()


def test_cartesian_recovery_and_feedback_stay_in_same_motor_thread(tmp_path, monkeypatch):
    from manipulation_agent.contracts import SkillError
    public_goal = "Place the two objects together."
    h = harness(tmp_path, TwoHandFixture, instruction=public_goal)
    h.backend.robot.arm_joint_names = {"left": ["left_wrist"], "right": ["right_wrist"]}
    goal = {"hand": "right", "site": "finger2", "target": "previous", "offset_m": [0, 0, 0],
            "wrist_orientation": "hold"}
    cmd = {**whole_body_move(), "hand_targets": [goal]}
    servo = Mock()
    servo.resolve.side_effect = [SkillError("arm_target_unavailable", "No prior goal"), {("right", "finger2"): 1}]
    monkeypatch.setattr(arm_control, "HandServo", lambda arm: servo)
    measured = {"hand": "right", "site": "finger2", "residual_m": .002,
                "error_base_m": [0, -.002, 0], "rotation_error_base_rad": [-.04, 0, 0]}
    def execute(cmd, *, servo, goals):
        assert goals == {("right", "finger2"): 1}
        assert cmd["hand_targets"][0]["wrist_orientation"] == "hold"
        h.backend.steps += cmd["ticks"]
        return {"hand_targets": [measured]}
    h.backend.joint_arm.move = execute
    sessions = scripted_agents(monkeypatch, [[cmd, {**cmd, "hand_targets": [{**goal, "target": "current"}]},
                                              {**DONE, "base_delta": None, "hand_targets": []}]])
    assert visual_action(h, "toggle_on", "servo")["ok"]
    turns = sessions[0]
    assert turns[0][0]["operation"]["task_goal"] == public_goal
    assert "operation" not in turns[1][0]
    assert turns[1][0]["sim_step"] == turns[0][0]["sim_step"]
    assert turns[1][0]["motion_feedback"] == {"error": "No prior goal"}
    assert turns[2][0]["sim_step"] == turns[0][0]["sim_step"] + 2
    assert turns[2][0]["motion_feedback"]["hand_targets"] == [measured]


def test_clicked_point_follows_only_the_selected_gripper_frame(monkeypatch):
    from manipulation_agent.contracts import SkillError
    from manipulation_agent.executors import hand_servo

    torch = pytest.importorskip("torch")
    left = SimpleNamespace(frame=(torch.zeros(3), torch.eye(3)))
    robot = SimpleNamespace(frame=(torch.zeros(3), torch.eye(3)), eef_links={"left": left})
    pixel = {"image_ref": "front", "point": [.4, .6]}
    ground = Mock(return_value=(None, torch.tensor([.2, 0., 0.]), None))
    servo = hand_servo.HandServo(SimpleNamespace(backend=SimpleNamespace(robot=robot, _ground=ground)))
    monkeypatch.setattr(hand_servo, "world_frame", lambda body: body.frame)
    goal = {"hand": "right", "site": "finger1", "target": dict(pixel, relative_to_hand="left"), "offset_m": [0, 0, 0]}
    arm_control.validate_command({**whole_body_move(), "hand_targets": [goal]}, {}, whole_body=True)
    anchored = servo.resolve([goal])
    ground.assert_called_once_with(pixel, require_object=False)
    fixed = servo.resolve([{**goal, "target": pixel}])
    servo.previous.update(anchored)
    left.frame = torch.tensor([1., 2., 0.]), torch.tensor([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
    key = ("right", "finger1")
    torch.testing.assert_close(fixed[key].world_position(robot), torch.tensor([.2, 0., 0.]))
    torch.testing.assert_close(anchored[key].world_position(robot), torch.tensor([1., 2.2, 0.]))
    resumed = servo.resolve([{**goal, "target": "previous", "offset_m": [0., .01, 0.]}])
    assert resumed[key].reference_hand == "left"
    torch.testing.assert_close(resumed[key].world_position(robot), torch.tensor([1., 2.21, 0.]))
    monkeypatch.setattr(servo, "site_position", lambda *args: torch.tensor([1., 2.2, 0.]))
    assert servo.feedback(resumed)[0]["residual_m"] == pytest.approx(.01, abs=1e-6)
    with pytest.raises(SkillError):
        servo.resolve([{**goal, "target": dict(pixel, relative_to_hand="right")}])


def test_whole_body_drive_configuration_is_scoped():
    from manipulation_agent.executors.omnigibson_backend import configure_joint_controllers
    for whole in (True, False):
        cfg = {}
        configure_joint_controllers(cfg, contact_grasp=True, whole_body=whole)
        for c in cfg["controller_config"].values():
            assert ("isaac_kp" in c and "isaac_kd" in c) is whole
        assert cfg["grasping_mode"] == "assisted"


def test_whole_body_joints_only_surface_and_executor(tmp_path, monkeypatch):
    from manipulation_agent.batch import arm_executor_args
    h = harness(tmp_path, TwoHandFixture)
    h.backend.astra_joints_only = True
    schema = astra_arm.JOINTS_ONLY_SCHEMA
    assert set(schema["required"]) == set(schema["properties"]) == {
        "decision", "targets", "ticks", "base_delta", "arm_ramp_ticks"}
    assert arm_executor_args({"arm_executor": "astra", "astra_joints_only": True}) == [
        "--arm-executor", "astra", "--astra-joints-only"]
    @contextmanager
    def start(deadline, *, whole_body, joints_only):
        assert whole_body and joints_only
        commands = iter([whole_body_move(right_wrist=1), {**DONE, "base_delta": None}])
        yield SimpleNamespace(thread_id="direct", pid=1, decide=lambda obs, imgs: next(commands))
    monkeypatch.setattr(arm_control, "start_arm_thread", start)
    monkeypatch.setattr(arm_control, "HandServo", Mock(side_effect=AssertionError("Cartesian solver reached")))
    assert visual_action(h, "toggle_on", "direct")["ok"] and h.backend.on
    h.backend._ground.assert_not_called()
    with pytest.raises(ValueError):
        arm_control.validate_command({**whole_body_move(), "hand_targets": []}, {}, whole_body=True, joints_only=True)


def test_relative_site_solver_accounts_for_motion_of_both_wrist_chains(monkeypatch):
    from manipulation_agent.executors import hand_servo
    torch = pytest.importorskip("torch")
    origin, remote = torch.zeros(3), torch.tensor([1., 0., 0.])
    link = lambda p: SimpleNamespace(get_position_orientation=lambda: (p, None))
    jac = torch.zeros(2, 6, 3)
    jac[0, 0, :2] = 1.  # Either support joint can translate the holding hand.
    jac[0, 5, 0] = 1.   # Only the first rotates the distant target about +Z.
    jac[1, 0, 2] = 1.   # Follower can translate along X only.
    robot = SimpleNamespace(get_joint_positions=lambda: torch.zeros(3), get_relative_jacobian=lambda: jac,
                            arm_control_idx={"left": torch.tensor([0, 1]), "right": torch.tensor([2])},
                            joint_lower_limits=-torch.ones(3), joint_upper_limits=torch.ones(3),
                            eef_links={"left": link(origin), "right": link(remote)})
    servo = hand_servo.HandServo(SimpleNamespace(backend=SimpleNamespace(robot=robot),
        parameters=SimpleNamespace(eef_rows={"left": 0, "right": 1})))
    monkeypatch.setattr(hand_servo, "world_frame", lambda body: (origin, torch.eye(3)))
    monkeypatch.setattr(servo, "site_position", lambda side, site: origin if side == "left" else remote)
    support = hand_servo.HandGoal(torch.tensor([.02, 0., 0.]), None)
    follower = hand_servo.HandGoal(remote, "left")
    q = torch.zeros(3)
    servo.apply(q, {("left", "grasp_center"): support, ("right", "finger1"): follower})
    assert q[0].abs() < .0001 and q[:2].sum() == pytest.approx(.02, abs=.0001)
    assert q[2] == pytest.approx(q[:2].sum().item(), abs=.0001)
    # A relative target on its own must leave every joint of the other arm alone.
    q = torch.tensor([.1, .2, 0.])
    servo.apply(q, {("right", "finger1"): follower})
    torch.testing.assert_close(q[:2], torch.tensor([.1, .2]))
    q = torch.tensor([.18, 0., 0.])
    free_axes = {"left": torch.tensor([1]), "right": torch.tensor([2])}
    servo.apply(q, {("left", "grasp_center"): support, ("right", "finger1"): follower}, arm_indices=free_axes)
    assert q[0] == pytest.approx(.18) and q[1] == pytest.approx(.02, abs=.0001)


def test_cartesian_and_named_wrist_share_a_public_move(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.robot.arm_joint_names = {"right": ["right_elbow", "right_wrist"]}
    h.backend.joint_arm.limits["right_elbow"] = (0., 1.)
    site = {"hand": "right", "site": "finger1", "target": "current", "offset_m": [.01, 0., 0.]}
    mixed = {**whole_body_move(right_wrist=.2), "hand_targets": [site]}
    full = {**whole_body_move(right_wrist=.2, right_elbow=.3), "hand_targets": [site]}
    servo = Mock()
    monkeypatch.setattr(arm_control, "HandServo", lambda arm: servo)
    calls = []
    def execute(cmd, **kwargs):
        calls.append(cmd)
        h.backend.steps += cmd["ticks"]
        return {"ticks": cmd["ticks"]}
    h.backend.joint_arm.move = execute
    sessions = scripted_agents(monkeypatch, [[full, mixed, {**DONE, "base_delta": None}]])
    assert visual_action(h, "toggle_on", "mixed")["ok"] and calls == [mixed]
    turns = sessions[0]
    assert "free" in turns[1][0]["motion_feedback"]["error"]
    assert turns[0][0]["sim_step"] == turns[1][0]["sim_step"]


def test_pad_projection_inverts_rgb_pixel_centres_and_omits_off_camera_sites():
    from manipulation_agent.executors.robot_parameters import pad_image_points
    from manipulation_agent.observations.rig import camera_mount
    np = pytest.importorskip("numpy")
    origin, usd = camera_mount("left", 1.2, pitch_degrees=32)
    rotation = np.array(usd) @ np.diag([1, -1, -1])
    camera = {"origin_base_m": origin, "optical_to_base_rotation": rotation.tolist(),
              "size_px": [320, 240], "K_px": [[170., 0., 160.], [0., 165., 120.], [0., 0., 1.]]}
    point = lambda xyz: (origin + rotation @ np.asarray(xyz)).tolist()
    uv = pad_image_points(point([2*(61.5-160)/170, 2*(171.5-120)/165, 2.]), {"left": camera})
    assert uv["left"] == pytest.approx([61/319, 171/239])
    for outside in ([0, 0, -1], [4, 0, 1]):
        assert pad_image_points(point(outside), {"left": camera}) == {}


def test_contact_feedback_preserves_brief_touches_and_reports_only_robot_links(monkeypatch):
    from manipulation_agent.executors.robot_parameters import RobotParameters

    def link(name):
        return SimpleNamespace(prim_path="/r1/" + name, body_name=name)

    finger, wrist, base = (link(name) for name in ("finger", "wrist", "base"))
    params = RobotParameters.__new__(RobotParameters)
    params.robot = SimpleNamespace(prim_path="/r1", scene=SimpleNamespace(idx=2),
        links={l.body_name: l for l in (finger, wrist, base)}, finger_links={"left": [finger]})

    def pairs(scene, paths, *, with_set, current_only):
        assert scene == 2 and with_set is None
        # The finger brushed another body early, then touched only our own wrist.
        held = {(finger.prim_path, wrist.prim_path), (wrist.prim_path, "/r1"),
                (base.prim_path, "/room/floor")}
        if not current_only:
            held.add((finger.prim_path, "/r1_stand/surface"))
        return {pair for pair in held if pair[0] in paths}

    monkeypatch.setitem(sys.modules, "omnigibson.utils.usd_utils",
                        SimpleNamespace(RigidContactAPI=SimpleNamespace(get_contact_pairs=pairs)))
    assert params.touching_fingers() == {"finger"}
    assert params._contact_names(params.link_paths, current_only=True) == {"base"}


def test_new_wheel_side_contact_is_detected_while_wheel_is_already_supported(monkeypatch):
    import numpy as np
    from manipulation_agent.contracts import SkillError
    from manipulation_agent.executors.navigation.sensor_motor import TravelContactMonitor
    from manipulation_agent.executors.robot_parameters import RobotParameters

    params = RobotParameters.__new__(RobotParameters)
    wheel = SimpleNamespace(prim_path="/r/w", body_name="wheel",
                            get_position_orientation=lambda: (np.array([0., 0., .08]), None))
    params.robot = SimpleNamespace(prim_path="/r", scene=SimpleNamespace(idx=0), links={"wheel": wheel},
        floor_touching_base_link_names=["wheel"], get_position_orientation=lambda: (None, [0, 0, 0, 1]))
    params.backend = SimpleNamespace(steps=0, og=SimpleNamespace(sim=SimpleNamespace(get_physics_dt=lambda: .01)))
    pairs = {(wheel.prim_path, "a")}
    counts = np.array([[1, 1]])
    view = SimpleNamespace(get_contact_data=lambda dt: (None, np.array([[0, 0, 0], [.08, 0, .08]]),
        np.array([[0, 0, 1], [-1, 0, 0]]), None, counts, np.array([[0, 1]])))
    api = SimpleNamespace(get_contact_pairs=lambda *a, **k: pairs, _CONTACT_VIEW={0: view},
                          _PATH_TO_ROW_IDX={0: {wheel.prim_path: 0}}, _PATH_TO_COL_IDX={0: {"a": 0, "b": 1}})
    monkeypatch.setitem(sys.modules, "omnigibson.utils.usd_utils", SimpleNamespace(RigidContactAPI=api))
    monitor = TravelContactMonitor(params, params.robot)
    assert not monitor.initial
    pairs.add((wheel.prim_path, "b"))
    with pytest.raises(SkillError, match="wheel"):
        monitor.check()
    counts[0, 1] = 0
    with pytest.raises(SkillError, match="wheel"):
        monitor.check()


def test_pad_jacobian_uses_native_inertial_origin_and_preserves_finger_slide():
    from manipulation_agent.executors.robot_parameters import RobotParameters
    torch = pytest.importorskip("torch")
    link = SimpleNamespace(center_of_mass=torch.tensor([.025, 0., 0.]))
    robot = SimpleNamespace(links={"finger": link}, finger_link_names={"right": ["finger"]})
    params = RobotParameters.__new__(RobotParameters)
    params.robot = robot
    params.hand_sites = SimpleNamespace(pad_offsets={"finger": torch.tensor([.06, 0., 0.])})
    link_to_base = torch.tensor([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])
    # The wrist rotates about the link origin. Its COM travels at -25 mm/rad
    # along base X, while the slide translates along base Y at both sites.
    jac = torch.zeros(6, 2)
    jac[0, 0], jac[5, 0], jac[1, 1] = -.025, 1., 1.
    result = params.pad_linear_jacobian("finger", jac, link_to_base)
    torch.testing.assert_close(result, torch.tensor([[-.06, 0.], [0., 1.], [0., 0.]]))


def test_local_displacement_basis_has_one_row_per_arm_joint_at_singular_poses():
    from manipulation_agent.executors.hand_servo import damped_inverse
    torch = pytest.importorskip("torch")
    jac = torch.zeros(3, 7)
    jac[0, 6], jac[1, 2] = .5, -.4
    basis = .01 * damped_inverse(jac)
    assert basis.shape == (7, 3) and basis.isfinite().all()
    assert basis[6, 0] > 0 and basis[2, 1] < 0
    assert basis[:, 2].count_nonzero() == 0
    torch.testing.assert_close(jac @ basis, torch.diag(torch.tensor([.01, .01, 0.])), atol=.0001, rtol=0.)


def test_wrist_orientation_is_optional_in_replays_and_checked_before_motion():
    from manipulation_agent.clients.astra_arm import HAND_TARGET_SCHEMA
    site = {"hand": "left", "site": "finger1", "target": "current", "offset_m": [0, 0, 0]}
    def check(spec):
        arm_control.validate_command({**whole_body_move(), "hand_targets": [spec]}, {}, whole_body=True)
    check(site)
    assert "wrist_orientation" in HAND_TARGET_SCHEMA["required"]
    for wrist in (None, "hold", "previous", [0, 0, 0, -1]):
        check(dict(site, wrist_orientation=wrist))
    for wrist in ([0, 0, 0, 0], [1, 1, 0, 0], [float("nan"), 0, 0, 1], "world", [0, 1]):
        with pytest.raises(ValueError, match="wrist quaternion"):
            check(dict(site, wrist_orientation=wrist))


def test_relative_wrist_and_signed_position_feedback_in_rotated_base(monkeypatch):
    from manipulation_agent.contracts import SkillError
    from manipulation_agent.executors import hand_servo
    torch = pytest.importorskip("torch")
    from scipy.spatial.transform import Rotation
    origin = torch.zeros(3)
    def body(angle):
        link = SimpleNamespace(quat=torch.tensor(Rotation.from_euler("z", angle).as_quat(), dtype=torch.float32))
        link.get_position_orientation = lambda: (origin, link.quat)
        return link
    def frame(link):
        return origin, torch.tensor(Rotation.from_quat(link.quat.numpy()).as_matrix(), dtype=torch.float32)
    monkeypatch.setattr(hand_servo, "world_frame", frame)
    robot = body(math.pi / 2)
    robot.eef_links = {"left": body(.2), "right": body(.7)}
    arm = SimpleNamespace(backend=SimpleNamespace(robot=robot, _ground=lambda *a, **k: (None, origin, None)))
    servo = hand_servo.HandServo(arm)
    monkeypatch.setattr(servo, "site_position", lambda *a: origin)
    target = {"image_ref": "rgb", "point": [.5, .5], "relative_to_hand": "left"}
    site = {"hand": "right", "site": "finger1", "target": target, "offset_m": [.01, 0, 0]}
    key = ("right", "finger1")
    with pytest.raises(SkillError, match="previous wrist"):
        servo.resolve([{**site, "wrist_orientation": "previous"}])
    held = servo.resolve([{**site, "wrist_orientation": "hold"}])
    assert servo.feedback(held)[0]["error_base_m"] == pytest.approx([.01, 0, 0], abs=1e-6)
    assert servo.feedback(held)[0]["rotation_error_base_rad"] == pytest.approx([0, 0, 0], abs=1e-6)
    servo.previous.update(held)
    robot.eef_links["left"].quat = body(.6).quat
    moved = servo.resolve([{**site, "target": "previous", "offset_m": [0, 0, 0], "wrist_orientation": "previous"}])
    assert moved[key].reference_hand == "left"
    assert servo.feedback(moved)[0]["rotation_error_base_rad"] == pytest.approx([0, 0, .4], abs=1e-6)
    absolute = servo.resolve([{**site, "target": "current", "wrist_orientation": [0, 0, 0, -1]}])
    assert servo.feedback(absolute)[0]["rotation_error_base_rad"] == pytest.approx([0, 0, math.pi/2-.7], abs=1e-6)
    # A half-turn must give a finite, nonzero correction.
    half_turn = hand_servo.rotation_error(torch.tensor([1., 0, 0, 0]), torch.tensor([0., 0, 0, 1.]))
    assert half_turn.tolist() == pytest.approx([math.pi, 0, 0], abs=1e-6)


def test_wrist_constraint_couples_support_and_follower_angular_rows(monkeypatch):
    from manipulation_agent.executors import hand_servo
    torch = pytest.importorskip("torch")
    origin = torch.zeros(3)
    ident = torch.tensor([0., 0., 0., 1.])
    link = SimpleNamespace(get_position_orientation=lambda: (origin, ident))
    jac = torch.zeros(2, 6, 2)
    jac[0, 5, 0] = jac[1, 5, 1] = 1
    robot = SimpleNamespace(get_joint_positions=lambda: torch.zeros(2), get_relative_jacobian=lambda: jac,
                            arm_control_idx={"left": torch.tensor([0]), "right": torch.tensor([1])},
                            joint_lower_limits=-torch.ones(2), joint_upper_limits=torch.ones(2),
                            eef_links={"left": link, "right": link})
    servo = hand_servo.HandServo(SimpleNamespace(backend=SimpleNamespace(robot=robot),
        parameters=SimpleNamespace(eef_rows={"left": 0, "right": 1})))
    monkeypatch.setattr(hand_servo, "world_frame", lambda _: (origin, torch.eye(3)))
    monkeypatch.setattr(servo, "site_position", lambda *args: origin)
    support = hand_servo.HandGoal(origin, None, torch.tensor([0., 0, math.sin(.04), math.cos(.04)]))
    follower = hand_servo.HandGoal(origin, "left", ident)
    q = torch.zeros(2)
    servo.apply(q, {("left", "grasp_center"): support, ("right", "finger1"): follower})
    assert .04 < q[0] < .09 and abs(q[1]-q[0]) < .01


def test_only_native_views_reach_each_motor_turn(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    parent_views = ["front", "back", "left", "right"]
    assert [f["view"] for f in h.snapshot["images"]] == parent_views
    parent_ref = h.snapshot["images"][0]["image_ref"]
    sessions = scripted_agents(monkeypatch, [[whole_body_move(right_wrist=1), {**DONE, "base_delta": None}]])
    assert visual_action(h, "toggle_on", "wrist")["ok"]
    first, second = sessions[0]
    for obs, images in (first, second):
        assert [label.split()[0] for label, _, _ in images] == list(MOTOR_CAMERA_PATHS)
        assert parent_ref not in json.dumps(obs)
    assert set(first[0]["robot_model"]["cameras"]) == set(MOTOR_CAMERA_PATHS)
    assert all(a[0] != b[0] for a, b in zip(first[1], second[1], strict=True))
    assert [f["view"] for f in h.snapshot["images"]] == parent_views


def test_click_transfer_parallax_occlusion_and_direct_control():
    import numpy as np
    calibration = dict(size_px=[5, 5], K_px=[[4, 0, 2.5], [0, 4, 2.5], [0, 0, 1]],
                       optical_to_base_rotation=np.eye(3), origin_base_m=[0, 0, 0])
    target = {"image_ref": "parent", "point": [.5, .5]}
    frames = {"parent": {"calibration": calibration}}
    pixel, bearing = transfer_click(target, frames, {}, allow_depth=False)
    assert pixel is None and bearing == {"unit_direction_base": [0, 0, 1], "origin_base_m": [0, 0, 0]}
    frames["parent"]["depth_linear"] = np.full((5, 5), 2.)
    cameras = {}
    for name, offset, depth in (("head", 0, .4), ("left_wrist", 2, 2), ("right_wrist", .5, 2)):
        cameras[name] = dict(calibration, origin_base_m=[offset, 0, 0], image_ref=name)
        frames[name] = {"depth_linear": np.full((5, 5), depth)}
    assert transfer_click(target, frames, cameras, allow_depth=True) == (
        {"image_ref": "right_wrist", "point": [.25, .5]}, bearing)
    frames["right_wrist"]["depth_linear"][2, 1] = .5
    assert transfer_click(target, frames, cameras, allow_depth=True) == (None, bearing)


def test_selective_release_without_a_projected_motor_pixel(tmp_path, monkeypatch):
    h = harness(tmp_path, TwoHandFixture)
    h.backend.items["right"] = "second"
    h.backend.astra_joints_only = True
    sessions = scripted_agents(monkeypatch, [[whole_body_move(right=0), {**DONE, "base_delta": None}]])
    assert visual_action(h, "release", "release-one")["ok"]
    op = sessions[0][0][0]["operation"]
    assert op["target"] is None and "target_bearing" in op
    assert h.backend.items == {"left": "first", "right": None}


@pytest.mark.parametrize("views", [("front", "back", "left", "right"),
                                   ("head", "left_wrist"), ("head", "right_wrist", "left_wrist"),
                                   ("head", "left_wrist", "right_wrist", "front")])
def test_motor_client_rejects_an_incorrect_camera_set_before_request(views):
    session = object.__new__(astra_arm.ArmThread)
    session.deadline = EpisodeDeadline()
    with pytest.raises(ArmClientError, match="Expected head"):
        session.decide({}, [(view + " ref", b"", "image/jpeg") for view in views])


def test_selected_tool_point_and_relative_rotation_share_a_world_pivot(monkeypatch):
    from manipulation_agent.contracts import SkillError
    from manipulation_agent.executors import hand_servo
    torch = pytest.importorskip("torch")
    from scipy.spatial.transform import Rotation
    def quat(axis, radians):
        return torch.tensor(Rotation.from_rotvec(axis * radians).as_quat(), dtype=torch.float32)
    import numpy as np
    up = np.eye(3)[2]
    base = SimpleNamespace(origin=torch.zeros(3), quat=quat(up, math.pi / 2))
    wrist = SimpleNamespace(origin=torch.zeros(3), quat=quat(up, 0))
    base.eef_links = {"left": wrist}
    wrist.get_position_orientation = lambda: (wrist.origin, wrist.quat)
    def frame(body):
        return body.origin, torch.tensor(Rotation.from_quat(body.quat).as_matrix(), dtype=torch.float32)
    monkeypatch.setattr(hand_servo, "world_frame", frame)
    picked = torch.tensor([.1, 0., 0.])
    backend = SimpleNamespace(robot=base, stock_motor_cameras=True, arm_images=[{"image_ref":"motor"}],
                              _ground=Mock(return_value=(None, picked, None)))
    servo = hand_servo.HandServo(SimpleNamespace(backend=backend))
    site = {"hand":"left","site":{"image_ref":"motor","point":[.4,.4]}, "target":"current",
            "offset_m":[0,0,0], "wrist_orientation":{"delta_base_rad":[math.pi/2,0,0]}}
    arm_control.validate_command({**whole_body_move(),"hand_targets":[site]}, {}, whole_body=True)
    goals = servo.resolve([site])
    # Start-base X points along world Y. A quarter turn should preserve the clicked pivot.
    wrist.quat = quat(np.eye(3)[1], math.pi/2)
    wrist.origin = torch.tensor([.1,0.,.1])
    assert servo.feedback(goals)[0]["residual_m"] < 1e-6
    assert math.hypot(*servo.feedback(goals)[0]["rotation_error_base_rad"]) < 1e-6
    backend._ground.assert_called_once_with(site["site"], require_object=False)
    with pytest.raises(SkillError, match="current motor cameras"):
        servo.resolve([{**site, "site":{"image_ref":"planner","point":[.4,.4]}}])
    with pytest.raises(ValueError):
        arm_control.validate_command({**whole_body_move(),"hand_targets":[{**site,
            "wrist_orientation":{"delta_base_rad":[0,0,4]}}]}, {}, whole_body=True)


def test_native_ik_validates_bimanual_absolute_poses_and_retains_parent_action_contract():
    left = {"hand": "left", "position_base_m": [.3, .2, .7], "rotation_vector_base_rad": [0., 0., 0.]}
    right = {**left, "hand": "right", "rotation_vector_base_rad": [0., 1., 0.]}
    move = {"decision": "move", "targets": [], "ticks": 3, "base_delta": None, "wrist_poses": [left, right]}
    def validate(command):
        arm_control.validate_command(command, {"finger": (0., .05)}, whole_body=True, native_ik=True)
    validate(move)
    for delta in (dict(forward_m=0, left_m=.1, yaw_rad=0), dict(forward_m=.2, left_m=0, yaw_rad=.3)):
        with pytest.raises(ValueError, match="straight drive"):
            validate({**move, "base_delta": delta})
    validate({**move, "base_delta": dict(forward_m=-.1, left_m=0, yaw_rad=0)})
    validate({**move, "wrist_poses": [right], "targets": [{"joint": "finger", "position": .01}]})
    for changed in ({"wrist_poses": [right, right]}, {"wrist_poses": [{**left, "position_base_m": [float("nan"), 0., 0.]}]},
                    {"decision": "done", "ticks": 0}, {"targets": [{"joint": "elbow", "position": .1}]},
                    {"hand_targets": []}):
        with pytest.raises(ValueError):
            validate({**move, **changed})
    with pytest.raises(ValueError):
        arm_control.validate_command(move, {}, whole_body=True)


def test_native_ik_config_replaces_only_arm_drives():
    from manipulation_agent.executors.omnigibson_backend import configure_joint_controllers
    args = {"action_normalize": True, "controller_config": {}}
    configure_joint_controllers(args, contact_grasp=True, whole_body=True, native_ik=True)
    assert not args["action_normalize"]
    for side in ("left", "right"):
        arm = args["controller_config"]["arm_" + side]
        assert (arm["name"], arm["mode"]) == ("InverseKinematicsController", "absolute_pose")
        assert arm["command_input_limits"] is arm["command_output_limits"] is None
        assert args["controller_config"]["gripper_" + side]["name"] == "JointController"
    assert args["controller_config"]["base"]["name"] == "HolonomicBaseJointController"
