import math
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import torch

from manipulation_agent.executors.navigation.sensor_motor import MotorNavigationGoal, camera_point_in_base, contact_grip
from manipulation_agent.executors.omnigibson_backend import configure_joint_controllers
from manipulation_agent.executors.omnigibson_rgb import RGBBackend
from manipulation_agent.executors import arm_control
from manipulation_agent.executors.navigation.sensor_motor import GripEvidence
from manipulation_agent.observations.motor_cameras import transfer_click


def base(x=0, y=0, yaw=0):
    return {"position_odom_m": [x, y, 0.],
            "quaternion_odom_xyzw": [0., 0., math.sin(yaw/2), math.cos(yaw/2)]}


def test_loaded_wrist_profile_tracks_short_rotation_across_pi_and_preserves_endpoint():
    from scipy.spatial.transform import Rotation
    from manipulation_agent.executors.native_wrist_ik import smooth_wrist_reference

    start = torch.tensor([0., 0., .1, 0., 0., math.radians(179)])
    goal = torch.tensor([0., 0., .2, 0., 0., math.radians(-179)])
    samples = smooth_wrist_reference(start, goal, 4)
    assert samples[:, 2].tolist() == pytest.approx([.115625, .15, .184375, .2])
    rotations = Rotation.from_rotvec(torch.vstack((start, samples))[:, 3:].numpy())
    increments = (rotations[:-1].inv() * rotations[1:]).magnitude()
    assert sum(increments) == pytest.approx(math.radians(2), abs=1e-6)
    assert torch.equal(samples[-1], goal)
    assert torch.equal(smooth_wrist_reference(start, goal, 1)[0], goal)


def test_wheel_support_requires_every_touch_under_hub_with_upward_normal():
    from manipulation_agent.executors.navigation.sensor_motor import supports_wheel

    hub = [0., 0., .08]
    floor = [.0005, -.0006, .0036]
    up = [0., 0., 1.]
    assert supports_wheel(hub, [floor], [up])
    assert not supports_wheel(hub, [floor, [.075, 0., .08]], [up, [-1., 0., 0.]])
    assert not supports_wheel(hub, [[.075, 0., .075]], [up])
    assert not supports_wheel(hub, [floor], [[0., 0., -1.]])
    assert not supports_wheel(hub, [floor], [[float("nan"), 0., 1.]])
    assert not supports_wheel(hub, [], [])


def test_original_click_stays_in_odometry_through_a_turn_and_a_forward_drive():
    calibration = dict(size_px=[3, 3], K_px=[[5, 0, 1.5], [0, 5, 1.5], [0, 0, 1]],
                       origin_base_m=[.1, 0, 1.], optical_to_base_rotation=[[0,0,1],[-1,0,0],[0,-1,0]])
    frames = {"image": {"calibration": calibration, "depth_linear": np.full((3, 3), 2.)}}
    point = camera_point_in_base(dict(image_ref="image", point=[.5,.5]), frames)
    np.testing.assert_allclose(point, [2.1,0,1])
    goal = MotorNavigationGoal("navigate_to", base(3,2,math.pi/2), point, 0.)
    np.testing.assert_allclose(goal.feedback(base(3,3,0))["clicked_surface_xy_base_m"], [0,1.1], atol=1e-8)
    frames["image"]["depth_linear"][:] = math.inf
    assert camera_point_in_base(dict(image_ref="image", point=[.5,.5]), frames) is None


def test_look_across_yaw_wrap():
    nav = MotorNavigationGoal("look", base(yaw=math.radians(170)), None, 30)
    assert nav.feedback(base(yaw=math.radians(-170)))["remaining_turn_rad"] == pytest.approx(math.radians(10))


def test_original_depth_available_outside_all_motor_views():
    frame = dict(calibration=dict(size_px=[3, 3], K_px=np.eye(3), origin_base_m=[1, 0, 0],
                                  optical_to_base_rotation=np.eye(3)), depth_linear=np.ones((3, 3)))
    click = dict(point=[0., 0.], image_ref="side")
    pixel, bearing = transfer_click(click, {"side": frame}, {}, allow_depth=True, include_surface=True)
    assert pixel is None and bearing["clicked_surface_at_capture_base_m"] == [1.5, .5, 1.]
    frame["depth_linear"][0, 0] = np.nan
    _, bearing = transfer_click(click, {"side": frame}, {}, allow_depth=True, include_surface=True)
    assert "clicked_surface_at_capture_base_m" not in bearing


def test_depth_probe_accepts_only_current_motor_views_and_returns_a_surface():
    from manipulation_agent.clients.astra_arm import unpack_roboharness_command

    frame = dict(calibration=dict(size_px=[3, 3], K_px=np.eye(3), origin_base_m=[0, 0, 0],
                                  optical_to_base_rotation=np.eye(3)), depth_linear=np.ones((3, 3)))
    backend = SimpleNamespace(arm_images=[{"image_ref": "wrist2"}],
                              current_frames={"wrist2": frame, "parent": frame}, steps=7)
    query = {"image_ref": "wrist2", "point": [.5, .5]}
    command = unpack_roboharness_command({"command": {"probe_depth": query}}, allowed=("probe_depth",))
    assert arm_control.probe_motor_depth(command, backend) == {**query, "surface_base_m": [1.5, 1.5, 1.]}
    assert backend.steps == 7
    for ref in ("parent", "old_wrist"):
        with pytest.raises(ValueError, match="current"):
            arm_control.probe_motor_depth({**command, "image_ref": ref}, backend)


