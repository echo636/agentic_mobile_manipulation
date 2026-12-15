"""Ultra-thin embodied harness utilities (pure Harness-side, CPU-only, domain-general).

Strictly real-robot deployable: operates ONLY on public RGB images, public tool
receipts, and the model's own tool inputs. Zero simulator state, zero task-specific
rules. All switches default to off so existing benchmark/baseline behavior is unchanged.

Components:
  1. ViewDiffTracker: patch-wise RGB pixel-diff deduplication across turns so unchanged
     views (e.g., side/rear cameras during stationary manipulation) are omitted from
     ImageContent while still listing their current image_refs.
  2. fast_encode_image: fast downscaled JPEG (uncapped clients) or binary-search WebP
     (byte-capped clients like agy <= 10 KB) keeping normalized [0, 1] coordinates exact.
  3. compact_receipt: strips redundant telemetry (sha256, mime_type, width/height,
     verification boilerplate) from model-facing JSON while leaving bridge logs intact.
  4. ACT_BATCH_TOOL & resolve_batch_step: pure-harness action chunking that executes
     1..12 sequential atomic act/look calls on the unchanged bridge, auto-threading
     revisions and stopping immediately on the first error.
"""
from __future__ import annotations

from copy import deepcopy
import io
from typing import Any


ACT_BATCH_MAX_STEPS = 12

ACT_BATCH_TOOL: dict[str, Any] = {
    'name': 'act_batch',
    'description': (
        'Execute 1 to 12 sequential atomic act/look steps in one model turn without intermediate round-trips. '
        'Stops immediately on the first error and returns a compact step log plus the final observation. '
        'Use this whenever steps are safe to chain without intermediate visual inspection: '
        '(1) navigate_to a visible target then immediately act on "front_center" (navigate_to faces the approached target at [0.5, 0.5]), '
        '(2) multiple stationary operations on the same target using target="same", '
        '(3) chains of targetless operations (e.g. wait, release, or deterministic multi-step actions). '
        'End a batch whenever you need to inspect newly revealed contents or updated visual state. '
        'Revisions are auto-threaded between steps; every atomic step still counts toward the episode step budget.'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'required': ['revision', 'steps'],
        'properties': {
            'revision': {'type': 'integer', 'description': 'Current observation revision.'},
            'steps': {
                'type': 'array',
                'minItems': 1,
                'maxItems': ACT_BATCH_MAX_STEPS,
                'items': {
                    'type': 'object',
                    'additionalProperties': True,
                    'required': ['primitive'],
                    'properties': {
                        'primitive': {
                            'type': 'string',
                            'description': 'An act primitive name (or "look" to turn in place).',
                        },
                        'target': {
                            'description': (
                                'Optional target: null for targetless actions; '
                                '"front_center" for front [0.5, 0.5] (e.g. right after navigate_to); '
                                '"same" to reuse the previous step target while stationary; '
                                '{"view": "front|back|left|right", "point": [x, y]} (valid before any move/turn in the batch); '
                                'or {"image_ref": "...", "point": [x, y]}.'
                            ),
                        },
                        'item': {'type': ['string', 'null']},
                        'count': {'type': ['integer', 'null']},
                        'wait_seconds': {'type': ['number', 'null']},
                        'yaw_degrees': {'type': ['number', 'null']},
                        'pitch_degrees': {'type': ['number', 'null']},
                    },
                },
            },
        },
    },
}


def batch_catalog(catalog: list[dict[str, Any]], *, enabled: bool = False) -> list[dict[str, Any]]:
    if not enabled:
        return catalog
    if any(spec['name'] == ACT_BATCH_TOOL['name'] for spec in catalog):
        return catalog
    return [*deepcopy(catalog), deepcopy(ACT_BATCH_TOOL)]


