"""VISTA-inspired Embodied Visual Memory & Dual-Note Harness (pure Harness-side, CPU-only).

Strictly real-robot deployable: reads ONLY the robot's own camera RGB images (via existing
image_ref fetch), public tool receipts, and the model's own tool inputs/notes. Zero simulator
state, zero object identities, zero domain-specific or task-specific rules.

Three independent default-off switches:
  1. --vista-visual-memory {off,on}:
       - Lossless external visual memory index (`VisualMemoryStore`, persisted across rolling handoffs)
       - `visual_history`: compact timeline of past steps/stances and their archived image_refs (0 action steps)
       - `inspect_views`: model-directed magnification and cross-time comparison of any archived or
         current RGB frame/region, with full-image normalized coordinate grid ticks on current frames
         (eliminating dual-coordinate confusion) and strict anti-loop guards (0 action steps)
  2. --vista-notes {off,on}:
       - Lightweight free-form dual Markdown notes (`VistaNotes`, persisted across rolling handoffs):
         `scene_map` (durable room/furniture/object/bookmark map, analogous to VISTA GUIDE.md) and
         `working` (active checklist & plan, analogous to VISTA WORKING.md)
       - `read_notes` and `update_notes` tools (0 action steps)
  3. --vista-predict-observe {off,on}:
       - Concise, environment-neutral predict-then-observe reasoning instruction.
"""
from __future__ import annotations

from copy import deepcopy
import io
import json
import math
from pathlib import Path
from typing import Any, Callable


MAX_INSPECTS_PER_STEP = 3
MAX_VIEWS_PER_INSPECT = 4
MIN_REGION_SPAN = 0.06
EXPANDED_MIN_SPAN = 0.14
NOTE_MAX_CHARS = 6000
MAX_HISTORY_RECORDS = 400
DEFAULT_HISTORY_LIMIT = 30
TILE_SIDE_PX = 448
HEADER_PX = 24


VISUAL_HISTORY_TOOL: dict[str, Any] = {
    'name': 'visual_history',
    'description': (
        'List your archived observation timeline (0 action steps, 0 robot time). Returns step, stance, '
        'public action outcome, your own labels, and the archived image_refs (front/back/left/right) '
        'from earlier turns so you can pick exact image_refs to inspect with inspect_views.'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'start_step': {'type': ['integer', 'null'], 'minimum': 0,
                           'description': 'Optional inclusive start step filter (null for earliest).'},
            'end_step': {'type': ['integer', 'null'], 'minimum': 0,
                         'description': 'Optional inclusive end step filter (null for latest).'},
            'limit': {'type': ['integer', 'null'], 'minimum': 1, 'maximum': 80,
                      'description': 'Max records to return (default 30, newest entries if more exist).'},
        },
    },
}

INSPECT_VIEWS_TOOL: dict[str, Any] = {
    'name': 'inspect_views',
    'description': (
        'Actively inspect 1 to 4 archived or current RGB camera views at full detail (0 action steps, 0 robot time). '
        'Use it to (a) zoom into small or cluttered areas on the newest frame with full-image [x, y] grid ticks so '
        'you can read exact coordinates for act, or (b) revisit and compare earlier frames across time without '
        'walking back or reopening closed doors. Pass a concrete visual question and 1-4 views; each view specifies '
        'label, image_ref, optional normalized crop region [x0, y0, x1, y1] in 0..1, and optional grid bool. '
        'At most 3 calls between two act/look actions.'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'required': ['question', 'views'],
        'properties': {
            'question': {
                'type': 'string',
                'minLength': 1,
                'maxLength': 240,
                'description': 'The concrete visual question these views are meant to settle.',
            },
            'views': {
                'type': 'array',
                'minItems': 1,
                'maxItems': MAX_VIEWS_PER_INSPECT,
                'items': {
                    'type': 'object',
                    'additionalProperties': False,
                    'required': ['label', 'image_ref'],
                    'properties': {
                        'label': {'type': 'string', 'minLength': 1, 'maxLength': 48},
                        'image_ref': {'type': 'string', 'minLength': 1, 'maxLength': 64},
                        'region': {
                            'type': ['array', 'null'],
                            'minItems': 4,
                            'maxItems': 4,
                            'items': {'type': 'number', 'minimum': 0.0, 'maximum': 1.0},
                            'description': 'Optional normalized [x0, y0, x1, y1] crop box (default full image [0,0,1,1]).',
                        },
                        'grid': {
                            'type': ['boolean', 'null'],
                            'description': 'Overlay full-image normalized [x, y] coordinate grid (auto-on for cropped current views).',
                        },
                    },
                },
            },
        },
    },
}

