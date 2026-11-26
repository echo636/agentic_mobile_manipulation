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


def base(x=0, y=0, yaw=0):
    return {"position_odom_m": [x, y, 0.],
            "quaternion_odom_xyzw": [0., 0., math.sin(yaw/2), math.cos(yaw/2)]}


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
