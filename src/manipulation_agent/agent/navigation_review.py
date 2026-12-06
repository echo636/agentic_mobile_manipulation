"""Ask for one observation suggestion when several navigation attempts keep yielding similar RGB."""
from .action_outcome import accepted
import base64
import fcntl
import io
import json
import math

from PIL import Image, ImageChops, ImageOps

from ..records import write_json
from .action_evidence import distance, signature
from .subagent_review import AccessReview


VIEWS = ('front', 'right', 'back', 'left')
GUIDANCE = """Review the actor's recent navigation attempts against its selected work. The four camera views have remained similar across several requests. Compare the earlier and current images. Consider all four current views for an intermediate viewpoint that would reveal a different approach to the work. If you suggest moving the base, give one current image_ref and a normalized [x,y] on visibly exposed floor, and describe what should become visible from there. If the images do not support such a target, suggest an observation that would resolve the uncertainty. Treat the actor's description of its location and intended destination as hypotheses. You have the same robot observations as the actor and cannot move it or edit its plan."""
HISTORY_GUIDANCE = GUIDANCE.replace('have remained similar across several requests',
                                    'resemble earlier views during the same work')

RETURN_OBSERVATION = (
    "Compare the earlier and current robot views. Describe the landmarks that match or differ, "
    "and what evidence for the selected work was visible in the area already visited. "
    "State any uncertainty about the place or the target. Keep the observation to two sentences."
)
RETURN_SCHEMA = {'type': 'object', 'additionalProperties': False,
                 'properties': {'visible_cue': {'type': 'string'}}, 'required': ['visible_cue']}


def panorama(signatures):
    """Resample the four 16-pixel pinhole views at uniform yaw, ignoring sky and chassis."""
    cols = [round(7.5 + 8 * math.tan(math.radians((i + .5) * 90 / 16 - 45))) for i in range(16)]
    pixels = bytes(signatures[view][16 * y + x]
                   for y in range(3, 13) for view in VIEWS for x in cols)
    return Image.frombytes('L', (64, 10), pixels)


def aligned_difference(current, earlier):
    """Choose one shared yaw for all four views by minimizing the worst sector's error."""
    best_peak = float('inf')
    best_mean = 0.
    for yaw in range(current.width):
        diff = ImageChops.difference(current, ImageChops.offset(earlier, -yaw, 0))
        totals = [sum(diff.crop((x, 0, x + 16, 10)).tobytes()) for x in range(0, 64, 16)]
        if max(totals) < best_peak:
            best_peak = max(totals)
            best_mean = sum(totals) / (64 * 10)
    return best_mean


