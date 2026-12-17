"""Lifetime management for one isolated, preflighted robot MCP interpreter."""
from contextlib import contextmanager
import os
from pathlib import Path
import selectors
import subprocess
import tempfile

SCRIPT = Path(__file__).with_name('warm_stdio.py').resolve()


class EpisodeStdio:
    def __init__(self, resources, command, config):
        self.command = command
        self.config = str(config)
        parent = tempfile.gettempdir()
        if len(os.fsencode(parent)) > 80:
            parent = '/dev/shm' if Path('/dev/shm').is_dir() else '/tmp'
        folder = resources.enter_context(tempfile.TemporaryDirectory(prefix='mas-', dir=parent))
        self.address = str(Path(folder) / 'mcp.sock')
        self.args = ['-I', '-S', '-B', str(SCRIPT), 'forward', self.address]

    @contextmanager
    def run(self, prefix, output, timeout):
        command = [self.command, '-B', str(SCRIPT), 'serve', self.address, self.config]
        if prefix:
            command = [*prefix, '--', *command]
        # The server uses a local robot bridge. No model credentials required.
        allowed = ('PATH', 'PYTHONPATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR',
                   'OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS',
                   'MAS_EPISODE_DEADLINE_UNIX', 'MAS_EXECUTION_CLOCK_PATH')
        env = {k: os.environ[k] for k in allowed if k in os.environ}
        env.update(PYTHONNOUSERSITE='1', NO_PROXY='127.0.0.1,localhost,::1')
        with (output / 'mcp_stack.stderr.log').open('ab') as errors:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=errors, env=env, bufsize=0) as child:
                try:
                    with selectors.DefaultSelector() as ready:
                        ready.register(child.stdout, selectors.EVENT_READ)
                        if not ready.select(timeout):
                            raise TimeoutError('Robot MCP listener did not start')
                        if child.stdout.readline() != b'ready\n':
                            raise RuntimeError('Robot MCP listener exited before binding')
                    yield child.pid
                finally:
                    child.stdin.close()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.terminate()
                        try:
                            child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait()
