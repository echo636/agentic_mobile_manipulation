"""General spatial and object state external memory compression from public receipts.

Strictly Harness-side (CPU-only, zero simulator or private scene imports, zero
evaluator access, zero domain-specific rules). Automatically maintains a compact
structured ledger solely from public tool calls (`initialize`, `look`, `act`,
`task_notes`, `remember`) and their public JSON receipts:

  (a) `visited_locations` and measured point-to-point travel cost matrix
      (for both model reference and zero-config consumption by task graph planners);
  (b) `hand_holding` (single-hand occupancy and held item tracking reconciled
      against public gripper proprioception and postcondition release stages);
  (c) `object_states` and `container_states` (observed item placements/transforms,
      enclosure open/closed states, verified items placed inside closed enclosures,
      active public process elapsed time, and public tool state receipts).

Also provides:
  - `render_memory_summary()`: bounded ~100-150 token text digest;
  - `prune_image_window()`: sliding-window trimmer for historical panorama images;
  - `build_handoff_context()`: lossless continuation payload for rolling sessions.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
from typing import Any

from ..observations.boundary import RELEASED_STAGES
from ..records import write_json
from ..runtime.elapsed_clock import elapsed_seconds
from .action_outcome import receipt_outcome

HAND_RELEASING_PRIMITIVES = frozenset({
    'place_inside', 'place_on_top', 'place_next_to', 'place_under',
    'attach', 'hang', 'release',
})
PLACEMENT_STATUS_MAP = {
    'place_inside': 'placed_inside',
    'place_on_top': 'placed_on_top',
    'place_next_to': 'placed_next_to',
    'place_under': 'placed_under',
    'attach': 'attached',
    'hang': 'hung',
    'release': 'released',
}
MACRO_TRAVEL_METERS = 1.5
MACRO_TRAVEL_SECONDS = 3.5
SAME_VIEW_CONTAINER_RADIUS = 0.25
# 2026-11-21 container matching by lines of sight (coordinator 09:34 / 09:58; offline replay sec20/container_match).
# A click is a line of sight: start = the robot's odometry stance when the clicked image was taken, direction = its
# odometry heading + the camera's yaw + the click's horizontal angle in the image. A record keeps all its lines of
# sight; a new click is the same container if it agrees with every one of them: stances within NEAR_STANCE_M ->
# headings within SAME_CONTAINER_HEADING_DEG and |dy| <= 0.25; stances further apart -> the lines cross
# RAY_MIN_M..RAY_MAX_M in front of both at CROSS_MIN_ANGLE_DEG or more, or nearly coincide (COLLINEAR_ACCEPT).
# Fallback only for close / place_inside / take out (the container is open now): the one open record here or within
# OPEN_FALLBACK_RADIUS_M; for close, when several are open, the one whose lines of sight loosely agree (45 deg at one
# stance, any crossing 0.2-4 m). open has no fallback. Without odometry: the old same-view rule. Odometry never reaches the
# model (the proxy strips _private_odometry).
SAME_CONTAINER_HEADING_DEG = 12.0
VIEW_YAW_DEG = {'front': 0.0, 'back': 180.0, 'left': 90.0, 'right': -90.0}
HALF_HFOV_TAN = 1.0   # 90-degree horizontal field of view (focal 10, aperture 20)
NEAR_STANCE_M = 0.5            # two clicks from stances this close: compare headings (and click y)
RAY_MIN_M, RAY_MAX_M = 0.3, 3.0  # stances further apart: the lines of sight must cross this far in front of both
OPEN_FALLBACK_RADIUS_M = 3.0   # close / place_inside fallback: the one open record here or within this distance
CROSS_MIN_ANGLE_DEG = 30.0     # lines of sight from different stances must meet at least at this angle
RAYS_MUST_ALL_AGREE = True     # a new click must agree with every line of sight of the record (else: any)
RAYS_RECENT = 0                # if > 0: only the record's most recent lines of sight are compared
OPEN_FALLBACK_LATEST = False   # several open records nearby: the one operated most recently
OPEN_FALLBACK_LOOSE = True     # several open records nearby: the one whose lines of sight loosely agree (best score)
LOOSE_FOR = ('close',)         # which actions may use the loose choice (coordinator 10:17, candidate (a))
COLLINEAR_ACCEPT = True        # shallow-angle lines of sight that nearly coincide (each stance <= NEAR_STANCE_M off
                               # the other line, same direction) are the same thing
PRIVATE_ODOMETRY_KEY = '_private_odometry'   # bridge -> memory only; the proxy removes it before the model


def _click_heading(obs_heading, view, point):
    if obs_heading is None or view not in VIEW_YAW_DEG or not point:
        return None
    offset = -math.degrees(math.atan((2.0 * float(point[0]) - 1.0) * HALF_HFOV_TAN))
    return (float(obs_heading) + VIEW_YAW_DEG[view] + offset) % 360.0


def _heading_gap(a, b):
    return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0)


def _rays_loose(a, b):
    """Looser agreement for choosing among open records: 45 deg at one stance, any crossing 0.2-4 m."""
    if a is None or b is None:
        return None
    ax, ay = a['xy']; bx, by = b['xy']
    gap = _heading_gap(a['heading'], b['heading'])
    if math.dist((ax, ay), (bx, by)) <= NEAR_STANCE_M:
        return gap / 45.0 if gap <= 45.0 else None
    d1 = (math.cos(math.radians(a['heading'])), math.sin(math.radians(a['heading'])))
    d2 = (math.cos(math.radians(b['heading'])), math.sin(math.radians(b['heading'])))
    den = d1[0] * d2[1] - d1[1] * d2[0]
    wx, wy = bx - ax, by - ay
    if abs(den) < 1e-3:
        lateral = abs(wx * d1[1] - wy * d1[0])
        return 1.0 + lateral if gap <= 45.0 and lateral <= 0.5 else None
    t = (wx * d2[1] - wy * d2[0]) / den
    u = (wx * d1[1] - wy * d1[0]) / den
    return 1.0 + abs(t - u) / 4.0 if 0.2 <= t <= 4.0 and 0.2 <= u <= 4.0 else None


def _rays_agree(a, b):
    """Two lines of sight {'xy', 'heading', 'y'} on one container? -> a score (lower = better) or None."""
    if a is None or b is None:
        return None
    ax, ay = a['xy']; bx, by = b['xy']
    gap = _heading_gap(a['heading'], b['heading'])
    if math.dist((ax, ay), (bx, by)) <= NEAR_STANCE_M:
        if gap > SAME_CONTAINER_HEADING_DEG:
            return None
        if a.get('y') is not None and b.get('y') is not None and abs(a['y'] - b['y']) > SAME_VIEW_CONTAINER_RADIUS:
            return None
        return gap / SAME_CONTAINER_HEADING_DEG
    d1 = (math.cos(math.radians(a['heading'])), math.sin(math.radians(a['heading'])))
    d2 = (math.cos(math.radians(b['heading'])), math.sin(math.radians(b['heading'])))
    den = d1[0] * d2[1] - d1[1] * d2[0]
    wx, wy = bx - ax, by - ay
    if abs(den) < math.sin(math.radians(max(5.0, CROSS_MIN_ANGLE_DEG))) and gap > 5.0:
        if COLLINEAR_ACCEPT and gap <= SAME_CONTAINER_HEADING_DEG:
            off_a = abs(wx * d1[1] - wy * d1[0]); off_b = abs(wx * d2[1] - wy * d2[0])
            if off_a <= NEAR_STANCE_M and off_b <= NEAR_STANCE_M:
                return 1.0 + max(off_a, off_b)
        return None
    if abs(den) < math.sin(math.radians(5)):
        # (anti)parallel: the same thing only when both look the same way along one line (stepped back / forward)
        lateral = abs(wx * d1[1] - wy * d1[0])
        return 1.0 + lateral if gap <= SAME_CONTAINER_HEADING_DEG and lateral <= NEAR_STANCE_M else None
    t = (wx * d2[1] - wy * d2[0]) / den      # distance along a's line of sight
    u = (wx * d1[1] - wy * d1[0]) / den      # distance along b's line of sight
    if RAY_MIN_M <= t <= RAY_MAX_M and RAY_MIN_M <= u <= RAY_MAX_M:
        return 1.0 + abs(t - u) / RAY_MAX_M
    return None
IMAGE_BLOCK_TYPES = frozenset({'input_image', 'image', 'image_url'})
OMITTED_IMAGE_PLACEHOLDER = '[omitted historical RGB frame; state retained in StateMemory]'


def _clean_short(value: Any, max_len: int = 48) -> str | None:
    if not isinstance(value, str):
        return None
    text = ' '.join(value.strip().split())
    if not text:
        return None
    return text[:max_len]


def _view_from_ref(image_ref: Any) -> str | None:
    if not isinstance(image_ref, str) or not image_ref:
        return None
    for view in ('front', 'back', 'left', 'right'):
        if image_ref.endswith('-' + view) or image_ref.endswith('_' + view) or f'-{view}-' in image_ref:
            return view
    return None


def _point_pair(target: Any) -> list[float] | None:
    if not isinstance(target, dict):
        return None
    pt = target.get('point')
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        try:
            x, y = float(pt[0]), float(pt[1])
            if math.isfinite(x) and math.isfinite(y):
                return [round(x, 3), round(y, 3)]
        except (TypeError, ValueError):
            return None
    return None


def _extract_intent_phrase(intent: Any, primitive: str | None = None) -> str | None:
    text = _clean_short(intent, max_len=80)
    if not text:
        return None
    lowered = text.rstrip('.!;:')
    if primitive == 'navigate_to':
        m = re.search(r'\b(?:navigate|move|walk|go|travel|return|head)\s+(?:back\s+)?(?:to|into|toward|towards|near)\s+(?:the\s+)?([A-Za-z0-9_ -]{2,36})', lowered, re.IGNORECASE)
        if m:
            return _clean_short(m.group(1), 36)
    elif primitive in {'open', 'close', 'grasp', 'place_inside', 'place_on_top'}:
        m = re.search(r'\b(?:open|close|grasp|pick up|take|place\s+.+?\s+(?:inside|into|in|on|onto))\s+(?:the\s+)?([A-Za-z0-9_ -]{2,36})', lowered, re.IGNORECASE)
        if m:
            return _clean_short(m.group(1), 36)
    return _clean_short(lowered, 40)


def _norm_key(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r'[^a-z0-9]+', '_', text.lower()).strip('_')
    return cleaned if len(cleaned) >= 3 else None


def _is_image_part(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    kind = node.get('type')
    if isinstance(kind, str) and kind.lower() in IMAGE_BLOCK_TYPES:
        return True
    source = node.get('source')
    if isinstance(source, dict) and str(source.get('media_type', '')).startswith('image/'):
        return True
    mime = node.get('mimeType') or node.get('mime_type')
    return isinstance(mime, str) and mime.startswith('image/') and isinstance(node.get('data'), str)



LABEL_MAX = 40
STATE_MEMORY_LABEL_KEYS = ('item_label', 'target_label')
STATE_MEMORY_LABEL_TEXT = (
    ' Optional item_label and target_label (short text up to 40 characters, or null) attach your own '
    'readable names for the item or target container/surface in state_memory.'
)


def state_memory_catalog(catalog, *, enabled: bool = False):
    """Proxy-side catalog transform for --state-memory on: expose optional item_label / target_label on act."""
    if not enabled:
        return catalog
    out = []
    for spec in catalog:
        spec = copy.deepcopy(spec)
        if spec.get('name') == 'act':
            props = spec.get('inputSchema', {}).get('properties', {})
            if 'item_label' not in props:
                props['item_label'] = {
                    'type': ['string', 'null'],
                    'maxLength': LABEL_MAX,
                    'description': 'Optional short label you choose for the manipulated item in state_memory (or null).',
                }
            if 'target_label' not in props:
                props['target_label'] = {
                    'type': ['string', 'null'],
                    'maxLength': LABEL_MAX,
                    'description': 'Optional short label you choose for the target container, surface, or unit in state_memory (or null).',
                }
            if STATE_MEMORY_LABEL_TEXT not in spec.get('description', ''):
                spec['description'] = spec.get('description', '') + STATE_MEMORY_LABEL_TEXT
        out.append(spec)
    return out


def _is_anonymous_id(value: Any, prefix: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(rf'{prefix}_\d+', value))


def _format_entity_id(entity_id: str, info: dict[str, Any] | None) -> str:
    if (info or {}).get('model_label'):
        return f"{entity_id} [your label: {info['model_label']}]"
    label = (info or {}).get('label')
    if isinstance(label, str) and label and label != entity_id:
        return f'{entity_id}({label})'
    return entity_id


def _placed_by_robot(info, object_states: dict[str, dict[str, Any]] | None = None):
    """Memory only counts items the robot itself placed inside; it never observes other contents."""
    items = info.get('items_inside') or []
    n = len(items)
    named = []
    for oid in items:
        obj = (object_states or {}).get(oid) if isinstance(object_states, dict) else None
        lbl = (obj or {}).get('model_label')
        if isinstance(lbl, str) and lbl:
            named.append(f'your label: {lbl}')
        elif not _is_anonymous_id(oid, 'item'):
            named.append(str(oid))
    if named:
        return f"robot placed {n} item(s) inside ({', '.join(named[:4])}); other contents not tracked"
    return f"robot placed {n} item(s) inside; other contents not tracked"

class StateMemory:
    """Automatic public-receipt spatial and object state external memory."""

    def __init__(self, *, output_dir: Path | str | None = None) -> None:
        self.output_dir = Path(output_dir) if output_dir is not None else None
        self.steps_observed: int = 0
        self.last_revision: int = 0
        self.robot_clock_s: float | None = None
        self.last_action_revision: int | None = None
        self._loc_seq: int = 0
        self._item_seq: int = 0
        self._container_seq: int = 0
        self._surface_seq: int = 0

        self.current_location: str = 'loc_0'
        self.visited_locations: dict[str, dict[str, Any]] = {
            'loc_0': {
                'id': 'loc_0',
                'first_step': 0,
                'last_step': 0,
                'visits': 1,
                'last_revision': 0,
                'latest_image_refs': [],
                'hint': None,
            }
        }
        self.travel_records: dict[str, dict[str, Any]] = {}
        # Harness option --place-travel (h6_vista_v4, default off): public_view lists the measured travel from the
        # current location to each listed place (shortest path over the robot's own measured travel receipts).
        self.show_place_travel: bool = False
        self.hand_holding: dict[str, Any] = {
            'status': 'empty',
            'item': None,
            'since_step': 0,
            'from_location': None,
            'hint': None,
        }
        self.object_states: dict[str, dict[str, Any]] = {}
        self.container_states: dict[str, dict[str, Any]] = {}
        self.process_state: dict[str, Any] = {
            'any_running': False,
            'active_since_clock_s': None,
            'elapsed_active_s': None,
            'active_location': None,
            'completed_transitions': 0,
            'recent_messages': [],
        }
        self.tool_state: dict[str, Any] = {
            'level': None,
            'state': None,
            'violation_occurred': False,
            'last_message': None,
            'last_step': None,
            'location': None,
        }
        self.unresolved_notes_goals: list[str] = []
        self.failure_streak: dict[str, Any] = {
            'count': 0,
            'primitives': [],
            'codes': [],
            'locations': [],
            'same_primitive_in_place': 0,
        }
        self._ingested_call_ids: set[str] = set()

    # ------------------------------------------------------------------
    # Serialization & Persistence
    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            'steps_observed': self.steps_observed,
            'last_revision': self.last_revision,
            'robot_clock_s': self.robot_clock_s,
            'clock_observed': self.robot_clock_s is not None,
            'last_action_revision': self.last_action_revision,
            'counters': {
                'loc': self._loc_seq,
                'item': self._item_seq,
                'container': self._container_seq,
                'surface': self._surface_seq,
            },
            'current_location': self.current_location,
            'visited_locations': copy.deepcopy(self.visited_locations),
            'travel_records': copy.deepcopy(self.travel_records),
            'travel_cost_matrix': self.travel_cost_matrix(),
            'hand_holding': copy.deepcopy(self.hand_holding),
            'object_states': copy.deepcopy(self.object_states),
            'container_states': copy.deepcopy(self.container_states),
            'process_state': copy.deepcopy(self.process_state),
            'tool_state': copy.deepcopy(self.tool_state),
            'unresolved_notes_goals': list(self.unresolved_notes_goals),
            'failure_streak': copy.deepcopy(self.failure_streak),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, output_dir: Path | str | None = None) -> StateMemory:
        mem = cls(output_dir=output_dir)
        if not isinstance(data, dict):
            return mem
        mem.last_action_revision = data.get('last_action_revision')
        mem.steps_observed = int(data.get('steps_observed') or 0)
        mem.last_revision = int(data.get('last_revision') or 0)
        mem.robot_clock_s = elapsed_seconds(data.get('robot_clock_s'))
        if mem.robot_clock_s == 0 and not data.get('clock_observed'):
            # Older snapshots used zero even when no clock had ever been received.
            mem.robot_clock_s = None
        counters = data.get('counters') or {}
        mem._loc_seq = int(counters.get('loc') or 0)
        mem._item_seq = int(counters.get('item') or 0)
        mem._container_seq = int(counters.get('container') or 0)
        mem._surface_seq = int(counters.get('surface') or 0)
        if isinstance(data.get('current_location'), str) and data['current_location']:
            mem.current_location = data['current_location']
        if isinstance(data.get('visited_locations'), dict) and data['visited_locations']:
            mem.visited_locations = copy.deepcopy(data['visited_locations'])
        if isinstance(data.get('travel_records'), dict):
            mem.travel_records = copy.deepcopy(data['travel_records'])
        if isinstance(data.get('hand_holding'), dict):
            mem.hand_holding.update(copy.deepcopy(data['hand_holding']))
        if isinstance(data.get('object_states'), dict):
            mem.object_states = copy.deepcopy(data['object_states'])
        if isinstance(data.get('container_states'), dict):
            mem.container_states = copy.deepcopy(data['container_states'])
        if isinstance(data.get('process_state'), dict):
            mem.process_state.update(copy.deepcopy(data['process_state']))
        if isinstance(data.get('tool_state'), dict):
            mem.tool_state.update(copy.deepcopy(data['tool_state']))
        if isinstance(data.get('unresolved_notes_goals'), list):
            mem.unresolved_notes_goals = [str(x) for x in data['unresolved_notes_goals']]
        if isinstance(data.get('failure_streak'), dict):
            mem.failure_streak.update(copy.deepcopy(data['failure_streak']))
        # Old snapshots used the actor's item label as the object's primary key.
        # Keep its grasp and placement records linked without asserting that identity.
        renamed = {}
        for old, obj in list(mem.object_states.items()):
            if label := obj.pop('label', None):
                key = old
                if not _is_anonymous_id(old, 'item'):
                    key = mem._new_item_id()
                    renamed[old] = key
                    del mem.object_states[old]
                obj.update(id=key, model_label=label)
                mem.object_states[key] = obj
        held = mem.hand_holding.get('item')
        if held in renamed:
            mem.hand_holding['item'] = renamed[held]
        if label := mem.hand_holding.pop('label', None):
            mem.hand_holding['model_label'] = label
        for container in mem.container_states.values():
            if renamed and 'items_inside' in container:
                container['items_inside'] = [renamed.get(i, i) for i in container['items_inside']]
        return mem

    def _persist(self) -> None:
        if self.output_dir is None:
            return
        try:
            write_json(self.output_dir / 'state_memory.json', self.to_dict())
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Spatial Graph & Planner Export (Zero-Config Route B Synergy)
    # ------------------------------------------------------------------
    @staticmethod
    def _edge_key(u: str, v: str) -> str:
        return f'{u}->{v}'

    def _record_travel(self, src: str, dst: str, seconds: float, meters: float | None, step: int) -> None:
        if src == dst or not math.isfinite(seconds) or seconds < 0:
            return
        for a, b in ((src, dst), (dst, src)):
            key = self._edge_key(a, b)
            existing = self.travel_records.get(key)
            if existing is None:
                self.travel_records[key] = {
                    'from_location': a,
                    'to_location': b,
                    'seconds': round(seconds, 2),
                    'meters': round(max(0.0, meters), 2) if meters is not None else None,
                    'min_seconds': round(seconds, 2),
                    'max_seconds': round(seconds, 2),
                    'samples': 1,
                    'last_step': step,
                }
            else:
                n = int(existing['samples']) + 1
                avg_s = (float(existing['seconds']) * (n - 1) + seconds) / n
                avg_m = None
                if existing['meters'] is not None and meters is not None:
                    avg_m = round((existing['meters'] * (n - 1) + max(0.0, meters)) / n, 2)
                existing.update(
                    seconds=round(avg_s, 2),
                    meters=avg_m,
                    min_seconds=round(min(float(existing['min_seconds']), seconds), 2),
                    max_seconds=round(max(float(existing['max_seconds']), seconds), 2),
                    samples=n,
                    last_step=step,
                )

    def travel_edges(self) -> list[dict[str, Any]]:
        seen: set[tuple[str, str]] = set()
        edges: list[dict[str, Any]] = []
        for rec in self.travel_records.values():
            u, v = rec['from_location'], rec['to_location']
            pair = (u, v) if u <= v else (v, u)
            if pair in seen:
                continue
            seen.add(pair)
            edges.append({
                'from_location': u,
                'to_location': v,
                'seconds': rec['seconds'],
                'meters': rec['meters'],
                'samples': rec['samples'],
            })
        return edges

    def travel_from(self, src: str) -> dict[str, tuple[float, float | None]]:
        """Shortest measured (seconds, meters) from `src` to every location reachable over measured travel edges."""
        import heapq
        adj: dict[str, list[tuple[str, float, float]]] = {}
        for rec in self.travel_records.values():
            adj.setdefault(rec['from_location'], []).append(
                (rec['to_location'], rec['seconds'], rec['meters'] if rec['meters'] is not None else math.inf))
        best: dict[str, tuple[float, float]] = {src: (0.0, 0.0)}
        heap: list[tuple[float, float, str]] = [(0.0, 0.0, src)]
        while heap:
            sec, met, u = heapq.heappop(heap)
            if (sec, met) > best.get(u, (math.inf, math.inf)):
                continue
            for v, ds, dm in adj.get(u, []):
                cand = (sec + ds, met + dm)
                if cand < best.get(v, (math.inf, math.inf)):
                    best[v] = cand
                    heapq.heappush(heap, (cand[0], cand[1], v))
        return {loc: (sec, met if math.isfinite(met) else None) for loc, (sec, met) in best.items()}

    def _listed_places(self) -> list[dict[str, Any]]:
        locs = list(self.visited_locations.values())
        return [r for r in locs[:-6] if r.get('name')] + locs[-6:]

    def place_travel_view(self) -> dict[str, str]:
        """{place: '~24 m / ~65 s' | 'here' | 'not measured'} for the places listed in the summary."""
        best = self.travel_from(self.current_location)
        out: dict[str, str] = {}
        for r in self._listed_places():
            key = r.get('name') or r['id']
            if r['id'] == self.current_location:
                out[key] = 'here'
            elif r['id'] in best:
                sec, met = best[r['id']]
                out[key] = (f'~{met:.0f} m / ' if met is not None else '') + f'~{sec:.0f} s'
            else:
                out[key] = 'not measured'
        return out

    def travel_cost_matrix(self, default_unobserved_s: float | None = None) -> dict[str, dict[str, float]]:
        locs = list(self.visited_locations.keys())
        n = len(locs)
        idx = {loc: i for i, loc in enumerate(locs)}
        dist = [[0.0 if i == j else math.inf for j in range(n)] for i in range(n)]
        for rec in self.travel_records.values():
            u, v = rec['from_location'], rec['to_location']
            if u in idx and v in idx:
                s = float(rec['seconds'])
                i, j = idx[u], idx[v]
                if s < dist[i][j]:
                    dist[i][j] = s
        for k in range(n):
            for i in range(n):
                for j in range(n):
                    if dist[i][k] + dist[k][j] < dist[i][j] - 1e-9:
                        dist[i][j] = dist[i][k] + dist[k][j]
        matrix: dict[str, dict[str, float]] = {}
        for i, u in enumerate(locs):
            row: dict[str, float] = {}
            for j, v in enumerate(locs):
                if math.isfinite(dist[i][j]):
                    row[v] = round(dist[i][j], 2)
                elif default_unobserved_s is not None:
                    row[v] = round(float(default_unobserved_s), 2)
            matrix[u] = row
        return matrix

    def verified_closed_containers(self) -> dict[str, dict[str, Any]]:
        return {
            cid: copy.deepcopy(info)
            for cid, info in self.container_states.items()
            if info.get('state') == 'closed' and info.get('verified_closed') is True
        }

    def open_containers(self) -> dict[str, dict[str, Any]]:
        return {
            cid: copy.deepcopy(info)
            for cid, info in self.container_states.items()
            if info.get('state') == 'open'
        }

    def _new_item_id(self) -> str:
        # A handle identifies a pickup in our history, independent of the actor's guess.
        while True:
            self._item_seq += 1
            key = f'item_{self._item_seq}'
            if key not in self.object_states and key != self.hand_holding.get('item'):
                return key

    def unverified_items(self) -> list[str]:
        return [
            oid for oid, info in self.object_states.items()
            if info.get('status') in {'unverified_after_release', 'placement_failed_after_release'}
        ]

    def for_planner(self, *, default_unobserved_travel_s: float | None = None) -> dict[str, Any]:
        """Structured zero-assumption state export for task graph planners."""
        occupancy = self.hand_holding.get('status')
        return {
            'current_location': self.current_location,
            'locations': list(self.visited_locations.keys()),
            'visited_locations': copy.deepcopy(self.visited_locations),
            'travel_cost': self.travel_cost_matrix(default_unobserved_s=default_unobserved_travel_s),
            'travel_edges': self.travel_edges(),
            'hand_holding': copy.deepcopy(self.hand_holding),
            'hand_occupied': {'holding_item': True, 'empty': False}.get(occupancy),
            'object_states': copy.deepcopy(self.object_states),
            'container_states': copy.deepcopy(self.container_states),
            'verified_closed_containers': self.verified_closed_containers(),
            'process_state': copy.deepcopy(self.process_state),
            'tool_state': copy.deepcopy(self.tool_state),
            'robot_clock_s': self.robot_clock_s,
        }

    # ------------------------------------------------------------------
    # Public Receipt Observation
    # ------------------------------------------------------------------
    def _resolve_location_on_move(self, arguments: dict[str, Any], hint: str | None) -> str:
        explicit = (
            _clean_short(arguments.get('to_location'), 40)
            or _clean_short(arguments.get('location'), 40)
            or _clean_short(arguments.get('destination'), 40)
        )
        if explicit:
            return explicit
        norm_hint = _norm_key(hint)
        if norm_hint:
            for loc_id, info in self.visited_locations.items():
                if _norm_key(info.get('hint')) == norm_hint or _norm_key(loc_id) == norm_hint:
                    return loc_id
        self._loc_seq += 1
        return f'loc_{self._loc_seq}'

    # ------------------------------------------------------------------
    # Harness options --place-names / --place-return (2026-11-21, default off). Names come only from the model.
    # ------------------------------------------------------------------
    @staticmethod
    def place_key(name: Any) -> str | None:
        if not isinstance(name, str):
            return None
        words = name.strip().lower().split()
        while words and words[0] in ('a', 'an', 'the'):
            words = words[1:]
        return ' '.join(words) or None

    def named_places(self) -> dict[str, str]:
        return {info['name']: loc for loc, info in self.visited_locations.items() if info.get('name')}

    def location_for_name(self, name: Any) -> str | None:
        key = self.place_key(name)
        if key is None:
            return None
        for loc, info in self.visited_locations.items():
            if info.get('name') and self.place_key(info['name']) == key:
                return loc
        return None

    def name_location(self, loc_id: str, name: str) -> dict[str, Any]:
        """Bind `name` to `loc_id`; one name per location and one location per name (latest wins)."""
        entry = self.visited_locations.get(loc_id)
        if entry is None:
            return {'ignored': True, 'message': f'No location {loc_id} to name.'}
        clean = ' '.join(name.strip().split())
        note: dict[str, Any] = {'location': loc_id, 'name': clean}
        previous_owner = self.location_for_name(clean)
        if previous_owner is not None and previous_owner != loc_id:
            self.visited_locations[previous_owner].pop('name', None)
            note['message'] = f"name '{clean}' moved from {previous_owner} to {loc_id}"
        old = entry.get('name')
        if old and self.place_key(old) != self.place_key(clean):
            note['message'] = f"{loc_id} renamed '{old}' -> '{clean}'"
        entry['name'] = clean
        note.setdefault('message', f"{loc_id} is now named '{clean}'")
        self._persist()
        return note

    def resolve_place(self, place: Any) -> tuple[str, int] | None:
        """A model-given place (a name or a loc id) -> (loc id, observation revision of its latest visit)."""
        if not isinstance(place, str) or not place.strip():
            return None
        loc = self.location_for_name(place)
        if loc is None and place.strip() in self.visited_locations:
            loc = place.strip()
        if loc is None:
            return None
        revision = self.visited_locations[loc].get('last_revision')
        return (loc, int(revision)) if isinstance(revision, int) else None

    def _touch_location(self, loc_id: str, step: int, revision: int, image_refs: list[str], hint: str | None = None) -> None:
        entry = self.visited_locations.get(loc_id)
        if entry is None:
            self.visited_locations[loc_id] = {
                'id': loc_id,
                'first_step': step,
                'last_step': step,
                'visits': 1,
                'last_revision': revision,
                'latest_image_refs': list(image_refs[:4]),
                'hint': hint,
            }
        else:
            if loc_id != self.current_location:
                entry['visits'] = int(entry.get('visits', 1)) + 1
            entry['last_step'] = step
            entry['last_revision'] = revision
            if image_refs:
                entry['latest_image_refs'] = list(image_refs[:4])
            if hint and not entry.get('hint'):
                entry['hint'] = hint
        self.current_location = loc_id

    def has_custom_labels(self) -> bool:
        for oid, info in self.object_states.items():
            if info.get('model_label') or not _is_anonymous_id(oid, 'item'):
                return True
        for cid, info in self.container_states.items():
            if info.get('label') or not _is_anonymous_id(cid, 'container'):
                return True
        return False

    def _match_or_create_container(
        self,
        arguments: dict[str, Any],
        *,
        view: str | None,
        point: list[float] | None,
        hint: str | None,
        expected_current_state: str | None,
        create_if_missing: bool = True,
    ) -> str | None:
        explicit = _clean_short(arguments.get('container_label') or arguments.get('target_label'), 40)
        heading = getattr(self, '_click_heading', None)
        stance = getattr(self, '_click_stance', None)
        ray = ({'xy': [round(stance[0], 3), round(stance[1], 3)], 'heading': round(heading, 1),
                'y': None if not point else point[1]} if heading is not None and stance is not None else None)

        def take(cid):
            if ray is not None:
                rays = self.container_states[cid].setdefault('rays', [])
                if ray not in rays:
                    rays.append(dict(ray))
            if explicit and not self.container_states[cid].get('label'):
                self.container_states[cid]['label'] = explicit
            return cid

        if explicit:
            if explicit in self.container_states:
                return take(explicit)
            norm_explicit = _norm_key(explicit)
            if norm_explicit:
                for info in reversed(list(self.container_states.values())):
                    if (_norm_key(info.get('label')) == norm_explicit
                            or _norm_key(info.get('id')) == norm_explicit):
                        return take(info['id'])

        candidates_here = [
            info for info in self.container_states.values()
            if info.get('location') == self.current_location
        ]
        norm_hint = _norm_key(hint)
        if norm_hint and not explicit:
            for info in reversed(candidates_here):
                if _norm_key(info.get('hint')) == norm_hint:
                    return take(info['id'])

        def state_ok(info):
            return not expected_current_state or info.get('state') in {expected_current_state, 'unknown'}

        def ray_score(info):
            """Best agreement between this click's line of sight and any of the record's; None = no match."""
            best = None
            rays = info.get('rays') or []
            for r in (rays[-RAYS_RECENT:] if RAYS_RECENT else rays):
                sc = _rays_agree(ray, r)
                if sc is None and RAYS_MUST_ALL_AGREE:
                    return None
                if sc is not None and (best is None or sc < best):
                    best = sc
            return best

        # Main rule. With a line of sight (odometry stance + heading): any of the record's lines of sight agrees
        # (same stance: heading within SAME_CONTAINER_HEADING_DEG and |dy| <= 0.25; different stances: the two
        # lines cross RAY_MIN_M..RAY_MAX_M in front of both). Without odometry: the old same-view rule.
        best_id, best_key = None, None
        for info in candidates_here:
            if not state_ok(info):
                continue
            if ray is not None and info.get('rays'):
                sc = ray_score(info)
                if sc is None:
                    continue
                key = (0, sc)
            elif ray is None and view and point and info.get('view') == view and isinstance(info.get('point'), list) \
                    and len(info['point']) == 2 and math.dist(point, info['point']) <= SAME_VIEW_CONTAINER_RADIUS:
                key = (1, math.dist(point, info['point']))
            else:
                continue
            if best_key is None or key < best_key:
                best_id, best_key = info['id'], key
        if best_id is not None:
            globals()['_last_match_rule'] = (('same_stance' if best_key[1] < 1.0 else 'crossing') if best_key[0] == 0
                                             else 'same_view')
            return take(best_id)

        # Fallback by action. close / place_inside / take out (expected open): the container is open right now, so
        # the one record here (or within OPEN_FALLBACK_RADIUS_M of the robot) marked open. open: no fallback.
        if expected_current_state == 'open':
            near = [info for info in self.container_states.values() if info.get('state') == 'open' and (
                info.get('location') == self.current_location or (stance is not None and any(
                    math.dist(stance, r['xy']) <= OPEN_FALLBACK_RADIUS_M for r in info.get('rays') or [])))]
            if OPEN_FALLBACK_LOOSE and len(near) > 1 and ray is not None and arguments.get('primitive') in LOOSE_FOR:
                scored = []
                for info in near:
                    scs = [sc for sc in (_rays_loose(ray, r) for r in info.get('rays') or []) if sc is not None]
                    if scs:
                        scored.append((min(scs), info['id']))
                if scored:
                    globals()['_last_match_rule'] = 'open_fallback_loose'
                    return take(min(scored)[1])
            if len(near) == 1 or (near and OPEN_FALLBACK_LATEST):
                globals()['_last_match_rule'] = 'open_fallback'
                return take(max(near, key=lambda r: int(r.get('last_step') or 0))['id'])
        elif expected_current_state and not point:
            # No click at all (old compatibility events): the one container here in that state.
            matching_state = [info for info in candidates_here if info.get('state') == expected_current_state]
            if len(matching_state) == 1:
                return take(matching_state[0]['id'])

        if not create_if_missing:
            return None
        if explicit:
            cid = explicit
        else:
            self._container_seq += 1
            cid = f'container_{self._container_seq}'
        entry = {
            'id': cid,
            'location': self.current_location,
            'state': 'unknown',
            'verified_closed': False,
            'items_inside': [],
            'partial_opening': False,
            'needs_reinspection': False,
            'opened_at_step': None,
            'closed_at_step': None,
            'last_step': self.steps_observed,
            'last_revision': self.last_revision,
            'view': view,
            'point': point,
            'hint': hint,
            'rays': [] if ray is None else [dict(ray)],
        }
        if explicit:
            entry['label'] = explicit
        self.container_states[cid] = entry
        return cid

    def _observe_notes(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        if not result.get('ok'):
            return
        notes_obj = result.get('notes') if isinstance(result.get('notes'), dict) else None
        raw_content = (notes_obj or {}).get('content') or arguments.get('content')
        if not isinstance(raw_content, str) or not raw_content.strip():
            return
        try:
            parsed = json.loads(raw_content)
        except ValueError:
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get('goals'), list):
            return
        done_statuses = {'done', 'completed', 'achieved', 'verified', 'satisfied'}
        unresolved: list[str] = []
        for g in parsed['goals']:
            if not isinstance(g, dict):
                continue
            gid = _clean_short(str(g.get('id') or g.get('description') or ''), 48)
            status = str(g.get('status') or 'pending').strip().lower()
            if gid and status not in done_statuses:
                unresolved.append(gid)
        self.unresolved_notes_goals = unresolved[:20]

    def observe(self, name: str, arguments: dict[str, Any] | None, result: dict[str, Any]) -> None:
        """Update structured external memory from one public tool call and receipt."""
        if not isinstance(result, dict):
            return
        args = arguments if isinstance(arguments, dict) else {}
        target = args.get('target') if isinstance(args.get('target'), dict) else None
        self._click_heading = _click_heading(getattr(self, '_obs_heading', None),
                                             _view_from_ref((target or {}).get('image_ref')), _point_pair(target))
        self._click_stance = getattr(self, '_obs_stance', None)
        try:
            self._observe_public(name, arguments, result)
        finally:
            odo = result.get(PRIVATE_ODOMETRY_KEY)
            if isinstance(odo, dict) and isinstance(odo.get('yaw_deg'), (int, float)) and math.isfinite(float(odo['yaw_deg'])):
                self._obs_heading = float(odo['yaw_deg'])   # heading of the new observation (the next click's image)
                xy = odo.get('xy')
                self._obs_stance = [float(xy[0]), float(xy[1])] if isinstance(xy, (list, tuple)) and len(xy) == 2 else None

    def _observe_public(self, name: str, arguments: dict[str, Any] | None, result: dict[str, Any]) -> None:
        if not isinstance(result, dict):
            return
        args = arguments if isinstance(arguments, dict) else {}

        obs = result.get('observation') if isinstance(result.get('observation'), dict) else {}
        previous_revision = self.last_revision
        previous_clock = self.robot_clock_s
        if isinstance(obs.get('revision'), int):
            self.last_revision = obs['revision']
        image_refs = [
            str(img['image_ref'])
            for img in (obs.get('images') or [])
            if isinstance(img, dict) and isinstance(img.get('image_ref'), str)
        ]

        budget = result.get('execution_budget') if isinstance(result.get('execution_budget'), dict) else {}
        if isinstance(budget.get('steps_used'), int):
            self.steps_observed = max(self.steps_observed, budget['steps_used'])

        rt = result.get('robot_time') if isinstance(result.get('robot_time'), dict) else {}
        # Only the public robot clock is read (v10): simulator physics time is not an interface a real robot has.
        if name in {'initialize', 'act', 'look'}:
            self.robot_clock_s = elapsed_seconds(result.get('elapsed_robot_seconds'))
            if self.robot_clock_s is None:
                self.robot_clock_s = elapsed_seconds(rt.get('total_s'))

        if name == 'initialize':
            init_loc = _clean_short(args.get('location'), 40) or self.current_location
            self._touch_location(init_loc, self.steps_observed, self.last_revision, image_refs)
            hand = (result.get('robot') or {}).get('hand') if isinstance(result.get('robot'), dict) else None
            self._reconcile_hand_proprioception(hand, {})
            self._persist()
            return

        if name in {'task_notes', 'remember'}:
            self._observe_notes(name, args, result)
            self._persist()
            return

        if name not in {'act', 'look'}:
            return

        error = result.get('error') if isinstance(result.get('error'), dict) else {}
        step_used = error.get('action_step_used')
        if step_used is False:
            # Validation/stale-ref refusal consumed no action step and did not change physics.
            hand = (result.get('robot') or {}).get('hand') if isinstance(result.get('robot'), dict) else None
            if hand in {'empty', 'holding_item'}:
                self._reconcile_hand_proprioception(hand, error)
            self._persist()
            return

        action_revision = obs.get('revision')
        if isinstance(action_revision, int) and args.get('revision') == action_revision - 1:
            if self.last_action_revision == action_revision:
                return
            self.last_action_revision = action_revision

        if not isinstance(budget.get('steps_used'), int):
            self.steps_observed += 1
        step = self.steps_observed

        primitive = str(args.get('primitive') or name)
        robot = result.get('robot')
        hand = robot.get('hand') if isinstance(robot, dict) else None
        outcome = receipt_outcome(name, result)
        effect = result.get('effect') if isinstance(result.get('effect'), dict) else {}
        status = effect.get('status')
        if hand is None and (primitive == 'grasp' or primitive in HAND_RELEASING_PRIMITIVES):
            if status in {'release_executed', 'failed_after_release'} or (primitive in {'attach', 'hang'} and status == 'not_attached'):
                hand = 'empty'
            elif primitive in HAND_RELEASING_PRIMITIVES and status == 'not_placed':
                hand = 'holding_item'
            elif outcome == 'unconfirmed' or (outcome == 'failed' and status == 'incomplete'):
                hand = 'unknown'
        if outcome == 'unconfirmed':
            self._reconcile_hand_proprioception(hand, error)
            self._persist()
            return

        target = args.get('target') if isinstance(args.get('target'), dict) else None
        view = _view_from_ref((target or {}).get('image_ref'))
        point = _point_pair(target)
        hint = _extract_intent_phrase(args.get('intent'), primitive)

        this_call = rt.get('this_call') if isinstance(rt.get('this_call'), dict) else {}
        travel_m = float(this_call.get('travel_m') or 0.0)
        travel_s = float(this_call.get('travel_s') or 0.0)

        ok = bool(result.get('ok'))
        effect = effect if ok else {}
        completed = outcome == 'success'

        # 1. Location & measured travel matrix update
        prev_loc = self.current_location
        if primitive == 'navigate_to' and completed:
            nav_status = effect.get('navigation_status') or status
            has_clock = bool(this_call)
            moved_macro = (
                (has_clock and (travel_m >= MACRO_TRAVEL_METERS or travel_s >= MACRO_TRAVEL_SECONDS))
                or (not has_clock and nav_status != 'already_at_closest_approach')
                or any(k in args for k in ('location', 'to_location', 'destination'))
            )
            if moved_macro and nav_status != 'already_at_closest_approach':
                dst_loc = self._resolve_location_on_move(args, hint)
                if has_clock:
                    self._record_travel(prev_loc, dst_loc, travel_s, travel_m, step)
                elif (previous_clock is not None and self.robot_clock_s is not None
                      and previous_revision + 1 == self.last_revision and args.get('revision') == previous_revision
                      and self.robot_clock_s >= previous_clock):
                    # Navigation charges base motion only. Two consecutive readings give
                    # its duration, without exposing a route or estimating metres.
                    self._record_travel(prev_loc, dst_loc, self.robot_clock_s - previous_clock, None, step)
                self._touch_location(dst_loc, step, self.last_revision, image_refs, hint=hint)
            else:
                self._touch_location(prev_loc, step, self.last_revision, image_refs)
        else:
            explicit_loc = _clean_short(args.get('location'), 40)
            if explicit_loc and explicit_loc != prev_loc:
                if travel_s > 0 or travel_m > 0:
                    self._record_travel(prev_loc, explicit_loc, travel_s, travel_m, step)
                self._touch_location(explicit_loc, step, self.last_revision, image_refs)
            else:
                self._touch_location(prev_loc, step, self.last_revision, image_refs)

        # 2. Failure streak & error-derived factual updates
        if not completed:
            code = str(error.get('code') or ('incomplete_navigation' if ok else 'unknown_error'))
            self.failure_streak['count'] = int(self.failure_streak['count']) + 1
            self.failure_streak['primitives'] = [*self.failure_streak['primitives'][-9:], primitive]
            self.failure_streak['codes'] = [*self.failure_streak['codes'][-9:], code]
            self.failure_streak['locations'] = [*self.failure_streak['locations'][-9:], self.current_location]
            same_count = 0
            for p, loc in zip(reversed(self.failure_streak['primitives']), reversed(self.failure_streak['locations'])):
                if p == primitive and loc == self.current_location:
                    same_count += 1
                else:
                    break
            self.failure_streak['same_primitive_in_place'] = same_count

            if code == 'container_closed':
                cid = self._match_or_create_container(
                    args, view=view, point=point, hint=hint, expected_current_state=None, create_if_missing=True
                )
                if cid:
                    cinfo = self.container_states[cid]
                    cinfo.update(state='closed', last_step=step, last_revision=self.last_revision)
            if error.get('stage') == 'articulation_contents_unconfirmed':
                cid = self._match_or_create_container(
                    args, view=view, point=point, hint=hint, expected_current_state=None, create_if_missing=False
                )
                if cid:
                    self.container_states[cid].update(verified_closed=False, needs_reinspection=True, last_step=step)
        else:
            if name == 'act' and primitive != 'wait':
                self.failure_streak = {
                    'count': 0,
                    'primitives': [],
                    'codes': [],
                    'locations': [],
                    'same_primitive_in_place': 0,
                }

        # 3. Container, Object & Hand transitions on completed `act`
        if name == 'act' and completed:
            self._apply_completed_act(primitive, args, effect, step=step, view=view, point=point, hint=hint)

        # 4. Public process & tool state receipts (present on any completed/reported act)
        if isinstance(effect.get('process'), dict):
            self._update_process_state(effect['process'], step=step)
        tool_rcpt = effect.get('tool_state') or effect.get('tool_cleanliness')
        if isinstance(tool_rcpt, dict):
            self._update_tool_state(tool_rcpt, step=step)

        # 5. Reconcile against public gripper proprioception & postcondition release errors
        self._reconcile_hand_proprioception(hand, error, step=step, failed_release=(status == 'failed_after_release'))

        self._persist()

    def _apply_completed_act(
        self,
        primitive: str,
        args: dict[str, Any],
        effect: dict[str, Any],
        *,
        step: int,
        view: str | None,
        point: list[float] | None,
        hint: str | None,
    ) -> None:
        if primitive == 'open':
            cid = self._match_or_create_container(
                args, view=view, point=point, hint=hint, expected_current_state='closed', create_if_missing=True
            )
            if cid:
                partial = bool((effect.get('opening') or {}).get('other_panels_not_operated'))
                cinfo = self.container_states[cid]
                cinfo.update(
                    state='open',
                    verified_closed=False,
                    partial_opening=partial,
                    needs_reinspection=False,
                    opened_at_step=step,
                    last_step=step,
                    last_revision=self.last_revision,
                    view=view or cinfo.get('view'),
                    point=point or cinfo.get('point'),
                )
                if hint and not cinfo.get('hint'):
                    cinfo['hint'] = hint

        elif primitive == 'close':
            cid = self._match_or_create_container(
                args, view=view, point=point, hint=hint, expected_current_state='open', create_if_missing=True
            )
            if cid:
                cinfo = self.container_states[cid]
                cinfo.update(
                    state='closed',
                    verified_closed=True,
                    partial_opening=False,
                    needs_reinspection=False,
                    closed_at_step=step,
                    last_step=step,
                    last_revision=self.last_revision,
                    view=view or cinfo.get('view'),
                    point=point or cinfo.get('point'),
                )
                if hint and not cinfo.get('hint'):
                    cinfo['hint'] = hint

        elif primitive == 'grasp':
            explicit_item = _clean_short(
                args.get('item_label') or args.get('object_label') or args.get('target_label'), 40
            )
            # A successful grasp while still holding the same load can be idempotent.
            # After a release, neither the click location nor a repeated name identifies it.
            item_id = self.hand_holding.get('item') or self._new_item_id()

            self.hand_holding = {
                'status': 'holding_item',
                'item': item_id,
                'since_step': step,
                'from_location': self.current_location,
                'hint': hint,
            }
            if explicit_item:
                self.hand_holding['model_label'] = explicit_item
            prev_obj = self.object_states.get(item_id, {})
            obj_entry = {
                **prev_obj,
                'id': item_id,
                'location': 'in_hand',
                'area': self.current_location,
                'status': 'held',
                'verified_placement': False,
                'container_id': None,
                'last_step': step,
                'last_revision': self.last_revision,
                'hint': hint or prev_obj.get('hint'),
            }
            if explicit_item:
                obj_entry['model_label'] = explicit_item
            self.object_states[item_id] = obj_entry

        elif primitive in HAND_RELEASING_PRIMITIVES:
            held_id = self.hand_holding.get('item')
            if not held_id:
                held_id = self._new_item_id()
            held_hint = self.hand_holding.get('hint')
            place_item_label = _clean_short(args.get('item_label') or args.get('object_label'), 40)
            status_label = PLACEMENT_STATUS_MAP.get(primitive, 'placed')
            dest_str = f'at:{self.current_location}'
            cid_used = None

            if primitive == 'place_inside':
                cid_used = self._match_or_create_container(
                    args, view=view, point=point, hint=hint, expected_current_state='open', create_if_missing=True
                )
                if cid_used:
                    cinfo = self.container_states[cid_used]
                    if cinfo.get('state') == 'unknown':
                        cinfo['state'] = 'open'
                    if held_id not in cinfo['items_inside']:
                        cinfo['items_inside'].append(held_id)
                    cinfo.update(
                        verified_closed=False,
                        last_step=step,
                        last_revision=self.last_revision,
                    )
                    dest_str = f'inside:{_format_entity_id(cid_used, cinfo)}'
            elif primitive == 'place_on_top':
                surf_label = _clean_short(args.get('surface_label') or args.get('target_label'), 40)
                if not surf_label:
                    self._surface_seq += 1
                    surf_label = f'surface@{self.current_location}'
                dest_str = f'on_top:{surf_label}'
            else:
                tgt_label = _clean_short(args.get('target_label'), 40)
                dest_str = f'{status_label}:{tgt_label}' if tgt_label else f'{status_label}:{self.current_location}'

            prev_obj = self.object_states.get(held_id, {})
            obj_entry = {
                **prev_obj,
                'id': held_id,
                'location': dest_str,
                'area': self.current_location,
                'status': status_label,
                'verified_placement': primitive != 'release',
                'container_id': cid_used,
                'last_step': step,
                'last_revision': self.last_revision,
                'hint': held_hint or prev_obj.get('hint') or hint,
            }
            if place_item_label and not obj_entry.get('model_label'):
                obj_entry['model_label'] = place_item_label
            self.object_states[held_id] = obj_entry
            self.hand_holding = {
                'status': 'empty',
                'item': None,
                'since_step': step,
                'from_location': None,
                'hint': None,
            }

        elif primitive == 'cut':
            cut_info = effect.get('cut') if isinstance(effect.get('cut'), dict) else {}
            target_id = _clean_short(args.get('target_label'), 40) or f'workpiece@{self.current_location}#{step}'
            self.object_states[target_id] = {
                'id': target_id,
                'location': f'at:{self.current_location}',
                'area': self.current_location,
                'status': str(cut_info.get('result') or 'cut_completed'),
                'verified_placement': True,
                'pieces_created': cut_info.get('pieces_created'),
                'last_step': step,
                'last_revision': self.last_revision,
                'hint': hint,
            }

        elif primitive in {'pour', 'scoop'}:
            transfer = effect.get('transfer') if isinstance(effect.get('transfer'), dict) else {}
            vessel_id = self.hand_holding.get('item') or f'vessel@{self.current_location}'
            prev_obj = self.object_states.get(vessel_id, {})
            self.object_states[vessel_id] = {
                **prev_obj,
                'id': vessel_id,
                'location': 'in_hand',
                'area': self.current_location,
                'status': 'transferred_contents',
                'source_has_more_material': transfer.get('source_has_more_material'),
                'some_material_not_retained': bool(transfer.get('some_material_not_retained')),
                'last_step': step,
                'last_revision': self.last_revision,
                'hint': prev_obj.get('hint') or hint,
            }

        elif primitive in {'toggle_on', 'toggle_off'}:
            target_id = (
                _clean_short(args.get('target_label'), 40)
                or (self.hand_holding.get('item') if self.hand_holding.get('status') == 'holding_item' else None)
                or f'unit@{self.current_location}'
            )
            prev_obj = self.object_states.get(target_id, {})
            self.object_states[target_id] = {
                **prev_obj,
                'id': target_id,
                'location': prev_obj.get('location') or f'at:{self.current_location}',
                'area': self.current_location,
                'status': 'toggled_on' if primitive == 'toggle_on' else 'toggled_off',
                'last_step': step,
                'last_revision': self.last_revision,
                'hint': hint or prev_obj.get('hint'),
            }

    def _reconcile_hand_proprioception(
        self,
        hand_prop: str | None,
        error: dict[str, Any],
        *,
        step: int | None = None,
        failed_release: bool = False,
    ) -> None:
        cur_step = self.steps_observed if step is None else step
        stage = str(error.get('stage') or '')
        code = str(error.get('code') or '')
        if hand_prop not in {'empty', 'holding_item'}:
            if stage in RELEASED_STAGES or code == 'empty_hand':
                hand_prop = 'empty'
            elif code == 'hand_occupied':
                hand_prop = 'holding_item'

        if hand_prop in {'unknown', 'empty'} and self.hand_holding.get('status') != hand_prop:
            old_item = self.hand_holding.get('item')
            if old_item:
                previous = self.object_states.get(old_item, {})
                release_status = 'placement_failed_after_release' if failed_release or stage in RELEASED_STAGES else 'unverified_after_release'
                self.object_states[old_item] = {
                    **previous, 'id': old_item,
                    'location': f'unverified_at:{self.current_location}' if hand_prop == 'empty' else 'unknown',
                    'area': self.current_location,
                    'status': release_status if hand_prop == 'empty' else 'hand_outcome_unconfirmed',
                    'verified_placement': False, 'last_step': cur_step, 'last_revision': self.last_revision,
                }
            self.hand_holding = {'status': hand_prop, 'item': None, 'since_step': cur_step,
                                 'from_location': None, 'hint': None}
        elif hand_prop == 'holding_item':
            if self.hand_holding.get('status') != 'holding_item':
                inferred_id = self._new_item_id()
                self.hand_holding = {
                    'status': 'holding_item',
                    'item': inferred_id,
                    'since_step': cur_step,
                    'from_location': self.current_location,
                    'hint': None,
                }

    def _update_process_state(self, proc: dict[str, Any], *, step: int) -> None:
        was_running = bool(self.process_state.get('any_running'))
        running = bool(proc.get('any_process_running', False))
        msgs = proc.get('messages') or ([proc['message']] if isinstance(proc.get('message'), str) else [])

        if running and not was_running:
            self.process_state['active_since_clock_s'] = self.robot_clock_s
            self.process_state['active_location'] = self.current_location
        elif not running and was_running:
            self.process_state['completed_transitions'] = int(self.process_state.get('completed_transitions') or 0) + 1
            self.process_state['active_since_clock_s'] = None
            self.process_state['active_location'] = None

        self.process_state['any_running'] = running
        since = self.process_state.get('active_since_clock_s')
        self.process_state['elapsed_active_s'] = (
            round(max(0.0, self.robot_clock_s - float(since)), 1)
            if running and self.robot_clock_s is not None and isinstance(since, (int, float))
            else None
        )
        recent = list(self.process_state.get('recent_messages') or [])
        for m in msgs:
            if isinstance(m, str) and m.strip():
                recent.append({
                    'step': step,
                    'clock_s': self.robot_clock_s,
                    'location': self.current_location,
                    'message': _clean_short(m, 96),
                })
        self.process_state['recent_messages'] = recent[-4:]

    def _update_tool_state(self, rcpt: dict[str, Any], *, step: int) -> None:
        lvl = rcpt.get('level') if 'level' in rcpt else rcpt.get('tool_dirtiness_level')
        st = rcpt.get('state') or rcpt.get('tool_state')
        viol = bool(rcpt.get('violation') or rcpt.get('cross_contamination_occurred'))
        msg = _clean_short(rcpt.get('message'), 96)
        self.tool_state = {
            'level': int(lvl) if isinstance(lvl, int) else None,
            'state': str(st) if isinstance(st, str) else None,
            'violation_occurred': viol,
            'last_message': msg,
            'last_step': step,
            'location': self.current_location,
        }

    # ------------------------------------------------------------------
    # Compact Summary, Sliding Image Window & Rolling Handoff Payload
    # ------------------------------------------------------------------
    def render_memory_summary(self, *, max_chars: int = 620) -> str:
        """Render a compact structured summary (~100-150 tokens) bounded by `max_chars`."""
        held_item = self.hand_holding.get('item')
        held_disp = _format_entity_id(str(held_item), self.object_states.get(held_item)) if held_item else None
        hand_desc = (
            f"holding({held_disp})"
            if self.hand_holding.get('status') == 'holding_item'
            else self.hand_holding.get('status', 'unknown')
        )
        clock = 'unknown' if self.robot_clock_s is None else f'{self.robot_clock_s:.1f}s'
        header = (
            f"[StateMemory | step={self.steps_observed} | clock={clock} "
            f"| stop={self.current_location} | hand={hand_desc}]"
        )
        lines = [header]

        # Line 1: Visited locations & measured point-to-point travel times
        locs = list(self.visited_locations.values())
        # Harness option --place-names (default off): named places are listed besides the last 6; without any
        # name the output is unchanged.
        shown = [r for r in locs[:-6] if r.get('name')] + locs[-6:]
        loc_parts = [
            f"{r['id']}" + (f' "{r["name"]}"' if r.get('name') else '')
            + (f"({r['hint']})" if r.get('hint') else '') + f":v{r['visits']}"
            for r in shown
        ]
        loc_prefix = "Navigation records (different IDs can describe the same place): " + ', '.join(loc_parts)
        edges = self.travel_edges()
        if edges:
            edge_str = ', '.join(
                f"{e['from_location']}<->{e['to_location']}={e['seconds']:.1f}s"
                for e in edges[-4:]
            )
            lines.append(f"- {loc_prefix} | travel: {edge_str}")
        else:
            lines.append(f"- {loc_prefix}")

        # Line 2: Containers (verified closed with items vs currently open)
        closed_verified = [
            f"{_format_entity_id(cid, info)}@{info['location']}[closed, {_placed_by_robot(info, self.object_states)}]"
            for cid, info in self.container_states.items()
            if info.get('state') == 'closed' and info.get('verified_closed')
        ]
        open_now = [
            f"{_format_entity_id(cid, info)}@{info['location']}[open, {_placed_by_robot(info, self.object_states)}"
            + (', partial_open' if info.get('partial_opening') else '') + ']'
            for cid, info in self.container_states.items()
            if info.get('state') == 'open'
        ]
        if closed_verified or open_now:
            c_parts = []
            if closed_verified:
                c_parts.append('verified_closed=' + ', '.join(closed_verified[-4:]))
            if open_now:
                c_parts.append('open=' + ', '.join(open_now[-4:]))
            lines.append('- Enclosures: ' + '; '.join(c_parts))

        # Line 3: Verified object placements / transforms & unverified alerts
        verified_objs = [
            info for info in self.object_states.values()
            if info.get('verified_placement') and info.get('status') != 'held'
        ]
        unverified = self.unverified_items()
        if verified_objs or unverified:
            recent_v = [
                f"{_format_entity_id(o['id'], o)}->{o['location']}"
                + (f"({o['pieces_created']}pcs)" if o.get('pieces_created') else '')
                for o in verified_objs[-4:]
            ]
            obj_line = f"- Confirmed actions({len(verified_objs)}): " + (', '.join(recent_v) if recent_v else 'none')
            if unverified:
                for uid in unverified[-3:]:
                    obj = self.object_states[uid]
                    result = 'placement failed after release' if obj['status'] == 'placement_failed_after_release' else 'landing unknown'
                    obj_line += f" | step {obj.get('last_step', '?')}: {_format_entity_id(uid, obj)} {result}"
            lines.append(obj_line)

        # Line 4: Process, tool state, and failure loop alert
        alerts: list[str] = []
        if self.process_state.get('any_running'):
            el = self.process_state.get('elapsed_active_s') or 0.0
            ploc = self.process_state.get('active_location') or '?'
            alerts.append(f"process_running=True(elapsed={el:.1f}s @{ploc})")
        elif self.process_state.get('completed_transitions'):
            alerts.append(f"processes_completed={self.process_state['completed_transitions']}")
        if self.tool_state.get('state') is not None:
            alerts.append(
                f"tool={self.tool_state['state']}"
                + (f"(lvl={self.tool_state['level']})" if self.tool_state.get('level') is not None else '')
                + ('[VIOLATION]' if self.tool_state.get('violation_occurred') else '')
            )
        same_fail = int(self.failure_streak.get('same_primitive_in_place') or 0)
        if same_fail >= 2 and self.failure_streak.get('primitives'):
            last_p = self.failure_streak['primitives'][-1]
            last_c = self.failure_streak['codes'][-1]
            alerts.append(f"streak_alert={last_p}x{same_fail}({last_c})")
        if alerts:
            lines.append('- Status: ' + '; '.join(alerts))

        summary = '\n'.join(lines)
        if len(summary) <= max_chars:
            return summary
        return summary[: max(80, max_chars - 3)].rstrip() + '...'

    def public_view(self, *, include_handoff: bool = False, instruction: str | None = None) -> dict[str, Any]:
        """Compact JSON block attached to public `initialize` / `look` / `act` receipts."""
        hand_item = self.hand_holding.get('item')
        hand_block: dict[str, Any] = {
            'status': self.hand_holding['status'],
            'item': hand_item,
            'source': 'episode_memory',
        }
        hand_lbl = self.hand_holding.get('model_label') or (self.object_states.get(hand_item) or {}).get('model_label')
        if hand_lbl:
            hand_block['model_label'] = hand_lbl
        view: dict[str, Any] = {
            'summary': self.render_memory_summary(),
            'current_location': self.current_location,
            'visited_locations': list(self.visited_locations.keys())[-12:],
            'measured_travel_s': {
                f"{e['from_location']}<->{e['to_location']}": e['seconds']
                for e in self.travel_edges()[-10:]
            },
            'hand_holding': hand_block,
            'verified_closed_containers': {
                cid: {
                    'location': info['location'],
                    'items_count': len(info['items_inside']),
                    'items': [
                        _format_entity_id(oid, self.object_states.get(oid))
                        for oid in info['items_inside'][-6:]
                    ],
                    'closed_at_step': info.get('closed_at_step'),
                    **({'label': info['label']} if info.get('label') and info['label'] != cid else {}),
                }
                for cid, info in self.container_states.items()
                if info.get('state') == 'closed' and info.get('verified_closed')
            },
            'open_containers': [
                _format_entity_id(cid, info)
                for cid, info in self.container_states.items()
                if info.get('state') == 'open'
            ],
            'verified_placements_count': sum(
                1 for o in self.object_states.values()
                if o.get('verified_placement') and o.get('status') != 'held'
            ),
            'unverified_items': self.unverified_items(),
            'any_process_running': bool(self.process_state.get('any_running')),
            'process_elapsed_s': self.process_state.get('elapsed_active_s'),
        }
        named = self.named_places()
        if named:
            view['named_places'] = named
        if self.show_place_travel:
            view['travel_from_here'] = self.place_travel_view()
        if self.tool_state.get('state') is not None:
            view['tool_state'] = {
                'level': self.tool_state.get('level'),
                'state': self.tool_state.get('state'),
                'violation_occurred': self.tool_state.get('violation_occurred'),
            }
        if include_handoff:
            view['handoff_context'] = self.build_handoff_context(instruction or '')
        return view

    def prune_image_window(
        self,
        messages: list[dict[str, Any]],
        *,
        keep_latest_captures: int = 4,
        include_memory_header: bool = True,
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Sliding-window historical panorama image pruner for message arrays.

        Keeps full RGB pixels only for the latest `keep_latest_captures` image-bearing
        items while replacing older historical panorama frames with lightweight text
        markers and retaining structured `StateMemory` context.
        """
        if keep_latest_captures < 0:
            raise ValueError('keep_latest_captures must be nonnegative')

        def _count_imgs(node: Any) -> int:
            if _is_image_part(node):
                return 1
            if isinstance(node, dict):
                return sum(_count_imgs(v) for v in node.values())
            if isinstance(node, list):
                return sum(_count_imgs(v) for v in node)
            return 0

        def _strip_imgs(node: Any) -> Any:
            if _is_image_part(node):
                return {'type': 'input_text', 'text': OMITTED_IMAGE_PLACEHOLDER}
            if isinstance(node, dict):
                return {k: _strip_imgs(v) for k, v in node.items()}
            if isinstance(node, list):
                return [_strip_imgs(v) for v in node]
            return node

        bearing = [(idx, _count_imgs(msg)) for idx, msg in enumerate(messages)]
        img_turns = [(idx, cnt) for idx, cnt in bearing if cnt > 0]
        keep_indices = (
            {idx for idx, _ in img_turns[-keep_latest_captures:]}
            if keep_latest_captures > 0
            else set()
        )
        pruned_list: list[dict[str, Any]] = []
        kept_images = 0
        pruned_images = 0
        for idx, msg in enumerate(messages):
            cnt = bearing[idx][1]
            if cnt == 0 or idx in keep_indices:
                pruned_list.append(copy.deepcopy(msg))
                kept_images += cnt
            else:
                pruned_list.append(_strip_imgs(msg))
                pruned_images += cnt

        if include_memory_header and pruned_images > 0:
            anchor = {
                'role': 'user',
                'content': [{'type': 'input_text', 'text': self.render_memory_summary()}],
            }
            insert_pos = 1 if pruned_list and pruned_list[0].get('role') == 'user' else 0
            pruned_list.insert(insert_pos, anchor)

        stats = {
            'image_turns': len(img_turns),
            'kept_images': kept_images,
            'pruned_images': pruned_images,
        }
        return pruned_list, stats

    def build_handoff_context(
        self,
        instruction: str,
        *,
        segment_index: int = 1,
        steps_remaining: int | None = None,
        planning_mode: str = 'off',
        progress_note: str | None = None,
    ) -> str:
        """Build a compact lossless continuation prompt for rolling session handoffs."""
        lines = [
            f'=== ROLLING SESSION HANDOFF (Segment #{segment_index} — Same Live Episode) ===',
            'Prior historical RGB frames were dropped to prevent context bloat and single-session image limits.',
            'The simulator episode was NOT reset; all prior world changes remain live.',
        ]
        if steps_remaining is not None:
            lines.append(f'Remaining step budget: {steps_remaining} act/look steps.')
        lines.append('')
        lines.append(self.render_memory_summary(max_chars=750))

        closed_map = self.verified_closed_containers()
        if closed_map:
            closed_desc = '; '.join(
                f"{_format_entity_id(cid, info)} at {info['location']} ({len(info['items_inside'])} verified item(s) inside: "
                f"{', '.join(_format_entity_id(oid, self.object_states.get(oid)) for oid in info['items_inside'][:6])})"
                for cid, info in list(closed_map.items())[:8]
            )
            lines.append(
                f'Verified closed enclosures (DO NOT reopen unless adding/removing items): {closed_desc}.'
            )

        open_map = self.open_containers()
        if open_map:
            open_desc = ', '.join(
                f"{_format_entity_id(cid, info)}@{info['location']}" for cid, info in list(open_map.items())[:8]
            )
            lines.append(f'Currently open enclosures: {open_desc}.')

        named = self.named_places()
        if named:
            lines.append('Named places: ' + ', '.join(f'"{n}" = {loc}' for n, loc in named.items()) + '.')

        if self.unresolved_notes_goals:
            lines.append(f"Unfinished subgoals from your task_notes: {', '.join(self.unresolved_notes_goals[:8])}.")

        if progress_note and progress_note.strip():
            # Harness option: the previous session's own note, passed verbatim.
            lines.extend([
                '',
                'Handoff note written by the previous session (its own account; confirm against current RGB):',
                progress_note.strip(),
            ])

        lines.extend([
            '',
            'Next actions:',
            '1. Call `initialize({})` first (0 action steps; does not reset the scene) to receive the latest 4 RGB views and current revision.',
            '2. Continue only the remaining unfinished requirements from the current state, then verify and call `finish`.',
        ])
        if planning_mode == 'task_graph':
            # Harness option (tier 3 only): the planner session lives in the episode, not the chat.
            lines.append(
                '3. Any task graph you declared with `plan_task_graph` persists in this episode '
                '(see `task_graph_status` in tool responses). Call `plan_task_graph` with only deltas '
                '(e.g. `completed_operations`, updated `state_vars`) to get the next step; declare one '
                'now if `graph_declared` is false.'
            )
        if instruction and instruction.strip():
            lines.extend(['', 'Original Task Instruction:', instruction.strip()])
        return '\n'.join(lines)

    def ingest_compat_events(self, compat_events: list[dict[str, Any]], *, namespace: str = '') -> int:
        """Replay public MCP tool calls/results from controller `compat` events.

        Client item ids (for example codex ``item_7``) restart in every new session, so callers
        replaying several sessions pass a distinct ``namespace`` per session; de-duplication is
        only within one namespace.
        """
        newly_ingested = 0
        for event in compat_events:
            if not isinstance(event, dict) or event.get('type') != 'item.completed':
                continue
            item = event.get('item') or {}
            if not isinstance(item, dict) or item.get('type') != 'mcp_tool_call':
                continue
            raw_id = str(item.get('id') or '')
            call_id = f'{namespace}#{raw_id}' if raw_id else ''
            if call_id and call_id in self._ingested_call_ids:
                continue
            tool = str(item.get('tool') or '')
            if tool not in {'initialize', 'look', 'act', 'task_notes', 'remember'}:
                continue
            args = item.get('arguments') if isinstance(item.get('arguments'), dict) else {}
            res_obj = item.get('result') if isinstance(item.get('result'), dict) else {}
            parsed_receipt = None
            for block in (res_obj.get('content') or []):
                if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
                    try:
                        cand = json.loads(block['text'])
                        if isinstance(cand, dict) and ('ok' in cand or 'initialized' in cand):
                            parsed_receipt = cand
                            break
                    except ValueError:
                        continue
            if parsed_receipt is None:
                continue
            if (parsed_receipt.get('error') or {}).get('code') == 'rolling_handoff_checkpoint':
                if call_id:
                    self._ingested_call_ids.add(call_id)
                continue
            if call_id:
                self._ingested_call_ids.add(call_id)
            self.observe(tool, args, parsed_receipt)
            if tool in {'act', 'look'}:
                newly_ingested += 1
        return newly_ingested


PublicStateMemory = StateMemory
