"""Report persistent similarity of the robot's own four camera views during navigation."""
import numpy as np

from .action_evidence import load_rgb, signature

VIEWS = {"front", "back", "left", "right"}


def panorama(frames):
    return {frame["view"]: signature(load_rgb(frame)) for frame in frames}


def similar_panorama(before, after, threshold=8):
    if before.keys() != VIEWS or after.keys() != VIEWS:
        return False
    # Flat walls provide little evidence. Require spatial contrast in multiple cameras.
    if sum(max(v) - min(v) >= 32 for v in before.values()) < 2:
        return False
    # Navigation can turn the base even when it stays put. Align all cameras
    # with the same horizontal shift; independent best matches would hide parallax.
    order = ("front", "right", "back", "left")
    left = np.asarray([before[v] for v in order], dtype=np.int16).reshape(4, 16, 16)
    right = np.asarray([after[v] for v in order], dtype=np.int16).reshape(4, 16, 16)
    for shift in (0, 1, -1, 2, -2, 3, -3, 4, -4):
        start = max(0, shift)
        end = min(16, 16 + shift)
        residual = np.abs(left[:, :, start:end] - right[:, :, start-shift:end-shift])
        if residual.mean(axis=(1, 2)).max() <= threshold:
            return True
    return False


def update_progress(state, primitive, view, before, after, revision):
    """An intervening door request can leave the approach unchanged; a new view ends it."""
    if primitive not in {"navigate_to", "open", "close", "look"}:
        return None
    if primitive != "navigate_to":
        return state if state and similar_panorama(before, after) else None
    if view not in VIEWS or not similar_panorama(before, after, threshold=22):
        return None
    # Compare to the starts of recent attempts as well as the last one. This
    # catches alternating views when fine adjustments keep returning to one spot.
    recent = (state or {}).get("recent", [])[-5:] + [{"before": before, "view": view, "step": revision}]
    for index, entry in enumerate(recent[:-1]):
        if similar_panorama(entry["before"], after):
            attempts = recent[index:]
            return {"recent": recent, "first": entry["step"], "attempts": len(attempts),
                    "views": sorted({x["view"] for x in attempts})}
    return {"recent": recent, "attempts": 0}

def public_progress(state):
    if not state or state["attempts"] < 2:
        return None
    return {
        "source": "four_camera_rgb",
        "navigation_attempts": state["attempts"],
        "since_action": state["first"],
        "selected_views": state["views"],
        "observation": "The four current views resemble those before this sequence of navigation requests, allowing for camera turning. Check whether the intended passage or approach is visible from a new side.",
        "next_decision": "If you still need to pass through, choose a different approach visible in the other views or retrace a previously traversed route. Carry the unsuccessful approach into the plan when resuming this work.",
    }
