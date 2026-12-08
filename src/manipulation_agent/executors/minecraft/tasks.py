"""Frozen Minecraft task specifications and their independent evaluator (benchmark side, pure Python).

A task file is JSON:
  task_id, public_instruction, public_context (list of str)       -- the only text the controller may show
  world: {seed, resolution [w, h], gui_scale, initial_commands [...], warmup_ticks, world_path (optional)}
  goal: a condition tree evaluated on the host-side state (never shown to the agent):
    {"all": [cond, ...]} | {"any": [cond, ...]}
    {"inventory_count_at_least": {"items": ["minecraft:oak_log", ...], "count": 3}}
"""
from __future__ import annotations

import json
from pathlib import Path

REQUIRED = ('task_id', 'public_instruction', 'world', 'goal')


def load_task(path) -> dict:
    task = json.loads(Path(path).read_text())
    missing = [k for k in REQUIRED if k not in task]
    if missing:
        raise ValueError(f'task file misses {missing}')
    world = task['world']
    if not isinstance(world.get('seed'), int):
        raise ValueError('world.seed must be an integer')
    task.setdefault('public_context', [])
    world.setdefault('resolution', [960, 540])
    world.setdefault('gui_scale', 2)
    world.setdefault('initial_commands', [])
    world.setdefault('warmup_ticks', 20)        # ticks run after the initial commands (chunk loading after a teleport)
    _check(task['goal'])
    return task


def public_text(task: dict) -> str:
    return '\n'.join([task['public_instruction'], *task.get('public_context', [])])


def _check(cond):
    if not isinstance(cond, dict) or len(cond) != 1:
        raise ValueError(f'a goal condition is a one-key object, got {cond!r}')
    (kind, body), = cond.items()
    if kind in ('all', 'any'):
        if not isinstance(body, list) or not body:
            raise ValueError(f'{kind} needs a non-empty list')
        for c in body:
            _check(c)
    elif kind == 'inventory_count_at_least':
        if not body.get('items') or not isinstance(body.get('count'), int):
            raise ValueError('inventory_count_at_least needs items and an integer count')
    else:
        raise ValueError(f'unknown goal condition {kind}')


def inventory_counts(state: dict) -> dict:
    counts = {}
    for stack in state.get('inventory') or []:
        counts[stack['item']] = counts.get(stack['item'], 0) + int(stack['count'])
    return counts


def evaluate_goal(cond: dict, state: dict):
    """(success, details) for a goal tree on a host state (the mod's per-tick player state)."""
    (kind, body), = cond.items()
    if kind in ('all', 'any'):
        parts = [evaluate_goal(c, state) for c in body]
        ok = all(p[0] for p in parts) if kind == 'all' else any(p[0] for p in parts)
        return ok, {kind: [p[1] for p in parts]}
    counts = inventory_counts(state)
    have = sum(counts.get(item, 0) for item in body['items'])
    return have >= body['count'], {'inventory_count_at_least': {'have': have, 'need': body['count']}}
