"""Shared process runner; deadline starts upstream after simulator/MCP initialization."""
from __future__ import annotations

import os
import json
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable

from .types import ClientCapability, ClientRunResult, PreparedProject
from .events import parse_events, successful_finish_event


BWRAP_RETRY_ATTEMPTS = 4
BWRAP_RETRY_WAIT_SECONDS = 10.


def _transient_start_failure(output: Path, returncode) -> str | None:
    """Transient facility start failure before the client produced any model event.

    Matches:
    - bwrap mount races (host autofs mount in transition),
    - 0-event MCP server handshake / required-server initialization timeouts.
    """
    if returncode in (0, None):
        return None
    events, err = output / 'model_events.jsonl', output / 'client.stderr.log'
    if events.exists() and events.stat().st_size > 0:
        return None
    try:
        text = err.read_text(errors='replace')[:65536]
    except OSError:
        return None
    if text.lstrip().startswith('bwrap:') and ('mount' in text):
        return 'bwrap_mount'
    low = text.lower()
    if 'timed out handshaking with mcp server' in low:
        return 'mcp_handshake_timeout'
    if 'required mcp servers failed to initialize' in low:
        return 'mcp_init_failed'
    return None


def _bwrap_start_failure(output: Path, returncode) -> bool:
    """Compatibility helper: True when the start failure is specifically a bwrap mount error."""
    return _transient_start_failure(output, returncode) == 'bwrap_mount'


def run_process(project: PreparedProject, output: Path, timeout: float | None,
                on_start: Callable[[int], None] | None = None, *,
                event_client: str = 'codex', finish_exit_grace: float = 5.0,
                cancel=None) -> ClientRunResult:
    """Retry a failed client start against the same episode. Keep failed-start evidence."""
    retries = []
    started = time.monotonic()
    for attempt in range(1, BWRAP_RETRY_ATTEMPTS + 1):
        remaining = max(0., timeout - (time.monotonic() - started)) if timeout is not None else None
        result = _run_process_once(project, output, remaining, on_start, event_client=event_client,
                                   finish_exit_grace=finish_exit_grace, cancel=cancel)
        reason = (result.cleanup_reason if result.cleanup_reason == 'robot_mcp_unavailable'
                  else _transient_start_failure(output, result.returncode))
        if reason == 'robot_mcp_unavailable' and parse_events(output / 'model_events.jsonl', 'claude').tools_called:
            # A tool request may already have run if the background connection became ready.
            break
        if attempt == BWRAP_RETRY_ATTEMPTS or not reason:
            break
        kept = output / f'client.stderr.bwrap_attempt{attempt}.log'
        (output / 'client.stderr.log').replace(kept)
        if reason == 'robot_mcp_unavailable':
            (output / 'model_events.jsonl').replace(output / f'robot_mcp_start_{attempt}.jsonl')
        retries.append({'attempt': attempt, 'reason': reason, 'returncode': result.returncode,
                        'stderr': kept.name, 'at_unix': time.time()})
        (output / 'bwrap_retries.json').write_text(json.dumps(retries, indent=1) + '\n')
        time.sleep(BWRAP_RETRY_WAIT_SECONDS * attempt)
    return result