READ_NOTES_TOOL: dict[str, Any] = {
    'name': 'read_notes',
    'description': (
        'Read your two persistent free-form Markdown notes for this episode (0 action steps): '
        'scene_map (durable rooms, landmarks, seen items, closed enclosures, and useful image_ref bookmarks) '
        'and working (your active task checklist and next steps).'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'properties': {},
    },
}

UPDATE_NOTES_TOOL: dict[str, Any] = {
    'name': 'update_notes',
    'description': (
        'Save concise updates to your persistent Markdown notes (0 action steps). Pass scene_map and/or working '
        'strings to replace those notes (omit or pass null to keep unchanged). Include useful image_ref bookmarks '
        '(e.g. before closing an enclosure or upon spotting key items) so you can inspect them later even after '
        'context resets. Only mark an item [x] in working or record a final placement in scene_map after directly '
        'confirming it in the latest RGB or public receipt; leave unverified items [ ].'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'scene_map': {
                'type': ['string', 'null'],
                'maxLength': NOTE_MAX_CHARS,
                'description': 'Durable map of observed rooms, furniture, items, closed enclosures, and image_ref bookmarks.',
            },
            'working': {
                'type': ['string', 'null'],
                'maxLength': NOTE_MAX_CHARS,
                'description': 'Active task checklist ([x]/[ ]), verified progress, and immediate next plan.',
            },
        },
    },
}


VISTA_TOOL_NAMES = frozenset({
    VISUAL_HISTORY_TOOL['name'],
    INSPECT_VIEWS_TOOL['name'],
    READ_NOTES_TOOL['name'],
    UPDATE_NOTES_TOOL['name'],
})


def vista_catalog(catalog: list[dict[str, Any]], *, visual_memory: bool = False,
                  notes: bool = False) -> list[dict[str, Any]]:
    """Return tool catalog with enabled VISTA tools appended (idempotent)."""
    extras: list[dict[str, Any]] = []
    if visual_memory:
        extras.extend([deepcopy(VISUAL_HISTORY_TOOL), deepcopy(INSPECT_VIEWS_TOOL)])
    if notes:
        extras.extend([deepcopy(READ_NOTES_TOOL), deepcopy(UPDATE_NOTES_TOOL)])
    if not extras:
        return catalog
    existing = {spec['name'] for spec in catalog}
    out = [deepcopy(spec) for spec in catalog]
    for spec in extras:
        if spec['name'] not in existing:
            out.append(spec)
    return out


def vista_instructions(*, visual_memory: bool = False, notes: bool = False,
                       predict_observe: bool = False) -> str:
    """Concise, strictly environment-neutral operating guidance for enabled VISTA switches."""
    parts: list[str] = []
    if predict_observe:
        parts.append(
            'Predict-and-verify loop: maintain a compact, revisable understanding of the environment and task state. '
            'Before each act, briefly anticipate the visible change you expect; afterward, check the new RGB and '
            'public feedback for all visible changes, expected or unexpected (e.g., missed target, still-closed door, '
            'or slipped item), and revise your next action accordingly.'
        )
    if visual_memory:
        parts.append(
            'Lossless visual memory (0 action steps): every camera frame you have seen is archived. '
            'Use visual_history to look up earlier steps/stances and their image_refs, and use inspect_views(question, views) '
            'to zoom into small/cluttered regions on the newest frame (the grid shows exact full-image [x, y] coordinates '
            'for act) or to revisit/compare earlier frames without walking back or reopening closed enclosures. '
            'Archived views are read-only; act always targets a newest image_ref.'
        )
    if notes:
        parts.append(
            'Persistent notes (0 action steps): use update_notes / read_notes to maintain concise Markdown notes in '
            'scene_map (observed areas, items, closed-enclosure contents, and key image_ref bookmarks) and working '
            '(checklist of required goals and next actions). Update notes at milestones and before context handoffs. '
            'Only mark an item [x] or record a final placement after verifying it in the latest RGB or public receipt; '
            'if fresh RGB ever disagrees with earlier notes, trust the fresh RGB and correct your notes.'
        )
    return '\n'.join(parts)


