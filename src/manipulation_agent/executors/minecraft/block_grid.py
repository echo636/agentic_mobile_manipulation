"""Executor-private block traversability grid and A* walking planner (pure Python, no game import).

The grid comes from our LiveCraft fork's host-only ``probe(grid=...)`` (one byte per block cell around the
player). It plays the role of a robot's traversability map: the executor plans and charges the walk with it;
nothing from it is ever shown to the agent.

A standing cell (x, y, z) is the block the feet occupy. It needs the feet and head cells free and a supporting
block below. Moves: 8 horizontal neighbours on the same level (diagonals need both side cells free), one-block
step-ups (cardinal, with head room for the jump) and drops of up to ``MAX_DROP`` blocks (cardinal).
Path length is the sum of straight segment lengths between successive cell centres, in metres (1 block = 1 m).
"""
from __future__ import annotations

import base64
import heapq
import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BLOCKS = 1      # collision above 0.2 of the cell
STAND = 2       # collision top at least half the cell
LIQUID = 4
HARM = 8        # lava, fire, magma, cactus, berry bush, powder snow, campfire, wither rose
TALL = 16       # collision above one cell (fences, walls): cannot be stepped onto
OPENABLE = 32   # door, fence gate, trapdoor
UNLOADED = 64   # chunk not loaded (or outside the grid)
OPEN = 128      # openable and currently open

MAX_DROP = 3
WATER_COST = 2.5          # wading is slower than walking
WALK_SPEED = 4.317        # m/s, vanilla walking speed
TICKS_PER_SECOND = 20

Cell = Tuple[int, int, int]


