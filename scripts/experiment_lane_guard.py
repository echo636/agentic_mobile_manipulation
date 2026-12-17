"""Resource-aware watchdog for registered, same-GPU YYF experiment lanes.

Only the dispatcher may create attempts. This watcher observes existing jobs, never
terminates a policy, and never bypasses the simulator's authoritative admission.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import time

GIB = 1024 ** 3
PROBE = Path(__file__).with_name('experiment_worker_probe.py')
ACTIVE = {'active', 'activating', 'deactivating', 'reloading'}
RESOURCE_ERRORS = ('Worker not free ', 'preflight failed:', 'Insufficient space or account quota')
TRANSIENT = ('connection', 'ssh', 'timed out', 'wire relay', 'quota', 'storage', 'space',
             'renderer', 'readback', 'lease', 'gpu', 'cannot allocate', 'capacity', 'cache',
             'no independent terminal evaluation', 'worker ended during initialization')


def read(path, default=None):
    if default is not None and not path.exists():
        return default
    return json.loads(path.read_bytes())


def now():
    return datetime.datetime.now().astimezone().isoformat()


def note(batch, **fields):
    with (batch/'journal.jsonl').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(dict(at=now(), event='lane_guard', **fields)) + '\n')


def attempt_name(row):
    return row['label'] + (('_attempt%d' % row['attempt']) if row['attempt'] > 1 else '')


def history(batch, label):
    paths = [batch/(label+'_run_record.json'), *batch.glob(label+'_attempt[0-9]*_run_record.json')]
    return sorted((r for path in paths if path.is_file() and (r := read(path))['label'] == label),
                  key=lambda r: r['attempt'])


def pending(batch, design, worker):
    for label in design['lanes'][worker]:
        records = history(batch, label)
        if not records:
            return label, records
        r = records[-1]
        name = attempt_name(r)
        if (batch/'checks'/(name+'.sealed')).is_file() and (batch/'scores'/(name+'.json')).is_file():
            continue
        if label in design.get('comparison_members', {}) and r.get('evaluator') is None and (
                r['stage'] in ('terminal', 'infrastructure')):
            continue
        return label, records
    return None, []


def eligible(records, interruptions):
    if not records:
        return 'ready'
    row = records[-1]
    if row.get('evaluator') is True:
        return 'archive_review'
    if attempt_name(row) in interruptions:
        return 'ready'
    if row['stage'] == 'terminal' or row.get('evaluator') is not None:
        return 'archive_review'
    if row['stage'] != 'infrastructure':
        return 'owner_review'
    error = row.get('error') or ''
    if error.startswith(RESOURCE_ERRORS):
        return 'ready'
    if not any(t in error.lower() for t in TRANSIENT):
        return 'fault_review'
    if sum(r.get('error') == error for r in records) >= 3:
        return 'repeated_fault'
    return 'ready'


def lease_info(directory, uuid):
    """Probe the existing shared lock and its owner. Never edit an owner record."""
    key = hashlib.sha256(uuid.encode()).hexdigest()[:24]
    path = directory/('gpu-' + key + '.lock')
    with path.open('a+') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False, None
        meta = path.with_suffix('.json')
        stream.seek(0)
        raw = meta.read_text() if meta.exists() else stream.read()
        owner = json.loads(raw) if raw.strip() else {}
        return True, None if owner.get('released') else owner.get('unit')


def reasons(snap, worker, seed_bytes, startup_gib):
    checks = {
        'owner_active': not snap['owners'],
        'gpu_identity': snap['gpu_uuid'] == worker['expected_gpu_uuid'],
        'gpu_capacity': snap['free_mib'] >= worker['minimum_free_gpu_mib'],
        'bridge_port': snap['port_free'],
        'data_disk': snap['disk_free'] > 40 * GIB + seed_bytes,
        'quota': snap['quota_free'] is None or snap['quota_free'] > 16 * GIB + seed_bytes,
        'account_memory': snap['account_free'] is None or snap['account_free'] >= (startup_gib + 1) * GIB,
        'host_memory': snap['host_free'] > (startup_gib + 2) * GIB,
    }
    return [key for key, ok in checks.items() if not ok]


def admission(batch, pool, worker, arm):
    uuid = worker['expected_gpu_uuid']
    units = set()
    for directory in (Path(pool['shared_lease_dir']), batch.parents[1]/'repaired100_20261009/leases'):
        free, unit = lease_info(directory, uuid)
        if not free:
            return ['lease_held'], {}
        if unit:
            units.add(unit)
    if arm.get('simulation_worker') != worker['id'] or not arm.get('simulation_volume'):
        return ['registration_mismatch'], {}
    request = dict(gpu=worker['gpu'], volume=arm['simulation_volume'], units=sorted(units))
    cmd = shlex.join(['/usr/bin/python3', '-B', '-', json.dumps(request)])
    proc = subprocess.run(worker['ssh'] + [cmd], input=PROBE.read_bytes(), capture_output=True, timeout=32)
    if proc.returncode:
        return ['ssh_unavailable' if proc.returncode == 255 else 'probe_failed'], dict(exit=proc.returncode)
    snap = json.loads(proc.stdout)
    seed = read(batch/'cache_verification.json')['renderer_seed']['bytes']
    if arm.get('renderer_seed_volume', request['volume']) != request['volume']:
        seed = 0
    return reasons(snap, worker, seed, arm.get('measured_startup_gib', 12)), snap


def progress(batch, row, timestamp):
    if not row:
        return {}
    result = dict(stage=row['stage'], attempt=row['attempt'])
    if row['stage'] != 'policy':
        return result
    controller = Path(row['controller_output'])
    wire = batch/'index'/attempt_name(row)/'wire/image_prune_gateway_prune/requests.jsonl'
    files = [controller/'feedback_state.json', controller/'model_events.jsonl', wire]
    mtimes = [p.stat().st_mtime for p in files if p.is_file()]
    if mtimes:
        result['idle_seconds'] = max(0, int(timestamp - max(mtimes)))
    return result


def stalled_capture(samples, row):
    """Require the same owned process and action, plus a blocked native rendering call."""
    if len(samples) < 2:
        return False
    previous, current = samples[-2:]
    for sample in (previous, current):
        if not sample.get('private_receipt_pending') or sample.get('run_id') != row['run_id']:
            return False
        if sample.get('unit') != row['unit'] or sample.get('unchanged_seconds', 0) < 360:
            return False
        frames = sample.get('stack', ())
        if not (any('orchestrator.py' in f and 'in step' in f for f in frames)
                and any('_wait_for_rgb_annotations' in f for f in frames)):
            return False
    return (current['sample_time'] - previous['sample_time'] >= 45
            and all(previous[k] == current[k] for k in ('pid', 'clock_index', 'last_capture_mtime')))


def capture_status(batch, row, last, timestamp):
    """An optional, explicitly pinned sampler can refine an alert, never stop an episode."""
    sampler = batch/'checks/sample_camera.py'
    marker = batch/'checks/lane_guard_sampler.sha256'
    if not marker.is_file():
        return {}
    if hashlib.sha256(sampler.read_bytes()).hexdigest() != marker.read_text().strip():
        return dict(capture='sampler_changed')
    label = attempt_name(row)
    evidence = batch/'evidence'/(label+'_camera_samples.jsonl')

    def samples():
        if not evidence.is_file():
            return []
        return [json.loads(s) for s in evidence.read_text().splitlines()[-2:]]

    previous = samples()
    changed = progress(batch, row, timestamp).get('idle_seconds', 0)
    if previous and previous[-1]['sample_time'] < timestamp - changed - 3:
        previous = []
    if not stalled_capture(previous, row):
        if last.get('attempt') == row['attempt'] and last.get('label') == row['label']:
            if 0 < last.get('sample_after', 0) - timestamp <= 300:
                return {k: last[k] for k in ('capture', 'sample_after') if k in last}
        if previous and timestamp - evidence.stat().st_mtime < 55:
            return dict(capture='awaiting_second_sample')
        try:
            proc = subprocess.run([sys.executable, '-B', str(sampler), label],
                                  capture_output=True, timeout=32)
        except subprocess.TimeoutExpired:
            return dict(capture='probe_timeout', sample_after=timestamp + 300)
        if proc.returncode:
            return dict(capture='no_confirmed_receipt', sample_after=timestamp + 300)
        previous = samples()
    if stalled_capture(previous, row):
        return dict(status='confirmed_render_stall', capture='pending_rgb',
                    clock_index=previous[-1]['clock_index'], evidence=str(evidence))
    return dict(capture='unconfirmed', sample_after=timestamp + 60)


def service_state(unit):
    proc = subprocess.run(['systemctl', '--user', 'is-active', unit], capture_output=True,
                          timeout=10, text=True)
    state = proc.stdout.strip()
    if state not in ACTIVE | {'failed', 'inactive', 'unknown'}:
        raise RuntimeError('systemd state unavailable')
    return state


def delay(failures):
    return min(600, 45 * 2**min(4, failures))


def attempt_retry_after(records):
    """Also throttle admission races when the SSH probe passed but staging failed."""
    if not records or records[-1]['stage'] != 'infrastructure':
        return 0
    latest = records[-1]
    failure = latest.get('error')
    repeats = 0
    for r in reversed(records):
        if r['stage'] != 'infrastructure' or r.get('error') != failure:
            break
        repeats += 1
    if repeats < 2 or not latest.get('at'):
        return 0
    ended = datetime.datetime.fromisoformat(latest['at'].replace('Z', '+00:00'))
    return ended.timestamp() + delay(repeats - 1)


def inspect_lane(batch, prefix, worker, design, protocol, pool, last, apply):
    label, records = pending(batch, design, worker)
    unit = prefix + '-' + worker
    base = dict(worker=worker, label=label, unit=unit)
    if not label:
        return dict(base, status='complete')
    t = time.time()
    state = service_state(unit)
    row = records[-1] if records else None
    if state in ACTIVE:
        details = progress(batch, row, t)
        status = 'progress_unconfirmed' if details.get('idle_seconds', 0) >= 900 else 'running'
        info = dict(base, status=status, **details)
        if apply and status == 'progress_unconfirmed':
            info.update(capture_status(batch, row, last, t))
        return info
    arm = next(r for r in protocol['runs'] if r['id'] == label)
    if arm.get('route') != 'yyf':
        return dict(base, status='route_review')
    rule = eligible(records, read(batch/'infrastructure_interruptions.json', {}))
    if rule != 'ready':
        return dict(base, status=rule)
    attempt = row['attempt'] + 1 if row else 1
    if last.get('label') != label or last.get('next_attempt') != attempt:
        last = {}
    if apply and 0 < last.get('retry_after', 0) - t <= 600:
        return last
    retry = attempt_retry_after(records)
    if apply and 0 < retry - t <= 600:
        return dict(base, status='waiting', reasons=['admission_backoff'],
                    next_attempt=attempt, retry_after=retry)
    candidate = next(w for w in pool['workers'] if w['id'] == worker)
    root = Path(protocol['local_controller_root'])
    local_free = shutil.disk_usage(root).free
    # Reserve space for controller events before touching any remote caches.
    if local_free < GIB:
        blocked, snap = ['controller_disk'], {}
    else:
        try:
            blocked, snap = admission(batch, pool, candidate, arm)
        except subprocess.TimeoutExpired:
            blocked, snap = ['probe_timeout'], {}
    base.update(next_attempt=attempt, gpu_uuid=candidate['expected_gpu_uuid'], probe=snap,
                controller_free=local_free, checked_at=now())
    if blocked:
        count = last.get('blocked_checks', 0) if last.get('reasons') == blocked else 0
        return dict(base, status='waiting', reasons=blocked, blocked_checks=count + 1,
                    retry_after=t + delay(count))
    if not apply:
        return dict(base, status='ready')
    # A fresh dispatcher starts just one checked label under its original lane lock.
    # The dispatcher rechecks label and attempt, then full simulation admission runs.
    if '# lane_guard: single-attempt-v1' not in (batch/'checks/dispatch.py').read_text():
        return dict(base, status='incompatible_dispatcher')
    if state == 'failed':
        subprocess.run(['systemctl', '--user', 'reset-failed', unit], capture_output=True, timeout=10)
    cmd = ['systemd-run', '--user', '--unit='+unit, '--working-directory='+str(batch),
           '/usr/bin/python3', '-Bu', str(batch/'checks/dispatch.py'), worker, '--one', label, str(attempt)]
    run = subprocess.run(cmd, capture_output=True, timeout=15)
    return dict(base, status='dispatched' if run.returncode == 0 else 'launch_failed',
                returncode=run.returncode, retry_after=t+120)


def cycle(batch, prefix, last, apply):
    design = read(batch/'design.json')
    protocol = read(batch/'physical_protocol.json')
    pool = read(batch/'workers.json')
    lanes = {}
    for worker in design['lanes']:
        prev = last.get(worker, {})
        try:
            info = inspect_lane(batch, prefix, worker, design, protocol, pool, prev, apply)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, StopIteration,
                subprocess.SubprocessError) as exc:
            info = dict(status='probe_error', worker=worker, error_type=type(exc).__name__)
        keys = ('label', 'status', 'reasons', 'error_type', 'next_attempt')
        changed = any(prev.get(k) != info.get(k) for k in keys)
        if apply and (changed or info.get('status') == 'dispatched' and info != prev):
            note(batch, **info)
        lanes[worker] = info
    return lanes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batch', type=Path)
    parser.add_argument('prefix')
    parser.add_argument('--apply', action='store_true', help='dispatch eligible registered arms')
    args = parser.parse_args()
    batch = args.batch.resolve()
    if not args.apply:
        print(json.dumps(cycle(batch, args.prefix, {}, False), indent=2))
        return
    path = batch/'lane_health.json'
    with (batch/'checks/lane_guard.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lanes = read(path, {}).get('lanes', {})
        source = hashlib.sha256(Path(__file__).read_bytes() + PROBE.read_bytes()).hexdigest()
        while True:
            lanes = cycle(batch, args.prefix, lanes, True)
            state = dict(at=now(), host=socket.gethostname(), pid=os.getpid(), interpreter=sys.executable,
                         source_sha256=source, output=str(path), lanes=lanes)
            tmp = path.with_suffix('.new')
            tmp.write_text(json.dumps(state, indent=2)+'\n')
            tmp.replace(path)
            if all(lane['status'] == 'complete' for lane in lanes.values()):
                break
            time.sleep(30)


if __name__ == '__main__':
    main()
