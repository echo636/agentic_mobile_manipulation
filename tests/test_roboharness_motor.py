from types import SimpleNamespace

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from manipulation_agent.clients.astra_arm import ROBOHARNESS_SCHEMA, unpack_roboharness_command
from manipulation_agent.executors.roboharness_grasp import ArmChain


def test_workspace_schema_and_move_discrimination():
    variants = ROBOHARNESS_SCHEMA["properties"]["command"]["anyOf"]
    assert len({next(iter(v["properties"])) for v in variants}) == len(variants)
    assert unpack_roboharness_command({"command": {"plan_grasp": {"hand": "right", "label": "rim", "inset_m": 0}}}) == {
        "decision": "plan_grasp", "hand": "right", "label": "rim", "inset_m": 0}
    assert unpack_roboharness_command({"command": {"decision": "done"}}) == {"decision": "done"}


def test_stock_fk_and_pose_ik_agree_with_numeric_twist():
    links = np.tile(np.eye(4), (7, 1, 1))
    links[:, :3, 3] = [[0,0,.3], [0,.1,0], [.18,0,0], [0,0,.11], [.16,0,0], [0,.07,0], [.09,0,0]]
    axes = np.eye(3)[[1, 0, 2, 1, 2, 1, 2]]
    chain = ArmChain(range(7), np.zeros(7), np.array([[-2.]*7,[2.]*7]), axes, links, np.eye(4), np.zeros((2, 3)))
    q = np.array([.1, .2, -.1, .4, -.3, .1, -.2])
    goal, jac = chain.forward(q)
    for i in range(7):
        moved, _ = chain.forward(q + np.eye(7)[i]*1e-6)
        angular = Rotation.from_matrix(moved[:3, :3] @ goal[:3, :3].T).as_rotvec()/1e-6
        assert np.allclose(np.r_[(moved[:3,3]-goal[:3,3])/1e-6, angular], jac[:,i], atol=1e-5)
    solution = chain.solve(goal[:3,3], goal[:3,:3], chain.q0)
    assert solution is not None
    assert np.allclose(chain.forward(solution)[0], goal, atol=.015)


def test_tracking_uses_current_depth_and_pixel_centres_after_handoff():
    pytest.importorskip("cv2")
    from manipulation_agent.executors.roboharness_motor import RoboHarnessMotor
    robot = SimpleNamespace(get_position_orientation=lambda: ([0,0,0],[0,0,0,1]))
    rng = np.random.default_rng(73)
    raw = {"width": 64, "height": 64, "rgb": rng.integers(10,240,(64,64,3),dtype=np.uint8),
           "depth_linear": SimpleNamespace(numpy=lambda: np.ones((64,64), dtype=np.float32)), "intrinsic": np.array([[32,0,32],[0,32,32],[0,0,1]]),
           "position": [0,0,0], "orientation": [0,0,0,1]}
    b = SimpleNamespace(current_frames={"frame1": raw}, arm_images=[{"view":"front","image_ref":"frame1"}],
        robot=robot, capture_index=1, steps=1, og=SimpleNamespace(sim=SimpleNamespace(get_sim_step_dt=lambda: 1/30)))
    motor = RoboHarnessMotor(SimpleNamespace(backend=b,parameters=SimpleNamespace(odom_origin=robot.get_position_orientation())))
    motor.mark("point", "frame1", [.5,.5])
    first = motor.points()["point"]
    assert np.allclose(first["position_base_m"], [0,0,-1])
    b.arm_images = [{"view":"front","image_ref":"frame2"}]
    b.current_frames = {"frame2": raw}
    b.capture_index += 1
    motor.update(b.arm_images)
    assert motor.points()["point"]["capture"] == 2
    with pytest.raises(ValueError, match="current capture"):
        motor.mark("point", "frame1", [.5,.5])
    assert motor.points()["point"]["status"] == "observed"
    motor.plan = {"plan_id":"old", "step":0, "capture":1}
    with pytest.raises(ValueError, match="expired"):
        motor.execute("old", 1000)


