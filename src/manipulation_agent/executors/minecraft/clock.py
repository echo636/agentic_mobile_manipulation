"""Robot time for the Minecraft backend: the game ticks that actually passed in the world (benchmark side).

Unlike the OmniGibson accounting clock (nominal speeds, physics not advanced), every tick charged here was really
simulated: walking advances the world by the walking time of the planned path, mining by the ticks the attack
button was held, waiting by the waited ticks, and each four-view observation by its four turning ticks.
The public block per action keeps the RobotClock shape ({this_call: {travel_m, travel_s, manipulation_s, wait_s},
total_s}) so receipts and state memory need no change. Observation ticks count in total_s only.
"""
from __future__ import annotations

import json
import time

from ...runtime.robot_clock import RobotClock

VERSION = 'game_tick_clock_v1'
KINDS = ('travel', 'look', 'manipulation', 'wait', 'observation')
NOT_MANIPULATION = frozenset({'navigate_to', 'look', 'wait'})


class TickClock(RobotClock):
    def __init__(self, tick_rate: float = 20.0):
        super().__init__()
        self.tick_rate = float(tick_rate)
        self.tick_counts = {kind: 0 for kind in KINDS}
        self._action = None
        self._primitive = None

    def seconds(self, kind: str) -> float:
        return self.tick_counts[kind] / self.tick_rate

    @property
    def manipulation_s(self):
        return self.seconds('manipulation')

    @property
    def total_s(self):
        return sum(self.tick_counts.values()) / self.tick_rate

    def charge(self, kind: str, ticks: int, distance_m: float = 0.0):
        ticks = int(ticks)
        if kind not in self.tick_counts or ticks < 0 or distance_m < 0:
            raise ValueError(f'bad charge {(kind, ticks, distance_m)}')
        self.tick_counts[kind] += ticks
        if kind in ('travel', 'look'):
            self.travel_s += ticks / self.tick_rate
        if kind == 'look':
            self.turn_s += ticks / self.tick_rate
        if kind == 'wait':
            self.wait_s += ticks / self.tick_rate
        if distance_m:
            self.travel_m += distance_m
            self.motions += 1
        if self._action is not None:
            self._action[kind] += ticks
            self._action['distance_m'] += distance_m

    def begin_action(self, primitive):
        self.in_action = True
        self._primitive = primitive
        self._action = {**{kind: 0 for kind in KINDS}, 'distance_m': 0.0}

    def end_action(self, backend, primitive, *, error=None):
        a = self._action or {**{kind: 0 for kind in KINDS}, 'distance_m': 0.0}
        self.actions += 1
        if primitive not in NOT_MANIPULATION:
            if a['manipulation'] > 0:
                self.manipulation_count += 1
                if error is not None:
                    self.failed_attempts_charged += 1
            elif error is not None:
                self.refused_acts += 1
        rate = self.tick_rate
        self.last_action = {'this_call': {'travel_m': round(a['distance_m'], 2),
                                          'travel_s': round((a['travel'] + a['look']) / rate, 2),
                                          'manipulation_s': round(a['manipulation'] / rate, 2),
                                          'wait_s': round(a['wait'] / rate, 2)},
                            'total_s': round(self.total_s, 2)}
        row = {'at_unix': time.time(), 'index': self.actions, 'primitive': primitive, 'ok': error is None,
               'error': getattr(error, 'code', None) if error is not None else None, 'ticks': dict(a),
               'total_ticks': dict(self.tick_counts), 'total_s': self.total_s, 'audience': 'executor_private'}
        try:
            with (backend.output / 'robot_clock.jsonl').open('a') as stream:
                stream.write(json.dumps(row) + '\n')
        except Exception as exc:  # accounting must never change execution
            self.anomaly('end_action', exc)
        self.in_action = False
        self._action = None
        self._primitive = None

    def record(self):
        return {'robot_time_seconds': self.total_s, 'travel_distance_m': self.travel_m,
                'travel_seconds': self.travel_s, 'manipulation_count': self.manipulation_count,
                'manipulation_seconds': self.manipulation_s, 'wait_seconds': self.wait_s,
                'robot_clock': {'version': VERSION, 'tick_rate': self.tick_rate,
                                'measure': 'game ticks actually advanced in the world, by kind',
                                'ticks_by_kind': dict(self.tick_counts),
                                'observation_seconds': self.seconds('observation'),
                                'travel_distance_measure': 'block-grid A* walking path length (1 block = 1 m)',
                                'committed_motions': self.motions, 'actions': self.actions,
                                'failed_manipulation_attempts_charged': self.failed_attempts_charged,
                                'refused_manipulation_acts': self.refused_acts,
                                'anomalies': list(self.anomalies)}}
