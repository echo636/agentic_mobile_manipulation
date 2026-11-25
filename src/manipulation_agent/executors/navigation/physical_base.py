"""Follow native map waypoints with R1 Pro's planar joint drives."""
import json
import math

from ...contracts import SkillError
from ...runtime.robot_clock import angle, simplify, yaw_of_xyzw
from ..arm_control import base_move_duration


def base_pose(robot):
    position, quaternion = robot.get_position_orientation()
    return position[:2].tolist(), yaw_of_xyzw(quaternion)


def drive_base_path(backend, points, end_yaw, max_steps):
    """Read world odometry after each native action, including partially executed commands."""
    backend.deadline.check()
    start_step = backend.steps
    xy, yaw = base_pose(backend.robot)
    # Remove redundant straight grid edges while preserving the actual bends.
    waypoints = simplify(points, tolerance=1e-6)
    distance = turn = 0.
    dt = backend.og.sim.get_sim_step_dt()
    xy_tolerance = .15 * backend.env.scene.trav_map.map_resolution
    yaw_tolerance = math.radians(1)
    planned = sum(math.dist(a, b) for a, b in zip(points, points[1:]))
    with (backend.output / 'base_motion.jsonl').open('a') as trace:
        def log(event, **fields):
            row = dict(event=event, follower='native_planar_drive', env_step=backend.steps,
                       start_step=start_step, actual_xy=xy, actual_yaw_rad=yaw,
                       parent_request_id=getattr(backend, '_active_request_id', None),
                       audience='executor_private', **fields)
            trace.write(json.dumps(row) + '\n')

        def sample():
            nonlocal xy, yaw, distance, turn
            measured, heading = base_pose(backend.robot)
            step_distance = math.dist(xy, measured)
            distance += step_distance
            turn += abs(angle(heading - yaw))
            backend.navigation_distance += step_distance
            xy, yaw = measured, heading
            log('tick', waypoint=index)

        log('start', planned_route_distance_m=planned, goal_xy=points[-1], goal_yaw_rad=end_yaw)
        try:
            for index, goal in enumerate(waypoints):
                heading = end_yaw if index == len(waypoints) - 1 else None
                best_error = math.inf
                while True:
                    dx, dy = goal[0] - xy[0], goal[1] - xy[1]
                    error = math.hypot(dx, dy)
                    dyaw = angle(heading - yaw) if heading is not None else 0.
                    if error <= xy_tolerance and abs(dyaw) <= yaw_tolerance:
                        break
                    remaining = max_steps - (backend.steps - start_step)
                    if remaining < 1:
                        raise SkillError('action_timeout', 'No steps left for the physical base motion')
                    # Compare progress between drive commands, in metres of linear
                    # or equivalent angular travel. Bound the open-loop horizon.
                    residual = error + .35 * abs(dyaw)
                    if residual >= best_error - .0005:
                        raise SkillError('navigation_stalled', 'Base drive made no progress toward the waypoint')
                    best_error = residual
                    scale = min(1., .4 / error) if error else 1.
                    c, s = math.cos(yaw), math.sin(yaw)
                    relative = dict(forward_m=scale * (c * dx + s * dy),
                                    left_m=scale * (-s * dx + c * dy),
                                    yaw_rad=max(-.5, min(.5, dyaw)))
                    duration = base_move_duration((0., 0., 0.), (scale * dx, scale * dy, relative['yaw_rad']), 0.)
                    ticks = min(remaining, max(1, math.ceil(duration / dt)))
                    backend.joint_arm.move(dict(targets=[], base_delta=relative, ticks=ticks),
                                           after_base_step=sample)
        except SkillError as exc:
            exc.changed |= backend.steps > start_step
            log('failed', error_code=exc.code, measured_distance_m=distance, measured_turn_rad=turn)
            raise
        log('completed', measured_distance_m=distance, measured_turn_rad=turn)
    return dict(steps=backend.steps-start_step, motion_steps=backend.steps-start_step,
                motor='native_planar_drive', nav_status='reached', actual_path_distance_m=distance,
                actual_turn_rad=turn, planned_route_distance_m=planned,
                distance_measure='world odometry at each native control step',
                continuous_motion_simulated=True, physical_controller=True)
