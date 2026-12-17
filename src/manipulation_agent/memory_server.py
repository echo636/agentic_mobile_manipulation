"""Optional episode memory around the actor's public robot tools."""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
from pathlib import Path

from .agent.state_memory import StateMemory, STATE_MEMORY_LABEL_KEYS, state_memory_catalog
from .agent.vista_harness import VisualMemoryStore, VistaNotes, camera_point, vista_catalog
from .records import write_json


def memory_catalog(catalog, config):
    progress_tool = 'update_plan' if config.get('dag_progress') else None
    if config.get('actor_solver'):
        from .agent.rolling_schedule import TOOL
        from .agent import schedule_execution
        solver = schedule_execution.tool(TOOL) if config.get('schedule_execution_review') else TOOL
        catalog = [*catalog, solver]
        if not config.get('schedule_execution_review'):
            progress_tool = TOOL['name']
    if config.get('interaction_memory'):
        if not config['visual_history'] or not config['state_memory']:
            raise ValueError('Interaction memory requires visual history and state memory')
        from .agent.interaction_memory import TOOL as interaction_tool
        catalog = [*catalog, interaction_tool]
    return vista_catalog(state_memory_catalog(catalog, enabled=config['state_memory']),
                         visual_memory=config['visual_history'], notes=config['notes'], progress_tool=progress_tool)


class EpisodeMemory:
    def __init__(self, config):
        self.root = Path(config['directory'])
        self.root.mkdir(parents=True, exist_ok=True)
        self.gallery = VisualMemoryStore(self.root / 'images.json') if config['visual_history'] else None
        self.interactions = None
        if config.get('interaction_memory'):
            from .agent.interaction_memory import InteractionMemory
            self.interactions = InteractionMemory(self.root / 'interactions.json',
                                                  lambda ref: self.image_path(ref).read_bytes())
        self.schedule = None
        if config.get('actor_solver'):
            from .agent.rolling_schedule import ScheduleLedger
            self.schedule = ScheduleLedger(self.root, clock_review=config.get('schedule_clock_review', False),
                                           execution_review=config.get('schedule_execution_review', False))
        scene_only = config.get('dag_progress') or (
            config.get('actor_solver') and not config.get('schedule_execution_review'))
        self.notes = (VistaNotes(self.root / 'notes.json', scene_only=bool(scene_only))
                      if config['notes'] else None)
        self.ledger = None
        if config['state_memory']:
            path = self.root / 'state.json'
            if path.exists():
                self.ledger = StateMemory.from_dict(json.loads(path.read_text()))
            else:
                self.ledger = StateMemory()
                self.ledger.hand_holding['status'] = 'unknown'
        self.step_limit = config['rolling_steps']
        self.image_limit = config['rolling_images']
        self.filtered_hand = bool(config.get('filtered_hand'))
        self.steps = self.images = 0
        self.due = False

    def image_path(self, ref):
        return self.root / ('frame-' + hashlib.sha256(ref.encode()).hexdigest())

    def record(self, name, args, body, parts):
        obs = body.get('observation') or {}
        frames = obs.get('images') or []
        # The upstream contract puts the current four images first. Derived comparison
        # panels and historical attachments never get indexed as a current camera.
        images = [p for p in parts if p.type == 'image']
        history = []
        if self.gallery and frames:
            if len(images) < len(frames):
                raise ValueError('Missing public camera attachment')
            for frame, part in zip(frames, images):
                path = self.image_path(frame['image_ref'])
                if not path.exists():
                    data = base64.b64decode(part.data)
                    if hashlib.sha256(data).hexdigest() != frame['sha256']:
                        raise ValueError('Camera attachment differs from the advertised frame')
                    tmp = path.with_suffix('.tmp')
                    tmp.write_bytes(data)
                    tmp.replace(path)
            if self.interactions:
                # A failure in optional historical recall must not lose a completed motor receipt.
                try:
                    info, history = self.interactions.observe(name, args, body, self.gallery)
                    if info is not None:
                        body['interaction_history'] = info
                except Exception as exc:
                    logging.getLogger(__name__).warning('Interaction memory unavailable (%s)', type(exc).__name__)
            if not (name == 'initialize' and args.get('reference_image_ref')):
                self.gallery.observe(name, args, body)
        if self.schedule and name in ('initialize','act','look') and not args.get('reference_image_ref'):
            self.schedule.observe(body, primitive=args.get('primitive') if name == 'act' else name)
            if name == 'initialize' and (schedule := self.schedule.current()) is not None:
                body['schedule'] = schedule
        if self.ledger and name in {'initialize', 'act', 'look'}:
            # Accept only public receipt fields. In particular, never give the ledger
            # simulator odometry, attachment handles, material states or evaluator data.
            public = {key: body[key] for key in ('ok', 'outcome', 'observation', 'execution_budget', 'robot_time', 'elapsed_robot_seconds', 'effect', 'error') if key in body}
            hand = body.get('hand') or {}
            measured = self.filtered_hand or hand.get('source') == 'gripper_sensor'
            if hand.get('state') in ('empty', 'holding') and measured:
                public['robot'] = {'hand': 'empty' if hand['state'] == 'empty' else 'holding_item'}
            self.ledger.observe(name, args, public)
            write_json(self.root / 'state.json', self.ledger.to_dict())
            body['state_memory'] = self.ledger.public_view()
        if name == 'initialize' and self.notes and self.notes.updates_count:
            body['notes'] = self.notes.read()
        if name in ('act','look') and frames and (body.get('error') or {}).get('action_step_used') is not False:
            self.steps += 1
        self.count_images(len(images) + len(history), body)
        return history

    def count_images(self, count, body):
        self.images += count
        if self.steps > 0 and ((self.step_limit and self.steps >= self.step_limit) or
                (self.image_limit and self.images >= self.image_limit)):
            self.due = True
            write_json(self.root / 'handoff-due.json', {'steps': self.steps, 'images': self.images})
            body['rolling_handoff'] = {
                'due': True,
                'message': 'Save useful observations, then request your next robot action to continue in a new session.',
            }

    async def recall(self, name, args):
        if name == 'solve_schedule':
            try:
                return self.schedule.apply(args), []
            except (ValueError, KeyError, TypeError) as exc:
                return {'ok': False, 'error': str(exc)}, []
        if name == 'recall_interaction':
            body, images = await asyncio.to_thread(self.interactions.query, **args)
            self.count_images(len(images), body)
            return body, images
        if name == 'visual_history':
            return self.gallery.query_history(**args), []
        if name == 'inspect_views':
            body, images = await asyncio.to_thread(
                self.gallery.inspect, args, lambda ref: self.image_path(ref).read_bytes(), limit_repeats=False)
            self.count_images(len(images), body)
            return body, images
        if name == 'read_notes':
            return self.notes.read(), []
        return self.notes.update(**args, step=self.gallery.step if self.gallery else
                                 (self.ledger.steps_observed if self.ledger else self.steps)), []


