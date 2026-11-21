"""Loaded placement regression for tilted geometry, edge clicks and separate support levels."""
import unittest
import numpy as np
from scipy.spatial.transform import Rotation
from manipulation_agent.executors.surface_geometry import (
    bottom_anchor, broad_resting_rotation, footprint_probes, surface_coverage)


class LoadedSupportGeometry(unittest.TestCase):
    def test_level_nearest_broad_face_with_either_local_side_up(self):
        base = np.array([[x, y, z] for x in (-.26, .26) for y in (-.18, .18) for z in (0, .018)])
        for roll in (4., 171.):
            held = Rotation.from_euler('xyz', [roll, -3., 46.], degrees=True)
            tilted = held.apply(base)
            correction = broad_resting_rotation(tilted)
            self.assertIsNotNone(correction)
            corrected = correction.apply(tilted)
            self.assertAlmostEqual(np.ptp(corrected[:, 2]), .018, places=6)
            self.assertLess(correction.magnitude(), np.deg2rad(12))
            self.assertLess(np.linalg.norm(bottom_anchor(corrected)[:2]), .01)

    def test_beveled_lower_patches_support_a_shallow_loaded_carrier(self):
        # The underside contacts a broad area within two millimeters, despite
        # each individual convex facet accounting for only a small part of it.
        xy = np.stack(np.meshgrid(np.linspace(-.22, .22, 15), np.linspace(-.18, .18, 13)), axis=-1).reshape(-1, 2)
        lower = np.c_[xy, .038 * np.sum(xy**2, axis=1)]
        shape = np.concatenate([lower, lower + [0., 0., .025]])
        held = Rotation.from_euler('xyz', [-3., 10., 34.], degrees=True).apply(shape)
        correction = broad_resting_rotation(held)
        self.assertIsNotNone(correction)
        self.assertLess(np.ptp(correction.apply(held)[:, 2]), .035)
        self.assertLess(np.linalg.norm(bottom_anchor(correction.apply(held))[:2]), .045)
        self.assertAlmostEqual(broad_resting_rotation(shape).magnitude(), 0.)

    def test_sphere_and_steep_face_keep_their_orientation(self):
        phi = np.linspace(0, np.pi, 24)
        theta = np.linspace(0, np.pi*2, 48, endpoint=False)
        ball = np.array([[np.sin(p)*np.cos(t), np.sin(p)*np.sin(t), np.cos(p)] for p in phi for t in theta])
        self.assertIsNone(broad_resting_rotation(ball))
        self.assertIsNone(broad_resting_rotation(.012 * ball))
        box = np.array([[x,y,z] for x in (0.,1.) for y in (0.,1.) for z in (0.,.01)])
        self.assertIsNone(broad_resting_rotation(Rotation.from_euler('x', 45, degrees=True).apply(box)))

    def test_real_shelf_outline_and_height_change_candidate_ranking(self):
        base = np.array([[x,y,0.] for x in (-.25,.25) for y in (-.16,.16)])
        probes = footprint_probes(base,bottom_anchor(base))
        # Diagonal table edge across the click. A second shelf covers the missing half in XY.
        triangle = np.array([[0.,0.,0.], [1.,0.,0.], [0.,1.,0.]])
        other = np.array([[1.,1.,.25], [0.,1.,.25], [1.,0.,.25]])
        fractions = surface_coverage(probes, [[.5,.5,0.], [.37,.37,0.], [.54,.54,0.]], [triangle, other])
        self.assertGreater(fractions[1], .9)
        self.assertLess(fractions[0], .6)
        self.assertLess(fractions[2], fractions[0])