def _clean_short(value: Any, max_len: int = 44) -> str | None:
    if not isinstance(value, str):
        return None
    text = ' '.join(value.strip().split())
    return text[:max_len] if text else None


def normalize_region(region: Any) -> list[float]:
    """Validate and normalize a [x0, y0, x1, y1] region in [0, 1], preventing degenerate crops."""
    if region is None:
        return [0.0, 0.0, 1.0, 1.0]
    if not isinstance(region, (list, tuple)) or len(region) != 4:
        raise ValueError('region must be [x0, y0, x1, y1] in 0..1 or null')
    vals = []
    for v in region:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError('region coordinates must be finite numbers in 0..1')
        vals.append(min(1.0, max(0.0, float(v))))
    x0, y0, x1, y1 = vals
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    if (x1 - x0) < MIN_REGION_SPAN:
        cx = 0.5 * (x0 + x1)
        half = 0.5 * EXPANDED_MIN_SPAN
        x0 = min(max(0.0, cx - half), 1.0 - EXPANDED_MIN_SPAN)
        x1 = x0 + EXPANDED_MIN_SPAN
    if (y1 - y0) < MIN_REGION_SPAN:
        cy = 0.5 * (y0 + y1)
        half = 0.5 * EXPANDED_MIN_SPAN
        y0 = min(max(0.0, cy - half), 1.0 - EXPANDED_MIN_SPAN)
        y1 = y0 + EXPANDED_MIN_SPAN
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


def render_inspect_tile(
    raw_bytes: bytes,
    *,
    label: str,
    image_ref: str,
    region: list[float],
    is_current: bool,
    draw_grid: bool,
    tile_size: int = TILE_SIDE_PX,
):
    """Crop, magnify, and annotate one view with full-image normalized coordinate grid ticks."""
    from PIL import Image, ImageDraw

    img = Image.open(io.BytesIO(raw_bytes)).convert('RGB')
    w, h = img.size
    x0, y0, x1, y1 = region
    left = min(w - 2, max(0, int(round(x0 * (w - 1)))))
    top = min(h - 2, max(0, int(round(y0 * (h - 1)))))
    right = min(w, max(left + 2, int(round(x1 * (w - 1))) + 1))
    bottom = min(h, max(top + 2, int(round(y1 * (h - 1))) + 1))

    cropped = img.crop((left, top, right, bottom))
    cw, ch = cropped.size
    scale = tile_size / float(max(cw, ch))
    rw = max(64, int(round(cw * scale)))
    rh = max(64, int(round(ch * scale)))
    resized = cropped.resize((rw, rh), Image.LANCZOS)

    canvas = Image.new('RGB', (rw, rh + HEADER_PX), (18, 18, 22))
    canvas.paste(resized, (0, HEADER_PX))
    draw = ImageDraw.Draw(canvas)

    status_tag = 'CURRENT [full-img x,y]' if is_current else 'ARCHIVED [VIEW ONLY]'
    tag_color = (120, 255, 140) if is_current else (255, 190, 90)
    header_text = f'{status_tag} | {label[:24]} | {image_ref}'
    draw.text((6, 6), header_text, fill=tag_color)

    if draw_grid:
        # Exact full-image normalized coordinates spanned by the cropped pixel box.
        fx0 = left / float(w - 1) if w > 1 else 0.0
        fy0 = top / float(h - 1) if h > 1 else 0.0
        fx1 = (right - 1) / float(w - 1) if w > 1 else 1.0
        fy1 = (bottom - 1) / float(h - 1) if h > 1 else 1.0
        divs = 4
        for k in range(1, divs):
            frac = k / float(divs)
            gx = int(round(frac * (rw - 1)))
            gy = HEADER_PX + int(round(frac * (rh - 1)))
            full_x = fx0 + frac * (fx1 - fx0)
            full_y = fy0 + frac * (fy1 - fy0)
            for colour, width in (((0, 0, 0), 3), ((255, 240, 80), 1)):
                draw.line([gx, HEADER_PX, gx, HEADER_PX + rh], fill=colour, width=width)
                draw.line([0, gy, rw, gy], fill=colour, width=width)
            lx = f'x={full_x:.2f}'
            ly = f'y={full_y:.2f}'
            tx = min(max(2, gx - 18), max(2, rw - 44))
            draw.rectangle([tx - 1, HEADER_PX + 2, tx + 42, HEADER_PX + 14], fill=(0, 0, 0))
            draw.text((tx + 1, HEADER_PX + 3), lx, fill=(255, 245, 90))
            ty = min(max(HEADER_PX + 16, gy - 6), HEADER_PX + rh - 14)
            draw.rectangle([2, ty - 1, 45, ty + 11], fill=(0, 0, 0))
            draw.text((4, ty), ly, fill=(255, 245, 90))
        # Also show corner bounds in bottom-right for quick reference.
        bounds_text = f'x:[{fx0:.2f}..{fx1:.2f}] y:[{fy0:.2f}..{fy1:.2f}]'
        bx = max(4, rw - len(bounds_text) * 6 - 8)
        by = HEADER_PX + rh - 15
        draw.rectangle([bx - 2, by - 1, rw - 2, HEADER_PX + rh - 2], fill=(0, 0, 0))
        draw.text((bx, by), bounds_text, fill=(255, 255, 255))

    return canvas