def test_plan_commands_only_the_selected_arm_and_stops_on_waypoint_error(monkeypatch):
    pytest.importorskip("cv2")
    from manipulation_agent.executors.roboharness_motor import RoboHarnessMotor

    names = ("right_shoulder", "right_elbow")
    q = np.array([0., 0.])
    robot = SimpleNamespace(arm_control_idx={"right": [0, 1]}, get_joint_positions=lambda: q.copy(),
                            get_position_orientation=lambda: ([0., 0., 0.], [0., 0., 0., 1.]),
                            get_relative_eef_pose=lambda side: ([0., 0., 0.], [0., 0., 0., 1.]))
    backend = SimpleNamespace(steps=1, capture_index=2, robot=robot)
    commands = []

    def move(command):
        commands.append(command)
        backend.steps += command["ticks"]
        for t in command["targets"]:
            q[names.index(t["joint"])] = t["position"]

    motor = RoboHarnessMotor(SimpleNamespace(backend=backend, move=move, parameters=SimpleNamespace(
        hands_holding=lambda: {"left": True, "right": False})))
    monkeypatch.setattr(ArmChain, "measure", lambda arm, side: SimpleNamespace(q0=q, solve=lambda *args: None))
    motor.plan = dict(plan_id="a", step=1, capture=2, hand="right", names=names, pre_q=[1.2, .8],
                      final_q=[1.5,.85], pre_eef_base_m=[.5, 0., 0.], eef_base_m=[.6, 0., 0.],
                      eef_quaternion_base_xyzw=[0., 0., 0., 1.])
    result = motor.execute("a", 1000)
    assert not result["reached"] and len(result["waypoint_measurements"]) == 1
    assert result["waypoint_measurements"][0]["eef_error_m"] == .5
    assert np.allclose(q, [1.2,.8]) and motor.plan is None
    assert {entry["joint"] for c in commands for entry in c["targets"]} == set(names)
    assert all(0 < c["ticks"] <= 30 for c in commands)


def test_waypoints_follow_the_clicked_surface_when_the_trunk_and_base_settle(monkeypatch):
    pytest.importorskip("cv2")
    from manipulation_agent.executors.roboharness_motor import RoboHarnessMotor

    sim = SimpleNamespace(steps=0, capture_index=1, joint=.1, base=0., shoulder=0.)
    identity = [0., 0., 0., 1.]
    sim.robot = SimpleNamespace(arm_control_idx={"left": [0]}, get_joint_positions=lambda: np.array([sim.joint]),
                                get_position_orientation=lambda: ([sim.base, 0., 0.], identity),
                                get_relative_eef_pose=lambda side: ([sim.shoulder + sim.joint, 0., 0.], identity))

    def move(command):
        for t in command["targets"]:
            assert t["joint"] == "left_arm_joint"
            sim.joint = t["position"]
        sim.steps += command["ticks"]
        sim.base, sim.shoulder = .04, .05

    def measure(arm, side):
        return SimpleNamespace(q0=np.array([sim.joint]),
                               solve=lambda position, rotation, q0: np.array([position[0] - sim.shoulder]))

    monkeypatch.setattr(ArmChain, "measure", measure)
    arm = SimpleNamespace(backend=sim, move=move, parameters=SimpleNamespace(hands_holding=lambda: {"left": False}))
    motor = RoboHarnessMotor(arm)
    motor.plan = dict(plan_id="b", step=0, capture=1, hand="left", names=["left_arm_joint"], pre_q=[.3],
                      final_q=[.375], pre_eef_base_m=[.3, 0., 0.], eef_base_m=[.375, 0., 0.],
                      eef_quaternion_base_xyzw=identity)
    report = motor.execute("b", 1000)
    assert report["reached"] and len(report["waypoint_measurements"]) == 2
    assert sim.base + sim.shoulder + sim.joint == pytest.approx(.375)
    assert all(m["corrections"][0]["eef_error_m"] == pytest.approx(.09) for m in report["waypoint_measurements"])
