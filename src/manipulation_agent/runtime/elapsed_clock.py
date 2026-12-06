"""Public stopwatch reading, in benchmark robot seconds (when available)."""
import math


def elapsed_seconds(value):
    if type(value) in (float, int) and math.isfinite(value) and value >= 0:
        return round(value, 1)
    return None
