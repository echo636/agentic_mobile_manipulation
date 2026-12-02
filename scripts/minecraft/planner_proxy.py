"""Expose planning tools alongside an unchanged upstream Minecraft MCP session."""
import asyncio
import json
import os

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from pydantic import ConfigDict


def block(value):
    return types.TextContent(type='text', text=json.dumps(value, ensure_ascii=False))


class Arguments(ArgModelBase):
    model_config = ConfigDict(extra='allow')

    def model_dump_one_level(self):
        return dict(self.model_extra or {})


async def serve_tools(config, extension, name):
    upstream = StdioServerParameters(command=config['upstream_command'], args=config['upstream_args'],
                                     env=dict(os.environ))
    async with stdio_client(upstream) as streams, ClientSession(*streams) as session:
        await session.initialize()
        specs = list((await session.list_tools()).tools)
        with extension(config, specs, session) as (extra, invoke):
            specs.extend(types.Tool(**s) for s in extra)
            lock = asyncio.Lock()

            def wrap(tool_name):
                async def call(**args):
                    async with lock:
                        return await invoke(tool_name, args)
                return call

            tools = [Tool(name=s.name, description=s.description or '', parameters=s.inputSchema,
                          fn=wrap(s.name), is_async=True, fn_metadata=FuncMetadata(arg_model=Arguments),
                          annotations=s.annotations, meta=s.meta) for s in specs]
            await FastMCP(name, log_level='WARNING', tools=tools).run_stdio_async()