def _run_process_once(project: PreparedProject, output: Path, timeout: float | None,
                on_start: Callable[[int], None] | None = None, *,
                event_client: str = 'codex', finish_exit_grace: float = 5.0, cancel=None) -> ClientRunResult:
    started = time.monotonic()
    timed_out = False
    finish_at = finish_monotonic = None
    cleanup_reason = None
    awaiting_claude_catalog = event_client == 'claude'
    kwargs = {"start_new_session": True, "text": True}
    if project.cwd is not None:
        kwargs["cwd"] = str(project.cwd)
    if project.env_overlay:
        kwargs["env"] = {**os.environ, **project.env_overlay}
    with tempfile.TemporaryFile(mode="w+t") as stdin, (output / "model_events.jsonl").open("w") as stdout, (output / "client.stderr.log").open("w") as stderr:
        # A file supplies the complete prompt and EOF even if the client starts
        # reading after the first polling interval. No pipe writes need resuming.
        stdin.write(project.stdin or "")
        stdin.seek(0)
        process = subprocess.Popen(project.argv, stdin=stdin, stdout=stdout, stderr=stderr, **kwargs)
        if on_start:
            on_start(process.pid)
        # stdout remains the unmodified evidence file. Tail complete lines once,
        # without reparsing all previous RGB payloads on each poll.
        with (output / 'model_events.jsonl').open('rb') as stream:
            claude_finish_ids = set()
            while True:
                try:
                    process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    pass
                if event_client in ('codex', 'claude', 'agy') and finish_at is None:
                    while True:
                        offset = stream.tell()
                        line = stream.readline()
                        if not line or not line.endswith(b'\n'):
                            stream.seek(offset)
                            break
                        if awaiting_claude_catalog and b'mcp_servers' in line:
                            try:
                                init = json.loads(line)
                            except (ValueError, UnicodeError):
                                init = {}
                            if init.get('type') == 'system' and init.get('subtype') == 'init':
                                awaiting_claude_catalog = False
                                if (init.get('tools') == [] and any(server.get('name') == 'manipulation'
                                        and server.get('status') in ('pending', 'failed')
                                        for server in init.get('mcp_servers', []) if isinstance(server, dict))):
                                    cleanup_reason = 'robot_mcp_unavailable'
                                    break
                        if event_client == 'claude':
                            if b'mcp__manipulation__finish' not in line and not claude_finish_ids:
                                continue
                            try:
                                event = json.loads(line)
                            except (ValueError, UnicodeError):
                                continue
                            for part in (event.get('message') or {}).get('content') or ():
                                if not isinstance(part, dict):
                                    continue
                                if part.get('type') == 'tool_use' and part.get('name') == 'mcp__manipulation__finish':
                                    claude_finish_ids.add(part['id'])
                                if part.get('type') == 'tool_result' and part.get('tool_use_id') in claude_finish_ids:
                                    claude_finish_ids.discard(part['tool_use_id'])
                                    if successful_finish_event({'type': 'user', 'message': {'content': [part]}}):
                                        finish_at, finish_monotonic = time.time(), time.monotonic()
                            if finish_at is not None:
                                break
                            continue
                        if b'"update_plan"' in line and b'work_boundary_transfer' in line:
                            from ..agent.work_handoff import transferred_work_event
                            try:
                                transfer = transferred_work_event(json.loads(line))
                            except (ValueError, UnicodeError):
                                transfer = False
                            if transfer:
                                finished = time.time()
                                cleanup_reason = 'dag_work_handoff'
                                break
                        if b'"finish"' not in line or (event_client == 'codex' and b'"mcp_tool_call"' not in line):
                            continue
                        try:
                            receipt = successful_finish_event(json.loads(line))
                        except (ValueError, UnicodeError):
                            receipt = False
                        if receipt:
                            finish_at, finish_monotonic = time.time(), time.monotonic()
                            break
                if finish_at is None and project.handoff_request is not None and project.handoff_request.is_file():
                    finished = time.time()
                    cleanup_reason = 'memory_handoff'
                    break
                if cancel is not None and cancel.is_set():
                    finished = time.time()
                    cleanup_reason = 'advisor_request_cancelled'
                    break
                if cleanup_reason == 'robot_mcp_unavailable':
                    finished = time.time()
                    break
                if cleanup_reason == 'dag_work_handoff':
                    break
                if process.poll() is not None:
                    finished = finish_at or time.time()
                    break
                if finish_monotonic is not None:
                    if time.monotonic() - finish_monotonic >= finish_exit_grace:
                        finished = finish_at
                        cleanup_reason = 'client_linger_after_successful_finish'
                        break
                elif timeout is not None and time.monotonic() - started >= timeout:
                    finished = time.time()
                    timed_out = True
                    break
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=20)
    return ClientRunResult(1 if cleanup_reason == 'robot_mcp_unavailable' else process.returncode, timed_out, finished,
                           time.monotonic() - started, process.pid,
                           finish_received=finish_at is not None, cleanup_reason=cleanup_reason)


class ClientAdapter:
    name: str
    required_flags: tuple[str, ...] = ()
    help_args: tuple[str, ...] = ("--help",)

    def resolve_executable(self) -> str | None:
        executable = shutil.which(self.name)
        if executable:
            return executable
        for fallback in getattr(self, "fallback_paths", ()):
            path = Path(fallback).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        return None

    def probe(self) -> ClientCapability:
        executable = self.resolve_executable()
        if executable is None:
            return ClientCapability(self.name, "unavailable", reason="Executable is not installed on PATH")
        try:
            version = subprocess.check_output([executable, "--version"], text=True, stderr=subprocess.DEVNULL, timeout=10).strip()
            if self.required_flags:
                help_text = subprocess.check_output([executable, *self.help_args], text=True, stderr=subprocess.STDOUT, timeout=10)
                missing = [flag for flag in self.required_flags if flag not in help_text]
                if missing:
                    return ClientCapability(self.name, "unsupported", version, executable,
                                            "Required CLI flags missing: " + ", ".join(missing))
            return ClientCapability(self.name, "available", version, executable)
        except (OSError, subprocess.SubprocessError) as exc:
            return ClientCapability(self.name, "unsupported", executable=executable,
                                    reason="CLI capability check failed: " + type(exc).__name__)

    def prepare_project(self, config, instructions: str, tool_names: list[str]) -> PreparedProject:
        raise NotImplementedError

    def run(self, project, output, timeout, on_start=None):
        return run_process(project, output, timeout, on_start, event_client=self.name)

    def parse(self, path: Path):
        return parse_events(path, self.name)
