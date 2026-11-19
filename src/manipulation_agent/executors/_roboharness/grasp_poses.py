"""RoboHarness V2 grasp-pose sampler, with axial offsets supplied by the host robot."""

from __future__ import annotations
import math
from typing import Any, Dict, List, Optional
import numpy as np

def mat_to_quat_xyzw(rotation: np.ndarray) -> np.ndarray:
    m = np.asarray(rotation, dtype=np.float64).reshape(3, 3)
    trace = float(np.trace(m))
    if trace > 0.0:
        scale = 2.0 * math.sqrt(trace + 1.0)
        quat = np.array(
            [
                (m[2, 1] - m[1, 2]) / scale,
                (m[0, 2] - m[2, 0]) / scale,
                (m[1, 0] - m[0, 1]) / scale,
                0.25 * scale,
            ],
            dtype=np.float64,
        )
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        scale = 2.0 * math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2])
        quat = np.array(
            [
                0.25 * scale,
                (m[0, 1] + m[1, 0]) / scale,
                (m[0, 2] + m[2, 0]) / scale,
                (m[2, 1] - m[1, 2]) / scale,
            ],
            dtype=np.float64,
        )
    elif m[1, 1] > m[2, 2]:
        scale = 2.0 * math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2])
        quat = np.array(
            [
                (m[0, 1] + m[1, 0]) / scale,
                0.25 * scale,
                (m[1, 2] + m[2, 1]) / scale,
                (m[0, 2] - m[2, 0]) / scale,
            ],
            dtype=np.float64,
        )
    else:
        scale = 2.0 * math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1])
        quat = np.array(
            [
                (m[0, 2] + m[2, 0]) / scale,
                (m[1, 2] + m[2, 1]) / scale,
                0.25 * scale,
                (m[1, 0] - m[0, 1]) / scale,
            ],
            dtype=np.float64,
        )
    return quat / max(float(np.linalg.norm(quat)), 1e-12)


def eef_frame_from_approach_roll(
    approach: np.ndarray,
    roll: float,
    ref_y: Optional[np.ndarray] = None,
) -> np.ndarray:
    z = np.asarray(approach, dtype=np.float64).reshape(3)
    z /= np.linalg.norm(z) + 1e-9
    up = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    if ref_y is not None:
        y0 = np.asarray(ref_y, dtype=np.float64).reshape(3)
        y0 = y0 - np.dot(y0, z) * z
    else:
        y0 = np.cross(z, up)
        if np.linalg.norm(y0) < 1e-3:
            y0 = np.cross(z, np.array([1.0, 0.0, 0.0]))
    y0 /= np.linalg.norm(y0) + 1e-9
    x0 = np.cross(y0, z)
    cosine, sine = math.cos(roll), math.sin(roll)
    x = cosine * x0 + sine * y0
    y = -sine * x0 + cosine * y0
    return np.column_stack([x, y, z])


def icosa_face_normals() -> np.ndarray:
    phi = (1.0 + 5.0 ** 0.5) / 2.0
    b, c = 1.0 / phi, phi
    vertices = []
    for sx in (1.0, -1.0):
        for sy in (1.0, -1.0):
            for sz in (1.0, -1.0):
                vertices.append((sx, sy, sz))
    for sy in (1.0, -1.0):
        for sz in (1.0, -1.0):
            vertices.append((0.0, sy * b, sz * c))
    for sx in (1.0, -1.0):
        for sz in (1.0, -1.0):
            vertices.append((sx * b, sz * c, 0.0))
    for sx in (1.0, -1.0):
        for sz in (1.0, -1.0):
            vertices.append((sx * c, 0.0, sz * b))
    result = np.asarray(vertices, dtype=np.float64)
    result /= np.linalg.norm(result, axis=1, keepdims=True) + 1e-12
    return result


def generate_rgbd_filter_poses(
    anchors: np.ndarray,
    *,
    axial_z_m: np.ndarray,
    n_roll: int = 8,
) -> List[Dict[str, Any]]:
    """Generate 20 approach x 8 roll x 7 axial placements per anchor."""
    normals = icosa_face_normals()
    rolls = 2.0 * np.pi * np.arange(int(n_roll), dtype=np.float64) / float(n_roll)
    poses: List[Dict[str, Any]] = []
    for pi, anchor in enumerate(np.asarray(anchors, dtype=np.float64).reshape(-1, 3)):
        for ni, normal in enumerate(normals):
            approach = -normal
            for ri, roll in enumerate(rolls):
                rotation = eef_frame_from_approach_roll(approach, float(roll))
                quat = mat_to_quat_xyzw(rotation)
                for ai, axial_z in enumerate(np.asarray(axial_z_m, dtype=np.float64)):
                    anchor_local = np.asarray([0.0, 0.0, axial_z], dtype=np.float64)
                    eef_pos = anchor - rotation @ anchor_local
                    poses.append(
                        {
                            "pi": int(pi),
                            "ni": int(ni),
                            "ri": int(ri),
                            "ai": int(ai),
                            "axial_point": f"p{ai + 1}",
                            "axial_z_m": float(axial_z),
                            "anchor_local": anchor_local,
                            "anchor": anchor.copy(),
                            "eef_pos": eef_pos,
                            "R": rotation,
                            "quat": quat.copy(),
                        }
                    )
    return poses
