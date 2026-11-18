"""Physics results must survive an executor step, including failed actions."""
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch
import torch

from manipulation_agent.executors.omnigibson_rgb import RGBBackend
from manipulation_agent.executors.omnigibson_backend import OmniGibsonBackend


class PhysicsStateOwnershipTests(TestCase):
    def backend(self):
        backend = RGBBackend.__new__(RGBBackend)
        backend._check_renderer_health = Mock()
        backend.deadline = NS(check=Mock())
        backend._base_target = None
        backend.og = NS(sim=NS(_render_on_step=True, _non_physics_step=Mock(), sync_physx_to_fabric=Mock()))
        backend._check_placement_objects = Mock()
        backend._video_frame = Mock()
        backend._transfer_base_pose = Mock()
        # Legacy state may exist in an adopted fixture; stepping must ignore it.
        backend._restore_base_target = Mock(side_effect=AssertionError('Rewrote physics result'))
        backend._carry_follow = Mock(side_effect=AssertionError('Projected grasp pose'))
        backend._restore_stabilized_containers = Mock(side_effect=AssertionError('Pinned released body'))
        return backend

    def test_idle_step_keeps_physics_displacement_without_pose_writes(self):
        backend = self.backend()
        body = NS(height=1.)
        def physics(_):
            body.height -= .1
        with patch.object(OmniGibsonBackend, '_step', side_effect=physics) as step:
            backend._step('hold')
            backend._step('hold')
        self.assertAlmostEqual(body.height, .8)
        self.assertEqual(step.call_count, 2)
        backend._transfer_base_pose.assert_not_called()

    def test_base_command_is_consumed_once_and_not_reapplied_after_collision(self):
        backend = self.backend()
        body = NS(x=0.)
        backend._base_target = {'position': 2., 'orientation': 0.}
        backend._transfer_base_pose.side_effect = lambda x, _: setattr(body, 'x', x)
        def physics(_):
            body.x += .1
        with patch.object(OmniGibsonBackend, '_step', side_effect=physics):
            backend._step('hold')
            backend._step('hold')
        self.assertAlmostEqual(body.x, 2.2)
        backend._transfer_base_pose.assert_called_once_with(2., 0.)
        self.assertIsNone(backend._base_target)

    def test_native_state_reads_moving_geometry_on_each_unrendered_step(self):
        backend = self.backend()
        sim = backend.og.sim
        pose = NS(physical=0, visual=0)
        seen = []
        native_update = sim._non_physics_step = lambda: seen.append(pose.visual)
        sim.sync_physx_to_fabric.side_effect = lambda: setattr(pose, 'visual', pose.physical)

        def step(_):
            self.assertFalse(sim._render_on_step)
            pose.physical += 1
            sim._non_physics_step()

        with patch.object(OmniGibsonBackend, '_step', side_effect=step):
            backend._step('move')
            backend._step('move')
        self.assertEqual(seen, [1, 2])
        self.assertEqual(sim.sync_physx_to_fabric.call_count, 2)
        self.assertIs(sim._non_physics_step, native_update)

    def test_native_failure_restores_render_setting_not_world_state(self):
        backend = self.backend()
        sim = backend.og.sim
        native_update = sim._non_physics_step
        native_update.side_effect = RuntimeError('Native fault')
        with patch.object(OmniGibsonBackend, '_step', side_effect=lambda _: sim._non_physics_step()):
            with self.assertRaisesRegex(RuntimeError, 'Native fault'):
                backend._step('hold')
        self.assertTrue(sim._render_on_step)
        self.assertIs(sim._non_physics_step, native_update)
        backend._transfer_base_pose.assert_not_called()

    def test_settling_keeps_trunk_command_after_load_deflects_measured_joints(self):
        backend = self.backend()
        backend.robot = NS(controller_action_idx={'trunk': torch.tensor([1, 2])})
        backend._trunk_hold_target = torch.tensor([.3, -.2])
        measured = backend._trunk_hold_target.clone()
        commands = []

        def physics(action):
            commands.append(action.clone())
            # A passive joint's no-op command follows its measured position.
            # A persistent holding target must survive that physical deflection.
            measured.sub_(.01)

        with patch.object(OmniGibsonBackend, '_step', side_effect=physics):
            for _ in range(3):
                action = torch.tensor([1., *measured.tolist(), 4.])
                original = action.clone()
                backend._step(action)
                torch.testing.assert_close(action, original)
        for action in commands:
            torch.testing.assert_close(action[1:3], backend._trunk_hold_target)
            torch.testing.assert_close(action[[0, 3]], torch.tensor([1., 4.]))
        torch.testing.assert_close(measured, torch.tensor([.27, -.23]))
        backend._transfer_base_pose.assert_not_called()

    def test_explicit_motion_without_fixed_trunk_target_keeps_its_commands(self):
        backend = self.backend()
        backend._trunk_hold_target = None
        action = torch.tensor([.7, .8])
        with patch.object(OmniGibsonBackend, '_step') as step:
            backend._step(action)
        self.assertIs(step.call_args.args[0], action)
