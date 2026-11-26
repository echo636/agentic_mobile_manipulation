"""Build R1 Pro actions for native absolute-pose arm IK and planar joint drives."""
import math


def measured_pose(robot, hand):
    import torch
    import omnigibson.utils.transform_utils as T
    position, quaternion = robot.get_relative_eef_pose(hand)
    return torch.cat((position, T.quat2axisangle(quaternion)))


def smooth_wrist_reference(start, goal, ticks):
    """Base-frame translation and shortest-arc rotation over one controller move."""
    import numpy as np
    from scipy.spatial.transform import Rotation, Slerp

    poses = np.stack([start.detach().cpu().numpy(), goal.detach().cpu().numpy()])
    phase = np.arange(1, ticks + 1, dtype=float) / ticks
    weight = phase * phase * (3. - 2. * phase)
    positions = poses[0, :3] + weight[:, None] * (poses[1, :3] - poses[0, :3])
    rotations = Slerp([0., 1.], Rotation.from_rotvec(poses[:, 3:]))(weight)
    references = goal.new_tensor(np.column_stack([positions, rotations.as_rotvec()]))
    references[-1] = goal
    return references


class NativeWristIK:
    def __init__(self, robot):
        from omnigibson.controllers import ControllerView
        self.robot = robot
        self.goals = {}
        for hand in robot.arm_names:
            group, _ = robot.controllers['arm_' + hand]
            if (ControllerView.get_controller_type_str(group) != 'InverseKinematicsController'
                    or ControllerView.get_mode(group) != 'absolute_pose'
                    or ControllerView.get_command_dim(group) != 6):
                raise ValueError('Expected native absolute-pose IK for ' + hand)
            self.goals[hand] = measured_pose(robot, hand)
        self.rest_poses = {hand: pose.clone() for hand, pose in self.goals.items()}

    def action(self, q, goals):
        import omnigibson.utils.transform_utils as T
        robot = self.robot
        idx = robot.controller_action_idx
        action = q.new_zeros(robot.action_dim)
        action[idx['trunk']] = q[robot.trunk_control_idx]
        for hand, target in goals.items():
            action[idx['arm_' + hand]] = target
            action[idx['gripper_' + hand]] = q[robot.gripper_control_idx[hand]]
        # Same root-to-body conversion as native Robot.q_to_action for the holonomic drive.
        base = robot.get_joint_positions()[robot.base_idx]
        desired = q[robot.base_control_idx]
        delta = base.new_zeros(3)
        delta[:2] = desired[:2] - base[:2]
        local = T.euler_intrinsic2mat(base[3:6]).T @ delta
        yaw = float(desired[2] - base[5])
        action[idx['base']] = q.new_tensor([float(local[0]), 0., math.atan2(math.sin(yaw), math.cos(yaw))])
        return action

    def feedback(self):
        import omnigibson.utils.transform_utils as T
        result = {}
        for hand, goal in self.goals.items():
            position, quaternion = self.robot.get_relative_eef_pose(hand)
            target_quat = T.axisangle2quat(goal[3:])
            alignment = (target_quat @ quaternion).abs().clamp(0, 1)
            result[hand] = {'position_error_m': float((goal[:3] - position).norm()),
                            'angle_error_rad': 2 * math.acos(float(alignment))}
        return result