def _image_to_jpeg(img, quality: int = 88) -> bytes:
    out = io.BytesIO()
    img.save(out, format='JPEG', quality=quality)
    return out.getvalue()


def compose_contact_sheet(tiles: list[Any], gap: int = 8) -> bytes:
    """Arrange 1..4 PIL tiles into a single clean grid image (1xN for 1-2, 2x2 for 3-4)."""
    from PIL import Image

    if len(tiles) == 1:
        return _image_to_jpeg(tiles[0])
    cols = 2
    rows = (len(tiles) + cols - 1) // cols
    cell_w = max(t.width for t in tiles)
    cell_h = max(t.height for t in tiles)
    sheet = Image.new('RGB', (cols * cell_w + (cols - 1) * gap, rows * cell_h + (rows - 1) * gap), (240, 240, 240))
    for idx, tile in enumerate(tiles):
        r, c = divmod(idx, cols)
        ox = c * (cell_w + gap) + (cell_w - tile.width) // 2
        oy = r * (cell_h + gap) + (cell_h - tile.height) // 2
        sheet.paste(tile, (ox, oy))
    return _image_to_jpeg(sheet)


class VisualMemoryStore:
    """Lossless episode visual archive metadata + anti-loop inspect controller."""

    def __init__(self, state_path: Path | str | None = None) -> None:
        self.state_path = Path(state_path) if state_path else None
        self.records: list[dict[str, Any]] = []
        self.latest_refs: set[str] = set()
        self.known_refs: dict[str, dict[str, Any]] = {}
        self.step: int = 0
        self.stance: int = 0
        self.inspects_since_step: int = 0
        self.seen_in_step: set[str] = set()
        self.total_inspect_calls: int = 0
        self.total_history_calls: int = 0
        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                return
            self.records = list(data.get('records') or [])[-MAX_HISTORY_RECORDS:]
            self.latest_refs = set(data.get('latest_refs') or [])
            self.known_refs = dict(data.get('known_refs') or {})
            self.step = int(data.get('step') or 0)
            self.stance = int(data.get('stance') or 0)
            self.inspects_since_step = int(data.get('inspects_since_step') or 0)
            self.seen_in_step = set(data.get('seen_in_step') or [])
            self.total_inspect_calls = int(data.get('total_inspect_calls') or 0)
            self.total_history_calls = int(data.get('total_history_calls') or 0)
        except Exception:
            pass

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + '.tmp')
            payload = {
                'records': self.records[-MAX_HISTORY_RECORDS:],
                'latest_refs': sorted(self.latest_refs),
                'known_refs': self.known_refs,
                'step': self.step,
                'stance': self.stance,
                'inspects_since_step': self.inspects_since_step,
                'seen_in_step': sorted(self.seen_in_step),
                'total_inspect_calls': self.total_inspect_calls,
                'total_history_calls': self.total_history_calls,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            tmp.replace(self.state_path)
        except Exception:
            pass

    def observe(self, name: str, arguments: dict[str, Any] | None, result: dict[str, Any]) -> None:
        if name not in ('initialize', 'act', 'look') or not isinstance(result, dict):
            return
        args = arguments if isinstance(arguments, dict) else {}
        obs = result.get('observation') if isinstance(result.get('observation'), dict) else {}
        images = obs.get('images') or []
        rev = obs.get('revision') if isinstance(obs.get('revision'), int) else None
        budget = result.get('execution_budget') if isinstance(result.get('execution_budget'), dict) else {}
        error = result.get('error') if isinstance(result.get('error'), dict) else None
        step_used = not (error is not None and error.get('action_step_used') is False)

        if name in ('act', 'look') and step_used:
            if isinstance(budget.get('steps_used'), int):
                self.step = max(self.step, budget['steps_used'])
            else:
                self.step += 1
            self.inspects_since_step = 0
            self.seen_in_step.clear()

        prim = str(args.get('primitive') or name) if name == 'act' else name
        ok = bool(result.get('ok', name == 'initialize'))
        if name == 'act' and ok and prim in ('navigate_to', 'return_to'):
            self.stance += 1

        views_map: dict[str, str] = {}
        for frame in images:
            if isinstance(frame, dict) and isinstance(frame.get('image_ref'), str):
                view = str(frame.get('view') or 'view')
                ref = frame['image_ref']
                views_map[view] = ref
                self.known_refs[ref] = {
                    'step': self.step,
                    'revision': rev,
                    'view': view,
                    'stance': self.stance,
                    'action': f'act:{prim}' if name == 'act' else name,
                }
        if views_map:
            self.latest_refs = set(views_map.values())

        # Avoid duplicating initialize snapshots if the same revision was already archived.
        if name == 'initialize' and self.records and self.records[-1].get('revision') == rev and views_map:
            self._save()
            return

        if not views_map and name == 'initialize':
            return

        label = (
            _clean_short(args.get('name_here'))
            or _clean_short(args.get('place'))
            or _clean_short(args.get('item_label'))
            or _clean_short(args.get('container_label'))
            or _clean_short(args.get('intent'))
        )
        sm = result.get('state_memory') if isinstance(result.get('state_memory'), dict) else {}
        place = _clean_short(args.get('name_here')) or _clean_short(sm.get('current_location_name')) or _clean_short(sm.get('current_location'))
        outcome = 'completed' if ok else str((error or {}).get('code') or 'failed')
        entry = {
            'step': self.step,
            'revision': rev,
            'stance': self.stance,
            'place': place,
            'action': f'act:{prim}' if name == 'act' else name,
            'ok': ok,
            'outcome': outcome,
            'label': label,
            'images': views_map,
        }
        self.records.append(entry)
        if len(self.records) > MAX_HISTORY_RECORDS:
            self.records = self.records[-MAX_HISTORY_RECORDS:]
        self._save()

    def query_history(self, *, start_step: int | None = None, end_step: int | None = None,
                      limit: int | None = None) -> dict[str, Any]:
        self.total_history_calls += 1
        self._save()
        lim = DEFAULT_HISTORY_LIMIT if limit is None else max(1, min(80, int(limit)))
        filtered = []
        for rec in self.records:
            st = int(rec.get('step') or 0)
            if start_step is not None and st < start_step:
                continue
            if end_step is not None and st > end_step:
                continue
            filtered.append(rec)
        shown = filtered[-lim:]
        lines = []
        for rec in shown:
            imgs = rec.get('images') or {}
            refs = ', '.join(f'{v}={r}' for v, r in imgs.items())
            loc_str = f' @{rec["place"]}' if rec.get('place') else ''
            lbl_str = f' [{rec["label"]}]' if rec.get('label') else ''
            lines.append(
                f'step {rec["step"]} (rev {rec["revision"]}, stance {rec["stance"]}{loc_str}): '
                f'{rec["action"]} -> {rec["outcome"]}{lbl_str} | {refs}'
            )
        return {
            'ok': True,
            'total_archived_entries': len(self.records),
            'returned': len(shown),
            'latest_refs': sorted(self.latest_refs),
            'timeline': lines,
        }

    def compact_handoff_index(self, tail: int = 12) -> str:
        """Compact index summary for rolling-handoff prompts."""
        if not self.records:
            return ''
        shown = self.records[-tail:]
        lines = [
            f'Archived visual memory ({len(self.records)} captures preserved; all earlier image_refs remain inspectable via inspect_views at 0 action cost):'
        ]
        for rec in shown:
            imgs = rec.get('images') or {}
            front = imgs.get('front') or next(iter(imgs.values()), '')
            prefix = front.rsplit('-', 1)[0] if '-' in front else front
            loc_str = f'@{rec["place"]}' if rec.get('place') else ''
            lbl_str = f' ({rec["label"]})' if rec.get('label') else ''
            lines.append(
                f'  - step {rec["step"]} (stance {rec["stance"]}{loc_str}): {rec["action"]}->{rec["outcome"]}{lbl_str} [{prefix}-{{front,back,left,right}}]'
            )
        return '\n'.join(lines)

    def _resolve_shorthand_ref(self, ref: str) -> str:
        """Resolve optional `rev:<N>:<view>` or `<N>:<view>` shorthand to its archived image_ref."""
        if ref in self.known_refs or ref in self.latest_refs:
            return ref
        parts = ref.split(':')
        if len(parts) == 3 and parts[0].lower() == 'rev' and parts[1].isdigit():
            rev_num, view = int(parts[1]), parts[2].strip().lower()
        elif len(parts) == 2 and parts[0].isdigit():
            rev_num, view = int(parts[0]), parts[1].strip().lower()
        else:
            return ref
        for rec in reversed(self.records):
            if rec.get('revision') == rev_num:
                imgs = rec.get('images') or {}
                if isinstance(imgs.get(view), str):
                    return imgs[view]
        return ref

    def inspect(
        self,
        arguments: dict[str, Any],
        fetch_image: Callable[[str], bytes],
        *,
        combine_sheet: bool = True,
    ) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
        """Validate and fulfill one inspect_views call. Returns (payload_dict, [(caption, jpeg_bytes)])."""
        if self.inspects_since_step >= MAX_INSPECTS_PER_STEP:
            return (
                {
                    'ok': False,
                    'error': {
                        'code': 'inspect_limit_reached',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': (
                            f'At most {MAX_INSPECTS_PER_STEP} inspect_views calls are allowed between two act/look calls. '
                            'Execute an act or look call now using the coordinates you observed.'
                        ),
                    },
                },
                [],
            )

        question = _clean_short(arguments.get('question'), 240) if isinstance(arguments, dict) else None
        views = arguments.get('views') if isinstance(arguments, dict) else None
        if not question:
            return (
                {
                    'ok': False,
                    'error': {
                        'code': 'invalid_arguments',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': (
                            'inspect_views requires a non-empty question and views list, e.g. '
                            '{"question": "Check exact coords of the small item", '
                            '"views": [{"label": "counter", "image_ref": "<latest_ref>", "region": [0.3, 0.4, 0.7, 0.8]}]}.'
                        ),
                    },
                },
                [],
            )
        if not isinstance(views, list) or not (1 <= len(views) <= MAX_VIEWS_PER_INSPECT):
            return (
                {
                    'ok': False,
                    'error': {
                        'code': 'invalid_arguments',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': (
                            f'views must be a list of 1 to {MAX_VIEWS_PER_INSPECT} objects with label and image_ref '
                            '(call visual_history to list valid archived image_refs).'
                        ),
                    },
                },
                [],
            )

        parsed_views: list[dict[str, Any]] = []
        sig_parts: list[str] = []
        for idx, item in enumerate(views):
            if not isinstance(item, dict):
                return (
                    {
                        'ok': False,
                        'error': {
                            'code': 'invalid_arguments',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': f'views[{idx}] must be an object with label and image_ref.',
                        },
                    },
                    [],
                )
            ref = item.get('image_ref')
            label = _clean_short(item.get('label'), 48) or f'view_{idx + 1}'
            if not isinstance(ref, str) or not ref.strip():
                return (
                    {
                        'ok': False,
                        'error': {
                            'code': 'invalid_arguments',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': (
                                f'views[{idx}].image_ref is required. Latest image_refs: '
                                + ', '.join(sorted(self.latest_refs))
                            ),
                        },
                    },
                    [],
                )
            ref = ref.strip()
            ref = self._resolve_shorthand_ref(ref)
            if self.known_refs and ref not in self.known_refs and ref not in self.latest_refs:
                return (
                    {
                        'ok': False,
                        'error': {
                            'code': 'unknown_image_ref',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': (
                                f'Unknown image_ref {ref!r}. Call visual_history to see archived refs, '
                                'or use one of the latest refs: ' + ', '.join(sorted(self.latest_refs))
                            ),
                        },
                    },
                    [],
                )
            try:
                region = normalize_region(item.get('region'))
            except ValueError as exc:
                return (
                    {
                        'ok': False,
                        'error': {
                            'code': 'invalid_arguments',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': f'views[{idx}]: {exc}',
                        },
                    },
                    [],
                )
            is_current = ref in self.latest_refs
            is_cropped = region != [0.0, 0.0, 1.0, 1.0]
            grid_arg = item.get('grid')
            draw_grid = bool(grid_arg) if isinstance(grid_arg, bool) else (is_current and is_cropped)
            parsed_views.append({
                'label': label,
                'image_ref': ref,
                'region': region,
                'is_current': is_current,
                'draw_grid': draw_grid,
            })
            sig_parts.append(f'{ref}:{region[0]:.2f},{region[1]:.2f},{region[2]:.2f},{region[3]:.2f}:{int(draw_grid)}')

        sig = '|'.join(sig_parts)
        if sig in self.seen_in_step:
            return (
                {
                    'ok': False,
                    'error': {
                        'code': 'duplicate_inspect_request',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': (
                            'You already inspected this exact image_ref and region since your last action. '
                            'Do not repeat the same inspect_views call; act on the coordinates you saw, inspect a '
                            'different view/region, or navigate_to/look for a better angle.'
                        ),
                    },
                },
                [],
            )

        tiles = []
        meta_views = []
        for spec in parsed_views:
            try:
                raw = fetch_image(spec['image_ref'])
            except Exception as exc:
                return (
                    {
                        'ok': False,
                        'error': {
                            'code': 'image_fetch_failed',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': (
                                f'Could not fetch archived image {spec["image_ref"]!r} ({type(exc).__name__}). '
                                'Call visual_history to verify available image_refs.'
                            ),
                        },
                    },
                    [],
                )
            tile = render_inspect_tile(
                raw,
                label=spec['label'],
                image_ref=spec['image_ref'],
                region=spec['region'],
                is_current=spec['is_current'],
                draw_grid=spec['draw_grid'],
            )
            tiles.append(tile)
            rec = self.known_refs.get(spec['image_ref']) or {}
            meta_views.append({
                'label': spec['label'],
                'image_ref': spec['image_ref'],
                'region': spec['region'],
                'is_current': spec['is_current'],
                'grid_full_image_coords': spec['draw_grid'],
                'captured_step': rec.get('step'),
                'captured_stance': rec.get('stance'),
            })

        self.inspects_since_step += 1
        self.total_inspect_calls += 1
        self.seen_in_step.add(sig)
        self._save()

        images_out: list[tuple[str, bytes]] = []
        if combine_sheet and len(tiles) > 1:
            sheet_bytes = compose_contact_sheet(tiles)
            labels_str = ', '.join(f'{m["label"]} ({m["image_ref"]})' for m in meta_views)
            images_out.append((
                f'Inspected views for "{question}": {labels_str}. '
                'Grid ticks (when shown) are FULL-IMAGE normalized [x, y] coordinates usable directly in act on CURRENT refs.',
                sheet_bytes,
            ))
        else:
            for tile, m in zip(tiles, meta_views):
                role = 'CURRENT (grid shows full-image [x, y] for act)' if m['is_current'] else 'ARCHIVED (view only, cannot act on old ref)'
                images_out.append((
                    f'Inspect [{m["label"]}] {m["image_ref"]} region={m["region"]} — {role}.',
                    _image_to_jpeg(tile),
                ))

        payload = {
            'ok': True,
            'question': question,
            'views': meta_views,
            'inspects_remaining_before_act': MAX_INSPECTS_PER_STEP - self.inspects_since_step,
            'note': (
                'Grid labels show exact FULL-IMAGE normalized [x, y] coordinates (0..1) that you can pass directly to '
                'act(target={"image_ref": <current_ref>, "point": [x, y]}). Archived views are read-only.'
            ),
        }
        return payload, images_out


