import json
from contextlib import contextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace, ModuleType
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

from manipulation_agent.executors.omnigibson_rgb import OBSERVATION_RENDER_PASSES, RGBBackend
from manipulation_agent.executors.omnigibson_backend import OmniGibsonBackend


class Tensor:
    def __init__(self,value):self.value=np.asarray(value);self.shape=self.value.shape
    def clone(self):return Tensor(self.value.copy())
    def detach(self):return self
    def cpu(self):return self
    def numpy(self):return self.value


class CameraReadiness(unittest.TestCase):
    def test_gpu_rig_and_optional_video_are_loaded_as_external_sensors(self):
        for record_video in (False, True):
            with self.subTest(record_video=record_video):
                b=RGBBackend.__new__(RGBBackend)
                b.use_gpu_dynamics=True;b.record_video=record_video;b.image_size=512
                existing={'name':'unrelated_sensor'}
                config={'env':{'external_sensors':[existing]}}
                with patch.object(OmniGibsonBackend,'_config',return_value=config):
                    result=b._config('fixture',2,100)
                sensors={s['name']:s for s in result['env']['external_sensors']}
                expected={'mas_rgb_'+v for v in ('front','back','left','right')}
                if record_video:expected.add('mas_spectator')
                self.assertEqual(set(sensors)-{'unrelated_sensor'},expected)
                self.assertIs(sensors['unrelated_sensor'],existing)
                for name in expected:
                    self.assertFalse(sensors[name]['include_in_obs'])
                    self.assertEqual(sensors[name]['sensor_type'],'VisionSensor')
                    self.assertEqual(sensors[name]['sensor_kwargs']['image_width'],512)
                    if name=='mas_spectator':
                        self.assertEqual(sensors[name]['modalities'],['rgb'])
                        self.assertNotIn('focal_length',sensors[name]['sensor_kwargs'])
                    else:
                        self.assertEqual(set(sensors[name]['modalities']),{'rgb','depth_linear'})
                        self.assertEqual(sensors[name]['sensor_kwargs']['focal_length'],10.)

    def test_gpu_rig_reuses_initialized_sensor_and_rejects_missing_preload(self):
        b=RGBBackend.__new__(RGBBackend);b.use_gpu_dynamics=True
        camera=SimpleNamespace(initialized=True)
        b.env=SimpleNamespace(external_sensors={'mas_rgb_front':camera})
        self.assertIs(b._preloaded_rgb_sensor('mas_rgb_front'),camera)
        with self.assertRaisesRegex(RuntimeError,'before physics'):
            b._preloaded_rgb_sensor('mas_rgb_back')
        camera.initialized=False
        with self.assertRaisesRegex(RuntimeError,'before physics'):
            b._preloaded_rgb_sensor('mas_rgb_front')
        b.use_gpu_dynamics=False
        self.assertIsNone(b._preloaded_rgb_sensor('mas_rgb_front'))

    def test_cpu_sensor_configuration_is_unchanged(self):
        b=RGBBackend.__new__(RGBBackend);b.use_gpu_dynamics=False
        config={'env':{'external_sensors':None}}
        with patch.object(OmniGibsonBackend,'_config',return_value=config):
            self.assertEqual(b._config('fixture',0,100),{'env':{'external_sensors':None}})

    def backend(self,output,ready_after):
        b=RGBBackend.__new__(RGBBackend);b.output=Path(output);b.steps=0;b.image_size=8
        b._position_rig=Mock();b.og=SimpleNamespace(sim=SimpleNamespace(render=Mock(),step=Mock(side_effect=AssertionError('physics advanced')),
            current_time=0.,current_time_step_index=0))
        b.robot=SimpleNamespace(get_position_orientation=lambda:(Tensor([1.,2.,0.]),Tensor([0.,0.,0.,1.])),
                                get_joint_positions=lambda:Tensor([.2,.4]))
        b._completed_render=0;b._test_require_barrier=True
        b._test_editing_usd=False
        @contextmanager
        def editing_usd():
            self.assertFalse(b._test_editing_usd, 'USD edit scopes cannot be nested')
            b._test_editing_usd=True
            try:yield
            finally:b._test_editing_usd=False
        b.og.sim.editing_usd=Mock(side_effect=editing_usd)
        def complete(**kwargs):
            self.assertEqual(kwargs,dict(delta_time=0.,pause_timeline=False,wait_for_render=True,rt_subframes=1))
            self.assertTrue(b._test_editing_usd, 'Replicator USD writes need the OG edit scope')
            b._completed_render=b.og.sim.render.call_count
        b._test_orchestrator=SimpleNamespace(step=Mock(side_effect=complete))
        lazy=ModuleType('omnigibson.lazy')
        lazy.omni=SimpleNamespace(replicator=SimpleNamespace(core=SimpleNamespace(orchestrator=b._test_orchestrator)),
                                 timeline=SimpleNamespace(get_timeline_interface=lambda:SimpleNamespace(get_current_time=lambda:0.)))
        og=ModuleType('omnigibson');og.lazy=lazy
        mock_import=patch.dict(sys.modules,{'omnigibson':og,'omnigibson.lazy':lazy})
        mock_import.start();self.addCleanup(mock_import.stop)
        class Sensor:
            def get_obs(self):
                if b._test_editing_usd:raise AssertionError('Readback preceded USD to Fabric synchronization')
                if b._test_require_barrier and b._completed_render != b.og.sim.render.call_count:
                    raise AssertionError('Readback consumed a previous rendered pose')
                return {'rgb':Tensor(np.full((8,8,4),b.og.sim.render.call_count)),
                        'depth_linear':Tensor(np.ones((8,8)))},{}
            @property
            def intrinsic_matrix(self):
                if b.og.sim.render.call_count<ready_after:
                    raise AssertionError('intrinsic matrix for sensor: mas_rgb_right is degenerate!')
                return Tensor([[4,0,4],[0,4,4],[0,0,1]])
        b.rig={v:Sensor() for v in ('front','back','left','right')}
        return b

    def test_unready_calibration_retries_all_views_with_frozen_physics(self):
        with tempfile.TemporaryDirectory() as d:
            b=self.backend(d,ready_after=7)
            pixels=b._render_rgb_views(require_calibration=True)
            self.assertEqual(set(pixels),set(b.rig));self.assertEqual(set(b._sensor_intrinsics),set(b.rig))
            self.assertTrue(all(np.all(value==7) for value in pixels.values()))
            b.og.sim.step.assert_not_called();self.assertEqual(b.steps,0)
            record=json.loads((Path(d)/'camera_readiness.jsonl').read_text())
            self.assertEqual(record['status'],'passed');self.assertEqual(record['render_attempts'],4)
            self.assertEqual(len(record['retries']),3)
            barriers=[json.loads(line) for line in (Path(d)/'annotation_barriers.jsonl').read_text().splitlines()]
            self.assertEqual(len(barriers),4)
            self.assertEqual([r['render_passes'] for r in barriers],
                             [OBSERVATION_RENDER_PASSES, 1, 1, 1])
            self.assertGreater(OBSERVATION_RENDER_PASSES, 1)
            self.assertEqual(b.og.sim.editing_usd.call_count,OBSERVATION_RENDER_PASSES + 3)
            self.assertFalse(b._test_editing_usd)
            self.assertTrue(all(r['before']==r['after'] and r['status']=='passed' for r in barriers))

    def test_batched_subframes_preserve_total_and_finish_at_frozen_time(self):
        for batch in (8, 13, 64):
            with self.subTest(batch=batch), tempfile.TemporaryDirectory() as d:
                b = self.backend(d, ready_after=1)
                b.observation_subframes = batch
                counts = []

                def complete(*, delta_time, pause_timeline, wait_for_render, rt_subframes):
                    self.assertEqual((delta_time, pause_timeline, wait_for_render), (0., False, True))
                    self.assertTrue(b._test_editing_usd)
                    counts.append(rt_subframes)
                    b._completed_render = b.og.sim.render.call_count

                b._test_orchestrator.step.side_effect = complete
                b._render_rgb_views(require_calibration=True)
                self.assertEqual(sum(counts), OBSERVATION_RENDER_PASSES)
                self.assertTrue(all(0 < i <= batch for i in counts))
                self.assertEqual(b.og.sim.editing_usd.call_count, len(counts))
                b.og.sim.step.assert_not_called()
                audit = json.loads((Path(d)/'annotation_barriers.jsonl').read_text())
                self.assertEqual(audit['before'], audit['after'])
                self.assertEqual(audit['dispatch_calls'], len(counts))
                self.assertGreaterEqual(audit['wall_seconds'], 0)
                b._wait_for_rgb_annotations(1)
                self.assertEqual(counts[-1], 1)

    def test_intermediate_ticks_keep_full_frame_count_and_last_fence(self):
        for stride in (2, 7, 64, 90):
            with self.subTest(stride=stride), tempfile.TemporaryDirectory() as d:
                b = self.backend(d, ready_after=1)
                b.observation_fence_stride = stride
                b._render_rgb_views(require_calibration=True)
                audit = json.loads((Path(d) / 'annotation_barriers.jsonl').read_text())
                self.assertEqual(audit['before'], audit['after'])
                self.assertEqual(audit['dispatch_calls'] + audit['renderer_ticks'], OBSERVATION_RENDER_PASSES)
                self.assertGreaterEqual(audit['dispatch_calls'], 2)
                self.assertGreater(audit['renderer_ticks'], 0)
                self.assertEqual(b._completed_render, b.og.sim.render.call_count)
                self.assertEqual(audit['renderer_ticks'] + 4, b.og.sim.render.call_count)
                self.assertEqual(b._test_orchestrator.step.call_count, audit['dispatch_calls'])
                b.og.sim.step.assert_not_called()
                b._wait_for_rgb_annotations(1)
                self.assertEqual(b._test_orchestrator.step.call_count, audit['dispatch_calls'] + 1)

    def test_render_only_motion_is_detected_before_readback(self):
        with tempfile.TemporaryDirectory() as d:
            b = self.backend(d, ready_after=1)
            b.observation_fence_stride = 8
            def moved():
                b.steps += 1
            b.og.sim.render.side_effect = moved
            with self.assertRaisesRegex(RuntimeError, 'Replicator capture changed simulation state'):
                b._wait_for_rgb_annotations(8)

    def test_permanent_invalid_calibration_fails_with_bounded_diagnostics(self):
        with tempfile.TemporaryDirectory() as d:
            b=self.backend(d,ready_after=1000)
            with self.assertRaisesRegex(RuntimeError,'Camera render products did not become ready'):
                b._render_rgb_views(require_calibration=True)
            self.assertEqual(b.og.sim.render.call_count,33)
            b.og.sim.step.assert_not_called()
            record=json.loads((Path(d)/'camera_readiness.jsonl').read_text())
            self.assertEqual(record['status'],'failed');self.assertEqual(len(record['retries']),30)
            self.assertFalse(hasattr(b,'_sensor_packets'))

    def test_barrier_time_or_joint_change_cannot_be_silently_accepted(self):
        for change in ('time','joints'):
            with self.subTest(change=change),tempfile.TemporaryDirectory() as d:
                b=self.backend(d,ready_after=1)
                def advances(**_):
                    if change=='time':b.og.sim.current_time=.1
                    else:b.robot.get_joint_positions=lambda:Tensor([.3,.4])
                b._test_orchestrator.step.side_effect=advances
                with self.assertRaisesRegex(RuntimeError,'Replicator capture changed simulation state'):
                    b._render_rgb_views(require_calibration=True)
                self.assertFalse(hasattr(b,'_sensor_packets'))
                record=json.loads((Path(d)/'annotation_barriers.jsonl').read_text())
                self.assertEqual(record['status'],'failed')
                self.assertIn('sim_time' if change=='time' else 'joints',record['changed_fields'])

    def test_video_only_readback_does_not_take_annotation_barrier(self):
        with tempfile.TemporaryDirectory() as d:
            b=self.backend(d,ready_after=1);b._test_require_barrier=False
            b._render_rgb_views(require_calibration=False)
            b._test_orchestrator.step.assert_not_called()
            b.og.sim.editing_usd.assert_not_called()
            self.assertFalse((Path(d)/'annotation_barriers.jsonl').exists())


if __name__=='__main__':unittest.main()
