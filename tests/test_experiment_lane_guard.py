import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


def load(script):
    path = Path(__file__).resolve().parents[1]/'scripts'/(script+'.py')
    spec = importlib.util.spec_from_file_location(script, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load('experiment_lane_guard')
probe = load('experiment_worker_probe')


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root/'checks').mkdir()
        self.candidate = dict(id='s1', expected_gpu_uuid='GPU-id', minimum_free_gpu_mib=14336)
        self.snap = dict(owners=[], gpu_uuid='GPU-id', free_mib=14336, port_free=True,
                         disk_free=51*guard.GIB, quota_free=None, account_free=13*guard.GIB,
                         host_free=15*guard.GIB)
        self.design = dict(lanes={'s1': ['trial', 'trial_other']})
        self.protocol = dict(local_controller_root=str(self.root),
                             runs=[dict(id='trial', route='yyf', simulation_worker='s1')])
        self.pool = dict(workers=[self.candidate])
        self.args = (self.root, 'unit', 's1', self.design, self.protocol, self.pool)
        self.row = dict(label='trial', attempt=1, stage='infrastructure', error='Worker not free s1')
        self.file = self.root/'trial_run_record.json'

    def test_free_gpu_lock_does_not_cancel_owner(self):
        name = 'gpu-' + hashlib.sha256(b'GPU-id').hexdigest()[:24]
        meta = self.root/(name+'.json')
        meta.write_text('{"unit":"old.service","released":false}')
        original = meta.read_bytes()
        self.assertEqual(guard.lease_info(self.root, 'GPU-id'), (True, 'old.service'))
        with (self.root/(name+'.lock')).open('a+') as fp:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(guard.lease_info(self.root, 'GPU-id'), (False, None))
        self.assertEqual(meta.read_bytes(), original)

    def test_dynamic_checks_and_seed_size(self):
        def why(**kw):
            return guard.reasons(dict(self.snap, **kw), self.candidate, 10*guard.GIB, 12)
        self.assertEqual(why(), [])
        self.assertEqual(why(free_mib=11300, disk_free=49*guard.GIB), ['gpu_capacity', 'data_disk'])
        self.assertEqual(why(port_free=False, owners=['old.service']), ['owner_active', 'bridge_port'])
        self.assertEqual(why(host_free=14*guard.GIB, account_free=12*guard.GIB),
                         ['account_memory', 'host_memory'])
        self.assertEqual(why(gpu_uuid='bad', quota_free=25*guard.GIB), ['gpu_identity', 'quota'])

    def test_quota_only_for_target_device(self):
        text = '/dev/root 900 900 900\n/dev/jobs 125 250 300\n'
        self.assertEqual(probe.quota_free(text, '/dev/jobs'), 125*1024)
        self.assertIsNone(probe.quota_free(text, 'tmpfs'))

    def test_unreachable_system_bus_does_not_free_owner(self):
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '')):
            self.assertTrue(probe.active_owner('example.service'))
        dead = subprocess.CompletedProcess([], 4, 'MainPID=0\nActiveState=inactive\n')
        with patch.object(subprocess, 'run', return_value=dead):
            self.assertFalse(probe.active_owner('example.service'))

    def test_archive_and_policy_outcomes_are_protected(self):
        for ok in [True, False]:
            row = dict(self.row, evaluator=ok, stage='terminal')
            self.assertEqual(guard.eligible([row], {}), 'archive_review')
        self.assertEqual(guard.eligible([dict(row, evaluator=True)], {'trial': {}}), 'archive_review')
        self.assertEqual(guard.eligible([dict(self.row, stage='policy')], {}), 'owner_review')
        self.assertEqual(guard.eligible([dict(self.row, error='ssh failed')]*3, {}), 'repeated_fault')

    def test_resume_does_not_match_label_prefix(self):
        self.file.write_text(json.dumps(self.row))
        (self.root/'trial_other_run_record.json').write_text(json.dumps(dict(self.row, label='trial_other')))
        self.assertEqual(guard.history(self.root, 'trial'), [self.row])

    def test_retry_delay_survives_watcher_restart(self):
        r = dict(self.row, at=guard.now())
        self.assertAlmostEqual(guard.attempt_retry_after([r]*200) - time.time(), 600, delta=2)
        self.assertEqual(guard.attempt_retry_after([r]), 0)

    @patch.object(guard, 'service_state', return_value='active')
    def test_hung_policy_only_alerts(self, _):
        row = dict(self.row, stage='policy', controller_output=str(self.root))
        self.file.write_text(json.dumps(row))
        f = self.root/'model_events.jsonl'
        f.touch()
        guard.os.utime(f, (10, 10))
        with patch.object(subprocess, 'run') as processes:
            result = guard.inspect_lane(*self.args, {}, True)
            self.assertEqual(result['status'], 'progress_unconfirmed')
            processes.assert_not_called()

    @patch.object(guard, 'service_state', return_value='inactive')
    def test_no_attempt_on_blocked_probe_and_no_retry_during_cooldown(self, _):
        with patch.object(guard.shutil, 'disk_usage', return_value=type('D', (), {'free': 3*guard.GIB})), \
             patch.object(guard, 'admission', return_value=(['owner_active'], {})) as probe_call, \
             patch.object(subprocess, 'run') as processes:
            result = guard.inspect_lane(*self.args, {}, True)
            self.assertEqual(guard.inspect_lane(*self.args, result, True), result)
            self.assertEqual(result['status'], 'waiting')
            self.assertEqual(probe_call.call_count, 1)
            processes.assert_not_called()
            self.assertFalse(self.file.exists())

    @patch.object(guard, 'service_state', return_value='inactive')
    def test_dispatch_one_verified_yyf_attempt(self, _):
        self.file.write_text(json.dumps(self.row))
        (self.root/'checks/dispatch.py').write_text('# lane_guard: single-attempt-v1')
        with patch.object(guard.shutil, 'disk_usage', return_value=type('D', (), {'free': 3*guard.GIB})), \
             patch.object(guard, 'admission', return_value=([], self.snap)), \
             patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as proc:
            self.protocol['runs'][0]['route'] = 'other'
            self.assertEqual(guard.inspect_lane(*self.args, {}, True)['status'], 'route_review')
            proc.assert_not_called()
            self.protocol['runs'][0]['route'] = 'yyf'
            self.assertEqual(guard.inspect_lane(*self.args, {}, False)['status'], 'ready')
            proc.assert_not_called()
            self.assertEqual(guard.inspect_lane(*self.args, {}, True)['status'], 'dispatched')
            self.assertEqual(proc.call_args.args[0][-4:], ['s1', '--one', 'trial', '2'])

    def test_render_stall_requires_matching_receipt_and_two_stacks(self):
        row = dict(unit='u', run_id='r')
        first = dict(row, pid=123, clock_index=50, last_capture_mtime=300,
                     private_receipt_pending=True, sample_time=400, unchanged_seconds=600,
                     stack=['orchestrator.py in step', 'in _wait_for_rgb_annotations'])
        self.assertFalse(guard.stalled_capture([first], row))
        second = dict(first, sample_time=460)
        self.assertTrue(guard.stalled_capture([first, second], row))
        for changes in [dict(sample_time=437), dict(stack=[]), dict(unit='other'), dict(pid=321),
                        dict(run_id='other'), dict(last_capture_mtime=333), dict(clock_index=51),
                        dict(unchanged_seconds=5), dict(private_receipt_pending=False)]:
            self.assertFalse(guard.stalled_capture([first, dict(second, **changes)], row))

    def test_sampler_pin_cannot_be_replaced(self):
        (self.root/'checks/sample_camera.py').write_text('raise AssertionError()')
        (self.root/'checks/lane_guard_sampler.sha256').write_text('different')
        with patch.object(subprocess, 'run') as proc:
            self.assertEqual(guard.capture_status(self.root, self.row, {}, 0),
                             {'capture': 'sampler_changed'})
            proc.assert_not_called()
