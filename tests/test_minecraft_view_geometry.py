import math

import pytest

from manipulation_agent.executors.minecraft import view_geometry as vg


def test_forward_matches_minecraft_yaw_convention():
    assert vg.forward(0, 0) == pytest.approx((0, 0, 1))          # yaw 0 faces south (+Z)
    assert vg.forward(90, 0) == pytest.approx((-1, 0, 0))        # yaw 90 faces west (-X)
    assert vg.forward(-90, 0) == pytest.approx((1, 0, 0))
    assert vg.forward(0, 90) == pytest.approx((0, -1, 0), abs=1e-9)  # pitch 90 looks straight down


def test_centre_pixel_is_the_view_direction():
    w, h = 960, 540
    d = vg.pixel_direction(w / 2 - 0.5, h / 2 - 0.5, w, h, 37.0, 12.0)
    assert d == pytest.approx(vg.forward(37.0, 12.0))
    assert vg.aim_delta(w / 2 - 0.5, h / 2 - 0.5, w, h, 37.0, 12.0) == pytest.approx((0.0, 0.0), abs=1e-9)


def test_top_edge_is_half_the_vertical_fov_up():
    w, h = 960, 540
    dpitch, dyaw = vg.aim_delta(w / 2 - 0.5, -0.5, w, h, 0.0, 0.0, vfov=70.0)
    assert dpitch == pytest.approx(-35.0)
    assert dyaw == pytest.approx(0.0, abs=1e-9)


def test_right_side_turns_right_positive_yaw():
    dpitch, dyaw = vg.aim_delta(900, 269.5, 960, 540, 0.0, 0.0)   # 269.5 = the centre row
    assert dyaw > 0
    assert abs(dpitch) < 1e-6


@pytest.mark.parametrize("yaw,pitch", [(0, 0), (123, -20), (-170, 45), (89, 80)])
def test_project_inverts_pixel_direction(yaw, pitch):
    w, h = 960, 540
    eye = (3.2, 70.0, -5.1)
    for u, v in [(10, 20), (480, 270), (900, 500)]:
        d = vg.pixel_direction(u, v, w, h, yaw, pitch)
        point = tuple(eye[i] + 7.0 * d[i] for i in range(3))
        assert vg.project(point, eye, yaw, pitch, w, h) == pytest.approx((u, v), abs=1e-6)


def test_aim_delta_puts_pixel_on_crosshair():
    w, h = 960, 540
    yaw, pitch = 30.0, 10.0
    u, v = 700, 120
    target = vg.pixel_direction(u, v, w, h, yaw, pitch)
    dpitch, dyaw = vg.aim_delta(u, v, w, h, yaw, pitch)
    assert vg.forward(yaw + dyaw, pitch + dpitch) == pytest.approx(target)


def test_yaw_wraps_across_south():
    assert vg.wrap_degrees(190) == pytest.approx(-170)
    assert vg.yaw_towards((0, 0, 0), (0, 0, -5)) == pytest.approx(-180)
    assert vg.yaw_towards((0, 0, 0), (5, 0, 0)) == pytest.approx(-90)
    assert math.isclose(vg.yaw_towards((0, 0, 0), (-5, 0, 0)), 90)
