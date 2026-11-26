"""Robot-only calibration and proprioception for the whole-body motor interface."""
from __future__ import annotations

from functools import cached_property
import hashlib
import math
from pathlib import Path
import xml.etree.ElementTree as ET

from .hand_servo import damped_inverse, point_jacobian


def pad_image_points(position, cameras):
    """Project the measured robot site to normalized pixel centres in each RGB view."""
    points = {}
    for view, camera in cameras.items():
        rotation = camera["optical_to_base_rotation"]
        delta = [v - o for v, o in zip(position, camera["origin_base_m"])]
        x, y, z = (sum(v * row[i] for v, row in zip(delta, rotation)) for i in range(3))
        if z <= 0:
            continue
        k = camera["K_px"]
        width, height = camera["size_px"]
        u = (k[0][0] * x / z + k[0][2] - .5) / (width - 1)
        v = (k[1][1] * y / z + k[1][2] - .5) / (height - 1)
        if 0 <= u <= 1 and 0 <= v <= 1:
            points[view] = [u, v]
    return points


def urdf_description(path):
    """Kinematics and inertials of the robot, without mesh paths or scene data."""
    data = Path(path).read_bytes()
    root = ET.fromstring(data)
    def vector(node, key, default):
        value = node.get(key, default) if node is not None else default
        return [float(v) for v in value.split()]

    def origin(node):
        pose = node.find("origin")
        return {"xyz_m": vector(pose, "xyz", "0 0 0"), "rpy_rad": vector(pose, "rpy", "0 0 0")}

    joints = {}
    for joint in root.findall("joint"):
        row = {"type": joint.attrib["type"], "parent": joint.find("parent").attrib["link"],
               "child": joint.find("child").attrib["link"], **origin(joint)}
        if row["type"] != "fixed":
            row["axis"] = vector(joint.find("axis"), "xyz", "1 0 0")
        joints[joint.attrib["name"]] = row
    inertials = {}
    for link in root.findall("link"):
        inertia = link.find("inertial")
        if inertia is not None:
            inertials[link.attrib["name"]] = {**origin(inertia), "mass_kg": float(inertia.find("mass").attrib["value"]),
                "inertia_kg_m2": {k: float(v) for k, v in inertia.find("inertia").attrib.items()}}
    return {"sha256": hashlib.sha256(data).hexdigest(), "joints": joints, "link_inertials": inertials}


