"""Episode-local RGB feedback between the motor MCP endpoint and its clients."""
from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import logging
import os
from pathlib import Path
import tempfile

from mcp import types
from PIL import Image

from .agent.action_outcome import accepted, classify
from .agent.navigation_memory import NavigationMemory, NAVIGATION_MEMORY_TOOLS
from .agent.navigation_progress import panorama, public_progress, update_progress
from .tools.feedback_help import feedback_tool_description, with_action_intent
from .agent.action_evidence import EvidenceMemory, INSPECT_TOOL, digest, sample, valid_point
from .agent.placement_history import PHOTO_LABEL, PlacementHistory
from .runtime.elapsed_clock import elapsed_seconds
from .agent.vista_harness import VISTA_TOOL_NAMES
from .observations.boundary import labeled_rgb_images
from .tools.zoom_select import ZOOM_TOOL

VIEWS = {'front', 'back', 'left', 'right'}
FRAME_KEYS = ('image_ref', 'view', 'width', 'height', 'mime_type', 'sha256')
CAMERA_TOOLS = {'initialize', 'act', 'look'}
BASIC_TOOLS = CAMERA_TOOLS | {'list_skills', 'read_skill', 'finish'}
PROTOCOL_ERRORS = {'stale_observation', 'stale_image_ref', 'unknown_image_ref', 'invalid_arguments',
                   'invalid_target', 'invalid_request_id', 'episode_closed', 'budget_exhausted',
                   'agent_step_budget_exhausted', 'episode_cancelled', 'episode_timeout'}
PANEL_LABEL = 'RGB selection history (derived, read-only). '