class NavigationReview:
    def __init__(self, planner, *, history=False):
        self.planner = planner
        self.history = history
        self.path = planner.output / ('navigation_history_state.json' if history else 'navigation_review_state.json')

    def repeated_views(self, old, revision, sample, previous_camera=None):
        """Compare a navigation view to earlier ones in the same uninterrupted work."""
        work = (self.planner.plan or {}).get('execution', {}).get('active')
        state = {'last': revision}
        if not sample or not work:
            return state, None
        continuing = old.get('last') == revision - 1 and old.get('work') == work
        if continuing and old.get('reviewed'):
            return {**state, 'work': work, 'reviewed': True}, None
        earlier = old.get('samples', [])[-7:] if continuing else []
        current = {'revision': revision, **sample}
        state.update(work=work, samples=[*earlier, current])
        if not earlier:
            if previous_camera:
                observation, images = previous_camera
                if observation and observation.get('revision') == revision - 1:
                    departure = self.sample(observation, images)
                    if departure:
                        state['departure_signatures'] = departure['signatures']
            return state, None
        two_moves_ago = earlier[-2]['signatures'] if len(earlier) >= 2 else old.get('departure_signatures')
        if two_moves_ago is None:
            return state, None
        matches = [row for row in earlier if all(
            distance(row['signatures'][view], sample['signatures'][view]) <= 8 for view in VIEWS)]
        reviewed = {'last': revision, 'work': work, 'reviewed': True}
        if len(earlier) >= 3 and len(matches) >= 2:
            return reviewed, ([row['revision'] for row in matches] + [revision], matches[0])

        current_view = panorama(sample['signatures'])
        adjacent = aligned_difference(current_view, panorama(earlier[-1]['signatures']))
        returned = aligned_difference(current_view, panorama(two_moves_ago))
        if adjacent >= 12 and returned < .55 * adjacent:
            state['alternating'] = old.get('alternating', 0) + 1
            if state['alternating'] >= 3:
                anchor = earlier[-2]
                return reviewed, ([anchor['revision'], revision], {**anchor, 'alternating': True})
        return state, None

    def sample(self, observation, images=None):
        frames = observation['images']
        if len(frames) != 4 or {f['view'] for f in frames} != set(VIEWS):
            return None
        # The planner binds the current camera attachments in metadata order before any recalled photo.
        delivered = self.planner.images if images is None else images
        if len(delivered) < len(frames):
            return None
        signatures = {}
        strip = Image.new('RGB', (4 * 160, 160))
        for f, part in zip(frames, delivered):
            with Image.open(io.BytesIO(base64.b64decode(part.data))) as image:
                signatures[f['view']] = signature(image)
                thumb = ImageOps.contain(image.convert('RGB'), (160, 160))
            x = 160 * VIEWS.index(f['view']) + (160 - thumb.width) // 2
            strip.paste(thumb, (x, (160 - thumb.height) // 2))
        buffer = io.BytesIO()
        strip.save(buffer, 'JPEG', quality=85)
        return {'signatures': signatures, 'strip': base64.b64encode(buffer.getvalue()).decode(),
                'images': [f['sha256'] for v in VIEWS for f in frames if f['view'] == v]}

    def claim(self, name, args, body, previous_camera=None):
        observation = body.get('observation') or {}
        revision = observation.get('revision')
        if (not (accepted(body) or body.get('outcome') == 'failed') or not body.get('evidence_id') or
                type(revision) is not int or type(args.get('revision')) is not int or
                revision != args['revision'] + 1):
            return None
        is_navigation = name == 'act' and args.get('primitive') == 'navigate_to'
        sample = self.sample(observation) if is_navigation else None
        with self.path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = json.loads(self.path.read_text()) if self.path.exists() else {}
            last = old.get('last', -1)
            if last >= revision:
                return None
            if self.history:
                state, claim = self.repeated_views(old, revision, sample, previous_camera)
                write_json(self.path, state)
                return claim
            state = {'last': revision}
            claim = None
            if sample:
                anchor = old.get('anchor')
                if (anchor and last == revision - 1 and
                        all(distance(anchor['signatures'][v], sample['signatures'][v]) <= 8 for v in VIEWS)):
                    state.update(anchor=anchor, first=old['first'])
                    if revision - old['first'] == 3:
                        claim = (old['first'], anchor)
                else:
                    state.update(anchor=sample, first=revision)
            write_json(self.path, state)
        return claim

    def advise(self, body, claim):
        source, anchor = claim
        revisions = source if self.history else list(range(source, source + 4))
        first = revisions[0]
        earlier = [{'type': 'input_text', 'text':
                    f'Earlier robot RGB after navigation, revision {first}. Left to right: front, right, back, left.'},
                   {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,' + anchor['strip'],
                    'detail': 'original'}]
        evidence = {'similar_navigation_revisions': revisions, 'earlier_rgb_sha256': anchor['images']}
        if anchor.get('alternating'):
            evidence['visual_pattern'] = (
                'On three successive moves the surrounding views resembled two moves ago more than '
                'one move ago after aligning camera headings. Check whether the return serves the current work.')
            return AccessReview(self.planner).advise(
                body, evidence=evidence, earlier_images=earlier, guidance=RETURN_OBSERVATION,
                event='navigation_review', schema=RETURN_SCHEMA)
        return AccessReview(self.planner).advise(
            body, evidence=evidence, earlier_images=earlier,
            guidance=HISTORY_GUIDANCE if self.history else GUIDANCE, event='navigation_review')