async def create_server(session, config):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools import Tool
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
    from pydantic import ConfigDict
    from jsonschema import Draft202012Validator

    class Arguments(ArgModelBase):
        model_config = ConfigDict(extra='allow')
        def model_dump_one_level(self):
            return dict(self.model_extra or {})

    memory = EpisodeMemory(config)
    lock = asyncio.Lock()
    upstream = (await session.list_tools()).tools
    existing = {s.name for s in upstream}
    catalog = memory_catalog([s.model_dump(exclude_none=True, by_alias=True) for s in upstream], config)

    def attach(parts, images):
        for caption, data in images:
            parts.extend([types.TextContent(type='text', text=caption),
                          types.ImageContent(type='image', mimeType='image/jpeg', data=base64.b64encode(data).decode())])

    def wrap(spec):
        name = spec['name']
        validator = Draft202012Validator(spec['inputSchema']) if name not in existing else None
        async def invoke(**args):
            if name == 'finish' and not (memory.due and args.get('outcome') == 'blocked'):
                return await session.call_tool(name, args)
            async with lock:
                if name not in existing:
                    validator.validate(args)
                    body, images = await memory.recall(name, args)
                    parts = [types.TextContent(type='text', text=json.dumps(body, ensure_ascii=False))]
                    attach(parts, images)
                    return types.CallToolResult(content=parts)
                if memory.due and name in ('act', 'look', 'finish'):
                    write_json(memory.root / 'handoff-request.json', {'tool': name})
                    body = {
                        'ok': False, 'error': {'code': 'rolling_handoff_checkpoint', 'action_step_used': False},
                        'rolling_handoff': {'due': True},
                    }
                    if name == 'finish':
                        body['closed'] = False
                    return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(body))])
                canonical_target = None
                target = args.get('target')
                if name == 'act' and memory.gallery and isinstance(target, dict):
                    ref = target.get('image_ref')
                    if isinstance(ref, str) and ref.startswith('crop-'):
                        geometry = memory.gallery.crops.get(ref)
                        try:
                            if geometry is None:
                                raise ValueError('Use a crop from the current observation or its current camera view.')
                            canonical_target = {**target, 'image_ref': geometry['source'],
                                                'point': camera_point(target.get('point'), geometry)}
                        except ValueError as exc:
                            return types.CallToolResult(isError=True, content=[types.TextContent(
                                type='text', text=json.dumps({'ok': False, 'error': {
                                    'code': 'invalid_crop_target', 'message': str(exc), 'action_step_used': False}}))])
                        args = {**args, 'target': canonical_target}
                forwarded = args
                if name == 'act' and memory.ledger:
                    forwarded = {k: v for k, v in args.items() if k not in STATE_MEMORY_LABEL_KEYS}
                result = await session.call_tool(name, forwarded)
                if canonical_target is not None:
                    # Outer DAG reviewers match selections to the original camera frames.
                    result = result.model_copy(update={'meta': {**(result.meta or {}),
                                                                'resolved_camera_target': canonical_target}})
                if name not in ('initialize', 'act', 'look') or result.isError or not result.content:
                    return result
                first, *parts = result.content
                if first.type != 'text':
                    return result
                body = json.loads(first.text)
                history = memory.record(name, args, body, parts)
                attach(parts, history)
                return result.model_copy(update={'content': [first.model_copy(update={
                    'text': json.dumps(body, ensure_ascii=False)}), *parts]})
        return invoke

    return FastMCP('robot-episode-memory', log_level='WARNING', tools=[
        Tool(name=s['name'], description=s.get('description', ''), parameters=s['inputSchema'],
             fn=wrap(s), is_async=True, fn_metadata=FuncMetadata(arg_model=Arguments),
             annotations=types.ToolAnnotations(**s['annotations']) if s.get('annotations') else None,
             meta=s.get('_meta')) for s in catalog])


async def run(config):
    if config.get('in_process_robot_stack'):
        from .transport.robot_stack import in_process_feedback
        async with in_process_feedback(config) as session:
            await (await create_server(session, config)).run_stdio_async()
        return

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    server = StdioServerParameters(command=config['upstream_command'], args=config['upstream_args'], env=dict(os.environ))
    async with stdio_client(server) as streams, ClientSession(*streams) as session:
        await session.initialize()
        await (await create_server(session, config)).run_stdio_async()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    asyncio.run(run(json.loads(parser.parse_args().config.read_text())))
