"""The only module that imports LiveCraft: one Minecraft 1.21.1 client in tick-locked step mode.

Runs in the LiveCraft Python (>= 3.12, with our fork's ``core`` on PYTHONPATH so ``probe(grid=...)`` exists).
Frames are RGB numpy arrays; ``png`` encodes one. ``hud`` is the player-readable HUD/F3/inventory state of the
last tick (read without advancing the game). ``command``/``probe``/``state``/``executor`` are host-only and executor-private.
"""
from __future__ import annotations

from typing import Iterable, Optional, Sequence


class LiveCraftSession:
    def __init__(self, *, seed: int, resolution: Sequence[int] = (960, 540), gui_scale: int = 2, gpu: int = 0,
                 initial_commands: Iterable[str] = (), world_path=None, video_dir=None, max_action_ticks: int = 400,
                 warmup_ticks: int = 20):
        from livecraft import MinecraftEnv   # noqa: deferred so CPU tests never need the game
        self.max_action_ticks = int(max_action_ticks)
        self.env = MinecraftEnv(resolution=tuple(int(v) for v in resolution), gui_scale=int(gui_scale), gl='egl',
                                gpu=int(gpu), visual_state=True, timing_mode='step',
                                initial_commands=tuple(initial_commands), max_action_ticks=self.max_action_ticks,
                                warmup_ticks=int(warmup_ticks),
                                world_path=world_path, video_dir=video_dir)
        obs, info = self.env.reset(seed=int(seed))
        self.frame = obs['image']
        self.info = info
        self.last_hud = self.hud()

    @property
    def tick_count(self) -> int:
        return int(self.info.get('tick', 0))

    def tick(self, action: Optional[dict] = None, frames: int = 1):
        """Hold `action` for `frames` ticks (split into chunks; keys held across chunks stay down).
        Returns (frame, hud) of the last tick. frames=0 returns the current frame and HUD."""
        action = dict(action or {})
        remaining = int(frames)
        first = True
        while remaining > 0:
            n = min(remaining, self.max_action_ticks)
            step = dict(action) if first else {k: v for k, v in action.items() if k not in ('camera', 'dwheel')}
            obs, _, _, _, info = self.env.step({**step, 'frames': n})
            self.frame, self.info = obs['image'], info
            remaining -= n
            first = False
        if frames > 0:
            self.last_hud = self.info.get('hud') or self.hud()
        return self.frame, self.last_hud

    def turn_frames(self, turns: Sequence[Sequence[float]]):
        """One tick per camera turn, back to back; returns the frame after each turn and the final HUD."""
        segments = [{'camera': [float(p), float(y)], 'frames': 1} for p, y in turns]
        obs, _, _, _, info = self.env.step_sequence(segments, keyframes=True)
        self.frame, self.info = obs['image'], info
        self.last_hud = info.get('hud') or self.hud()
        return list(info['keyframes']), self.last_hud

    def hud(self) -> dict:
        with self.env._condition:          # same guard as LiveCraft's EvaluationReader
            return self.env._backend.hud()

    def executor(self, **query) -> dict:
        """Executor inventory operation of our LiveCraft fork (craft / put / take / hotbar); never advances the game.
        Host-side and executor-private, like command/probe."""
        with self.env._condition:
            return self.env._backend.executor(**query)

    def command(self, command: str) -> dict:
        return self.env.evaluation.command(command)

    def probe(self, **query) -> dict:
        return self.env.evaluation.probe(**query)

    def state(self) -> dict:
        return self.env.evaluation.read_state()

    @staticmethod
    def png(frame) -> bytes:
        import cv2
        ok, data = cv2.imencode('.png', cv2.cvtColor(frame, cv2.COLOR_RGB2BGR))
        if not ok:
            raise RuntimeError('PNG encoding failed')
        return data.tobytes()

    def close(self):
        self.env.close()