def test_sensor_summary_uses_only_physical_hand_readings():
    from manipulation_agent.runtime.vision_harness import VisionHarness
    sample = {"right": {"state": "contact_only"}}
    arm = SimpleNamespace(parameters=SimpleNamespace(grip_evidence=lambda: sample))
    harness = SimpleNamespace(backend=SimpleNamespace(astra_sensor_motor=True, joint_arm=arm,
                                                      _get_held=Mock(side_effect=AssertionError)))
    assert VisionHarness._public_hand_state(harness) == "contact_only"
    sample["right"]["state"] = "contact_through_lift"
    assert VisionHarness._public_hand_state(harness) == "holding_item"


def test_wrist_path_checks_waypoints_in_order_without_actuating(monkeypatch):
    from manipulation_agent.executors.roboharness_grasp import ArmChain
    tool = np.eye(4)
    tool[0, 3] = .1
    chain = ArmChain(("joint",), np.array([0.]), np.array([[-1.], [1.]]),
                     np.array([[0., 0., 1.]]), np.eye(4)[None], tool, np.zeros((2, 3)))
    monkeypatch.setattr(ArmChain, "measure", lambda arm, side, *, include_trunk: chain)
    poses = [dict(position_base_m=[.1, 0., 0.], rotation_vector_base_rad=[0., 0., 0.]),
             dict(position_base_m=[2., 0., 0.], rotation_vector_base_rad=[0., 0., 0.])]
    query = dict(decision="check_wrist_path", hand="right", poses=poses)
    estimate = arm_control.check_wrist_path(query, None)
    assert estimate == {"solved_waypoints": [{"nearest_limit_joint": "joint", "limit_margin_rad": 1.}],
                        "first_unsolved_index": 1}
    assert arm_control.check_wrist_path({**query, "poses": poses[:1]}, None)["first_unsolved_index"] is None
    arm = SimpleNamespace(backend=SimpleNamespace(robot=SimpleNamespace(trunk_joint_names=["joint"])))
    assisted = arm_control.check_wrist_path({**query, "poses": poses[:1], "include_trunk": True}, arm)
    assert assisted["solved_waypoints"][0]["trunk_targets"] == [{"joint": "joint", "position": 0.}]


def test_lift_evidence_resets_on_contact_loss_and_regrasp():
    history = GripEvidence()
    assert history.sample(10, .08, True, .12)["state"] == "contact_only"
    assert history.sample(11, .08, True, .13)["state"] == "contact_only"
    assert history.sample(12, .08, True, .16)["state"] == "contact_through_lift"
    lost = history.sample(13, 0., False, None)
    assert lost["state"] == "no_opposed_contact" and lost["last_contact_loss_step"] == 13
    fresh = history.sample(14, .08, True, .18)
    assert fresh["state"] == "contact_only" and fresh["contact_start_step"] == 14


def test_grip_uses_opposed_contact_and_aperture_without_object_identity():
    cfg = {}
    configure_joint_controllers(cfg, whole_body=True, native_ik=True, contact_grasp=True, physical_grip=True)
    assert cfg["disable_grasp_handling"] and cfg["grasping_mode"] == "physical"
    robot = SimpleNamespace(get_joint_positions=lambda: torch.tensor([.004,.005]), joint_lower_limits=torch.zeros(2),
                            _grasping_direction="lower", arm_names=["right"], gripper_control_idx={"right":[0,1]},
                            finger_links={"right":[SimpleNamespace(body_name=f) for f in ("a","b")]})
    assert contact_grip(robot, {"a", "b"}) == {"right":True}
    assert contact_grip(robot, {"a"}) == {"right":False}
    robot.get_joint_positions = lambda: torch.zeros(2)
    assert contact_grip(robot, {"a", "b"}) == {"right":False}


@pytest.mark.parametrize("primitive", ["look", "navigate_to", "grasp", "release", "toggle_on"])
def test_public_dispatch_requires_motor_even_without_a_scene(primitive, monkeypatch):
    backend = SimpleNamespace(arm_executor="astra", astra_sensor_motor=True)
    motor = Mock(return_value={"implementation":"astra_physical_sensor_motor"})
    monkeypatch.setattr(arm_control, "execute_arm_action", motor)
    target = {"image_ref":"rgb", "point":[.5,.4]} if primitive != "look" else None
    assert RGBBackend._execute_visual(backend, primitive, target, 200) == motor.return_value
    motor.assert_called_once_with(backend, primitive, target, 200, {})

def test_sensor_schema_and_executor_agree_on_zero_tick_decisions():
    from jsonschema import Draft202012Validator
    from manipulation_agent.clients.astra_arm import MAX_COMMAND_TICKS, SENSOR_MOTOR_SCHEMA, unpack_sensor_command
    from manipulation_agent.executors.arm_control import validate_command

    schema = Draft202012Validator(SENSOR_MOTOR_SCHEMA)
    move = {"decision": "move", "base_delta": {"forward_m": 0, "left_m": 0, "yaw_rad": 1.2},
            "targets": [], "wrist_poses": [], "ticks": 0}
    for ticks in (0, 1, MAX_COMMAND_TICKS, MAX_COMMAND_TICKS + 1):
        item = {"command": {**move, "ticks": ticks}}
        assert schema.is_valid(item) == (1 <= ticks <= MAX_COMMAND_TICKS)
        if schema.is_valid(item):
            validate_command(unpack_sensor_command(item), {}, whole_body=True, native_ik=True)
    for name in ("done", "blocked"):
        item = {"command": {name: {}}}
        assert schema.is_valid(item)
        assert not schema.is_valid({"command": {name: {"ticks": 2}}})
        validate_command(unpack_sensor_command(item), {}, whole_body=True, native_ik=True)
    query = {"command": {"probe_depth": {"image_ref": "head", "point": [.4, .6]}}}
    assert schema.is_valid(query) and unpack_sensor_command(query)["decision"] == "probe_depth"
