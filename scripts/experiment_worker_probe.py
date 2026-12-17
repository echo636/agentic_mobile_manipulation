"""Read-only worker snapshot for experiment_lane_guard. No imports from the robot runtime."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

GIB = 1024 ** 3


def command(*args, env=None):
    return subprocess.check_output(args, text=True, timeout=8, env=env).strip()


def quota_free(text, device):
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == [device]:
            used, soft, hard = (int(v.rstrip('*')) for v in fields[1:4])
            limits = [n for n in (soft, hard) if n]
            if limits:
                return (min(limits) - used) * 1024
    return None


def active_owner(unit):
    runtime = '/run/user/%d' % os.getuid()
    env = dict(os.environ, XDG_RUNTIME_DIR=runtime,
               DBUS_SESSION_BUS_ADDRESS='unix:path=' + runtime + '/bus')
    # An unloaded transient service can return exit 4 even with complete metadata.
    cmd = ['systemctl', '--user', 'show', '-p', 'ActiveState,MainPID', '--', unit]
    proc = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=6)
    rows = set(proc.stdout.splitlines())
    return not ('MainPID=0' in rows and rows.intersection({'ActiveState=inactive', 'ActiveState=failed'}))


def snapshot(request):
    gpu = request['gpu']
    uuid, free = command('nvidia-smi', '-i', str(gpu), '--query-gpu=uuid,memory.free',
                         '--format=csv,noheader,nounits').split(',')
    volume = Path(request['volume'])
    if not volume.is_mount() and volume != Path('/dev/shm'):
        raise ValueError('volume unavailable')
    device = command('df', '--output=source', str(volume)).splitlines()[-1].strip()
    quota = subprocess.run(['quota', '-wvl'], text=True, capture_output=True, timeout=8)
    if quota.returncode and not quota.stdout.strip():
        raise RuntimeError('quota unavailable')
    group = Path('/sys/fs/cgroup/user.slice') / ('user-%s.slice' % os.getuid())
    limit = (group/'memory.max').read_text().strip()
    stats = dict((k, int(v)) for k, v in
                 (line.split() for line in (group/'memory.stat').read_text().splitlines()))
    clean = max(0, stats['file'] - sum(stats.get(k, 0) for k in
                                      ('shmem', 'file_dirty', 'file_writeback')))
    work = max(0, int((group/'memory.current').read_text()) - clean - stats.get('slab_reclaimable', 0))
    available = next(int(line.split()[1]) * 1024 for line in Path('/proc/meminfo').read_text().splitlines()
                     if line.startswith('MemAvailable:'))
    with socket.socket() as port:
        port.settimeout(2)
        import errno
        port_free = port.connect_ex(('127.0.0.1', 25320 + gpu)) == errno.ECONNREFUSED
    return dict(host=socket.gethostname(), interpreter=sys.executable, pid=os.getpid(),
                gpu_uuid=uuid.strip(), free_mib=int(free), port_free=port_free, volume=str(volume),
                disk_free=shutil.disk_usage(volume).free, quota_free=quota_free(quota.stdout, device),
                account_free=None if limit == 'max' else int(limit) - work,
                host_free=available, owners=[u for u in request['units'] if active_owner(u)])


if __name__ == '__main__':
    print(json.dumps(snapshot(json.loads(sys.argv[1]))))
