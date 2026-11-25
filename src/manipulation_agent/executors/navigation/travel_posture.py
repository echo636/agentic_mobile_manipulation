"""Physical transition from a manipulation pose to an R1 Pro driving pose."""
import math
import json

from ...contracts import SkillError
from ..arm_control import smoothstep
from ..native_wrist_ik import measured_pose
from .movable_obstacles import loose_objects


class TravelPosture:
    def __init__(self, backend):
        self.backend = backend
        self.robot = backend.robot
        self.arm = backend.joint_arm
        self.loads = {hand: obj for hand, obj in self.robot._ag_obj_in_hand.items()
                      if obj is not None and self.robot._ag_release_counter[hand] is None}
        base_z = float(self.robot.get_position_orientation()[0][2])
        self.floor = min(backend.env.scene.trav_map.floor_heights, key=lambda z: abs(z-base_z))
        # Query robot links specifically. A carried container's normal contacts
        # with its contents aren't collisions between the robot and the room.
        self.movable_links = {link.prim_path: obj for obj in loose_objects(backend)
                              for link in obj.links.values()}
        self.initial_contacts = {obj: obj.get_position_orientation()[0].clone()
                                 for obj in self._movable_contacts()}

    def _movable_contacts(self):
        from omnigibson.utils.usd_utils import RigidContactAPI
        pairs = RigidContactAPI.get_contact_pairs(self.robot.scene.idx, [self.robot], None, current_only=False)
        return {self.movable_links[other] for _, other in pairs if other in self.movable_links}

    def record(self, state, **fields):
        with (self.backend.output/'travel_posture.jsonl').open('a') as out:
            out.write(json.dumps(dict(state=state, env_step=self.backend.steps, **fields))+'\n')

    def check_transport(self):
        orientation = self.robot.get_position_orientation()[1]
        up_z = 1. - 2. * (float(orientation[0]) ** 2 + float(orientation[1]) ** 2)
        if up_z < math.cos(math.radians(12.)):
            self.record('unstable', base_tilt_deg=math.degrees(math.acos(max(-1., up_z))))
            raise SkillError('navigation_unstable', 'Base is tilting; drive stopped')
        contacts = self._movable_contacts()
        for obj in contacts:
            initial = self.initial_contacts.get(obj)
            if initial is None or float((obj.get_position_orientation()[0] - initial).norm()) > .015:
                self.record('contact', object=obj.name)
                raise SkillError('navigation_obstructed', 'Contact with a movable obstacle; drive stopped')
        # Allow separation from initial contact, then protect against re-entry.
        for obj in self.initial_contacts.keys() - contacts:
            del self.initial_contacts[obj]
        for hand, obj in self.loads.items():
            if self.robot._ag_obj_in_hand[hand] is not obj or self.robot._ag_release_counter[hand] is not None:
                raise SkillError('navigation_load_lost', 'Gripper lost its load during navigation')

    def _check_lift_space(self, lift):
        from omnigibson.utils.sampling_utils import raytest
        objects = set(self.loads.values())
        if any(obj.fixed_base for obj in objects):
            raise SkillError('navigation_posture_blocked', 'Release the fixed grasp before driving')
        if lift <= .01:
            return
        ignore = [link.prim_path for obj in [self.robot, *objects] for link in obj.links.values()]
        for obj in objects:
            low, high = (v.cpu() for v in obj.aabb)
            for fx, fy in ((.05,.05), (.05,.95), (.95,.05), (.95,.95), (.5,.5)):
                start = low + (high-low) * low.new_tensor([fx, fy, 1.])
                if raytest(start, start + start.new_tensor([0., 0., lift]), ignore_bodies=ignore)['hit']:
                    raise SkillError('navigation_posture_blocked', 'Insufficient overhead clearance to lift the load')

    def prepare(self, max_steps):
        import omnigibson.utils.transform_utils as T
        self.check_transport()
        robot, arm = self.robot, self.arm
        start = {h: measured_pose(robot, h) for h in robot.arm_names}
        rest = arm.native_wrists.rest_poses
        lift = max([0.] + [max(float(rest[h][2]-start[h][2]), self.floor+.14-float(obj.aabb[0][2]))
                            for h, obj in self.loads.items()])
        self._check_lift_space(lift)
        goals = {h: pose.clone() for h, pose in rest.items()}
        for h in self.loads:
            goals[h] = start[h].clone()
            goals[h][2] += lift
        trunk = robot.reset_joint_pos[robot.trunk_control_idx]
        targets = [dict(joint=n, position=float(v)) for n, v in zip(robot.trunk_joint_names, trunk, strict=True)]
        span = float((robot.get_joint_positions()[robot.trunk_control_idx]-trunk).abs().max())
        wrist_span = max(float((goals[h][:3]-p[:3]).norm()) for h, p in start.items())
        rotations = {}
        max_angle = 0.
        for h, p in start.items():
            a, b = T.axisangle2quat(p[3:]), T.axisangle2quat(goals[h][3:])
            rotations[h] = a, b
            max_angle = max(max_angle, 2*math.acos(min(1., abs(float(a @ b)))))
        dt = self.backend.og.sim.get_sim_step_dt()
        duration = max(1.5*span/.9, math.sqrt(6*span/2.4), 1.5*wrist_span/.30, max_angle/1.4)
        ramp_ticks = max(1, math.ceil(duration/dt))
        self.record('start', held_hands=list(self.loads), lift_m=lift, ramp_ticks=ramp_ticks)
        elapsed = 0
        while True:
            if elapsed >= max_steps:
                raise SkillError('action_timeout', 'No steps left for travel posture')
            ticks = min(4, max_steps-elapsed, max(1, ramp_ticks-elapsed) if elapsed < ramp_ticks else 4)
            phase = smoothstep((elapsed+ticks)/ramp_ticks)
            wrists = []
            for h, p in start.items():
                a, b = rotations[h]
                pos = p[:3] + phase*(goals[h][:3]-p[:3])
                rot = T.quat2axisangle(T.quat_slerp(a, b, a.new_tensor(phase)))
                wrists.append(dict(hand=h, position_base_m=pos.tolist(), rotation_vector_base_rad=rot.tolist()))
            feedback = arm.move(dict(targets=targets, wrist_poses=wrists, ticks=ticks))
            elapsed += ticks
            self.check_transport()
            if elapsed < ramp_ticks:
                continue
            torso_error = float((robot.get_joint_positions()[robot.trunk_control_idx]-trunk).abs().max())
            clearances = {h: float(obj.aabb[0][2])-self.floor for h,obj in self.loads.items()}
            measured = {h: measured_pose(robot,h) for h in start}
            # A loaded wrist can settle inward as the trunk straightens. A stable,
            # compact pose carrying the load upright is a valid travel pose.
            ready = torso_error < .13
            for h, pose in measured.items():
                if h in self.loads:
                    ready &= (clearances[h] >= .08 and float(pose[2]) >= float(rest[h][2])-.09
                              and float(pose[:2].norm()) <= float(start[h][:2].norm())+.06
                              and feedback['wrist_errors'][h]['angle_error_rad'] < .30
                              and float(robot.get_relative_eef_lin_vel(h).norm()) < .08)
                else:
                    ready &= feedback['wrist_errors'][h]['position_error_m'] < .10
            if ready:
                # Latch the measured loaded poses rather than pulling laterally
                # toward the pick-site XY throughout the drive.
                if self.loads:
                    if elapsed >= max_steps:
                        raise SkillError('action_timeout', 'No steps left to hold the travel posture')
                    hold = [dict(hand=h, position_base_m=measured[h][:3].tolist(),
                                 rotation_vector_base_rad=measured[h][3:].tolist()) for h in self.loads]
                    arm.move(dict(targets=[], wrist_poses=hold, ticks=1))
                    self.check_transport()
                self.record('ready', torso_error_rad=torso_error, load_clearance_m=clearances,
                            wrist_poses={h:p.tolist() for h,p in measured.items()})
                return
            if (elapsed-ramp_ticks)*dt >= 1.5:
                self.record('blocked', torso_error_rad=torso_error, load_clearance_m=clearances,
                            wrist_poses={h:p.tolist() for h,p in measured.items()},
                            wrist_errors=feedback['wrist_errors'])
                raise SkillError('navigation_posture_blocked', 'Could not reach a supported travel posture')
