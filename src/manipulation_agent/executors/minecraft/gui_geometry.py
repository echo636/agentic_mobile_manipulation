"""Screen geometry of the vanilla HUD (pure math): which hotbar slot a screenshot pixel is on.

Vanilla 1.21.1 draws the hotbar texture (182 x 22 GUI units) centred at the bottom of the scaled GUI:
left = guiWidth / 2 - 91, top = guiHeight - 22; slot i spans 20 units starting at left + 1 + 20 i.
The scaled GUI size is the framebuffer size divided by the effective GUI scale, rounded up.
"""
from __future__ import annotations

import math
from typing import Optional

HOTBAR_WIDTH = 182
HOTBAR_HEIGHT = 22
SLOT_PITCH = 20


def gui_size(width: int, height: int, gui_scale: int):
    return math.ceil(width / gui_scale), math.ceil(height / gui_scale)


def hotbar_slot_at(u: float, v: float, width: int, height: int, gui_scale: int) -> Optional[int]:
    """0-based hotbar slot under screenshot pixel (u, v), or None if the pixel is not on the hotbar."""
    if gui_scale < 1:
        raise ValueError("gui_scale must be positive")
    gw, gh = gui_size(width, height, gui_scale)
    left, top = gw // 2 - HOTBAR_WIDTH // 2, gh - HOTBAR_HEIGHT
    gx, gy = (u + 0.5) / gui_scale, (v + 0.5) / gui_scale
    if not (top <= gy < gh and left <= gx < left + HOTBAR_WIDTH):
        return None
    return min(8, max(0, int((gx - left - 1) // SLOT_PITCH)))


def hotbar_slot_centre(slot: int, width: int, height: int, gui_scale: int):
    """Screenshot pixel at the centre of a 0-based hotbar slot (tests and probes)."""
    gw, gh = gui_size(width, height, gui_scale)
    left, top = gw // 2 - HOTBAR_WIDTH // 2, gh - HOTBAR_HEIGHT
    gx, gy = left + 1 + SLOT_PITCH * slot + SLOT_PITCH / 2, top + HOTBAR_HEIGHT / 2
    return gx * gui_scale - 0.5, gy * gui_scale - 0.5
