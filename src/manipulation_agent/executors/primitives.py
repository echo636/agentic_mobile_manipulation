"""Robot action primitives, distinct from agent workflow skills in skills/."""
PRIMITIVES = ("navigate_to", "grasp", "attach", "hang", "place_inside", "place_on_top", "place_under", "place_next_to",
              "open", "close", "toggle_on", "toggle_off", "release", "wait",
              "wipe", "sweep", "vacuum", "spray", "spread", "soak", "cut", "pour", "scoop", "fold")

HELD_TARGET_PRIMITIVES = ("open", "close", "toggle_on", "toggle_off")
HELD_TARGET_DESCRIPTION = (
    f"For {', '.join(HELD_TARGET_PRIMITIVES)}, target=null selects the item in the sole occupied gripper."
)
