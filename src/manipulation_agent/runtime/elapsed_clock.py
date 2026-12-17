"""Public stopwatch reading, in benchmark robot seconds (when available)."""
import math


CLOCK_DECIMALS = 1
CLOCK_UNITS_PER_SECOND = 10 ** CLOCK_DECIMALS


def elapsed_seconds(value):
    if type(value) in (float, int) and math.isfinite(value) and value >= 0:
        return round(value, CLOCK_DECIMALS)
    return None


def elapsed_interval(start, current):
    """Bounds on elapsed time between two rounded public readings.

    Each endpoint has at most half a tick of error. Work in ticks so that a
    difference of e.g. 240.1 is never rounded down across a whole-second
    boundary by binary subtraction. A monotone clock cannot go below zero.
    """
    units = CLOCK_UNITS_PER_SECOND
    delta = round(current * units) - round(start * units)
    if delta < 0:
        raise ValueError('The public clock moved backwards')
    return max(0, delta - 1) / units, (delta + 1) / units
