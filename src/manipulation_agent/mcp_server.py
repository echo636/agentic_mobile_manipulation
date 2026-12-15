"""Official SDK FastMCP proxy for one owner-thread simulator episode.

All transports share the same bridge, action budget and image revision. HTTP is
loopback-only and is not a multi-tenant episode service. Simulator calls remain
queued by bridge.py; this process never calls the simulator API directly.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from copy import deepcopy
import hashlib
import ipaddress
import json
from pathlib import Path
import sys
import time
import uuid
import urllib.request
from urllib.parse import quote

_startup_started = time.monotonic()



# Harness option (off by default): the next session starts without this
# conversation or its images. Ask for facts only, never an ordering strategy.
HANDOFF_NOTE_REQUEST = (
    ' Before ending the turn, write a handoff note as your final message for a fresh session that will have '
    'no access to this conversation or its images. State facts only: (1) task requirements already completed '
    'and the evidence you saw; (2) requirements not yet completed; (3) where the relevant objects, furniture, '
    'appliances and rooms are, described visually, with the state_memory location/container/item ids you '
    'know for them; (4) what each opened or closed container or appliance now holds, any running or finished '
    'process, and what the robot is holding.'
)

THIN_HANDOFF_NOTE_REQUEST = (
    ' Stop calling tools now and end this turn (do NOT call finish) with a concise (<150 words) factual handoff '
    'note for a fresh session: (1) required items/goals already completed and verified; (2) remaining items/goals '
    'and exact quantities; (3) active timed processes (which station/wing, what is running, approx seconds left); '
    '(4) current inventory, current location/facing, and immediate next batch.'
)

def _startup(stage):
    if __name__ == '__main__':
        print('MAS_MCP_STARTUP ' + json.dumps({
            'stage': stage, 'seconds': time.monotonic() - _startup_started,
        }), file=sys.stderr, flush=True)


_startup('proxy_import')
from .transport.bridge import rpc
from .runtime.deadline import tool_wait_seconds
from .tools.finish_guard import FinishGuard
from .agent.state_memory import StateMemory, PRIVATE_ODOMETRY_KEY, STATE_MEMORY_LABEL_KEYS, state_memory_catalog
from .agent.place_options import place_catalog, place_instructions, prepare as place_prepare, apply_name as place_apply_name
from .agent.place_options import load_memory as place_load_memory, save_memory as place_save_memory
from .agent.receipt_next_step import next_step as receipt_next_step
from .agent.failure_memory import FailureMemory
from .agent.stance_repeat import StanceRepeatGuard
from .agent.vista_harness import (
    INSPECT_VIEWS_TOOL,
    READ_NOTES_TOOL,
    UPDATE_NOTES_TOOL,
    VISUAL_HISTORY_TOOL,
    VISTA_TOOL_NAMES,
    VisualMemoryStore,
    VistaNotes,
    vista_catalog,
    vista_instructions,
)
from .agent.thin_harness import (
    ACT_BATCH_TOOL,
    ViewDiffTracker,
    batch_catalog,
    batch_instructions,
    compact_receipt,
    compose_quad_mosaic,
    fast_encode_image,
    resolve_batch_step,
    select_smart_views,
    summarize_batch_step,
)
from .agent.thin_planner import (
    PLAN_SKETCH_TOOL,
    THIN_PLANNER_INSTRUCTION,
    THIN_PLANNER_TOOL,
    solve_thin_schedule,
    thin_planner_catalog,
)
from .tools.zoom_select import ZOOM_LIMIT, ZOOM_TOOL, compose_region, two_step_catalog, zoom_image, zoom_to_full

# v12b (--two-step-select only): correct call shapes quoted in rejection messages.
TARGET_SHAPE = ('target {"image_ref": <newest image_ref>, "point": [x, y]} or {"zoom_ref": <latest zoom_ref>, '
                '"point": [x, y]}')
ACT_SHAPE = ('act takes {"primitive": <primitive>, "revision": <latest revision>, "target": {"image_ref": <newest '
             'image_ref>, "point": [x, y]} (or {"zoom_ref": <latest zoom_ref>, "point": [x, y]}), '
             '"placement_roll_degrees": null, "placement_yaw_degrees": null, "wait_seconds": null}.')
from .tools.finish_evidence import FinishEvidence, agy_judge, codex_judge, relay_judge
from .agent.task_graph_planner import TaskGraphSession
from .contracts import SkillError, validate
from .observations.boundary import without_wall_clock

# Harness option (--click-echo on, default off): crop around the model's selected pixel on the chosen RGB image.
ECHO_HALF_PX = 80
ECHO_SCALE = 2


def echo_caption(image_ref, size):
    return (f'Click echo: your selected point on {image_ref} (the image you selected on, before '
            f'this action). The crop shows {size}x{size} px around it, enlarged {ECHO_SCALE}x; the magenta ring is '
            'centred on the exact pixel you selected.')


def click_echo(data, point):
    import io
    from PIL import Image, ImageDraw
    image = Image.open(io.BytesIO(data)).convert('RGB')
    width, height = image.size
    x = min(width - 1, max(0, round(float(point[0]) * (width - 1))))
    y = min(height - 1, max(0, round(float(point[1]) * (height - 1))))
    size = min(2 * ECHO_HALF_PX, width, height)
    left = min(max(0, x - size // 2), width - size)
    top = min(max(0, y - size // 2), height - size)
    crop = image.crop((left, top, left + size, top + size)).resize((size * ECHO_SCALE, size * ECHO_SCALE), Image.LANCZOS)
    cx, cy = (x - left) * ECHO_SCALE + ECHO_SCALE // 2, (y - top) * ECHO_SCALE + ECHO_SCALE // 2
    draw = ImageDraw.Draw(crop)
    for colour, line in (((0, 0, 0), 5), ((255, 0, 255), 2)):
        draw.ellipse([cx - 13, cy - 13, cx + 13, cy + 13], outline=colour, width=line)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            draw.line([cx + 6 * dx, cy + 6 * dy, cx + 26 * dx, cy + 26 * dy], fill=colour, width=line)
    out = io.BytesIO()
    crop.save(out, format='JPEG', quality=90)
    return out.getvalue(), size


LOOK_AGAIN_MID_HALF_PX = 160   # mid-scale context window: 320x320 px of the 512 px view
LOOK_AGAIN_DIFF = 6.0          # mean absolute RGB difference (0-255) below which before/after count as unchanged


def _marked_window(data, point, half, scale):
    import io
    from PIL import Image, ImageDraw
    image = Image.open(io.BytesIO(data)).convert('RGB')
    width, height = image.size
    x = min(width - 1, max(0, round(float(point[0]) * (width - 1))))
    y = min(height - 1, max(0, round(float(point[1]) * (height - 1))))
    size = min(2 * half, width, height)
    left = min(max(0, x - size // 2), width - size)
    top = min(max(0, y - size // 2), height - size)
    crop = image.crop((left, top, left + size, top + size))
    if scale != 1:
        crop = crop.resize((size * scale, size * scale), Image.LANCZOS)
    cx, cy = (x - left) * scale + scale // 2, (y - top) * scale + scale // 2
    draw = ImageDraw.Draw(crop)
    for colour, line in (((0, 0, 0), 4), ((255, 0, 255), 2)):
        draw.ellipse([cx - 10, cy - 10, cx + 10, cy + 10], outline=colour, width=line)
    return crop, size


def _jpeg(image):
    import io
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=90)
    return out.getvalue()


def look_again_images(before, after, point, *, close_already_shown):
    """Harness option --failure-look-again. Returns [(kind, jpeg bytes, size)].

    If the selected view changed around the pixel, one before|after pair of close crops. If it did not (a
    rejected action leaves the scene as it was), the same pixel at two scales instead: the close crop (skipped
    when the click echo already shows it) and a mid-scale crop with the surroundings.
    """
    from PIL import Image, ImageChops, ImageStat
    a, size = _marked_window(before, point, ECHO_HALF_PX, ECHO_SCALE)
    b, _ = _marked_window(after, point, ECHO_HALF_PX, ECHO_SCALE)
    diff = sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3.0
    if diff >= LOOK_AGAIN_DIFF:
        gap = 8
        canvas = Image.new('RGB', (a.width + gap + b.width, max(a.height, b.height)), (255, 255, 255))
        canvas.paste(a, (0, 0))
        canvas.paste(b, (a.width + gap, 0))
        return [('pair', _jpeg(canvas), size)]
    out = [] if close_already_shown else [('close', _jpeg(b), size)]
    mid, mid_size = _marked_window(after, point, LOOK_AGAIN_MID_HALF_PX, 1)
    out.append(('mid', _jpeg(mid), mid_size))
    return out


def look_again_caption(kind, before_ref, after_ref, size):
    if kind == 'pair':
        return (f'Look again after the failed action: LEFT is {before_ref} before the action, RIGHT is {after_ref} '
                f'(same camera view) after it, both {size}x{size} px around the pixel you selected, enlarged '
                f'{ECHO_SCALE}x; the magenta ring marks that pixel. If the robot moved, the same pixel may show a '
                'different spot.')
    if kind == 'close':
        return (f'Look again after the failed action: {after_ref} was unchanged around your pixel. Close view, '
                f'{size}x{size} px around the pixel you selected, enlarged {ECHO_SCALE}x; the magenta ring marks it.')
    return (f'Look again after the failed action: wider view of {after_ref}, {size}x{size} px around the pixel '
            'you selected (not enlarged); the magenta ring marks it. Use it to see what the point is on and what '
            'surrounds it.')


# Harness option --echo-full-frame (v12, default off): echoes are shown on the FULL camera view the model cited, with
# the selected point marked, so coordinates have a single frame of reference; the enlarged crops stay, labelled as
# detail-only. Uses only the robot's own image.
CROP_ONLY_NOTE = (' This crop is only for seeing details: read and give coordinates only from the full view '
                  '(normalized to the whole image), never from a crop.')


def full_frame_marked(images, point):
    """JPEG of one or more full views side by side, each marked (cross + ring + [x, y] label) at `point`."""
    import io
    from PIL import Image, ImageDraw
    frames = [Image.open(io.BytesIO(data)).convert('RGB') for data in images]
    gap = 8
    canvas = Image.new('RGB', (sum(f.width for f in frames) + gap * (len(frames) - 1), max(f.height for f in frames)),
                       (255, 255, 255))
    left = 0
    for frame in frames:
        width, height = frame.size
        x = min(width - 1, max(0, round(float(point[0]) * (width - 1))))
        y = min(height - 1, max(0, round(float(point[1]) * (height - 1))))
        draw = ImageDraw.Draw(frame)
        for colour, line in (((0, 0, 0), 5), ((255, 0, 255), 2)):
            draw.ellipse([x - 12, y - 12, x + 12, y + 12], outline=colour, width=line)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                draw.line([x + 5 * dx, y + 5 * dy, x + 24 * dx, y + 24 * dy], fill=colour, width=line)
        label = f'[{float(point[0]):.2f}, {float(point[1]):.2f}]'
        tx, ty = min(max(0, x + 16), width - 90), min(max(0, y + 14), height - 16)
        draw.rectangle([tx - 2, ty - 1, tx + 86, ty + 13], fill=(0, 0, 0))
        draw.text((tx, ty), label, fill=(255, 255, 255))
        canvas.paste(frame, (left, 0))
        left += width + gap
    out = io.BytesIO()
    canvas.save(out, format='JPEG', quality=88)
    return out.getvalue()


def full_frame_caption(kind, refs, point):
    where = f'[{float(point[0]):.2f}, {float(point[1]):.2f}]'
    if kind == 'pair':
        return (f'Full views: LEFT is {refs[0]} before the action, RIGHT is {refs[1]} (same camera) after it; the '
                f'magenta cross marks the point you selected, {where} in whole-image normalized coordinates.')
    return (f'Full view {refs[0]} with the point you selected marked by the magenta cross at {where} '
            '(whole-image normalized coordinates).')


def place_look_again_caption(kind, before_ref, after_ref, size):
    """Harness option --place-look-again (v9): same crops as the failure look-again, after a completed placement."""
    if kind == 'pair':
        return (f'Look again after placing: LEFT is {before_ref} before the action, RIGHT is {after_ref} (same camera '
                f'view) after it, both {size}x{size} px around the point you selected, enlarged {ECHO_SCALE}x; the '
                'magenta ring marks that point. Please confirm the item ended up where you meant to put it. If the '
                'robot moved during the action, the same pixel may show a different spot; then check the full views.')
    if kind == 'close':
        return (f'Look again after placing: {after_ref} looks unchanged around your point. Close view, {size}x{size} '
                f'px around it, enlarged {ECHO_SCALE}x. Please confirm the item ended up where you meant to put it; '
                'check the full views if you cannot see it here.')
    return (f'Look again after placing: wider view of {after_ref}, {size}x{size} px around the point you selected '
            '(not enlarged); the magenta ring marks it. Please confirm the item ended up where you meant to put it.')


def evidence_crops(data, point):
    """Harness option --finish-evidence (v9): close and mid crops of the point the model cites as evidence."""
    close, _ = _marked_window(data, point, ECHO_HALF_PX, ECHO_SCALE)
    mid, _ = _marked_window(data, point, LOOK_AGAIN_MID_HALF_PX, 1)
    return [('close', _jpeg(close)), ('wider', _jpeg(mid))]


PLACE_PRIMITIVES = ('place_on_top', 'place_inside', 'place_next_to')


def adjusted_caption(image_ref, size):
    return (f'Adjusted selection: the point the executor used instead, on {image_ref} (before this action). '
            f'The crop shows {size}x{size} px around it, enlarged {ECHO_SCALE}x; the magenta ring marks the adjusted point.')


def result_caption(image_ref, size, subject):
    return (f'Result crop: where the {subject} is after this action, on {image_ref}. The crop shows {size}x{size} px '
            f'around it, enlarged {ECHO_SCALE}x; the magenta ring marks that position.')


def parse_string_tool_arguments(message):
    """Client adaptation: some clients send tools/call `arguments` as a JSON string.

    The MCP SDK rejects that as invalid request parameters before any tool runs.
    Parse it into an object so the harness can validate (and record) the request.
    Returns True when the message was changed.
    """
    root = getattr(message, 'root', None)
    if getattr(root, 'method', None) != 'tools/call':
        return False
    params = getattr(root, 'params', None)
    if not isinstance(params, dict) or not isinstance(params.get('arguments'), str):
        return False
    try:
        parsed = json.loads(params['arguments'])
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    params['arguments'] = parsed
    return True


# Harness transport option (--max-inline-image-bytes N, default 0 = off):
# Antigravity CLI (`agy`) offloads MCP ImageContent blocks > 10,240 bytes to disk files instead of
# attaching them inline to the model turn. Adaptive WebP re-encoding on the MCP proxy side keeps
# normalized [0, 1] coordinates 100% invariant while guaranteeing inline multimodal delivery.
def encode_within_byte_limit(data: bytes, mime_type: str, max_bytes: int) -> tuple[bytes, str]:
    if max_bytes <= 0 or len(data) <= max_bytes:
        return data, mime_type
    import io
    from PIL import Image
    image = Image.open(io.BytesIO(data)).convert('RGB')
    orig_w, orig_h = image.size
    for scale_px in (min(orig_w, orig_h), 448, 384, 320, 256, 192, 160, 128, 96):
        if scale_px > min(orig_w, orig_h):
            continue
        if scale_px == min(orig_w, orig_h) and orig_w == orig_h:
            resized = image
        else:
            w = max(64, round(orig_w * scale_px / max(orig_w, orig_h)))
            h = max(64, round(orig_h * scale_px / max(orig_w, orig_h)))
            resized = image.resize((w, h), Image.LANCZOS)
        for quality in (75, 65, 55, 45, 35, 25, 15):
            buf = io.BytesIO()
            resized.save(buf, format='WEBP', quality=quality)
            encoded = buf.getvalue()
            if len(encoded) <= max_bytes:
                return encoded, 'image/webp'
    buf = io.BytesIO()
    image.resize((64, 64), Image.LANCZOS).save(buf, format='WEBP', quality=10)
    return buf.getvalue(), 'image/webp'


def fetch(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=30) as response:
        return response.read()


def loopback_host(value):
    if value == 'localhost': return value
    try:
        if ipaddress.ip_address(value).is_loopback: return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError('MCP HTTP supports loopback hosts only (one shared episode)')


async def create_server(url: str, *, host='127.0.0.1', port=29431, finish_guard=False, guard_state=None,
                        enable_click_echo=False, max_inline_image_bytes=0, state_memory=False,
                        rolling_handoff_steps=0, rolling_handoff_images=0, rolling_handoff_turns=0,
                        planning_mode='off', handoff_note=False,
                        selection_assist=False, argument_tolerance=False, failure_look_again=False,
                        failure_memory=False, place_look_again=False, finish_evidence=False,
                        finish_evidence_judge=None, finish_evidence_dir=None, finish_evidence_state=None,
                        stance_repeat_guard=False, stance_repeat_state=None, echo_full_frame=False,
                        two_step_select=False, place_names=False, place_return=False, place_travel=False, place_memory_state=None,
                        receipt_next_step_on=False, vista_visual_memory=False, vista_notes=False,
                        vista_predict_observe=False, vista_state_dir=None,
                        thin_images=False, view_diff_dedup=False, compact_receipts=False,
                        action_batch=False, image_detail='original',
                        smart_views=False, mosaic_views=False, thin_planner=False, plan_sketch=False):
    """Freeze the bridge catalog and register it without changing its schemas.

    SDK Tool/FuncMetadata support schemas from external catalogs. The permissive
    argument carrier intentionally preserves JSON types and unknown fields so
    the owner-thread harness can reject them and record the original request.
    It also preserves the existing nullable-default compatibility for old act
    clients; generating a Pydantic signature here would coerce or drop inputs.
    """
    if planning_mode not in ('off', 'task_graph'):
        raise ValueError('Unknown planning mode')
    _startup('sdk_import')
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools import Tool
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
    from pydantic import ConfigDict

    _startup('bridge_health')
    host = loopback_host(host)
    health = json.loads(await asyncio.to_thread(fetch, url.rstrip('/') + '/healthz'))
    if not health.get('ready'):
        raise RuntimeError('Simulator bridge is not ready')
    _startup('catalog_registration')
    catalog = health['tools']
    rpc_timeout=health.get('rpc_timeout_seconds',tool_wait_seconds(1800))
    if len({spec['name'] for spec in catalog}) != len(catalog):
        raise ValueError('Duplicate bridge tool names')
    lock = asyncio.Lock()
    # Harness-side option, off by default: defer early finishes while act/look budget remains.
    guard = FinishGuard(guard_state, state_memory=state_memory) if finish_guard else None
    proxy_memory = StateMemory() if state_memory else None
    # Harness options --place-names / --place-return (2026-11-21, default off): both read and write state_memory.
    if (place_names or place_return) and proxy_memory is None:
        raise ValueError('--place-names / --place-return need --state-memory on')
    # With place_names / place_return or custom item/target labels, the model sees this proxy's memory, so it must
    # survive the proxy restarts of rolling handoffs: kept in place_memory_state when provided.
    if proxy_memory is not None and place_memory_state:
        proxy_memory = place_load_memory(place_memory_state) or proxy_memory
    # Harness option --place-travel (h6_vista_v4, default off): state_memory.travel_from_here.
    if place_travel and proxy_memory is None:
        raise ValueError('--place-travel needs --state-memory on')
    if proxy_memory is not None:
        proxy_memory.show_place_travel = bool(place_travel)
    # Harness option (--failure-memory, default off): the model's own recent failed attempts.
    failures = FailureMemory() if failure_memory else None
    # Harness option (--stance-repeat-guard, v12, default off): same primitive failing repeatedly at one stance.
    stance = StanceRepeatGuard(state_path=stance_repeat_state) if stance_repeat_guard else None
    # Harness option (--two-step-select, v12, default off): zoom state (newest frame refs, open zoom_refs).
    zoom_state = {'latest_refs': set(), 'zooms': {}, 'zoomed_since_step': 0, 'count': 0, 'latest': None}
    # Harness option (--finish-evidence, v9, default off): item-by-item image evidence before finish(achieved).
    evidence = None
    if finish_evidence:
        judge = None
        if finish_evidence_judge:
            judge_config = json.loads(Path(finish_evidence_judge).read_text())
            judge = (relay_judge if judge_config.get('queue') else
                     agy_judge if judge_config.get('client') == 'agy' else codex_judge)(judge_config)
        evidence = FinishEvidence(judge=judge, log_dir=finish_evidence_dir, crop=evidence_crops,
                                  state_path=finish_evidence_state)
    segment_steps = 0
    segment_images = 0
    segment_turns = 0
    handoff_due_emitted = False

    def _handoff_limit_hit(extra_images: int = 0) -> bool:
        return (
            (rolling_handoff_steps > 0 and segment_steps >= rolling_handoff_steps)
            or (rolling_handoff_images > 0 and (segment_images + extra_images) >= rolling_handoff_images)
            or (rolling_handoff_turns > 0 and segment_turns >= rolling_handoff_turns)
        )

    def _handoff_note_tail() -> str:
        if not handoff_note:
            return ''
        return THIN_HANDOFF_NOTE_REQUEST if compact_receipts else HANDOFF_NOTE_REQUEST

    def _handoff_due_payload(projected_images: int) -> dict:
        _vista_handoff_tail = ''
        if vista_note_store is not None:
            _vista_handoff_tail += (
                ' Before ending this turn, call update_notes to save your latest scene_map '
                '(with key image_ref bookmarks) and working checklist.'
            )
        if vista_memory is not None:
            _vista_handoff_tail += (
                ' All prior RGB frames remain archived in visual_history / inspect_views.'
            )
        base_msg = (
            'Rolling context checkpoint reached.'
            if compact_receipts else
            'Rolling context checkpoint reached. If the task is not yet complete, end this '
            'turn briefly without calling finish so the controller can continue in a fresh '
            'context window with state_memory.'
        )
        return {
            'due': True,
            'segment_steps': segment_steps,
            'segment_turns': segment_turns,
            'segment_images': projected_images,
            'message': base_msg + _vista_handoff_tail + _handoff_note_tail(),
        }
    _vista_root = Path(vista_state_dir) if vista_state_dir else None
    vista_memory = (
        VisualMemoryStore((_vista_root / 'visual_memory_index.json') if _vista_root else None)
        if vista_visual_memory
        else None
    )
    vista_note_store = (
        VistaNotes((_vista_root / 'vista_notes.json') if _vista_root else None)
        if vista_notes
        else None
    )
    bridge_has_task_graph = any(spec['name'] == 'plan_task_graph' for spec in catalog)
    local_task_graph = (
        TaskGraphSession()
        if (planning_mode == 'task_graph' and not bridge_has_task_graph)
        else None
    )
    thin_graph_session = TaskGraphSession() if thin_planner else None
    view_diff = ViewDiffTracker() if view_diff_dedup else None
    latest_obs_state = {'revision': None, 'views': {}, 'last_front_was_screen': False}
    act_schema_info = {
        'act_props': ((next((s for s in catalog if s['name'] == 'act'), {}).get('inputSchema') or {}).get('properties') or {}),
        'look_props': ((next((s for s in catalog if s['name'] == 'look'), {}).get('inputSchema') or {}).get('properties') or {}),
    }

    def _encode_inline(data: bytes, mime_type: str) -> tuple[bytes, str]:
        if thin_images:
            return fast_encode_image(data, mime_type, max_bytes=max_inline_image_bytes)
        return encode_within_byte_limit(data, mime_type, max_inline_image_bytes)

    def _img_meta() -> dict | None:
        return None if image_detail == 'auto' else {'codex/imageDetail': image_detail}

    def _update_latest_obs(res: dict) -> None:
        obs = res.get('observation') if isinstance(res, dict) else None
        if isinstance(obs, dict):
            if isinstance(obs.get('revision'), int):
                latest_obs_state['revision'] = obs['revision']
            imgs = obs.get('images') or ()
            if imgs:
                latest_obs_state['views'] = {
                    f['view']: f['image_ref'] for f in imgs
                    if isinstance(f, dict) and isinstance(f.get('view'), str) and isinstance(f.get('image_ref'), str)
                }

    async def _attach_rgb_observation(
        result: dict,
        extra_blocks: list,
        *,
        force_front: bool = False,
        tool_name: str = 'act',
        primitives_executed: list[str] | None = None,
    ) -> list:
        nonlocal segment_images
        observation = result.get('observation') if isinstance(result, dict) else None
        unchanged: list[str] = []
        image_blocks: list = []
        if isinstance(observation, dict) and observation.get('observation_mode') == 'rgb_only':
            frames = list(observation.get('images') or ())
            frame_by_view = {f['view']: f for f in frames}
            avail = [f['view'] for f in frames]
            meta = _img_meta()

            async def _fetch_verified(v: str) -> bytes:
                fr = frame_by_view[v]
                d = await asyncio.to_thread(fetch, url.rstrip('/') + '/image/' + quote(fr['image_ref'], safe=''))
                if hashlib.sha256(d).hexdigest() != fr['sha256']:
                    raise RuntimeError('RGB image content hash mismatch')
                return d

            if smart_views:
                mode, chosen = select_smart_views(
                    tool_name=tool_name,
                    primitives_executed=list(primitives_executed or ()),
                    ok=bool(result.get('ok', True)),
                    screen_opened=force_front,
                    last_front_was_screen=bool(latest_obs_state.get('last_front_was_screen')),
                    available_views=avail,
                )
                if mode == 'none':
                    unchanged = avail
                    latest_obs_state['last_front_was_screen'] = False
                elif mode == 'mosaic' and mosaic_views and len(chosen) >= 2:
                    raw_by_view = {v: await _fetch_verified(v) for v in chosen}
                    out_data, out_mime = await asyncio.to_thread(
                        compose_quad_mosaic, raw_by_view, max_bytes=max_inline_image_bytes
                    )
                    image_blocks.append(types.TextContent(
                        type='text',
                        text='2x2 mosaic (TL=front, TR=right, BL=back, BR=left; local [0..1] per quadrant)',
                    ))
                    img_kwargs = {'type': 'image', 'data': base64.b64encode(out_data).decode(), 'mimeType': out_mime}
                    if meta is not None:
                        img_kwargs['_meta'] = meta
                    image_blocks.append(types.ImageContent(**img_kwargs))
                    latest_obs_state['last_front_was_screen'] = False
                else:
                    unchanged = [v for v in avail if v not in chosen]
                    for v in chosen:
                        raw_v = await _fetch_verified(v)
                        fr = frame_by_view[v]
                        out_data, out_mime = await asyncio.to_thread(_encode_inline, raw_v, fr['mime_type'])
                        label = (f'{fr["view"]}={fr["image_ref"]}' if compact_receipts
                                 else f'RGB view={fr["view"]}, image_ref={fr["image_ref"]}')
                        image_blocks.append(types.TextContent(type='text', text=label))
                        img_kwargs = {'type': 'image', 'data': base64.b64encode(out_data).decode(), 'mimeType': out_mime}
                        if meta is not None:
                            img_kwargs['_meta'] = meta
                        image_blocks.append(types.ImageContent(**img_kwargs))
                    latest_obs_state['last_front_was_screen'] = bool(force_front)
            else:
                raw_by_view = {f['view']: await _fetch_verified(f['view']) for f in frames}
                if view_diff is not None:
                    force = {'front'}
                    changed_views, unchanged = view_diff.filter_changed(raw_by_view, force_views=force)
                else:
                    changed_views = avail
                if mosaic_views and len(changed_views) >= 3:
                    out_data, out_mime = await asyncio.to_thread(
                        compose_quad_mosaic, {v: raw_by_view[v] for v in changed_views}, max_bytes=max_inline_image_bytes
                    )
                    image_blocks.append(types.TextContent(
                        type='text',
                        text='2x2 mosaic (TL=front, TR=right, BL=back, BR=left; local [0..1] per quadrant)',
                    ))
                    img_kwargs = {'type': 'image', 'data': base64.b64encode(out_data).decode(), 'mimeType': out_mime}
                    if meta is not None:
                        img_kwargs['_meta'] = meta
                    image_blocks.append(types.ImageContent(**img_kwargs))
                else:
                    for v in changed_views:
                        frame = frame_by_view[v]
                        out_data, out_mime = await asyncio.to_thread(_encode_inline, raw_by_view[v], frame['mime_type'])
                        label = (f'{frame["view"]}={frame["image_ref"]}' if compact_receipts
                                 else f'RGB view={frame["view"]}, image_ref={frame["image_ref"]}')
                        image_blocks.append(types.TextContent(type='text', text=label))
                        img_kwargs = {'type': 'image', 'data': base64.b64encode(out_data).decode(), 'mimeType': out_mime}
                        if meta is not None:
                            img_kwargs['_meta'] = meta
                        image_blocks.append(types.ImageContent(**img_kwargs))
        payload_out = compact_receipt(result, unchanged_views=unchanged or None) if compact_receipts else result
        if not compact_receipts and unchanged and isinstance(payload_out, dict):
            payload_out = {**payload_out, 'unchanged_views': unchanged}
        content = [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload_out), ensure_ascii=False))]
        content.extend(extra_blocks)
        content.extend(image_blocks)
        segment_images += sum(1 for item in content if isinstance(item, types.ImageContent))
        return content

    class BridgeArguments(ArgModelBase):
        model_config = ConfigDict(extra='allow')

        def model_dump_one_level(self):
            return dict(self.model_extra or {})

    def wrap(name):
        async def invoke(**arguments):
            if argument_tolerance:
                # Same unwrapping as the harness, so the finish guard and proxy memory read the real fields.
                from .tools.tolerance import unwrap
                unwrapped, _ = unwrap(arguments)
                if isinstance(unwrapped, dict):
                    arguments = unwrapped

            async def call():
                nonlocal segment_steps, segment_images, segment_turns, handoff_due_emitted, arguments
                if name in ('act', 'look') and _handoff_limit_hit():
                    reason_detail = (
                        f'{segment_turns} turns ({segment_steps} steps)'
                        if rolling_handoff_turns > 0 else
                        (f'{segment_steps} act/look steps ({segment_images} images)'
                         if rolling_handoff_images > 0 else f'{segment_steps} act/look steps')
                    )
                    checkpoint = {
                        'ok': False,
                        'error': {
                            'code': 'rolling_handoff_checkpoint',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': (
                                f'Rolling context checkpoint reached after {reason_detail} in this '
                                'session. Stop calling tools and end this turn briefly now (do NOT call finish); '
                                'the controller will immediately continue this live episode in a fresh context window.'
                                + _handoff_note_tail()
                            ),
                        },
                    }
                    return [types.TextContent(type='text', text=json.dumps(without_wall_clock(checkpoint), ensure_ascii=False))]
                zoom_note = None
                if two_step_select and name in ('act', 'look') and isinstance(arguments, dict):
                    # v12b: arguments meant for zoom (top-level image_ref/point) sent to act/look -> show the shape.
                    if 'image_ref' in arguments or ('point' in arguments and 'target' not in arguments):
                        how = (ACT_SHAPE if name == 'act' else
                               'look takes only {"revision": <latest revision>, "yaw_degrees": <degrees>} and turns '
                               'the view. To enlarge part of an image call zoom {"image_ref": <newest image_ref>, '
                               '"point": [x, y]}; to act on a point call act with ' + TARGET_SHAPE + '.')
                        rejected = {'ok': False, 'error': {
                            'code': 'invalid_arguments', 'action_step_used': False, 'world_may_have_changed': False,
                            'message': 'image_ref and point are not top-level arguments of ' + name + '. ' + how}}
                        return [types.TextContent(type='text', text=json.dumps(without_wall_clock(rejected), ensure_ascii=False))]
                if two_step_select and name == 'act' and isinstance(arguments, dict):
                    zt = arguments.get('target')
                    if isinstance(zt, dict) and 'zoom_ref' in zt:
                        zoom = zoom_state['zooms'].pop(zt.get('zoom_ref'), None)
                        zp = zt.get('point')
                        if (zoom is None or not isinstance(zp, list) or len(zp) != 2
                                or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in zp)):
                            latest = zoom_state['latest'] if zoom_state['zooms'] else None
                            msg = ('target.point must be [x, y] normalized to the zoomed image (0..1). '
                                   if zoom is not None else
                                   ('Only the latest zoom_ref (' + latest + ') can be used, by the next act only. '
                                    if latest else 'There is no usable zoom_ref (a zoom_ref serves the next act '
                                    'only and expires after any act or look). '))
                            msg += ('Call act with target {"zoom_ref": "' + latest + '", "point": [x, y]}, or with '
                                    '{"image_ref": <newest image_ref>, "point": [x, y]} on a full image.'
                                    if latest else 'Call act with target {"image_ref": <newest image_ref>, "point": '
                                    '[x, y]} on a full image, or call zoom first.')
                            if zoom is not None:
                                zoom_state['zooms'][zt['zoom_ref']] = zoom   # a malformed point does not use it up
                            rejected = {'ok': False, 'error': {
                                'code': 'invalid_arguments', 'action_step_used': False, 'world_may_have_changed': False,
                                'message': msg}}
                            return [types.TextContent(type='text', text=json.dumps(without_wall_clock(rejected), ensure_ascii=False))]
                        full_point = zoom_to_full(zoom['region'], zp)
                        arguments = {**arguments, 'target': {'image_ref': zoom['image_ref'], 'point': full_point}}
                        zoom_note = {'zoom_ref': zt['zoom_ref'], 'zoom_point': zp,
                                     'image_ref': zoom['image_ref'], 'point': full_point}
                target = (arguments.get('target') if ((enable_click_echo or selection_assist or failure_look_again
                                                       or place_look_again)
                                                      and name == 'act'
                                                      and isinstance(arguments, dict)) else None)
                pre_source = None
                if (isinstance(target, dict) and isinstance(target.get('image_ref'), str)
                        and isinstance(target.get('point'), list) and len(target['point']) == 2):
                    try:
                        pre_source = await asyncio.to_thread(
                            fetch, url.rstrip('/') + '/image/' + quote(target['image_ref'], safe='')
                        )
                    except Exception:
                        pre_source = None
                forward_args, observe_args, name_here, early = place_prepare(
                    name, arguments, proxy_memory, names=place_names, ret=place_return)
                if early is not None:
                    return [types.TextContent(type='text', text=json.dumps(without_wall_clock(early), ensure_ascii=False))]
                if state_memory and name == 'act' and isinstance(forward_args, dict):
                    if any(k in forward_args for k in STATE_MEMORY_LABEL_KEYS):
                        forward_args = {k: v for k, v in forward_args.items() if k not in STATE_MEMORY_LABEL_KEYS}
                result = await asyncio.to_thread(rpc, url, name, forward_args, str(uuid.uuid4()),timeout=rpc_timeout)
                if isinstance(result, dict):
                    _update_latest_obs(result)
                try:
                    if two_step_select and name in ('initialize', 'act', 'look') and isinstance(result, dict):
                        images = (result.get('observation') or {}).get('images') or []
                        if images:
                            zoom_state['latest_refs'] = {f.get('image_ref') for f in images}
                        if name in ('act', 'look'):
                            zoom_state['zooms'].clear()
                            zoom_state['zoomed_since_step'] = 0
                        if zoom_note is not None:
                            result['zoom_selection'] = {**zoom_note, 'note': 'zoom point converted to the full image'}
                    if proxy_memory is not None and isinstance(result, dict):
                        proxy_memory.observe(name, observe_args if isinstance(observe_args, dict) else {}, result)
                        if place_names:
                            place_apply_name(result, proxy_memory, name_here)
                        if place_memory_state:
                            place_save_memory(proxy_memory, place_memory_state)
                        if name in ('initialize', 'act', 'look') and (
                            'state_memory' not in result
                            or place_names
                            or place_return
                            or place_travel
                            or (proxy_memory.has_custom_labels()
                                and (name != 'initialize' or proxy_memory.steps_observed > 0))
                        ):
                            result['state_memory'] = proxy_memory.public_view(
                                include_handoff=(name == 'initialize' and proxy_memory.steps_observed > 0)
                            )
                    if name == 'initialize' and (place_names or place_return or place_travel) and isinstance(result, dict):
                        result['place_guidance'] = place_instructions(names=place_names, ret=place_return,
                                                                      travel=place_travel)
                    if guard is not None:
                        guard_args = (observe_args if isinstance(observe_args, dict) and isinstance(result, dict)
                                      and result.get('ok') else arguments)
                        guard.observe(result, name, guard_args)
                    if evidence is not None and name in ('initialize', 'act', 'look') and isinstance(result, dict):
                        note = evidence.observe(name, result, observe_args if isinstance(observe_args, dict) else None)
                        if note:
                            result['finish_evidence_note'] = note
                finally:
                    if isinstance(result, dict):
                        result.pop(PRIVATE_ODOMETRY_KEY, None)   # bridge -> memory only, never to the model
                if vista_memory is not None and isinstance(result, dict):
                    vista_memory.observe(name, observe_args if isinstance(observe_args, dict) else arguments, result)
                if receipt_next_step_on:
                    receipt_next_step(result, name, forward_args)
                if failures is not None and isinstance(result, dict):
                    summary = failures.observe(name, arguments if isinstance(arguments, dict) else {}, result)
                    if summary is not None:
                        result['failure_memory'] = summary
                if stance is not None and isinstance(result, dict):
                    note = stance.observe(name, arguments if isinstance(arguments, dict) else {}, result)
                    if note is not None:
                        result.update(note)
                if local_task_graph is not None:
                    if proxy_memory is not None:
                        local_task_graph.sync_from_state_memory(proxy_memory)
                    local_task_graph.observe_public_action(name, arguments if isinstance(arguments, dict) else None, result)
                if thin_graph_session is not None:
                    if proxy_memory is not None:
                        thin_graph_session.sync_from_state_memory(proxy_memory)
                    thin_graph_session.observe_public_action(name, arguments if isinstance(arguments, dict) else None, result)
                if (rolling_handoff_steps > 0 or rolling_handoff_images > 0 or rolling_handoff_turns > 0) and name in ('act', 'look') and isinstance(result, dict):
                    step_used = not (isinstance(result.get('error'), dict)
                                     and result['error'].get('action_step_used') is False)
                    if step_used:
                        segment_steps += 1
                        segment_turns += 1
                        obs_now = result.get('observation') if isinstance(result.get('observation'), dict) else {}
                        obs_imgs = (
                            len(obs_now.get('images') or [])
                            if obs_now.get('observation_mode') == 'rgb_only' else 0
                        )
                        if not handoff_due_emitted and _handoff_limit_hit(extra_images=obs_imgs):
                            handoff_due_emitted = True
                            result['rolling_handoff'] = _handoff_due_payload(segment_images + obs_imgs)
                extra_blocks = []
                adjustment = result.get('selection_adjustment') if isinstance(result, dict) else None
                if (selection_assist and pre_source is not None and isinstance(adjustment, dict)
                        and adjustment.get('applied') and adjustment.get('image_ref') == target.get('image_ref')):
                    try:
                        echo, size = click_echo(pre_source, adjustment['adjusted_point'])
                        echo, echo_mime = encode_within_byte_limit(echo, 'image/jpeg', max_inline_image_bytes)
                        extra_blocks.append(types.TextContent(type='text', text=adjusted_caption(target['image_ref'], size)))
                        extra_blocks.append(types.ImageContent(
                            type='image', data=base64.b64encode(echo).decode(), mimeType=echo_mime,
                            _meta={'codex/imageDetail': 'original'}))
                    except Exception:
                        pass
                where = result.get('result_echo') if isinstance(result, dict) else None
                if selection_assist and isinstance(where, dict) and isinstance(where.get('image_ref'), str):
                    try:
                        after = await asyncio.to_thread(
                            fetch, url.rstrip('/') + '/image/' + quote(where['image_ref'], safe=''))
                        echo, size = click_echo(after, where['point'])
                        echo, echo_mime = encode_within_byte_limit(echo, 'image/jpeg', max_inline_image_bytes)
                        extra_blocks.append(types.TextContent(type='text', text=result_caption(
                            where['image_ref'], size, where.get('subject', 'item'))))
                        extra_blocks.append(types.ImageContent(
                            type='image', data=base64.b64encode(echo).decode(), mimeType=echo_mime,
                            _meta={'codex/imageDetail': 'original'}))
                    except Exception:
                        pass
                if enable_click_echo and pre_source is not None and result.get('observation') is not None:
                    try:
                        if echo_full_frame:
                            full, full_mime = encode_within_byte_limit(
                                full_frame_marked([pre_source], target['point']), 'image/jpeg', max_inline_image_bytes)
                            extra_blocks.append(types.TextContent(type='text', text=full_frame_caption(
                                'single', [target['image_ref']], target['point'])))
                            extra_blocks.append(types.ImageContent(
                                type='image', data=base64.b64encode(full).decode(), mimeType=full_mime,
                                _meta={'codex/imageDetail': 'original'}))
                        echo, size = click_echo(pre_source, target['point'])
                        echo, echo_mime = encode_within_byte_limit(echo, 'image/jpeg', max_inline_image_bytes)
                        extra_blocks.append(types.TextContent(type='text', text=echo_caption(target['image_ref'], size)
                                                         + (CROP_ONLY_NOTE if echo_full_frame else '')))
                        extra_blocks.append(types.ImageContent(
                            type='image', data=base64.b64encode(echo).decode(), mimeType=echo_mime,
                            _meta={'codex/imageDetail': 'original'}))
                    except Exception:
                        pass
                observation = result.get('observation', {})
                if (failure_look_again and pre_source is not None and isinstance(result, dict)
                        and result.get('ok') is False and isinstance(result.get('error'), dict)
                        and observation.get('observation_mode') == 'rgb_only'):
                    view = target['image_ref'].rsplit('-', 1)[-1]
                    same = next((f for f in observation['images'] if f.get('view') == view), None)
                    if same is not None:
                        try:
                            after = await asyncio.to_thread(
                                fetch, url.rstrip('/') + '/image/' + quote(same['image_ref'], safe=''))
                            if echo_full_frame:
                                full, full_mime = encode_within_byte_limit(
                                    full_frame_marked([pre_source, after], target['point']), 'image/jpeg',
                                    max_inline_image_bytes)
                                extra_blocks.append(types.TextContent(type='text', text=full_frame_caption(
                                    'pair', [target['image_ref'], same['image_ref']], target['point'])))
                                extra_blocks.append(types.ImageContent(
                                    type='image', data=base64.b64encode(full).decode(), mimeType=full_mime,
                                    _meta={'codex/imageDetail': 'original'}))
                            for kind, data, size in look_again_images(
                                    pre_source, after, target['point'], close_already_shown=enable_click_echo):
                                data, mime = encode_within_byte_limit(data, 'image/jpeg', max_inline_image_bytes)
                                extra_blocks.append(types.TextContent(type='text', text=look_again_caption(
                                    kind, target['image_ref'], same['image_ref'], size)
                                    + (CROP_ONLY_NOTE if echo_full_frame else '')))
                                extra_blocks.append(types.ImageContent(
                                    type='image', data=base64.b64encode(data).decode(), mimeType=mime,
                                    _meta={'codex/imageDetail': 'original'}))
                        except Exception:
                            pass
                if (place_look_again and pre_source is not None and isinstance(result, dict)
                        and result.get('ok') is True and arguments.get('primitive') in PLACE_PRIMITIVES
                        and observation.get('observation_mode') == 'rgb_only'):
                    view = target['image_ref'].rsplit('-', 1)[-1]
                    same = next((f for f in observation['images'] if f.get('view') == view), None)
                    if same is not None:
                        try:
                            after = await asyncio.to_thread(
                                fetch, url.rstrip('/') + '/image/' + quote(same['image_ref'], safe=''))
                            if echo_full_frame:
                                full, full_mime = encode_within_byte_limit(
                                    full_frame_marked([pre_source, after], target['point']), 'image/jpeg',
                                    max_inline_image_bytes)
                                extra_blocks.append(types.TextContent(type='text', text=full_frame_caption(
                                    'pair', [target['image_ref'], same['image_ref']], target['point'])))
                                extra_blocks.append(types.ImageContent(
                                    type='image', data=base64.b64encode(full).decode(), mimeType=full_mime,
                                    _meta={'codex/imageDetail': 'original'}))
                            for kind, data, size in look_again_images(
                                    pre_source, after, target['point'], close_already_shown=False):
                                data, mime = encode_within_byte_limit(data, 'image/jpeg', max_inline_image_bytes)
                                extra_blocks.append(types.TextContent(type='text', text=place_look_again_caption(
                                    kind, target['image_ref'], same['image_ref'], size)
                                    + (CROP_ONLY_NOTE if echo_full_frame else '')))
                                extra_blocks.append(types.ImageContent(
                                    type='image', data=base64.b64encode(data).decode(), mimeType=mime,
                                    _meta={'codex/imageDetail': 'original'}))
                        except Exception:
                            pass
                eff_now = result.get('effect') if isinstance(result, dict) and isinstance(result.get('effect'), dict) else {}
                force_front = bool(eff_now.get('screen_opened')) or (
                    name == 'act' and isinstance(arguments, dict) and arguments.get('primitive') == 'inventory'
                )
                prims_now = ([str(arguments.get('primitive'))] if name == 'act' and isinstance(arguments, dict) and arguments.get('primitive')
                             else ([name] if name == 'look' else []))
                return await _attach_rgb_observation(
                    result, extra_blocks, force_front=force_front, tool_name=name, primitives_executed=prims_now
                )
            # Finish must reach bridge.request_finish while an action is pending.
            # The bridge sets only stop intent here; simulator access and scoring
            # still happen serially on its owner thread, after action cancellation.
            if name == 'finish':
                # v10b: with --finish-evidence the item-by-item check of finish(achieved) belongs to it; the finish
                # guard then keeps only its unresolved-records deferral for achieved (blocked/aborted unchanged).
                deferred = (guard.deferral(arguments, evidence_mode=evidence is not None)
                            if guard is not None else None)
                if (deferred is not None and stance is not None and stance.active
                        and isinstance(arguments, dict) and arguments.get('outcome') in ('blocked', 'aborted')):
                    # v12: the finish guard says the same thing as the stance-repeat advisory (no "keep trying here").
                    receipts = deferred['error']['message'].split('\n', 1)
                    deferred['error']['message'] = (
                        f"finish(outcome={arguments['outcome']}) was not accepted yet. " + stance.message()
                        + ('\n' + receipts[1] if len(receipts) > 1 else ''))
                if deferred is not None:
                    return [types.TextContent(type='text', text=json.dumps(without_wall_clock(deferred), ensure_ascii=False))]
                if evidence is not None:
                    def fetch_image(ref):
                        return fetch(url.rstrip('/') + '/image/' + quote(ref, safe=''))
                    forward, payload, images = await asyncio.to_thread(evidence.on_finish, arguments, fetch_image)
                    if not forward:
                        content = [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]
                        for caption, data in images:
                            data, mime = encode_within_byte_limit(data, 'image/jpeg', max_inline_image_bytes)
                            content.append(types.TextContent(type='text', text=caption))
                            content.append(types.ImageContent(
                                type='image', data=base64.b64encode(data).decode(), mimeType=mime,
                                _meta={'codex/imageDetail': 'original'}))
                        return content
                return await call()
            # Serialize ordinary actions and their RGB downloads to retain refs.
            async with lock:
                return await call()
        return invoke

    if two_step_select:
        catalog = two_step_catalog(catalog)
    catalog = state_memory_catalog(catalog, enabled=state_memory)
    catalog = place_catalog(catalog, names=place_names, ret=place_return)
    catalog = vista_catalog(catalog, visual_memory=vista_visual_memory, notes=vista_notes)
    catalog = batch_catalog(catalog, enabled=action_batch)
    catalog = thin_planner_catalog(catalog, enabled=thin_planner)
    registered = [Tool(
        fn=wrap(spec['name']), name=spec['name'], description=spec.get('description', ''),
        parameters=deepcopy(spec['inputSchema']), is_async=True,
        fn_metadata=FuncMetadata(arg_model=BridgeArguments),
        annotations=types.ToolAnnotations(**spec['annotations']) if spec.get('annotations') else None,
        meta=deepcopy(spec.get('_meta')),
    ) for spec in catalog if spec['name'] != ZOOM_TOOL['name']
        and spec['name'] not in VISTA_TOOL_NAMES
        and spec['name'] != ACT_BATCH_TOOL['name']
        and spec['name'] != THIN_PLANNER_TOOL['name']]
    if action_batch:
        async def invoke_act_batch(**arguments):
            nonlocal segment_steps, segment_turns, handoff_due_emitted
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped
                if _handoff_limit_hit():
                    checkpoint = {
                        'ok': False,
                        'error': {
                            'code': 'rolling_handoff_checkpoint',
                            'action_step_used': False,
                            'world_may_have_changed': False,
                            'message': (
                                'Rolling context checkpoint reached. Stop calling tools and end this turn '
                                'briefly without calling finish.'
                                + _handoff_note_tail()
                            ),
                        },
                    }
                    return [types.TextContent(type='text', text=json.dumps(without_wall_clock(checkpoint), ensure_ascii=False))]
                steps = arguments.get('steps') if isinstance(arguments, dict) else None
                rev = arguments.get('revision') if isinstance(arguments, dict) else None
                if not isinstance(steps, list) or not (1 <= len(steps) <= 12):
                    err = {'ok': False, 'error': {'code': 'invalid_arguments', 'action_step_used': False,
                                                  'world_may_have_changed': False,
                                                  'message': 'act_batch requires steps (list of 1..12 action objects) and integer revision.'}}
                    return [types.TextContent(type='text', text=json.dumps(err, ensure_ascii=False))]
                if type(rev) is not int:
                    if argument_tolerance and isinstance(latest_obs_state['revision'], int):
                        rev = latest_obs_state['revision']
                    else:
                        err = {'ok': False, 'error': {'code': 'invalid_arguments', 'action_step_used': False,
                                                      'world_may_have_changed': False,
                                                      'message': 'act_batch requires integer revision matching the latest observation.'}}
                        return [types.TextContent(type='text', text=json.dumps(err, ensure_ascii=False))]
                cur_rev = rev
                latest_views = dict(latest_obs_state['views'])
                moved = False
                last_target = None
                step_log = []
                last_result = None
                force_front = False
                for idx, step in enumerate(steps):
                    try:
                        tool_name, tool_args, new_last = resolve_batch_step(
                            step, idx=idx, cur_rev=cur_rev, latest_views=latest_views,
                            moved=moved, last_target=last_target, act_schema=act_schema_info,
                        )
                    except ValueError as exc:
                        step_log.append({'i': idx, 'ok': False, 'error': 'invalid_arguments', 'msg': str(exc)})
                        if last_result is None:
                            err = {'ok': False, 'error': {'code': 'invalid_arguments', 'action_step_used': False,
                                                          'world_may_have_changed': False, 'message': str(exc)},
                                   'batch': {'executed': 0, 'requested': len(steps), 'ok': False, 'steps': step_log}}
                            return [types.TextContent(type='text', text=json.dumps(err, ensure_ascii=False))]
                        last_result = {**last_result, 'ok': False,
                                       'error': {'code': 'invalid_arguments', 'message': str(exc), 'action_step_used': False}}
                        break
                    res = await asyncio.to_thread(rpc, url, tool_name, tool_args, str(uuid.uuid4()), timeout=rpc_timeout)
                    if isinstance(res, dict):
                        res.pop(PRIVATE_ODOMETRY_KEY, None)
                        _update_latest_obs(res)
                        if guard is not None:
                            guard.observe(res, tool_name, tool_args)
                        if vista_memory is not None:
                            vista_memory.observe(tool_name, tool_args, res)
                        if thin_graph_session is not None:
                            thin_graph_session.observe_public_action(tool_name, tool_args, res)
                        if failures is not None:
                            failures.observe(tool_name, tool_args, res)
                        if (rolling_handoff_steps > 0 or rolling_handoff_images > 0):
                            step_used = not (isinstance(res.get('error'), dict) and res['error'].get('action_step_used') is False)
                            if step_used:
                                segment_steps += 1
                    last_result = res if isinstance(res, dict) else {'ok': False}
                    obs = last_result.get('observation') if isinstance(last_result.get('observation'), dict) else None
                    if obs is not None:
                        if isinstance(obs.get('revision'), int):
                            cur_rev = obs['revision']
                        latest_views = dict(latest_obs_state['views'])
                    ok = bool(last_result.get('ok'))
                    prim = tool_args.get('primitive', tool_name)
                    eff = last_result.get('effect') if isinstance(last_result.get('effect'), dict) else {}
                    err_obj = last_result.get('error') if isinstance(last_result.get('error'), dict) else {}
                    entry = summarize_batch_step(idx, prim, tool_args.get('item'), ok, eff, err_obj)
                    step_log.append(entry)
                    if ok:
                        if tool_name == 'look':
                            moved = True
                            last_target = None
                        elif prim == 'navigate_to':
                            moved = True
                            if eff.get('navigation_status') in ('approached', 'already_at_closest_approach'):
                                last_target = ('front', [0.5, 0.5])
                            else:
                                last_target = None
                        else:
                            last_target = new_last
                        if bool(eff.get('screen_opened')) or prim == 'inventory':
                            force_front = True
                    else:
                        break
                final_res = dict(last_result or {'ok': False})
                final_res['batch'] = {
                    'executed': len(step_log),
                    'requested': len(steps),
                    'ok': all(s.get('ok') for s in step_log),
                    'steps': step_log,
                }
                if step_log and (rolling_handoff_steps > 0 or rolling_handoff_images > 0 or rolling_handoff_turns > 0):
                    segment_turns += 1
                    if not handoff_due_emitted and _handoff_limit_hit():
                        handoff_due_emitted = True
                        final_res['rolling_handoff'] = _handoff_due_payload(segment_images)
                prims_ran = [str(s.get('p')) for s in step_log if s.get('p')]
                last_opened = bool(step_log and (step_log[-1].get('screen_opened') or step_log[-1].get('p') == 'inventory'))
                return await _attach_rgb_observation(
                    final_res, [], force_front=last_opened, tool_name='act_batch', primitives_executed=prims_ran
                )

        registered.append(Tool(
            fn=invoke_act_batch, name=ACT_BATCH_TOOL['name'], description=ACT_BATCH_TOOL['description'],
            parameters=deepcopy(ACT_BATCH_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
    if two_step_select:
        async def invoke_zoom(**arguments):
            async with lock:
                ref, point = arguments.get('image_ref'), arguments.get('point')
                error = None
                latest = zoom_state['latest'] if zoom_state['zooms'] else None
                if zoom_state['zoomed_since_step'] >= ZOOM_LIMIT:
                    error = ('Zoom limit reached (' + str(ZOOM_LIMIT) + ' zooms between two act/look calls). Call act '
                             'now with target {"zoom_ref": "' + str(latest) + '", "point": [x, y]}, or call look.')
                elif ref not in zoom_state['latest_refs'] and ref != latest:
                    error = ('image_ref must be one of the newest observation images ('
                             + ', '.join(sorted(r for r in zoom_state['latest_refs'] if r)) + ')'
                             + (' or the latest zoom_ref (' + latest + ')' if latest else '')
                             + '. For another view, call look first to get a new picture, then zoom on it.')
                elif (not isinstance(point, list) or len(point) != 2
                      or not all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in point)):
                    error = ('point must be [x, y] normalized to that image (0..1), for example '
                             '{"image_ref": "' + str(ref) + '", "point": [0.5, 0.5]}.')
                if error:
                    payload = {'ok': False, 'error': {'code': 'invalid_arguments', 'action_step_used': False,
                                                      'world_may_have_changed': False, 'message': error}}
                    return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]
                if ref == latest:   # nested zoom on the latest zoomed image
                    parent = zoom_state['zooms'][latest]
                    jpeg, sub, clean = zoom_image(parent['clean'], point, with_clean=True)
                    region, source = compose_region(parent['region'], sub), parent['image_ref']
                else:
                    data = await asyncio.to_thread(fetch, url.rstrip('/') + '/image/' + quote(ref, safe=''))
                    jpeg, region, clean = zoom_image(data, point, with_clean=True)
                    source = ref
                zoom_state['count'] += 1
                zoom_ref = f'zoom-{zoom_state["count"]:05d}'
                zoom_state['zooms'] = {zoom_ref: {'image_ref': source, 'region': region, 'clean': clean}}
                zoom_state['latest'] = zoom_ref
                zoom_state['zoomed_since_step'] += 1
                ref = source
                payload = {'ok': True, 'zoom_ref': zoom_ref, 'source_image_ref': ref, 'region': region,
                           'message': ('Enlarged view of the region above (grid lines every 0.125 of the zoomed '
                                       'image). To act on a point in it, use target {"zoom_ref": "' + zoom_ref
                                       + '", "point": [u, v]} with u, v normalized to this zoomed image.')}
                jpeg, mime = encode_within_byte_limit(jpeg, 'image/jpeg', max_inline_image_bytes)
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False)),
                        types.ImageContent(type='image', data=base64.b64encode(jpeg).decode(), mimeType=mime,
                                           _meta={'codex/imageDetail': 'original'})]

        registered.append(Tool(
            fn=invoke_zoom, name=ZOOM_TOOL['name'], description=ZOOM_TOOL['description'],
            parameters=deepcopy(ZOOM_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
    if local_task_graph is not None:
        from .tools import tool_specs
        from .tools.intent import validate_intent
        require_intent = any(
            'intent' in ((spec.get('inputSchema') or {}).get('properties') or {})
            for spec in catalog
        )
        tg_spec = next(
            s for s in tool_specs('minimal', require_intent=require_intent, planning_mode='task_graph')
            if s['name'] == 'plan_task_graph'
        )

        async def invoke_local_task_graph(**arguments):
            async with lock:
                try:
                    if require_intent:
                        validate_intent(arguments)
                    validate(arguments, tg_spec['inputSchema'])
                    exec_args = {k: v for k, v in arguments.items() if k != 'intent'}
                    if proxy_memory is not None:
                        local_task_graph.sync_from_state_memory(proxy_memory)
                    payload = {'ok': True, **local_task_graph.update_and_solve(exec_args)}
                except SkillError as exc:
                    payload = {'ok': False, 'error': {'code': exc.code, 'message': str(exc)}}
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]

        registered.append(Tool(
            fn=invoke_local_task_graph,
            name=tg_spec['name'],
            description=tg_spec.get('description', ''),
            parameters=deepcopy(tg_spec['inputSchema']),
            is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments),
            annotations=types.ToolAnnotations(**tg_spec['annotations']) if tg_spec.get('annotations') else None,
            meta=deepcopy(tg_spec.get('_meta')),
        ))
    if vista_memory is not None:
        async def invoke_visual_history(**arguments):
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped
                payload = vista_memory.query_history(
                    start_step=arguments.get('start_step'),
                    end_step=arguments.get('end_step'),
                    limit=arguments.get('limit'),
                )
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]

        async def invoke_inspect_views(**arguments):
            nonlocal segment_images, handoff_due_emitted
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped

                def _fetch_archived(ref):
                    return fetch(url.rstrip('/') + '/image/' + quote(ref, safe=''))

                # For byte-capped clients (agy <= 10KB/image), send each tile individually so each gets full budget;
                # for uncapped clients (codex/claude), combine multi-view requests into one contact sheet.
                payload, images_out = await asyncio.to_thread(
                    vista_memory.inspect,
                    arguments,
                    _fetch_archived,
                    combine_sheet=(max_inline_image_bytes == 0),
                )
                projected_images = segment_images + len(images_out)
                if (rolling_handoff_images > 0 and not handoff_due_emitted
                        and projected_images >= rolling_handoff_images and isinstance(payload, dict)):
                    handoff_due_emitted = True
                    payload['rolling_handoff'] = _handoff_due_payload(projected_images)
                content = [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]
                for caption, img_bytes in images_out:
                    enc_bytes, enc_mime = encode_within_byte_limit(img_bytes, 'image/jpeg', max_inline_image_bytes)
                    content.append(types.TextContent(type='text', text=caption))
                    content.append(types.ImageContent(
                        type='image', data=base64.b64encode(enc_bytes).decode(), mimeType=enc_mime,
                        _meta={'codex/imageDetail': 'original'}))
                segment_images = projected_images
                return content

        registered.append(Tool(
            fn=invoke_visual_history, name=VISUAL_HISTORY_TOOL['name'], description=VISUAL_HISTORY_TOOL['description'],
            parameters=deepcopy(VISUAL_HISTORY_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
        registered.append(Tool(
            fn=invoke_inspect_views, name=INSPECT_VIEWS_TOOL['name'], description=INSPECT_VIEWS_TOOL['description'],
            parameters=deepcopy(INSPECT_VIEWS_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
    if vista_note_store is not None:
        async def invoke_read_notes(**arguments):
            async with lock:
                payload = vista_note_store.read()
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]

        async def invoke_update_notes(**arguments):
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped
                step_now = (
                    vista_memory.step if vista_memory is not None
                    else (proxy_memory.steps_observed if proxy_memory is not None else segment_steps)
                )
                payload = vista_note_store.update(
                    scene_map=arguments.get('scene_map'),
                    working=arguments.get('working'),
                    step=step_now,
                )
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]

        registered.append(Tool(
            fn=invoke_read_notes, name=READ_NOTES_TOOL['name'], description=READ_NOTES_TOOL['description'],
            parameters=deepcopy(READ_NOTES_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
        registered.append(Tool(
            fn=invoke_update_notes, name=UPDATE_NOTES_TOOL['name'], description=UPDATE_NOTES_TOOL['description'],
            parameters=deepcopy(UPDATE_NOTES_TOOL['inputSchema']), is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments)))
    if thin_graph_session is not None:
        async def invoke_thin_planner(**arguments):
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped
                try:
                    if proxy_memory is not None:
                        thin_graph_session.sync_from_state_memory(proxy_memory)
                    payload = solve_thin_schedule(thin_graph_session, arguments)
                except SkillError as exc:
                    payload = {'ok': False, 'error': {'code': exc.code, 'message': str(exc)}}
                return [types.TextContent(type='text', text=json.dumps(without_wall_clock(payload), ensure_ascii=False))]

        registered.append(Tool(
            fn=invoke_thin_planner,
            name=THIN_PLANNER_TOOL['name'],
            description=THIN_PLANNER_TOOL['description'],
            parameters=deepcopy(THIN_PLANNER_TOOL['inputSchema']),
            is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments),
        ))
    if plan_sketch:
        async def invoke_plan_sketch(**arguments):
            async with lock:
                if argument_tolerance:
                    from .tools.tolerance import unwrap
                    unwrapped, _ = unwrap(arguments)
                    if isinstance(unwrapped, dict):
                        arguments = unwrapped
                plan_txt = str(arguments.get('plan') or '').strip()
                if not plan_txt:
                    payload = {'ok': False, 'error': {'code': 'invalid_plan_sketch', 'message': 'plan must be a non-empty string'}}
                else:
                    payload = {'ok': True, 'recorded': True, 'chars': len(plan_txt)}
                return [types.TextContent(type='text', text=json.dumps(payload, ensure_ascii=False))]

        registered.append(Tool(
            fn=invoke_plan_sketch,
            name=PLAN_SKETCH_TOOL['name'],
            description=PLAN_SKETCH_TOOL['description'],
            parameters=deepcopy(PLAN_SKETCH_TOOL['inputSchema']),
            is_async=True,
            fn_metadata=FuncMetadata(arg_model=BridgeArguments),
        ))
    mcp_instructions = (
        'One shared simulator episode. All clients share image revisions, budgets and closure. '
        'Select targets from the latest RGB. Tool completion is not task success.'
    )
    place_hint = place_instructions(names=place_names, ret=place_return, travel=place_travel)
    if place_hint:
        mcp_instructions += ' ' + place_hint
    vista_hint = vista_instructions(
        visual_memory=vista_visual_memory, notes=vista_notes, predict_observe=vista_predict_observe
    )
    if vista_hint:
        mcp_instructions += ' ' + vista_hint
    if action_batch:
        mcp_instructions += ' ' + batch_instructions(mosaic=mosaic_views)
    if thin_planner:
        mcp_instructions += ' ' + THIN_PLANNER_INSTRUCTION
    return FastMCP(
        'manipulation-agentic-system', tools=registered, host=host, port=port,
        instructions=mcp_instructions,
        log_level='WARNING',
    )


async def run_stdio_parsing_string_arguments(server):
    """FastMCP stdio loop with one client adaptation: JSON-string tool arguments become objects."""
    import anyio
    from mcp.server.stdio import stdio_server
    async with stdio_server() as (read_stream, write_stream):
        send, receive = anyio.create_memory_object_stream(0)

        async def pump():
            async with send:
                async for item in read_stream:
                    if not isinstance(item, Exception):
                        try:
                            if parse_string_tool_arguments(item.message):
                                print('MAS_MCP_ARGUMENTS_PARSED_FROM_STRING', file=sys.stderr, flush=True)
                        except Exception:
                            pass
                    await send.send(item)

        async with anyio.create_task_group() as group:
            group.start_soon(pump)
            await server._mcp_server.run(receive, write_stream, server._mcp_server.create_initialization_options())
            group.cancel_scope.cancel()


async def run(url: str, *, transport='stdio', host='127.0.0.1', port=29431, finish_guard=False, guard_state=None,
              enable_click_echo=False, max_inline_image_bytes=0, state_memory=False, rolling_handoff_steps=0,
              rolling_handoff_images=0, rolling_handoff_turns=0,
              planning_mode='off', handoff_note=False, selection_assist=False, argument_tolerance=False,
              failure_look_again=False, failure_memory=False, place_look_again=False, finish_evidence=False,
              finish_evidence_judge=None, finish_evidence_dir=None, finish_evidence_state=None,
              stance_repeat_guard=False, stance_repeat_state=None, echo_full_frame=False, two_step_select=False,
              place_names=False, place_return=False, place_travel=False, place_memory_state=None,
              receipt_next_step_on=False,
              vista_visual_memory=False, vista_notes=False, vista_predict_observe=False, vista_state_dir=None,
              thin_images=False, view_diff_dedup=False, compact_receipts=False,
              action_batch=False, image_detail='original', smart_views=False, mosaic_views=False,
              thin_planner=False, plan_sketch=False):
    server = await create_server(url, host=host, port=port, finish_guard=finish_guard, guard_state=guard_state,
                                 enable_click_echo=enable_click_echo,
                                 max_inline_image_bytes=max_inline_image_bytes,
                                 state_memory=state_memory,
                                 rolling_handoff_steps=rolling_handoff_steps,
                                 rolling_handoff_images=rolling_handoff_images,
                                 rolling_handoff_turns=rolling_handoff_turns,
                                 planning_mode=planning_mode, handoff_note=handoff_note,
                                 selection_assist=selection_assist, argument_tolerance=argument_tolerance,
                                 failure_look_again=failure_look_again, failure_memory=failure_memory,
                                 place_look_again=place_look_again, finish_evidence=finish_evidence,
                                 finish_evidence_judge=finish_evidence_judge,
                                 finish_evidence_dir=finish_evidence_dir,
                                 finish_evidence_state=finish_evidence_state,
                                 stance_repeat_guard=stance_repeat_guard, stance_repeat_state=stance_repeat_state,
                                 echo_full_frame=echo_full_frame, two_step_select=two_step_select,
                                 place_names=place_names, place_return=place_return, place_travel=place_travel,
                                 place_memory_state=place_memory_state, receipt_next_step_on=receipt_next_step_on,
                                 vista_visual_memory=vista_visual_memory, vista_notes=vista_notes,
                                 vista_predict_observe=vista_predict_observe, vista_state_dir=vista_state_dir,
                                 thin_images=thin_images, view_diff_dedup=view_diff_dedup,
                                 compact_receipts=compact_receipts, action_batch=action_batch,
                                 image_detail=image_detail, smart_views=smart_views, mosaic_views=mosaic_views,
                                 thin_planner=thin_planner, plan_sketch=plan_sketch)
    _startup('serving')
    if transport == 'stdio' and argument_tolerance:
        await run_stdio_parsing_string_arguments(server)
    elif transport == 'stdio':
        await server.run_stdio_async()
    elif transport == 'sse':
        await server.run_sse_async()
    elif transport == 'streamable-http':
        await server.run_streamable_http_async()
    else:
        raise ValueError('Unknown MCP transport')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge', default='http://127.0.0.1:29430')
    parser.add_argument('--transport', choices=('stdio', 'sse', 'streamable-http'), default='stdio')
    parser.add_argument('--host', type=loopback_host, default='127.0.0.1')
    parser.add_argument('--port', type=int, default=29431)
    parser.add_argument('--finish-guard', choices=('off', 'on'), default='off',
                        help='harness option: defer early finishes while act/look budget remains')
    parser.add_argument('--guard-state', default=None, help='finish-guard state file kept across client restarts')
    parser.add_argument('--click-echo', choices=('off', 'on'), default='off',
                        help='harness option: attach enlarged crop around selected pixel on act calls')
    parser.add_argument('--max-inline-image-bytes', type=int, default=0,
                        help='harness option: re-encode MCP images above N bytes to WebP so CLI clients attach them inline (0=off)')
    parser.add_argument('--state-memory', choices=('off', 'on'), default='off',
                        help='harness option: attach structured public state memory and enable memory-aware finish guard')
    parser.add_argument('--rolling-handoff-steps', type=int, default=0,
                        help='harness option: pause session after N act/look steps for rolling context handoff (0=off)')
    parser.add_argument('--rolling-handoff-images', type=int, default=0,
                        help='harness option: pause session after M inline images sent in this segment for rolling context handoff (0=off)')
    parser.add_argument('--rolling-handoff-turns', type=int, default=0,
                        help='harness option: pause session after K act/look/act_batch turns in this segment for lean rolling handoff (0=off)')
    parser.add_argument('--planning-mode', choices=('off', 'task_graph'), default='off',
                        help='harness option: general precondition and cost-aware task graph planner (default off)')
    parser.add_argument('--handoff-progress-note', choices=('off', 'on'), default='off',
                        help='harness option: at the rolling checkpoint, ask the session for a factual handoff note')
    parser.add_argument('--selection-assist', choices=('off', 'on'), default='off',
                        help='route A selection option: crops for an adjusted point and for the result position')
    parser.add_argument('--argument-tolerance', choices=('off', 'on'), default='off',
                        help='client adaptation (every arm): parse JSON-string tools/call arguments')
    parser.add_argument('--failure-look-again', choices=('off', 'on'), default='off',
                        help='harness option: after a failed act, attach before|after crops of the selected view at the selected pixel')
    parser.add_argument('--failure-memory', choices=('off', 'on'), default='off',
                        help='harness option: attach the model\'s own recent failed attempts and a repeat warning')
    parser.add_argument('--place-look-again', choices=('off', 'on'), default='off',
                        help='harness option (v9): after a completed placement, attach before|after crops at the selected point')
    parser.add_argument('--finish-evidence', choices=('off', 'on'), default='off',
                        help='harness option (v9): finish(achieved) needs per-item fresh image evidence, checked by a '
                             'separate history-free call of the same model')
    parser.add_argument('--finish-evidence-judge', default=None,
                        help='JSON file {model, effort, provider, gateway, output} for the evidence judge (codex path)')
    parser.add_argument('--finish-evidence-dir', default=None, help='directory for finish_evidence.jsonl')
    parser.add_argument('--finish-evidence-state', default=None,
                        help='finish-evidence state file kept across rolling-handoff proxy restarts')
    parser.add_argument('--stance-repeat-guard', choices=('off', 'on'), default='off',
                        help='harness option (v12): after 3 failures in a row of one primitive at one stance, advise a '
                             'new stance or look; the finish guard uses the same advice')
    parser.add_argument('--stance-repeat-state', default=None,
                        help='state file of the stance-repeat guard (read by the unfinished-turn nudge)')
    parser.add_argument('--echo-full-frame', choices=('off', 'on'), default='off',
                        help='harness option (v12): echoes and look-again show the full cited view with the point marked')
    parser.add_argument('--place-names', choices=('off', 'on'), default='off',
                        help='harness option: act/look accept name_here to name the current place in state_memory')
    parser.add_argument('--place-return', choices=('off', 'on'), default='off',
                        help='harness option: act primitive return_to drives back to a named or visited place')
    parser.add_argument('--place-travel', choices=('off', 'on'), default='off',
                        help='harness option (h6_vista_v4): state_memory.travel_from_here = measured travel to listed places')
    parser.add_argument('--receipt-next-step', choices=('off', 'on'), default='off',
                        help='harness option: empty_hand / hand_occupied receipts add the operation to call next')
    parser.add_argument('--place-memory-state', default=None,
                        help='with --place-names/--place-return: file keeping the proxy state_memory across restarts')
    parser.add_argument('--two-step-select', choices=('off', 'on'), default='off',
                        help='harness option (v12): zoom tool; act may target a point in the newest zoomed image')
    parser.add_argument('--vista-visual-memory', choices=('off', 'on'), default='off',
                        help='harness option (h6_vista): lossless visual memory index + visual_history + inspect_views')
    parser.add_argument('--vista-notes', choices=('off', 'on'), default='off',
                        help='harness option (h6_vista): persistent free-form Markdown notes read_notes/update_notes')
    parser.add_argument('--vista-predict-observe', choices=('off', 'on'), default='off',
                        help='harness option (h6_vista): concise environment-neutral predict-then-observe prompt')
    parser.add_argument('--vista-state-dir', default=None,
                        help='directory keeping VISTA visual memory index and dual notes across restarts')
    parser.add_argument('--thin-images', choices=('off', 'on'), default='off',
                        help='harness option: fast downscaled JPEG (uncapped) or binary-search WebP (byte-capped)')
    parser.add_argument('--view-diff-dedup', choices=('off', 'on'), default='off',
                        help='harness option: omit views whose pixels did not change since the last shown frame')
    parser.add_argument('--compact-receipts', choices=('off', 'on'), default='off',
                        help='harness option: strip redundant telemetry from model-facing JSON receipts')
    parser.add_argument('--action-batch', choices=('off', 'on'), default='off',
                        help='harness option: expose act_batch for sequential stop-on-error atomic action chunking')
    parser.add_argument('--image-detail', choices=('original', 'auto', 'low'), default='original',
                        help='harness option: codex/imageDetail metadata on returned ImageContent blocks')
    parser.add_argument('--smart-views', choices=('off', 'on'), default='off',
                        help='harness option: action-aware 0/1/4 view selection (omit stationary side/rear views)')
    parser.add_argument('--mosaic-views', choices=('off', 'on'), default='off',
                        help='harness option: pack multi-view observations into one 2x2 labeled contact sheet')
    parser.add_argument('--thin-planner', choices=('off', 'on'), default='off',
                        help='harness option: ultra-thin zero-domain spatiotemporal schedule planner (plan_schedule)')
    parser.add_argument('--plan-sketch', choices=('off', 'on'), default='off',
                        help='harness option: zero-solver plain-text global schedule recorder (record_plan)')
    args = parser.parse_args()
    asyncio.run(run(args.bridge, transport=args.transport, host=args.host, port=args.port,
                    finish_guard=args.finish_guard == 'on', guard_state=args.guard_state,
                    enable_click_echo=args.click_echo == 'on',
                    max_inline_image_bytes=max(0, int(args.max_inline_image_bytes)),
                    state_memory=args.state_memory == 'on',
                    rolling_handoff_steps=max(0, int(args.rolling_handoff_steps)),
                    rolling_handoff_images=max(0, int(args.rolling_handoff_images)),
                    rolling_handoff_turns=max(0, int(args.rolling_handoff_turns)),
                    planning_mode=args.planning_mode,
                    handoff_note=args.handoff_progress_note == 'on',
                    selection_assist=args.selection_assist == 'on',
                    argument_tolerance=args.argument_tolerance == 'on',
                    failure_look_again=args.failure_look_again == 'on',
                    failure_memory=args.failure_memory == 'on',
                    place_look_again=args.place_look_again == 'on',
                    finish_evidence=args.finish_evidence == 'on',
                    finish_evidence_judge=args.finish_evidence_judge,
                    finish_evidence_dir=args.finish_evidence_dir,
                    finish_evidence_state=args.finish_evidence_state,
                    stance_repeat_guard=args.stance_repeat_guard == 'on',
                    stance_repeat_state=args.stance_repeat_state,
                    echo_full_frame=args.echo_full_frame == 'on',
                    two_step_select=args.two_step_select == 'on',
                    place_names=args.place_names == 'on', place_return=args.place_return == 'on',
                    place_travel=args.place_travel == 'on',
                    place_memory_state=args.place_memory_state,
                    receipt_next_step_on=args.receipt_next_step == 'on',
                    vista_visual_memory=args.vista_visual_memory == 'on',
                    vista_notes=args.vista_notes == 'on',
                    vista_predict_observe=args.vista_predict_observe == 'on',
                    vista_state_dir=args.vista_state_dir,
                    thin_images=args.thin_images == 'on',
                    view_diff_dedup=args.view_diff_dedup == 'on',
                    compact_receipts=args.compact_receipts == 'on',
                    action_batch=args.action_batch == 'on',
                    image_detail=args.image_detail,
                    smart_views=args.smart_views == 'on',
                    mosaic_views=args.mosaic_views == 'on',
                    thin_planner=args.thin_planner == 'on',
                    plan_sketch=args.plan_sketch == 'on'))


if __name__ == '__main__':
    main()