class RobotParameters:
    def __init__(self, backend, groups):
        self.backend = backend
        self.robot = backend.robot
        self.groups = groups
        self.encoder_origin = None
        self.grip_step = None
        self.grip_readings = {}
        self.odom_origin = (None if getattr(backend, "astra_sensor_motor", False) else
                            tuple(v.clone() for v in self.robot.get_position_orientation()))

    @cached_property
    def hand_sites(self):
        from .hand_servo import HandSites
        return HandSites(self.robot)

    @cached_property
    def eef_rows(self):
        from omnigibson.utils.usd_utils import ControllableObjectViewAPI
        robot = self.robot
        return {arm: ControllableObjectViewAPI.get_link_index(robot.articulation_root_path, robot.eef_link_names[arm]) - 1
                for arm in robot.arm_names}

    @cached_property
    def finger_rows(self):
        from omnigibson.utils.usd_utils import ControllableObjectViewAPI
        return {name: ControllableObjectViewAPI.get_link_index(self.robot.articulation_root_path, name) - 1
                for names in self.robot.finger_link_names.values() for name in names}

    @cached_property
    def finger_centers_of_mass(self):
        return {name: self.robot.links[name].center_of_mass.clone()
                for names in self.robot.finger_link_names.values() for name in names}

    def pad_linear_jacobian(self, link_name, jacobian, link_to_base):
        # PhysX reports the linear velocity at the rigid body's centre of mass.
        # Both offsets below are measured in the same finger link frame.
        lever = self.hand_sites.pad_offsets[link_name] - self.finger_centers_of_mass[link_name]
        return point_jacobian(jacobian, link_to_base @ lever.to(link_to_base))

    def hands_holding(self):
        if getattr(self.backend, 'astra_sensor_motor', False):
            return {arm: data["state"] == "contact_through_lift" for arm, data in self.grip_evidence().items()}
        return {arm: int(self.robot.is_grasping(arm)) == 1 for arm in self.robot.arm_names}

    @cached_property
    def grip_history(self):
        from .navigation.sensor_motor import GripEvidence
        return {arm: GripEvidence() for arm in self.robot.arm_names}

    def grip_evidence(self):
        from .navigation.sensor_motor import jaw_samples
        step = self.backend.steps
        if self.grip_step != step:
            touching = self._contact_names(self.finger_paths, current_only=True)
            readings = {}
            for arm, (aperture, opposed) in jaw_samples(self.robot, touching).items():
                z = float(self.robot.get_relative_eef_pose(arm)[0][2]) if opposed else None
                readings[arm] = self.grip_history[arm].sample(step, aperture, opposed, z)
            self.grip_readings, self.grip_step = readings, step
        return self.grip_readings

    @cached_property
    def finger_paths(self):
        return {link.prim_path: link.body_name for links in self.robot.finger_links.values() for link in links}

    @cached_property
    def link_paths(self):
        return {link.prim_path: link.body_name for link in self.robot.links.values()}

    def _external_contact_pairs(self, paths, *, current_only):
        from omnigibson.utils.usd_utils import RigidContactAPI
        pairs = RigidContactAPI.get_contact_pairs(self.robot.scene.idx, set(paths),
                                                  with_set=None, current_only=current_only)
        root = self.robot.prim_path.rstrip("/")
        return [(path, other) for path, other in pairs if other != root and not other.startswith(root + "/")]

    def _contact_names(self, paths, *, current_only):
        return {paths[path] for path, _ in self._external_contact_pairs(paths, current_only=current_only)}

    @cached_property
    def palm_links(self):
        robot = self.robot
        return {name: hand for hand in robot.arm_names for name in robot.gripper_link_names[hand]
                if name not in robot.finger_link_names[hand]}

    @cached_property
    def stationary_palm_patches(self):
        return {}

    def _tactile_samples(self, pairs):
        from omnigibson.utils.usd_utils import RigidContactAPI
        scene = self.robot.scene.idx
        view = RigidContactAPI._CONTACT_VIEW[scene]
        forces, points, normals, _, counts, starts = view.get_contact_data(dt=self.backend.og.sim.get_physics_dt())
        # Collider handles select tactile samples only. Group by robot link before comparing forces.
        samples = {}
        for path, other in pairs:
            link = self.link_paths[path]
            row = RigidContactAPI._PATH_TO_ROW_IDX[scene][path]
            col = RigidContactAPI._PATH_TO_COL_IDX[scene][other]
            count, start = int(counts[row, col]), int(starts[row, col])
            end = start + count
            if count <= 0 or start < 0 or end > min(len(points), len(normals)):
                samples[link] = None
                continue
            sample = samples.setdefault(link, ([], [], []))
            if sample is not None:
                sample[0].extend(points[start:end].tolist())
                sample[1].extend(normals[start:end].tolist())
                if forces is not None and end <= len(forces):
                    sample[2].extend(forces[start:end].tolist())
        return samples

    def _palm_patch(self, link, sample, evidence):
        from .hand_servo import world_frame
        from .navigation.sensor_motor import PalmPressurePatch
        import numpy as np
        hand = self.palm_links[link]
        if not sample or evidence[hand]["state"] != "contact_through_lift":
            return None
        origin, rotation = world_frame(self.robot.links[link])
        origin = origin.tolist()
        rotation = np.asarray(rotation.tolist())
        pads = [self.hand_sites.site_position(hand, site).tolist() for site in ("finger1", "finger2")]
        points, normals, forces = sample
        return PalmPressurePatch.from_samples(evidence[hand]["contact_start_step"],
            (np.asarray(pads) - origin) @ rotation, (np.asarray(points) - origin) @ rotation,
            np.asarray(normals) @ rotation, forces)

    def sample_stationary_palms(self):
        evidence = self.grip_evidence()
        candidates = {link: hand for link, hand in self.palm_links.items()
                      if evidence[hand]["state"] == "contact_through_lift"
                      and (link not in self.stationary_palm_patches or
                           self.stationary_palm_patches[link].grip_start != evidence[hand]["contact_start_step"])}
        if not candidates:
            return
        paths = {self.robot.links[n].prim_path for n in candidates}
        pairs = self._external_contact_pairs(paths, current_only=True)
        if not pairs:
            return
        for link, sample in self._tactile_samples(pairs).items():
            palm = self.robot.links[link]
            if float(palm.get_linear_velocity().norm()) > .015 or float(palm.get_angular_velocity().norm()) > .1:
                continue
            patch = self._palm_patch(link, sample, evidence)
            if patch is not None:
                self.stationary_palm_patches[link] = patch

    def drive_contact_links(self):
        """Exclude wheel support and a matching pressure patch from the same sustained grip."""
        from .navigation.sensor_motor import supports_wheel
        paths = self.link_paths
        wheels = self.robot.floor_touching_base_link_names
        references = self.stationary_palm_patches
        pairs = self._external_contact_pairs(paths, current_only=False)
        classified = [(p, other) for p, other in pairs if paths[p] in wheels or paths[p] in references]
        contacts = {paths[p] for p, _ in pairs if paths[p] not in wheels and paths[p] not in references}
        if classified:
            for link, sample in self._tactile_samples(classified).items():
                if link in wheels:
                    hub = self.robot.links[link].get_position_orientation()[0].tolist()
                    if sample and supports_wheel(hub, sample[0], sample[1]):
                        continue
                elif references[link].matches(self._palm_patch(link, sample, self.grip_evidence())):
                    continue
                contacts.add(link)
        return contacts

    def touching_fingers(self):
        """External finger contacts anywhere in the last control tick."""
        return self._contact_names(self.finger_paths, current_only=False)

    @cached_property
    def calibration(self):
        robot = self.robot
        names = list(robot.joints)
        base_axes = [names[i] for i in robot.base_idx.tolist()]
        joints = {}
        for i, (name, joint) in enumerate(robot.joints.items()):
            linear = joint.joint_type == "PrismaticJoint"
            joints[name] = {
                "type": joint.joint_type, "position_unit": "m" if linear else "rad",
                "effort_unit": "N" if linear else "Nm", "axis_in_joint_frame": str(joint.axis),
                "parent_link": joint.body0.rsplit("/", 1)[-1], "child_link": joint.body1.rsplit("/", 1)[-1],
                "joint_in_parent": [joint.local_position_0.tolist(), joint.local_orientation_0.tolist()],
                "joint_in_child": [joint.local_position_1.tolist(), joint.local_orientation_1.tolist()],
                "has_position_limits": bool(joint.has_limit),
                "position_limits": [float(robot.joint_lower_limits[i]), float(robot.joint_upper_limits[i])],
                "max_velocity": float(joint.max_velocity), "max_effort": float(joint.max_effort),
                "drive_stiffness": float(joint.stiffness), "drive_damping": float(joint.damping),
            }
            if name not in base_axes:
                joints[name]["reset_position"] = float(robot.reset_joint_pos[i])
        b = self.backend
        return {"model": robot.model, "control_tick_seconds": b.og.sim.get_sim_step_dt(),
                "physics_tick_seconds": b.og.sim.get_physics_dt(), "groups": self.groups, "base_odometry_axes": base_axes,
                "axes": "+X forward, +Y left, +Z up; camera optical +X right, +Y down, +Z forward",
                "gripper_closes_toward": robot._grasping_direction + "_joint_limits",
                "joints": joints, "urdf": urdf_description(robot.urdf_path),
                "eef_links": dict(robot.eef_link_names), "finger_links": dict(robot.finger_link_names)}

    def measure(self, indices, setpoints):
        from omnigibson.utils import transform_utils as T
        robot = self.robot
        q, dq, effort = robot.get_joint_positions(), robot.get_joint_velocities(), robot.get_joint_efforts()
        pos, quat = robot.get_position_orientation()
        if getattr(self.backend, 'astra_sensor_motor', False):
            axes = q[robot.base_idx]
            drive_pose = axes[:3], T.mat2quat(T.euler_intrinsic2mat(axes[3:6]))
            if self.encoder_origin is None:
                self.encoder_origin = tuple(v.clone() for v in drive_pose)
            odom_pos, odom_quat = T.relative_pose_transform(*drive_pose, *self.encoder_origin)
        else:
            odom_pos, odom_quat = T.relative_pose_transform(pos, quat, *self.odom_origin)
        to_base = T.quat2mat(quat).T
        cameras = self.backend.motor_cameras
        jac = robot.get_relative_jacobian()
        col_offset = jac.shape[-1] - len(q)
        hands = {}
        holding = self.hands_holding()
        for arm in robot.arm_names:
            eef, orn = robot.get_relative_eef_pose(arm)
            names = [*self.groups["trunk"], *self.groups["arm_" + arm]]
            columns = [indices[name] + col_offset for name in names]
            hands[arm] = {
                "position_base_m": eef.tolist(), "quaternion_base_xyzw": orn.tolist(),
                "linear_velocity_in_base_m_s": robot.get_relative_eef_lin_vel(arm).tolist(),
                "angular_velocity_in_base_rad_s": robot.get_relative_eef_ang_vel(arm).tolist(),
                "finger_link_positions_base_m": {name: T.relative_pose_transform(
                    *robot.links[name].get_position_orientation(), pos, quat)[0].tolist()
                    for name in robot.finger_link_names[arm]},
                "holding": holding[arm],
                "jacobian_columns": names, "jacobian_base_linear_then_angular": jac[self.eef_rows[arm]][:, columns].tolist(),
            }
            pads = {}
            for i, link_name in enumerate(robot.finger_link_names[arm]):
                site = f"finger{i+1}"
                pad = self.hand_sites.site_position(arm, site)
                position = (to_base @ (pad - pos)).tolist()
                pads[site] = {"position_base_m": position,
                              "in_frame_uv": pad_image_points(position, cameras)}
                if getattr(self.backend, "astra_joints_only", False):
                    orientation = robot.links[link_name].get_position_orientation()[1]
                    finger = robot.finger_joint_names[arm][i]
                    chain = [*columns, indices[finger] + col_offset]
                    linear = self.pad_linear_jacobian(link_name, jac[self.finger_rows[link_name]][:, chain],
                                                      to_base @ T.quat2mat(orientation))
                    arm_linear = linear[:, len(self.groups["trunk"]):len(names)]
                    pads[site].update(joint_columns=[*names, finger], linear_jacobian_base=linear.tolist(),
                                      arm_delta_rad_per_cm_xyz=(.01 * damped_inverse(arm_linear)).tolist())
            hands[arm]["distal_pads"] = pads
            if getattr(self.backend, "astra_sensor_motor", False):
                hands[arm]["grip_evidence"] = self.grip_evidence()[arm]
            if getattr(self.backend, "astra_joints_only", False):
                hands[arm]["distal_pad_positions_base_m"] = {k: pad["position_base_m"] for k, pad in pads.items()}
        base = {"position_odom_m": odom_pos.tolist(), "quaternion_odom_xyzw": odom_quat.tolist(),
                "linear_velocity_base_m_s": (to_base @ robot.get_linear_velocity()).tolist(),
                "angular_velocity_base_rad_s": (to_base @ robot.get_angular_velocity()).tolist(),
                "joint_efforts_in_odometry_axes_order": effort[robot.base_idx].tolist()}
        result = {"joints": {name: {"position": float(q[i]), "velocity": float(dq[i]), "effort": float(effort[i]),
                                  "setpoint": setpoints[name]} for name, i in indices.items()},
                "base": base,
                "hands": hands, "gripper_holding": any(hand["holding"] for hand in hands.values()),
                "control_tick_seconds": self.backend.og.sim.get_sim_step_dt()}
        result["cameras"] = cameras
        if getattr(self.backend, "astra_joints_only", False) or getattr(self.backend, "astra_sensor_motor", False):
            base["tilt_from_upright_rad"] = math.acos(max(-1., min(1., float(to_base[2, 2]))))
            result["external_contact_links"] = sorted(self._contact_names(self.link_paths, current_only=True))
        return result


def base_joint_goal(q, delta, limits):
    """Convert one body-heading-relative displacement into absolute planar joint targets."""
    x, y, yaw = map(float, q)
    c, s = math.cos(yaw), math.sin(yaw)
    dx, dy, turn = delta["forward_m"], delta["left_m"], delta["yaw_rad"]
    target = [x + c*dx - s*dy, y + s*dx + c*dy, math.atan2(math.sin(yaw+turn), math.cos(yaw+turn))]
    if not all(lo <= value <= hi for value, (lo, hi) in zip(target, limits, strict=True)):
        raise ValueError("Base target outside its native joint limits")
    return target
