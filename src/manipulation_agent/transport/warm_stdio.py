"""Episode-local MCP stdio transport with a reusable SDK interpreter.

The small client is also run by path with -I -S. It copies bytes only. Each
connection constructs fresh SDK sessions and reads the persisted episode state.
A private socket directory and a lifetime pipe belong to one controller.
"""
import os
import socket
import sys


def forward(address):
    import threading

    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(address)

        def send():
            try:
                while block := os.read(0, 65536):
                    stream.sendall(block)
                stream.shutdown(socket.SHUT_WR)
            except OSError:
                stream.close()

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        while block := stream.recv(65536):
            remaining = memoryview(block)
            while remaining:
                remaining = remaining[os.write(1, remaining):]


async def _lines(reader):
    # The SDK owns all JSON parsing. Do not impose StreamReader.readline's
    # default 64 KiB request limit on an otherwise valid tool invocation.
    pending = bytearray()
    while block := await reader.read(65536):
        start = 0
        while (end := block.find(b'\n', start)) >= 0:
            pending.extend(block[start:end + 1])
            yield pending.decode('utf-8', errors='replace')
            pending.clear()
            start = end + 1
        pending.extend(block[start:])
    if pending:
        yield pending.decode('utf-8', errors='replace')


class _Output:
    def __init__(self, writer):
        self.writer = writer

    async def write(self, line):
        self.writer.write(line.encode('utf-8'))

    async def flush(self):
        await self.writer.drain()


async def serve(address, config_path):
    import asyncio
    import json
    from pathlib import Path

    config = json.loads(Path(config_path).read_bytes())
    if not config.get('in_process_robot_stack'):
        raise ValueError('Warm stdio requires the in-process robot stack')
    closed = asyncio.Event()
    loop = asyncio.get_running_loop()
    def parent_exit():
        loop.remove_reader(0)
        closed.set()
    loop.add_reader(0, parent_exit)
    serial = asyncio.Lock()

    async def session(reader, writer):
        try:
            async with serial:
                from mcp.server.stdio import stdio_server
                from manipulation_agent.memory_server import create_server
                from manipulation_agent.transport.robot_stack import in_process_feedback
                async with in_process_feedback(config) as feedback:
                    app = await create_server(feedback, config)
                    # Match FastMCP.run_stdio_async, with the standard SDK
                    # encoder and decoder operating on the private byte stream.
                    server = app._mcp_server
                    async with stdio_server(_lines(reader), _Output(writer)) as streams:
                        await server.run(*streams, server.create_initialization_options())
        except Exception as exc:
            # Report only the exception type, never request or response data.
            print('MCP session failed:', type(exc).__name__, file=sys.stderr, flush=True)
        finally:
            writer.close()

    async with await asyncio.start_unix_server(session, path=address):
        print('ready', flush=True)
        await closed.wait()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'forward':
        forward(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == 'serve':
        import asyncio
        asyncio.run(serve(*sys.argv[2:]))
    else:
        raise SystemExit('Expected forward SOCKET or serve SOCKET CONFIG')
