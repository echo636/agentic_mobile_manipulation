import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import unittest

path = Path(__file__).resolve().parents[1]/'scripts/experiment_ports.py'
spec = importlib.util.spec_from_file_location('experiment_ports', path)
ports = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ports)


class PortTests(unittest.TestCase):
    def test_conflict_and_ownership(self):
        with socket.socket() as other, subprocess.Popen(['sleep', '3']) as child:
            try:
                other.bind(('127.0.0.1', 0))
                other.listen()
                occupied = other.getsockname()[1]
                with ports.select_port(occupied) as port:
                    self.assertNotEqual(port, occupied)
                    self.assertTrue(ports.owns_listener(os.getpid(), occupied))
                    self.assertFalse(ports.owns_listener(child.pid, occupied))
                    self.assertFalse(ports.owns_listener(os.getpid(), port))
            finally:
                child.terminate()

    def test_hand_off_until_released(self):
        with ports.select_port(0) as first:
            with ports.select_port(first) as second:
                self.assertNotEqual(first, second)
            with socket.socket() as real:
                real.bind(('127.0.0.1', first))
                self.assertFalse(ports.owns_listener(os.getpid(), first))
                real.listen()
                self.assertTrue(ports.owns_listener(os.getpid(), first))
        with ports.select_port(first) as available:
            self.assertEqual(available, first)
