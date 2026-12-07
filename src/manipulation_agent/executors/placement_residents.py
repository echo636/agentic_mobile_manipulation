"""Protect the items already inside a container during a new release."""
import math


def _tilt(quaternion):
    x, y, _, _ = quaternion
    return math.degrees(math.acos(max(-1., min(1., 1. - 2. * (float(x)**2 + float(y)**2)))))


def snapshot(residents):
    saved = []
    for obj, _, _ in residents:
        position, orientation = obj.get_position_orientation()
        saved.append((obj, tuple(float(v) for v in position), _tilt(orientation)))
    return saved


def displaced(target, saved):
    from omnigibson.object_states import Inside
    failures = []
    for obj, previous, tilt in saved:
        position, orientation = obj.get_position_orientation()
        distance = math.dist(previous, tuple(float(v) for v in position))
        tilt_change = abs(_tilt(orientation) - tilt)
        inside = bool(obj.states[Inside].get_value(target))
        if not inside or distance > .12 or tilt_change > 45.:
            failures.append(dict(name=obj.name, inside=inside, displacement_m=distance,
                                 tilt_change_degrees=tilt_change))
    return failures
