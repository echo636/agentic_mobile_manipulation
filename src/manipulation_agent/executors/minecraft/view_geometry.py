"""Pixel <-> view-direction geometry of the Minecraft first-person camera (pure math, no game import).

Minecraft conventions: yaw 0 faces +Z (south) and grows clockwise seen from above (90 faces -X, -90 faces +X);
pitch is positive when looking down and is clamped to [-90, 90]; the FOV option is the VERTICAL field of view in
degrees (GameRenderer builds a standard perspective matrix from it). The eye is 1.62 blocks above the feet.

The executor uses this the way a player uses the mouse: to turn the crosshair onto the pixel the agent pointed at.
It never reads what lies behind that pixel from here; the game's own crosshair ray decides that.
"""
from __future__ import annotations

import math
from typing import Sequence, Tuple

EYE_HEIGHT = 1.62
DEFAULT_VFOV = 70.0

Vec = Tuple[float, float, float]


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(v: Sequence[float]) -> Vec:
    n = math.sqrt(sum(c * c for c in v))
    if n == 0.0:
        raise ValueError("zero vector")
    return (v[0] / n, v[1] / n, v[2] / n)


def wrap_degrees(angle: float) -> float:
    """Wrap to [-180, 180)."""
    return (angle + 180.0) % 360.0 - 180.0


def forward(yaw: float, pitch: float) -> Vec:
    """Unit view direction for a yaw/pitch in degrees."""
    y, p = math.radians(yaw), math.radians(pitch)
    return (-math.sin(y) * math.cos(p), -math.sin(p), math.cos(y) * math.cos(p))


def camera_basis(yaw: float, pitch: float) -> Tuple[Vec, Vec, Vec]:
    """(forward, right, up) unit vectors of the camera."""
    f = forward(yaw, pitch)
    y = math.radians(yaw)
    r = (-math.cos(y), 0.0, -math.sin(y))
    u = _cross(r, f)
    return f, r, _unit(u)


def focal_pixels(height: int, vfov: float = DEFAULT_VFOV) -> float:
    return (height / 2.0) / math.tan(math.radians(vfov) / 2.0)


def pixel_direction(u: float, v: float, width: int, height: int, yaw: float, pitch: float,
                    vfov: float = DEFAULT_VFOV) -> Vec:
    """World-space unit ray through pixel (u, v) (origin top-left, u right, v down; pixel centres at +0.5)."""
    f_px = focal_pixels(height, vfov)
    x = (u + 0.5 - width / 2.0) / f_px
    y = -(v + 0.5 - height / 2.0) / f_px
    fwd, right, up = camera_basis(yaw, pitch)
    return _unit(tuple(fwd[i] + x * right[i] + y * up[i] for i in range(3)))


def direction_angles(direction: Sequence[float]) -> Tuple[float, float]:
    """(yaw, pitch) in degrees that look along a direction."""
    dx, dy, dz = _unit(direction)
    yaw = math.degrees(math.atan2(-dx, dz))
    pitch = math.degrees(-math.asin(max(-1.0, min(1.0, dy))))
    return wrap_degrees(yaw), pitch


def aim_delta(u: float, v: float, width: int, height: int, yaw: float, pitch: float,
              vfov: float = DEFAULT_VFOV) -> Tuple[float, float]:
    """(delta_pitch, delta_yaw) in degrees that bring the crosshair onto pixel (u, v)."""
    new_yaw, new_pitch = direction_angles(pixel_direction(u, v, width, height, yaw, pitch, vfov))
    return new_pitch - pitch, wrap_degrees(new_yaw - yaw)


def project(point: Sequence[float], eye: Sequence[float], yaw: float, pitch: float, width: int, height: int,
            vfov: float = DEFAULT_VFOV):
    """Pixel (u, v) where a world point appears, or None if it is behind the camera."""
    fwd, right, up = camera_basis(yaw, pitch)
    d = tuple(point[i] - eye[i] for i in range(3))
    depth = sum(d[i] * fwd[i] for i in range(3))
    if depth <= 1e-6:
        return None
    f_px = focal_pixels(height, vfov)
    x = sum(d[i] * right[i] for i in range(3)) / depth
    y = sum(d[i] * up[i] for i in range(3)) / depth
    return (x * f_px + width / 2.0 - 0.5, -y * f_px + height / 2.0 - 0.5)


def yaw_towards(src: Sequence[float], dst: Sequence[float]) -> float:
    """Yaw in degrees that faces from src to dst horizontally."""
    return wrap_degrees(math.degrees(math.atan2(-(dst[0] - src[0]), dst[2] - src[2])))