def batch_instructions(*, mosaic: bool = False) -> str:
    msg = (
        'Efficiency (act_batch): prefer act_batch (up to 12 steps) to chain safe sequences in one turn—for example: '
        '(a) navigate_to a chest then use "front_center"; '
        '(b) take from current chest, then navigate_to the next visible chest/station and use/put/put_fuel on "front_center"; '
        '(c) chain all ready craft steps (and final inventory check) in one batch. '
        'End a batch right after opening an unknown screen (use/inventory) to inspect it. '
        'Stationary turns omit unchanged views (0 images for pure craft/put/take/select, or front-only for screens/wait); '
        'all current view image_refs in views remain valid targets. '
        'Before calling finish(achieved), verify required items/counts (e.g. via inventory).'
    )
    if mosaic:
        msg += (
            ' When a 2x2 mosaic is shown (top-left FRONT, top-right RIGHT, bottom-left BACK, bottom-right LEFT), '
            'give coordinates [x, y] in 0..1 local to THAT quadrant (yellow edge ticks mark 0.25/0.5/0.75) with '
            'target={"view": "front|right|back|left", "point": [x, y]} (or the matching image_ref).'
        )
    return msg


def _views_map(observation: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(observation, dict):
        return {}
    out: dict[str, str] = {}
    for frame in observation.get('images') or ():
        if isinstance(frame, dict) and isinstance(frame.get('view'), str) and isinstance(frame.get('image_ref'), str):
            out[frame['view']] = frame['image_ref']
    return out


def _view_from_ref(ref: str) -> str | None:
    if not isinstance(ref, str) or '-' not in ref:
        return None
    suffix = ref.rsplit('-', 1)[-1]
    return suffix if suffix in ('front', 'back', 'left', 'right') else None


def resolve_batch_step(
    step: dict[str, Any],
    *,
    idx: int,
    cur_rev: int,
    latest_views: dict[str, str],
    moved: bool,
    last_target: tuple[str, list[float]] | None,
    act_schema: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], tuple[str, list[float]] | None]:
    """Translate one act_batch step into (bridge_tool_name, bridge_args, new_last_target).

    Raises ValueError with an actionable message if the step is invalid or uses a stale view after movement.
    """
    if not isinstance(step, dict):
        raise ValueError(f'steps[{idx}] must be an object')
    prim = step.get('primitive')
    if not isinstance(prim, str) or not prim.strip():
        raise ValueError(f'steps[{idx}].primitive must be a non-empty string')
    prim = prim.strip()

    if prim == 'look':
        yaw = step.get('yaw_degrees', 0.0)
        if yaw is None:
            yaw = 0.0
        args: dict[str, Any] = {'yaw_degrees': float(yaw), 'revision': cur_rev}
        if 'pitch_degrees' in step:
            args['pitch_degrees'] = step['pitch_degrees']
        elif act_schema is None or 'pitch_degrees' in ((act_schema.get('look_props')) or {}):
            args['pitch_degrees'] = None
        return 'look', args, None

    raw_target = step.get('target', None)
    resolved_target: dict[str, Any] | None = None
    new_last_target = last_target

    if raw_target is None:
        resolved_target = None
    elif isinstance(raw_target, str):
        key = raw_target.strip().lower()
        if key == 'front_center':
            if 'front' not in latest_views:
                raise ValueError(f'steps[{idx}]: no current front view available for "front_center"')
            resolved_target = {'image_ref': latest_views['front'], 'point': [0.5, 0.5]}
            new_last_target = ('front', [0.5, 0.5])
        elif key == 'same':
            if last_target is None:
                raise ValueError(f'steps[{idx}]: target="same" requires a previous target in this batch')
            v, pt = last_target
            if v not in latest_views:
                raise ValueError(f'steps[{idx}]: view {v!r} unavailable for target="same"')
            resolved_target = {'image_ref': latest_views[v], 'point': list(pt)}
            new_last_target = (v, list(pt))
        else:
            raise ValueError(f'steps[{idx}]: unknown string target {raw_target!r} (use "front_center", "same", null, or object)')
    elif isinstance(raw_target, dict):
        pt = raw_target.get('point')
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f'steps[{idx}].target.point must be [x, y]')
        pt_list = [float(pt[0]), float(pt[1])]
        if 'view' in raw_target and isinstance(raw_target['view'], str):
            v = raw_target['view'].strip().lower()
            if moved and idx > 0:
                raise ValueError(
                    f'steps[{idx}]: explicit view {v!r} is invalid after navigate_to/look in the same batch; '
                    'use "front_center" for the approached target or end the batch to inspect the new views.'
                )
            if v not in latest_views:
                raise ValueError(f'steps[{idx}]: unknown view {v!r}')
            resolved_target = {'image_ref': latest_views[v], 'point': pt_list}
            new_last_target = (v, pt_list)
        elif 'image_ref' in raw_target and isinstance(raw_target['image_ref'], str):
            ref = raw_target['image_ref'].strip()
            v = _view_from_ref(ref)
            if idx == 0:
                resolved_target = {'image_ref': ref, 'point': pt_list}
                new_last_target = (v, pt_list) if v else None
            else:
                if moved:
                    raise ValueError(
                        f'steps[{idx}]: image_ref {ref!r} is stale after navigate_to/look in the same batch; '
                        'use "front_center" or end the batch to inspect the new views.'
                    )
                if v and v in latest_views:
                    resolved_target = {'image_ref': latest_views[v], 'point': pt_list}
                    new_last_target = (v, pt_list)
                else:
                    raise ValueError(f'steps[{idx}]: cannot refresh image_ref {ref!r} on step {idx}')
        else:
            raise ValueError(f'steps[{idx}].target object must specify "view" or "image_ref" and "point"')
    else:
        raise ValueError(f'steps[{idx}].target has unsupported type')

    args = {'primitive': prim, 'target': resolved_target, 'revision': cur_rev}
    act_props = (act_schema or {}).get('act_props') or {}
    if act_props:
        for opt_key, prop in act_props.items():
            if opt_key in ('primitive', 'target', 'revision'):
                continue
            if opt_key in step:
                args[opt_key] = step[opt_key]
            elif 'null' in (prop.get('type') or ()):
                args[opt_key] = None
    else:
        for opt_key in ('item', 'count', 'wait_seconds', 'placement_yaw_degrees', 'placement_roll_degrees'):
            if opt_key in step:
                args[opt_key] = step[opt_key]
    return 'act', args, new_last_target