@dataclass(frozen=True)
class BlockGrid:
    origin: Cell
    size: Tuple[int, int, int]   # (nx, ny, nz)
    cells: bytes                 # y, then z, then x (x fastest)

    @classmethod
    def from_probe(cls, grid: dict) -> "BlockGrid":
        if grid.get("order", "y,z,x") != "y,z,x":
            raise ValueError(f"unsupported grid order {grid.get('order')}")
        cells = base64.b64decode(grid["cells"])
        nx, ny, nz = (int(v) for v in grid["size"])
        if len(cells) != nx * ny * nz:
            raise ValueError("grid size does not match the cell count")
        return cls(tuple(int(v) for v in grid["origin"]), (nx, ny, nz), cells)

    @classmethod
    def from_layers(cls, origin: Cell, layers: Sequence[Sequence[Sequence[int]]]) -> "BlockGrid":
        """Test helper: layers[y][z][x] codes."""
        ny, nz, nx = len(layers), len(layers[0]), len(layers[0][0])
        flat = bytes(code for layer in layers for row in layer for code in row)
        return cls(tuple(origin), (nx, ny, nz), flat)

    def code(self, x: int, y: int, z: int) -> int:
        ox, oy, oz = self.origin
        nx, ny, nz = self.size
        i, j, k = x - ox, y - oy, z - oz
        if not (0 <= i < nx and 0 <= j < ny and 0 <= k < nz):
            return UNLOADED
        return self.cells[(j * nz + k) * nx + i]

    def contains(self, cell: Cell) -> bool:
        return not self.code(*cell) & UNLOADED

    # ---- cell predicates ---------------------------------------------------

    def free(self, x: int, y: int, z: int) -> bool:
        """A body cell the player can occupy (open doors and gates count as free; water does)."""
        c = self.code(x, y, z)
        if c & (UNLOADED | HARM):
            return False
        if c & BLOCKS and not (c & OPENABLE and c & OPEN):
            return False
        return True

    def standable(self, x: int, y: int, z: int) -> bool:
        if not (self.free(x, y, z) and self.free(x, y + 1, z)):
            return False
        below = self.code(x, y - 1, z)
        return bool(below & STAND) and not below & (TALL | HARM | UNLOADED)

    def wet(self, x: int, y: int, z: int) -> bool:
        return bool(self.code(x, y, z) & LIQUID)

    # ---- planning -----------------------------------------------------------

    def neighbours(self, cell: Cell) -> Iterable[Tuple[Cell, float]]:
        x, y, z = cell
        for dx in (-1, 0, 1):
            for dz in (-1, 0, 1):
                if dx == 0 and dz == 0:
                    continue
                nx_, nz_ = x + dx, z + dz
                diagonal = dx != 0 and dz != 0
                if diagonal:
                    # Both side cells must be free at body height, or the player would clip a corner.
                    if not (self.free(x + dx, y, z) and self.free(x + dx, y + 1, z)
                            and self.free(x, y, z + dz) and self.free(x, y + 1, z + dz)):
                        continue
                horizontal = math.sqrt(2.0) if diagonal else 1.0
                if self.standable(nx_, y, nz_):
                    yield (nx_, y, nz_), horizontal
                    continue
                if diagonal:
                    continue
                # Step up one block: needs head room above the current cell for the jump.
                if self.standable(nx_, y + 1, nz_) and self.free(x, y + 2, z):
                    yield (nx_, y + 1, nz_), math.sqrt(2.0)
                    continue
                # Drop down: the column next to us must be free, then fall to the first standable cell.
                if self.free(nx_, y, nz_) and self.free(nx_, y + 1, nz_):
                    for drop in range(1, MAX_DROP + 1):
                        if self.standable(nx_, y - drop, nz_):
                            yield (nx_, y - drop, nz_), math.sqrt(1.0 + drop * drop)
                            break
                        if not self.free(nx_, y - drop, nz_):
                            break

    def plan(self, start: Cell, goals: Sequence[Cell], max_expansions: int = 60000) -> Optional[List[Cell]]:
        """Cheapest walk from start to any goal cell (A*), or None. Wading cells cost WATER_COST per metre."""
        goal_set = {tuple(g) for g in goals if self.standable(*g)}
        if not goal_set or not self.standable(*start):
            return None
        targets = list(goal_set)

        def h(c: Cell) -> float:
            return min(math.dist(c, g) for g in targets) if len(targets) < 64 else 0.0

        frontier = [(h(start), 0.0, start)]
        came: Dict[Cell, Optional[Cell]] = {start: None}
        cost: Dict[Cell, float] = {start: 0.0}
        expansions = 0
        while frontier:
            _, g, cell = heapq.heappop(frontier)
            if g > cost.get(cell, math.inf):
                continue
            if cell in goal_set:
                path = [cell]
                while came[path[-1]] is not None:
                    path.append(came[path[-1]])
                return path[::-1]
            expansions += 1
            if expansions > max_expansions:
                return None
            for nxt, step in self.neighbours(cell):
                weight = WATER_COST if self.wet(*nxt) else 1.0
                ng = g + step * weight
                if ng < cost.get(nxt, math.inf):
                    cost[nxt] = ng
                    came[nxt] = cell
                    heapq.heappush(frontier, (ng + h(nxt), ng, nxt))
        return None

    def stances_near(self, target: Sequence[float], reach: float, eye_height: float = 1.62,
                     radius: int = 4) -> List[Cell]:
        """Standable cells whose eye point is within `reach` metres of a target point."""
        tx, ty, tz = target
        out = []
        for x in range(math.floor(tx) - radius, math.floor(tx) + radius + 1):
            for z in range(math.floor(tz) - radius, math.floor(tz) + radius + 1):
                for y in range(math.floor(ty) - radius, math.floor(ty) + radius + 1):
                    if self.standable(x, y, z) and math.dist((x + 0.5, y + eye_height, z + 0.5), target) <= reach:
                        out.append((x, y, z))
        return out


def path_length(path: Sequence[Cell]) -> float:
    return sum(math.dist(a, b) for a, b in zip(path, path[1:]))


def walking_ticks(path: Sequence[Cell], grid: Optional[BlockGrid] = None) -> int:
    """Game ticks a walk takes at vanilla walking speed (wading cells slowed by WATER_COST)."""
    metres = 0.0
    for a, b in zip(path, path[1:]):
        weight = WATER_COST if grid is not None and grid.wet(*b) else 1.0
        metres += math.dist(a, b) * weight
    return int(math.ceil(metres / WALK_SPEED * TICKS_PER_SECOND))