def txt(value):
    return types.TextContent(type='text', text=value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def reply(body, parts=(), *, error=False):
    # Construct a fresh MCP envelope: annotations, untrusted text, structuredContent and isError
    # in the upstream motor reply may disclose private postcondition checks.
    return types.CallToolResult(content=[txt(body), *parts], isError=error)


def receipt_id(name, args, observation):
    # Correlate a clipped native CLI transcript to its actual RGB packet without
    # exposing a simulator event counter. Identical requests at a revision are idempotent.
    identity = [name, args, observation['revision'], [f['sha256'] for f in observation['images']]]
    return 'rgb-' + digest(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode())


def public_hand(raw):
    hand = raw.get('hand') or {}
    # Older simulated grippers report their attachment constraint as occupancy.
    # A measured gripper reading must identify its source before it can cross this boundary.
    if hand.get('source') != 'gripper_sensor':
        return 'unavailable'
    value = hand.get('state')
    return value if value in ('holding', 'empty') else 'unavailable'


def public_result(name, args, raw, *, controller_feedback=False, previous_hand=None):
    if name == 'act' or name == 'look':
        code = (raw.get('error') or {}).get('code')
        if code in PROTOCOL_ERRORS:
            message = {
                'stale_observation': 'The observation is out of date.',
                'stale_image_ref': 'The target image is out of date.',
                'unknown_image_ref': 'The requested image is unavailable.',
                'invalid_arguments': 'Invalid tool arguments.',
                'invalid_target': 'Invalid action target.',
                'invalid_request_id': 'Invalid request identifier.',
            }.get(code, code.replace('_', ' ').capitalize() + '.')
            if name == 'look' and code == 'invalid_arguments':
                message = 'Use the current revision and a yaw_degrees value from -90 to +90.'
            return {'ok': False, 'error': {'code': code, 'message': message}}
        primitive = args.get('primitive', name)
        effect = {'primitive': primitive, 'status': 'request_processed', 'verification': 'inspect_returned_rgb'}
        hand = public_hand(raw)
        outcome, status, message = classify(primitive, raw, hand, previous_hand)
        wipe_reported = primitive == 'wipe' and status in {'completed', 'not_completed'}
        if controller_feedback or status == 'not_executed' or wipe_reported:
            effect.update(status=status, message=message)
            if status == 'not_executed':
                effect['verification'] = 'manipulation_controller'
            return {**({'outcome': outcome} if controller_feedback else {}),
                    'ok': {'success': True, 'failed': False, 'unconfirmed': None}[outcome],
                    'effect': effect, 'hand': {'state': hand}}
        return {'ok': True, 'effect': effect, 'hand': {'state': hand}}
    if name == 'initialize':
        if raw.get('initialized') is not True:
            return {'ok': False, 'error': {'code': 'initialize_failed'}}
        return {'ok': True, 'initialized': True, 'hand': {'state': public_hand(raw)}}
    if name == 'finish':
        error = raw.get('error') or {}
        if error.get('code') in {'blocked_observation_required', 'finish_deferred_budget_remaining', 'finish_evidence_required', 'finish_evidence_unconfirmed'}:
            return {'ok': False, 'closed': False, 'error': {'code': error['code'], 'message': error['message']}}
        return {'ok': raw.get('closed') is True, 'closed': raw.get('closed') is True,
                'agent_outcome': args.get('outcome')}
    if name == 'list_skills' and raw.get('ok') and 'skills' in raw:
        return {'ok': True, 'skills': [{k: item[k] for k in ('name','description','resources')} for item in raw['skills']],
                'bundle_sha256': raw['bundle_sha256']}
    if name == 'read_skill' and raw.get('ok') and 'text' in raw:
        return {k: raw[k] for k in ('ok', 'name', 'resource', 'text', 'bundle_sha256')}
    return {'ok': False, 'error': {'code': 'tool_unavailable'}}


def camera_images(parts, frames):
    """Select original RGB when the rc5 proxy also returns captioned click crops."""
    images = [part for part in parts if part.type == 'image']
    if len(images) <= len(frames):
        return images
    labels = {label for _, label in frames}
    originals = {part.text: image for part, image in zip(parts, parts[1:])
                 if part.type == 'text' and part.text in labels and image.type == 'image'}
    return [originals[label] for _, label in frames if label in originals]


def attachments(raw, parts):
    obs = raw['observation']
    frames = [{k: f[k] for k in FRAME_KEYS} for f in obs['images']]
    if (obs.get('observation_mode') != 'rgb_only' or len(frames) != len(VIEWS) or
            {f['view'] for f in frames} != VIEWS or len({f['image_ref'] for f in frames}) != len(VIEWS)):
        raise ValueError('Invalid current RGB packet')
    schema = {'observation_mode': 'rgb_only', 'revision': obs['revision'], 'images': frames}
    reference = raw.get('reference_image')
    metadata = list(frames)
    if reference:
        reference = {'revision': reference['revision'], 'image': {k: reference['image'][k] for k in FRAME_KEYS}}
        if reference['image']['view'] not in VIEWS:
            raise ValueError('Historical image is outside the robot camera rig')
        metadata.append(reference['image'])
    images = camera_images(parts, list(labeled_rgb_images(obs, reference)))
    if len(images) != len(metadata):
        raise ValueError('RGB metadata / attachment count mismatch')
    verified = []
    for f, p in zip(metadata, images):
        data = base64.b64decode(p.data, validate=True)
        if p.mimeType != f['mime_type'] or f['mime_type'] not in ('image/jpeg','image/png') or digest(data) != f['sha256']:
            raise ValueError('RGB attachment hash or MIME mismatch')
        with Image.open(io.BytesIO(data)) as im:
            if im.size != (f['width'], f['height']) or Image.MIME[im.format] != f['mime_type']:
                raise ValueError('RGB dimensions or format mismatch')
        verified.append({**f, 'data': p.data})
    return schema, verified[:len(frames)], reference, verified[len(frames):]


def public_images(frames, historical=()):
    parts = []
    for f in [*frames, *historical]:
        label = ('RGB' if f in frames else 'Historical RGB for comparison only.')
        parts.extend((txt(f"{label} view={f['view']}, image_ref={f['image_ref']}"),
                      types.ImageContent(type='image', mimeType=f['mime_type'], data=f['data'],
                                         _meta={'codex/imageDetail': 'original'})))
    return parts


def planner_parts(result):
    """Keep the original-camera cardinality check and verify independent derived imagery."""
    first = result.content[0] if result.content else None
    if first is None or first.type != 'text' or not first.text.startswith('{'):
        return result, []
    body = json.loads(first.text)
    expected = []
    evidence = body.get('visual_evidence')
    if evidence and 'sha256' in evidence:
        expected.append((PANEL_LABEL, evidence.get('mime_type', 'image/png'), evidence['sha256'], json.dumps(evidence, ensure_ascii=False)))
    for row in body.get('placement_history_photos', ()):
        for key in ('marked_sha256', 'panorama_sha256'):
            expected.append((PHOTO_LABEL, 'image/jpeg', row[key], ''))
    if not expected:
        return result, []
    split = len(result.content) - 2*len(expected)
    if split < 1:
        raise ValueError('Missing derived camera images')
    extra = []
    for i, (prefix, mime, sha, description) in enumerate(expected):
        label, img = result.content[split+2*i:split+2*i+2]
        if (label.type != 'text' or not label.text.startswith(prefix) or img.type != 'image'
                or img.mimeType != mime or digest(base64.b64decode(img.data, validate=True)) != sha):
            raise ValueError('Derived camera image does not match its evidence record')
        extra.extend([{'type':'input_text', 'text':label.text + description},
                      {'type':'input_image', 'image_url':'data:'+mime+';base64,'+img.data, 'detail':'original'}])
    return result.model_copy(update={'content': result.content[:split]}), extra


from .agent.revisit_memory import RevisitMemory


class Feedback:
    def __init__(self, mode, path=None, *, action_continuation=False, revisit_memory=False, automatic_visual_history=False, jpeg_selection_images=False, reopen_reference=False, placement_history=False,
                 retain_release_selections=False, earlier_close_views=False, immediate_access_views=False, navigation_progress=False, compare_route_observations=False, navigation_memory=False):
        if mode not in ('sensor_only', 'evidence'):
            raise ValueError('Unknown action feedback mode')
        self.navigation_progress = navigation_progress and mode == "evidence"
        self.action_continuation = action_continuation
        self.last_action_plan = None
        self.nav_state = None
        feature_dir = Path(path).with_suffix('.place-features') if path is not None else None
        self.places = NavigationMemory(feature_dir=feature_dir) if navigation_memory and mode == 'evidence' else None
        self.enabled = mode == 'evidence'
        self.visits = RevisitMemory() if self.enabled and revisit_memory else None
        self.observed_route = None
        if self.enabled and compare_route_observations:
            from .agent.observed_route import ObservedRoute
            self.observed_route = ObservedRoute()
        self.automatic_visual_history = self.enabled and automatic_visual_history
        self.jpeg_selection_images = jpeg_selection_images
        self.reopen_reference = self.automatic_visual_history and reopen_reference
        self.last_close = None
        self.last_comparison = None
        self.path = Path(path) if path else None
        self.placements = PlacementHistory(self.path) if self.enabled and placement_history else None
        self.show_placements_after_grasp = self.placements is not None and placement_history == 'after-grasp'
        self.placement_grasp_receipt = None
        self.memory_options = {}
        if self.enabled and retain_release_selections:
            self.memory_options['retain_release_selections'] = True
        if self.enabled and earlier_close_views:
            self.memory_options['earlier_close_views'] = True
        if self.enabled and immediate_access_views:
            self.memory_options['immediate_access_views'] = True
        self.current = {}
        self.observation = None
        self.elapsed_robot_seconds = None
        self.last_hand_before_action = None
        self.memory = EvidenceMemory(**self.memory_options)
        if self.path and self.path.exists():
            state = json.loads(self.path.read_text())
            if self.navigation_progress:
                self.nav_state = state.get('navigation_progress')
            if self.places is not None:
                self.places = NavigationMemory(state.get('navigation_memory'), feature_dir)
            self.observation = state['observation']
            if action_continuation:
                self.last_action_plan = state.get('last_action_plan')
            if self.observed_route is not None:
                self.observed_route.state = state.get('observed_route', {})
            if self.visits is not None:
                self.visits = RevisitMemory(state.get('revisit_memory'))
            self.elapsed_robot_seconds = elapsed_seconds(state.get('elapsed_robot_seconds'))
            self.last_hand_before_action = state.get('last_hand_before_action')
            self.current = {f['image_ref']: f for f in state['current']}
            self.memory = EvidenceMemory(state['memory'], **self.memory_options)
            if self.placements is not None:
                self.placements = PlacementHistory(self.path, state.get('placement_history', ()))
                self.placement_grasp_receipt = state.get('placement_grasp_receipt')
            if self.reopen_reference:
                self.last_close = state.get('last_close')
                self.last_comparison = state.get('last_comparison')

    def persist(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as out:
                state = dict(observation=self.observation, current=list(self.current.values()),
                             memory=self.memory.state(), elapsed_robot_seconds=self.elapsed_robot_seconds,
                             last_hand_before_action=self.last_hand_before_action)
                if self.places is not None:
                    state['navigation_memory'] = self.places.state
                if self.observed_route is not None and self.observed_route.state:
                    state['observed_route'] = self.observed_route.state
                if self.nav_state:
                    state['navigation_progress'] = self.nav_state
                if self.visits is not None:
                    state['revisit_memory'] = self.visits.records
                if self.last_action_plan:
                    state['last_action_plan'] = self.last_action_plan
                if self.last_close:
                    state['last_close'] = self.last_close
                if self.last_comparison:
                    state['last_comparison'] = self.last_comparison
                if self.placements is not None:
                    state['placement_history'] = self.placements.records
                    if self.placement_grasp_receipt:
                        state['placement_grasp_receipt'] = self.placement_grasp_receipt
                json.dump(state, out, separators=(',', ':'))
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def render(self, body, history=(), inspection=None, placement_revision=None):
        if body.get('observation') is not None and self.elapsed_robot_seconds is not None:
            body['elapsed_robot_seconds'] = self.elapsed_robot_seconds
        if self.last_comparison and accepted(body) and body.get('observation') == self.observation and not history:
            frame = self.last_comparison['frame']
            history = [frame]
            body['reference_image'] = {'revision': self.last_comparison['revision'],
                                       'image': {k: frame[k] for k in FRAME_KEYS}}
            body['reference_context'] = ('Earlier camera image before your close request. A similar region changed '
                'in reverse. Compare the subject in both views before reporting a change.')
        progress = public_progress(self.nav_state)
        if progress and (accepted(body) or body.get('outcome') == 'failed') and body.get('observation') == self.observation:
            if 'effect' in body:
                body['effect']['visual_navigation_progress'] = progress
            else:
                body['visual_navigation_progress'] = progress
        parts = public_images(list(self.current.values()), history)
        if self.last_action_plan and (body.get('observation') or {}).get('revision') == self.last_action_plan['step']:
            parts.append(txt({'your_last_action_plan': self.last_action_plan}))
        if inspection is not None and self.enabled:
            # A deliberate zoom shows only the selected location. Keep earlier
            # selections as public references on ordinary replies.
            memory = EvidenceMemory() if inspection and not self.automatic_visual_history else self.memory
            info, data = memory.panel(self.current, inspection,
                                      draw_image=self.automatic_visual_history or inspection is not None,
                                      jpeg=self.jpeg_selection_images)
            if info:
                body['visual_evidence'] = info
            if data:
                parts.extend((txt(PANEL_LABEL + 'Left: source view. Middle: selected patch. Right: current full view from that camera.'),
                              types.ImageContent(type='image', mimeType=info.get('mime_type', 'image/png'),
                              data=base64.b64encode(data).decode('ascii'), _meta={'codex/imageDetail': 'original'})))
        if self.automatic_visual_history and self.placements is not None and placement_revision is not None:
            rows, photos = self.placements.images(placement_revision)
            if rows:
                body['placement_history_photos'] = rows
            for i, row in enumerate(rows):
                labels = (f"Revision {row['request_revision']}. Your {row['primitive']} selection.",
                          f"Revision {row['returned_revision']}. Four views returned after that request.")
                for label, data in zip(labels, photos[2*i:2*i+2]):
                    parts.extend((txt(PHOTO_LABEL + label), types.ImageContent(
                        type='image', mimeType='image/jpeg', data=data, _meta={'codex/imageDetail':'original'})))
        return reply(body, parts, error=not body['ok'] and 'outcome' not in body)

    def inspect(self, args):
        if not self.observation:
            return reply({'ok': False, 'error': {'code': 'initialize_first'}}, error=True)
        ref = args.get('image_ref')
        src = self.current.get(ref) if isinstance(ref, str) else None
        if (set(args) != {'revision','image_ref','point'} or type(args.get('revision')) is not int
                or args['revision'] != self.observation['revision'] or not src or not valid_point(args.get('point'))):
            return self.render({'ok': False, 'error': {'code': 'invalid_inspection'},
                                'observation': self.observation})
        crop = sample(src, args['point'], 'inspect_target', args['revision'])
        return self.render({'ok': True, 'observation': self.observation,
                            'evidence_id': receipt_id('inspect_target', args, self.observation), 'hand': {'state': self.memory.occupancy}},
                           inspection=crop, placement_revision=args['revision'])

    def clear_observation(self):
        self.last_action_plan = None
        if self.places is not None:
            self.places.disconnect()
        if self.observed_route is not None:
            self.observed_route.reset()
        if self.visits is not None:
            self.visits = RevisitMemory()
        self.nav_state = None
        self.current = {}
        self.observation = None
        self.elapsed_robot_seconds = None
        self.last_hand_before_action = None
        self.memory = EvidenceMemory(**self.memory_options)
        self.last_close = None
        self.last_comparison = None
        if self.placements is not None:
            self.placements = PlacementHistory(self.path)
        self.placement_grasp_receipt = None
        self.persist()

    def invalidate(self, code='observation_unavailable'):
        self.clear_observation()
        message = ('The action outcome is unknown because fresh camera views were unavailable.'
                   if code == 'observation_unavailable' else code.replace('_', ' ').capitalize() + '.')
        return reply({'ok': False, 'error': {'code': code, 'message': message}}, error=True)

    def receive(self, name, args, upstream, *, authored_plan=None):
        first = upstream.content[0] if upstream.content else None
        if first is None or first.type != 'text' or not first.text.startswith('{'):
            if name in CAMERA_TOOLS:
                return self.invalidate()
            return reply({'ok': False, 'error': {'code': 'upstream_unavailable'}}, error=True)
        raw = json.loads(first.text)
        before_hand = None
        previous_revision = (self.observation or {}).get('revision')
        if name in {'act', 'look'}:
            if args.get('revision') == previous_revision:
                before_hand = self.memory.occupancy
            elif (self.last_hand_before_action and
                  self.last_hand_before_action['revision'] == args.get('revision')):
                before_hand = self.last_hand_before_action['state']
        body = public_result(name, args, raw, controller_feedback=self.enabled, previous_hand=before_hand)
        # These optional fields are generated by the rc5 public memory/handoff proxy.
        for key in ('state_memory', 'rolling_handoff', 'failure_memory', 'place_guidance', 'episode_budget_note'):
            if key in raw:
                body[key] = raw[key]
        if (raw.get('error') or {}).get('code') == 'rolling_handoff_checkpoint':
            return reply({'ok': False, 'error': raw['error']}, error=True)
        action_receipt = 'effect' in body
        # Legacy motors can attach their pre-action image on interruption, including a
        # nominally successful motor return that raced with a request to finish.
        stopped = (raw.get('error') or {}).get('code') in {'episode_cancelled', 'episode_timeout', 'episode_closed'}
        same_revision = (name in {'act', 'look'} and action_receipt and
                         isinstance(args.get('revision'), int) and
                         (raw.get('observation') or {}).get('revision') == args['revision'])
        missing = 'observation' not in raw and (body['ok'] or action_receipt)
        if name in CAMERA_TOOLS and (stopped or same_revision or missing):
            code = raw['error']['code'] if stopped else 'observation_unavailable'
            return self.invalidate(code)
        if name not in CAMERA_TOOLS or 'observation' not in raw:
            return reply(body, error=not body['ok'])
        obs, current, reference, history = attachments(raw, upstream.content)
        if reference and (name != 'initialize' or reference['image']['image_ref'] != args.get('reference_image_ref')):
            raise ValueError('Unrequested historical RGB attachment')
        prev = (self.observation or {}).get('revision')
        rev = obs['revision']
        placement_revision = reference['revision'] if reference else None
        if prev is not None and rev < prev:
            return self.render({'ok': False, 'error': {'code': 'stale_observation'}, 'observation': self.observation})
        if obs != self.observation:
            self.last_action_plan = None
            if (self.action_continuation and authored_plan and name == 'act' and action_receipt
                    and prev == args.get('revision') == rev - 1 and body.get('outcome') != 'failed'):
                self.last_action_plan = {'step': rev, 'primitive': args['primitive'],
                                         'selected_in': (args.get('target') or {}).get('image_ref'), **authored_plan}
        current_receipt = receipt_id(name, args, obs)
        hand = public_hand(raw)
        if self.visits is not None and obs != self.observation:
            if name == 'act' and prev is not None and args.get('revision') == prev and rev == prev + 1 and action_receipt:
                note = self.visits.update(args, body['effect'], self.current, current, prev)
                if note:
                    body['visual_history'] = note
            elif name != 'look' or prev is None or rev != prev + 1:
                self.visits = RevisitMemory()
        if self.observed_route is not None and obs != self.observation:
            if name == 'act' and prev is not None and prev == args.get('revision') == rev - 1 and action_receipt:
                note = self.observed_route.update(args, self.current, current, prev)
                if note:
                    body.setdefault('visual_history', {})['repeated_navigation'] = note
            else:
                self.observed_route.reset()
        if obs != self.observation:
            self.last_comparison = None
            self.placement_grasp_receipt = None
            if rev == prev:
                self.nav_state = None
                self.last_close = None
                if self.placements is not None:
                    self.placements = PlacementHistory(self.path)
        if rev != prev:
            self.last_hand_before_action = ({'revision': prev, 'state': before_hand}
                                            if action_receipt and prev == args.get('revision') else None)
            if (name in ('act', 'look') and self.enabled and prev is not None and
                    args.get('revision') == prev and rev == prev + 1 and action_receipt):
                if self.navigation_progress:
                    op = args.get('primitive', name)
                    if op == 'navigate_to' or self.nav_state and op in ('look', 'open', 'close'):
                        selected = self.current.get((args.get('target') or {}).get('image_ref'), {})
                        self.nav_state = update_progress(self.nav_state, op, selected.get('view'),
                            panorama(self.current.values()), panorama(current), rev)
                    else:
                        self.nav_state = None
                dispatched = accepted(body) and body['effect']['status'] != 'not_executed'
                primitive = args.get('primitive', name) if dispatched else None
                target = args.get('target') if dispatched else None
                if dispatched and self.placements is not None:
                    try:
                        self.placements.record(args.get('primitive'), args.get('target'), self.current, current, prev)
                    except OSError:
                        logging.getLogger(__name__).warning('Earlier placement photos could not be stored')
                    if args.get('primitive') == 'grasp':
                        self.placement_grasp_receipt = current_receipt
                if dispatched and self.reopen_reference:
                    from .agent.reopen_reference import access_reference
                    self.last_close, prior = access_reference(self.last_close, args.get('primitive'),
                        args.get('target'), self.current, current, prev)
                    if prior:
                        self.last_comparison = {'revision': prior['revision'], 'frame': prior['frame']}
            else:
                self.nav_state = None
                self.memory = EvidenceMemory(**self.memory_options)
                self.last_close = None
                if self.placements is not None:
                    self.placements = PlacementHistory(self.path)
        if self.places is not None and obs != self.observation:
            self.places.observe(name, args, accepted(body), self.current, current, rev)
        self.memory.observation(hand)
        # A crop or replay of this packet has the same sensor timestamp. Never
        # carry a reading onto a new revision or a different set of camera frames.
        if obs != self.observation:
            self.elapsed_robot_seconds = None
        elapsed = elapsed_seconds(raw.get('elapsed_robot_seconds'))
        if elapsed is not None and (body['ok'] or (action_receipt and rev != prev)):
            self.elapsed_robot_seconds = elapsed
        self.current = {f['image_ref']: f for f in current}
        self.observation = obs
        if self.placements is not None and accepted(body) and current_receipt == self.placement_grasp_receipt:
            earlier = self.placements.preceding(rev)
            if earlier:
                # Auto-approach can bring the destination into a different camera.
                body['earlier_placement_views'] = [
                    frame['image_ref'] for record in earlier for frame in record['returned']]
                if self.show_placements_after_grasp:
                    placement_revision = rev
        body['observation'] = obs
        body['evidence_id'] = current_receipt
        if reference:
            body['reference_image'] = reference
            # A comparison requested by the actor takes precedence on this snapshot.
            self.last_comparison = None
        self.persist()
        return self.render(body, history, placement_revision=placement_revision)


async def create_server(session, config):
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools import Tool
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
    from pydantic import ConfigDict
    import fcntl

    catalog = list((await session.list_tools()).tools)
    memory_tools = VISTA_TOOL_NAMES | {ZOOM_TOOL['name']}
    if not {t.name for t in catalog} <= (BASIC_TOOLS | memory_tools):
        raise ValueError('Feedback requires a minimal or basic-skills robot endpoint')
    for index, tool in enumerate(catalog):
        if tool.name == 'finish':
            # This is the policy-facing catalog. The supervisor still owns external cancellation.
            actor_tool = tool.model_copy(deep=True)
            actor_tool.inputSchema['properties']['outcome']['enum'] = ['achieved', 'blocked']
            catalog[index] = actor_tool
    continuation = config.get('action_continuation', False)
    if config.get('action_intent') or continuation:
        catalog = [tool.model_copy(update={'inputSchema': with_action_intent(tool.inputSchema, continuation=continuation)})
                   if tool.name == 'act' else tool for tool in catalog]
    if config['mode'] == 'evidence':
        catalog.append(types.Tool(**INSPECT_TOOL))
        if config.get('navigation_memory'):
            # Fail in MCP preflight before the policy acts if this optional
            # interpreter was staged without the registered feature extractor.
            from .agent.panorama_landmarks import descriptor
            catalog.extend(types.Tool(**spec) for spec in NAVIGATION_MEMORY_TOOLS)
    class Arguments(ArgModelBase):
        model_config = ConfigDict(extra='allow')
        def model_dump_one_level(self):
            return dict(self.model_extra or {})
    lock = asyncio.Lock()
    state = Path(config['state'])
    state.parent.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def locked_feedback():
        # Separate MCP transports can attach to the same live robot on resume.
        async with lock:
            with state.with_suffix('.lock').open('a') as lock_file:
                await asyncio.to_thread(fcntl.flock, lock_file, fcntl.LOCK_EX)
                yield Feedback(config['mode'], state, action_continuation=continuation,
                               revisit_memory=config.get('revisit_memory', False), automatic_visual_history=config.get('automatic_visual_history', False),
                               jpeg_selection_images=config.get('jpeg_selection_images', False),
                               reopen_reference=config.get('reopen_reference', False),
                               placement_history=config.get('placement_history', False),
                               retain_release_selections=config.get('retain_release_selections', False),
                               earlier_close_views=config.get('earlier_close_views', False),
                               immediate_access_views=config.get('immediate_access_views', False),
                               navigation_progress=config.get('navigation_progress', False),
                               compare_route_observations=config.get('compare_route_observations', False),
                               navigation_memory=config.get('navigation_memory', False))

    def wrap(name):
        async def invoke(**args):
            authored_plan = None
            if name == 'act' and (config.get('action_intent') or continuation):
                effect = args.pop('intended_effect', None)
                if continuation:
                    followup = args.pop('next_if_observed', None)
                    if isinstance(effect, str) and isinstance(followup, str):
                        authored_plan = {'intended_effect': effect, 'next_if_observed': followup}
            if name in memory_tools:
                # Read/write the episode's public visual archive and the actor's notes.
                return await session.call_tool(name, args)
            if name == 'finish':
                if args.get('outcome') == 'aborted':
                    return reply({'ok': False, 'closed': False,
                                  'message': 'This episode is still open. Continue the remaining work. '
                                             'Use blocked if an observed obstacle prevents all remaining work.'}, error=True)
                # Send closure immediately so it can interrupt an action holding the lock.
                # Once it returns, local inspection must no longer serve that action's RGB.
                clear_camera = True
                try:
                    upstream = await session.call_tool(name, args)
                    result = Feedback(config['mode']).receive(name, args, upstream)
                    clear_camera = json.loads(result.content[0].text).get('closed', True)
                    return result
                finally:
                    if clear_camera:
                        async with locked_feedback() as feedback:
                            feedback.clear_observation()
            if name in ('list_skills', 'read_skill'):
                upstream = await session.call_tool(name, args)
                return Feedback(config['mode']).receive(name, args, upstream)
            async with locked_feedback() as feedback:
                if name == 'remember_place':
                    result = feedback.places.remember(args)
                    if result['ok']:
                        feedback.persist()
                    return reply(result, error=not result['ok'])
                if name == 'recall_place':
                    result = feedback.places.recall(args, feedback.current.values())
                    return reply(result, error=not result['ok'])
                if name == 'inspect_target':
                    return feedback.inspect(args)
                try:
                    upstream = await session.call_tool(name, args)
                    return feedback.receive(name, args, upstream, authored_plan=authored_plan)
                except asyncio.CancelledError:
                    feedback.invalidate()
                    raise
                except Exception as exc:
                    # The motor may have moved before the transport or image check failed.
                    logging.getLogger(__name__).warning('Camera reply unavailable (%s)', type(exc).__name__)
                    return feedback.invalidate()
        return invoke
    return FastMCP('robot-rgb-feedback', log_level='WARNING', tools=[
        Tool(name=t.name, description=feedback_tool_description(t, controller_feedback=config['mode'] == 'evidence'), parameters=t.inputSchema,
             fn=wrap(t.name), is_async=True, fn_metadata=FuncMetadata(arg_model=Arguments),
             annotations=t.annotations, meta=t.meta) for t in catalog])


async def run(config):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    upstream = StdioServerParameters(command=config['upstream_command'], args=config['upstream_args'], env=dict(os.environ))
    async with stdio_client(upstream) as streams, ClientSession(*streams) as session:
        await session.initialize()
        await (await create_server(session, config)).run_stdio_async()


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--config', type=Path, required=True)
    asyncio.run(run(json.loads(p.parse_args().config.read_text())))
