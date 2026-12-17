"""Run the standard robot and feedback MCP servers in the memory process.

Each internal link stays an initialized SDK session. Only its transport changes.
Custom commands, transports and virtual environments require the stdio path.
"""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from .. import evidence_server, mcp_server


def _argument(config, module, flag):
    command = config.get('upstream_command')
    args = config.get('upstream_args')
    # Resolving symlinks here would conflate different virtual environments.
    if (not isinstance(command, str) or os.path.abspath(command) != os.path.abspath(sys.executable)
            or not isinstance(args, list) or len(args) != 4 or not isinstance(args[3], str)
            or args[:3] != ['-m', 'manipulation_agent.' + module, flag]):
        raise ValueError('In-process robot stack requires the standard ' + module + ' in this interpreter')
    return args[3]


def stack_config(config):
    path = Path(_argument(config, 'evidence_server', '--config'))
    feedback = json.loads(path.read_bytes())
    url = _argument(feedback, 'mcp_server', '--bridge')
    parts = urlsplit(url)
    if (parts.scheme != 'http' or not parts.hostname or not parts.port or parts.username is not None
            or parts.path not in ('', '/') or parts.query or parts.fragment):
        raise ValueError('Expected a loopback bridge URL with an explicit port')
    mcp_server.loopback_host(parts.hostname)
    return feedback, url


@asynccontextmanager
async def in_process_feedback(config):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    feedback, url = stack_config(config)
    async with connect(await mcp_server.create_server(url)) as motor:
        async with connect(await evidence_server.create_server(motor, feedback)) as session:
            yield session
