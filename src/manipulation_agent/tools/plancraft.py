"""Expose the published Plancraft Gym action space to the visual actor and DAG advisor."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import time
from typing import Literal

from mcp import types
from mcp.server.fastmcp import FastMCP

from ..records import write_json

INSTRUCTIONS = """You control a Plancraft crafting table. Call initialize for the objective and current RGB.
The crafting grid is [A1] through [C3] in row-major order. Output is [0]; [I1] through [I36] are
inventory slots in row-major order. Read item identities and quantities from RGB. Use act to send
one official move, smelt, or impossible action. Use look to revisit a previously seen observation.
After the upstream environment terminates, call finish. Keep a single episode throughout."""


def text_block(body):
    return types.TextContent(type='text', text=json.dumps(body))


class Episode:
    def __init__(self, root, split, index):
        from plancraft.simple import PlancraftGymWrapper, get_plancraft_examples
        self.root = root
        self.env = PlancraftGymWrapper(get_plancraft_examples(split)[index], use_text_inventory=False)
        self.obs, *_ = self.env.step()
        self.objective = self.obs['text']
        record = root/'validation.json'
        self.record = json.loads(record.read_text()) if record.exists() else dict(
            split=split, index=index, id=self.env.example.id, task=self.objective, started=time.time(),
            status='running', limit=self.env.max_steps, host=socket.gethostname(), python=sys.executable,
            gpu_uuid=None, pid=os.getpid())
        self.log = root/'steps.jsonl'
        if self.log.exists():
            for line in self.log.read_text().splitlines():
                self.obs, *_ = self.env.step(json.loads(line)['action'])
        self.save()

    def save(self):
        write_json(self.root/'validation.json', self.record)

    def image(self, revision):
        from PIL import Image
        path = self.root/f'screen-{revision:03}.png'
        if revision == self.env.current_step and 'image' in self.obs and not path.exists():
            buf = io.BytesIO()
            Image.fromarray(self.obs['image']).save(buf, format='PNG')
            path.write_bytes(buf.getvalue())
        if not path.exists():
            return None
        blob = path.read_bytes()
        with Image.open(io.BytesIO(blob)) as img:
            width, height = img.size
        digest = hashlib.sha256(blob).hexdigest()
        frame = dict(image_ref=f'{revision}-{digest[:12]}', view='front', width=width, height=height,
                     mime_type='image/png', sha256=digest)
        return frame, types.ImageContent(type='image', mimeType='image/png', data=base64.b64encode(blob).decode())

    def reply(self, before=None):
        rev = self.env.current_step
        body = dict(ok=True, task=self.objective, feedback=self.obs['text'], revision=rev,
                    terminal=self.record['status'] != 'running')
        current = self.image(rev)
        if current is None:
            return [text_block(body)]
        frame, pixels = current
        body['observation'] = dict(revision=rev, observation_mode='rgb_only', images=[frame])
        if before is None or before == rev:
            return [text_block(body), pixels]
        old = self.image(before)
        if old is None:
            return [text_block(dict(ok=False, error='Observation unavailable', revision=rev))]
        old_frame, old_pixels = old
        body['reference_image'] = dict(image=old_frame,revision=before)
        return [text_block(body), pixels, old_pixels]

    def execute(self, revision, command):
        if revision != self.env.current_step or self.record['status'] != 'running':
            return [text_block(dict(ok=False, revision=self.env.current_step,
                                    terminal=self.record['status'] != 'running', error='Stale or terminal action'))]
        self.obs, reward, done, truncated, info = self.env.step(command)
        row = dict(revision=revision,action=command,step=self.env.current_step,reward=reward,
                   done=done,truncated=truncated,info=info,at=time.time())
        with self.log.open('a') as stream:
            print(json.dumps(row), file=stream)
        self.record.update(steps=self.env.current_step,reward=reward,truncated=truncated)
        if done or truncated:
            self.record.update(status='passed' if reward else 'failed',reason=info.get('reason'),
                               elapsed_s=round(time.time()-self.record['started'],2))
        self.save()
        return self.reply()


def server(root=None, split=None, index=None):
    app = FastMCP('plancraft-player', log_level='WARNING')
    episode = None

    @app.tool()
    def initialize():
        """Observe the current official task and GUI. Calling again preserves progress."""
        nonlocal episode
        if episode is None:
            episode = Episode(root, split, index)
        return episode.reply()

    @app.tool()
    def act(intent: str, revision: int, primitive: Literal['move','smelt','impossible'], arguments: str):
        """Play one official action: for move/smelt pass 'from [Source] to [Target] with quantity N'.
        For impossible pass the reason for stopping. Use the current observation revision."""
        if episode is None:
            return [text_block(dict(ok=False,error='Initialize first'))]
        return episode.execute(revision, f'{primitive}: {arguments}')

    @app.tool()
    def look(revision: int):
        """Review the current GUI together with a recorded GUI at the requested revision."""
        return episode.reply(before=revision) if episode else [text_block(dict(ok=False,error='Initialize first'))]

    @app.tool()
    def finish(reason: str):
        """Close the episode after task completion or when blocked."""
        if episode is None:
            return [text_block(dict(ok=False,error='Initialize first'))]
        if episode.record['status'] == 'running':
            episode.record.update(status='failed',reward=0,reason='agent_stopped_before_goal',
                                  elapsed_s=round(time.time()-episode.record['started'],2))
        episode.record.update(finish_received=True, finish_reason=reason)
        episode.save()
        return [text_block(dict(ok=True,closed=True))]

    return app


def catalog():
    return [t.model_dump() for t in asyncio.run(server().list_tools())]


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--split', required=True)
    parser.add_argument('--index', required=True, type=int)
    args = parser.parse_args()
    server(args.output, args.split, args.index).run()