class ViewDiffTracker:
    """Patch-wise RGB pixel-diff deduplicator across turns (pure Harness, RGB-only).

    Downsamples each frame to 96x54 and splits into an 8x6 grid of 12x9 patches.
    A view counts as changed if ANY patch has mean absolute RGB diff >= threshold.
    This reliably detects even small HUD/hotbar/furnace changes while skipping
    genuinely stationary side/rear views (whose patch diff is ~0).
    """

    def __init__(self, *, patch_threshold: float = 6.0, thumb_size: tuple[int, int] = (96, 54)):
        self.patch_threshold = float(patch_threshold)
        self.thumb_size = thumb_size
        self._last_sent: dict[str, bytes] = {}   # view -> raw RGB bytes of thumb_size

    def _thumb_rgb(self, data: bytes) -> bytes:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert('RGB').resize(self.thumb_size, Image.BILINEAR)
        return im.tobytes()

    def _max_patch_diff(self, a: bytes, b: bytes) -> float:
        w, h = self.thumb_size
        pw, ph = 12, 9
        cols, rows = w // pw, h // ph
        # Pure-Python fast path: exact byte equality short-circuits in microseconds!
        if a == b:
            return 0.0
        best = 0.0
        mv_a, mv_b = memoryview(a), memoryview(b)
        stride = w * 3
        patch_elems = pw * ph * 3
        for r in range(rows):
            y0 = r * ph
            for c in range(cols):
                x0 = c * pw * 3
                total = 0
                for dy in range(ph):
                    row_off = (y0 + dy) * stride + x0
                    row_a = mv_a[row_off:row_off + pw * 3]
                    row_b = mv_b[row_off:row_off + pw * 3]
                    if row_a != row_b:
                        for k in range(pw * 3):
                            d = row_a[k] - row_b[k]
                            total += d if d >= 0 else -d
                mad = total / patch_elems
                if mad > best:
                    best = mad
                    if best >= self.patch_threshold:
                        return best
        return best

    def filter_changed(
        self,
        raw_frames: dict[str, bytes],
        *,
        force_views: set[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Return (changed_views, unchanged_views) and update last-sent cache for changed views."""
        force = force_views or set()
        changed: list[str] = []
        unchanged: list[str] = []
        for view, data in raw_frames.items():
            thumb = self._thumb_rgb(data)
            prev = self._last_sent.get(view)
            if prev is None or view in force or self._max_patch_diff(prev, thumb) >= self.patch_threshold:
                changed.append(view)
                self._last_sent[view] = thumb
            else:
                unchanged.append(view)
        return changed, unchanged


def compose_quad_mosaic(
    raw_by_view: dict[str, bytes],
    *,
    max_bytes: int = 0,
    quad_width: int = 320,
    jpeg_quality: int = 80,
) -> tuple[bytes, str]:
    """Compose front/right/back/left into one labeled 2x2 contact sheet (1 ImageContent instead of 4).

    Quadrant layout: top-left=FRONT, top-right=RIGHT, bottom-left=BACK, bottom-right=LEFT.
    Each quadrant keeps its exact aspect ratio with subtle 0.25/0.5/0.75 edge ticks for local [0, 1] coords.
    """
    from PIL import Image, ImageDraw

    views_im = {v: Image.open(io.BytesIO(raw)).convert('RGB') for v, raw in raw_by_view.items()}
    sample = next(iter(views_im.values()))
    orig_w, orig_h = sample.size
    aspect = orig_h / float(orig_w)
    layout = (('front', 0, 0), ('right', 1, 0), ('back', 0, 1), ('left', 1, 1))
    colors = {'front': (90, 255, 130), 'right': (120, 210, 255), 'back': (255, 200, 100), 'left': (255, 140, 210)}

    def _render(qw: int):
        qh = max(64, round(qw * aspect))
        header, gap = 16, 4
        cw, ch = qw, qh + header
        canvas = Image.new('RGB', (cw * 2 + gap, ch * 2 + gap), (20, 20, 24))
        draw = ImageDraw.Draw(canvas)
        for v, col, row in layout:
            ox = col * (cw + gap)
            oy = row * (ch + gap)
            draw.text((ox + 4, oy + 2), f'{v.upper()} [0..1]', fill=colors[v])
            if v in views_im:
                thumb = views_im[v].resize((qw, qh), Image.LANCZOS)
                canvas.paste(thumb, (ox, oy + header))
                for frac in (0.25, 0.5, 0.75):
                    gx = ox + round(frac * (qw - 1))
                    gy = oy + header + round(frac * (qh - 1))
                    draw.line([(gx, oy + header), (gx, oy + header + 5)], fill=(255, 255, 0), width=1)
                    draw.line([(ox, gy), (ox + 5, gy)], fill=(255, 255, 0), width=1)
        return canvas

    if max_bytes <= 0:
        canvas = _render(quad_width)
        buf = io.BytesIO()
        canvas.save(buf, format='JPEG', quality=jpeg_quality, optimize=False)
        return buf.getvalue(), 'image/jpeg'

    for qw in (288, 256, 224, 192, 160):
        canvas = _render(qw)
        lo, hi = 18, 65
        best: bytes | None = None
        for _ in range(4):
            mid = (lo + hi) // 2
            buf = io.BytesIO()
            canvas.save(buf, format='WEBP', quality=mid)
            enc = buf.getvalue()
            if len(enc) <= max_bytes:
                best = enc
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best, 'image/webp'
    buf = io.BytesIO()
    _render(144).save(buf, format='WEBP', quality=12)
    return buf.getvalue(), 'image/webp'


STATIONARY_NO_IMAGE_PRIMITIVES = frozenset({'craft', 'select', 'put', 'put_fuel', 'take'})


def select_smart_views(
    *,
    tool_name: str,
    primitives_executed: list[str],
    ok: bool,
    screen_opened: bool,
    last_front_was_screen: bool,
    available_views: list[str],
) -> tuple[str, list[str]]:
    """Action-aware view selection (pure Harness, uses only public actions & receipts).

    Returns (mode, views_to_send) where mode is 'none' | 'single' | 'mosaic' | 'all'.
    """
    moved = tool_name in ('initialize', 'look') or any(p in ('navigate_to', 'return_to', 'look') for p in primitives_executed)
    if screen_opened or 'inventory' in primitives_executed:
        # Always give the opened GUI screen full-detail solo image; if we also moved in the same batch,
        # keep it crisp as solo front (the model will inspect the screen first, then navigate/look if needed).
        return ('single', ['front']) if 'front' in available_views else ('all', available_views)
    if moved:
        return ('mosaic', available_views)
    if not ok or last_front_was_screen:
        return ('single', ['front']) if 'front' in available_views else ('all', available_views)
    if primitives_executed and all(p in STATIONARY_NO_IMAGE_PRIMITIVES for p in primitives_executed):
        return ('none', [])
    return ('single', ['front']) if 'front' in available_views else ('all', available_views)


def fast_encode_image(
    data: bytes,
    mime_type: str,
    *,
    max_bytes: int = 0,
    max_width: int = 512,
    jpeg_quality: int = 80,
) -> tuple[bytes, str]:
    """Fast, predictable image compression keeping normalized [0, 1] coordinates invariant.

    - Byte-capped clients (max_bytes > 0, e.g. agy <= 9600 B): single resize + 3-step binary
      search over WebP quality (~15-25 ms vs ~100 ms brute-force loop).
    - Uncapped clients (max_bytes == 0, e.g. codex): single resize to max_width + JPEG q80
      (~16-22 KB vs ~397 KB uncompressed PNG, ~5-10 ms).
    """
    from PIL import Image
    image = Image.open(io.BytesIO(data)).convert('RGB')
    orig_w, orig_h = image.size

    if max_bytes <= 0:
        if max_width > 0 and orig_w > max_width:
            w = max_width
            h = max(64, round(orig_h * w / orig_w))
            image = image.resize((w, h), Image.LANCZOS)
        buf = io.BytesIO()
        image.save(buf, format='JPEG', quality=jpeg_quality, optimize=False)
        return buf.getvalue(), 'image/jpeg'

    if len(data) <= max_bytes:
        return data, mime_type

    # Byte-capped WebP: try reasonable target widths (starting at 540 for 960x540) with binary-search quality.
    widths = [w for w in (540, 448, 384, 320, 256, 192, 128) if w <= orig_w]
    if not widths:
        widths = [orig_w]
    for w in widths:
        h = max(64, round(orig_h * w / orig_w))
        resized = image if (w == orig_w and h == orig_h) else image.resize((w, h), Image.LANCZOS)
        # Quick check at low quality floor first if needed? No, binary search [15, 72] in 4 steps finds best quality!
        lo, hi = 15, 72
        best: bytes | None = None
        for _ in range(4):
            mid = (lo + hi) // 2
            buf = io.BytesIO()
            resized.save(buf, format='WEBP', quality=mid)
            enc = buf.getvalue()
            if len(enc) <= max_bytes:
                best = enc
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best, 'image/webp'
    buf = io.BytesIO()
    image.resize((128, max(64, round(orig_h * 128 / orig_w))), Image.LANCZOS).save(buf, format='WEBP', quality=10)
    return buf.getvalue(), 'image/webp'


def _compact_effect(effect: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(effect, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in effect.items():
        if k in ('verification',) or v is None:
            continue
        if k == 'status' and v == 'completed':
            continue
        if k == 'message' and isinstance(v, str):
            msg = v.replace(' Inspect the updated views and the hotbar.', '').replace(' Inspect the updated views.', '').replace(' Inspect the updated RGB.', '').strip()
            if msg:
                out[k] = msg
            continue
        out[k] = v
    return out or None


def compact_receipt(result: dict[str, Any], *, unchanged_views: list[str] | None = None) -> dict[str, Any]:
    """Produce a lean model-facing JSON receipt without dropping any decision-relevant facts.

    Non-observation tools (e.g. list_skills, read_skill) pass through untouched.
    """
    if not isinstance(result, dict):
        return result
    if not any(k in result for k in ('observation', 'effect', 'batch', 'initialized', 'closed')):
        return result
    out: dict[str, Any] = {}
    if 'ok' in result:
        out['ok'] = result['ok']
    if 'initialized' in result:
        out['initialized'] = result['initialized']
    if 'closed' in result:
        out['closed'] = result['closed']
    if 'outcome' in result:
        out['outcome'] = result['outcome']
    if 'reason' in result:
        out['reason'] = result['reason']

    obs = result.get('observation')
    if isinstance(obs, dict):
        if 'revision' in obs:
            out['rev'] = obs['revision']
        views = _views_map(obs)
        if views:
            out['views'] = views
    if unchanged_views:
        out['unchanged_views'] = unchanged_views

    eff = _compact_effect(result.get('effect'))
    if eff:
        out['effect'] = eff

    if isinstance(result.get('error'), dict):
        err = result['error']
        out['error'] = {k: err[k] for k in ('code', 'message', 'action_step_used', 'current_image_refs') if k in err}

    if 'batch' in result:
        out['batch'] = result['batch']

    rt = result.get('robot_time')
    if isinstance(rt, dict):
        total = rt.get('total_s')
        this_call = rt.get('this_call') if isinstance(rt.get('this_call'), dict) else {}
        t_info: dict[str, Any] = {}
        if isinstance(total, (int, float)):
            t_info['total_s'] = round(float(total), 1)
        for k in ('travel_m', 'travel_s', 'manipulation_s', 'wait_s'):
            val = this_call.get(k)
            if isinstance(val, (int, float)) and val > 0:
                t_info[k] = round(float(val), 1)
        if t_info:
            out['clock'] = t_info

    budget = result.get('execution_budget')
    if isinstance(budget, dict) and budget.get('steps_remaining') is not None:
        out['steps_left'] = budget['steps_remaining']
        if budget.get('message'):
            out['budget_msg'] = budget['message']

    for passthrough in ('rolling_handoff', 'failure_memory', 'finish_guard', 'state_memory', 'auxiliary_feedback'):
        if passthrough in result:
            out[passthrough] = result[passthrough]

    return out


_BATCH_WARNING_TOKENS = (
    'dropped', 'full', 'partial', 'warning', 'clamped',
    'truncated', 'overflow', 'lost', 'spill', 'insufficient',
)


def summarize_batch_step(
    idx: int,
    prim: str,
    item: Any,
    ok: bool,
    eff: dict[str, Any] | None,
    err_obj: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one compact act_batch step receipt without swallowing non-nominal warnings."""
    entry: dict[str, Any] = {'i': idx, 'p': prim, 'ok': ok}
    if item:
        entry['item'] = item
    if ok:
        e = eff if isinstance(eff, dict) else {}
        for k in ('items_crafted', 'items_moved', 'items_collected', 'dropped', 'screen_opened', 'navigation_status'):
            if k in e and e[k] not in (None, False, 0):
                entry[k] = e[k]
        eff_msg = e.get('message')
        if isinstance(eff_msg, str) and any(w in eff_msg.lower() for w in _BATCH_WARNING_TOKENS):
            entry['msg'] = eff_msg
    else:
        eo = err_obj if isinstance(err_obj, dict) else {}
        entry['err'] = eo.get('code')
        entry['msg'] = eo.get('message')
    return entry
