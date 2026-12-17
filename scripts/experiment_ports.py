"""Reserve a loopback port between cooperating launches and verify its actual Linux owner."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import socket


@contextmanager
def select_port(preferred):
    """Keep the registered port when possible. A kernel socket guards the handoff."""
    for candidate in [preferred] + [0] * 12:
        reservation = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
                    check.bind(('127.0.0.1', candidate))
                    port = check.getsockname()[1]
                    reservation.bind('\0mas-experiment-%d-%d' % (os.getuid(), port))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                continue
            yield port
            return
        finally:
            reservation.close()
    raise RuntimeError('No available loopback port for the wire relay')


def owns_listener(pid, port):
    """A response from an unrelated process must never satisfy a health check."""
    process = Path('/proc')/str(pid)
    needle = '0100007F:%04X' % port
    try:
        with (process/'net/tcp').open() as tcp:
            sockets = {'socket:[' + row[9] + ']' for row in map(str.split, tcp)
                       if len(row) >= 10 and row[1] == needle and row[3] == '0A'}
        if not sockets:
            return False
        for fd in (process/'fd').iterdir():
            try:
                if os.readlink(fd) in sockets:
                    return True
            except FileNotFoundError:
                continue
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
    return False