class VistaNotes:
    """Persistent dual free-form Markdown notes (`scene_map` + `working`), analogous to GUIDE.md + WORKING.md."""

    def __init__(self, state_path: Path | str | None = None) -> None:
        self.state_path = Path(state_path) if state_path else None
        self.scene_map: str = ''
        self.working: str = ''
        self.updated_at_step: int = 0
        self.updates_count: int = 0
        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                self.scene_map = str(data.get('scene_map') or '')[:NOTE_MAX_CHARS]
                self.working = str(data.get('working') or '')[:NOTE_MAX_CHARS]
                self.updated_at_step = int(data.get('updated_at_step') or 0)
                self.updates_count = int(data.get('updates_count') or 0)
        except Exception:
            pass

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + '.tmp')
            tmp.write_text(
                json.dumps(
                    {
                        'scene_map': self.scene_map,
                        'working': self.working,
                        'updated_at_step': self.updated_at_step,
                        'updates_count': self.updates_count,
                    },
                    ensure_ascii=False,
                ),
                encoding='utf-8',
            )
            tmp.replace(self.state_path)
        except Exception:
            pass

    def read(self) -> dict[str, Any]:
        return {
            'ok': True,
            'scene_map': self.scene_map,
            'working': self.working,
            'updated_at_step': self.updated_at_step,
        }

    def update(self, *, scene_map: Any = None, working: Any = None, step: int = 0) -> dict[str, Any]:
        changed: list[str] = []
        if scene_map is not None:
            if not isinstance(scene_map, str):
                return {
                    'ok': False,
                    'error': {
                        'code': 'invalid_arguments',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': 'scene_map must be a Markdown string or null.',
                    },
                }
            self.scene_map = scene_map.strip()[:NOTE_MAX_CHARS]
            changed.append('scene_map')
        if working is not None:
            if not isinstance(working, str):
                return {
                    'ok': False,
                    'error': {
                        'code': 'invalid_arguments',
                        'action_step_used': False,
                        'world_may_have_changed': False,
                        'message': 'working must be a Markdown string or null.',
                    },
                }
            self.working = working.strip()[:NOTE_MAX_CHARS]
            changed.append('working')
        if not changed:
            return {
                'ok': False,
                'error': {
                    'code': 'invalid_arguments',
                    'action_step_used': False,
                    'world_may_have_changed': False,
                    'message': 'Provide at least one of scene_map or working string to update_notes.',
                },
            }
        self.updated_at_step = int(step)
        self.updates_count += 1
        self._save()
        return {
            'ok': True,
            'updated': changed,
            'scene_map_chars': len(self.scene_map),
            'working_chars': len(self.working),
            'updated_at_step': self.updated_at_step,
        }

    def handoff_block(self) -> str:
        parts: list[str] = []
        if self.scene_map:
            parts.append(
                '=== Persistent SCENE_MAP.md (self-authored notes & image_ref bookmarks; '
                'if fresh RGB conflicts with earlier notes, trust fresh RGB) ===\n' + self.scene_map
            )
        if self.working:
            parts.append(
                '=== Persistent WORKING.md (self-authored checklist; '
                're-verify [x] items against fresh RGB/receipts before finishing) ===\n' + self.working
            )
        return '\n\n'.join(parts)
