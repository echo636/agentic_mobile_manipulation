"""Request scheduling advice when the actor keeps issuing similar state-setting commands."""
from .action_outcome import accepted, recorded_request
import base64
import fcntl
import io
import json
import math

from PIL import Image

from ..records import write_json
from .action_evidence import distance, signature
from .subagent_review import AccessReview


CONTROLS = {'open', 'close', 'toggle_on', 'toggle_off'}
GUIDANCE = (
    "Several requests during the selected work used the same command at nearby image positions "
    "in similar views. They may concern different controls. Use the robot's images, commands and "
    "remaining DAG to assess what is still uncertain. Compare another observation with doing "
    "independent ready work under the plausible states. Recommend one feasible next action, "
    "its expected visible evidence and when to return or change course. Preserve outstanding "
    "requirements. The actor chooses the work and controls every motion."
)
SEQUENCE_GUIDANCE = (
    "The selected work has produced a run of control requests. Several selections used a similar "
    "camera view. The positions and the physical controls can differ. Use the observed scene, the "
    "recent requests and the remaining DAG to decide what should happen next. Weigh continued "
    "control or a different observation against independent ready work. Explain what is still "
    "unconfirmed, one feasible next action and the condition for returning or changing course. "
    "The actor chooses the work and controls every motion."
)


def selection(arguments, body):
    """Identify the selected camera using a matched public before/after selection record."""
    primitive = arguments.get('primitive')
    if primitive not in CONTROLS:
        return None
    target = arguments.get('target') or {}
    for row in (body.get('visual_evidence') or {}).get('rows', []):
        source = row.get('original') or {}
        if (source.get('primitive') != primitive or source.get('revision') != arguments.get('revision')
                or source.get('image_ref') != target.get('image_ref') or source.get('point') != target.get('point')):
            continue
        current = row.get('current') or {}
        view = source.get('view')
        frame = next((f for f in body['observation']['images'] if f.get('view') == view
                      and f.get('image_ref') == current.get('image_ref') and f.get('sha256') == current.get('sha256')), None)
        point = target.get('point')
        if (frame and isinstance(point, (list, tuple)) and len(point) == 2
                and all(type(coord) in (int, float) and 0 <= coord <= 1 for coord in point)):
            return dict(primitive=primitive, view=view, point=point, input_revision=source['revision']), frame
    return None


def advance(previous, revision, work, sample, *, alternatives=()):
    """Emit one opportunity within a continuous sequence of controls for the same work."""
    if previous.get('last', -1) >= revision:
        return previous, None
    state = {'last': revision}
    if not work or not sample:
        return state, None
    state['work'] = work
    continuing = previous.get('last') == revision - 1 and previous.get('work') == work
    if continuing and previous.get('reviewed'):
        return {**state, 'reviewed': True}, None
    history = previous.get('samples', []) if continuing else []
    matches = [old for old in history[-4:] if old['primitive'] == sample['primitive'] and old['view'] == sample['view']
               and math.dist(old['point'], sample['point']) <= .05 and distance(old['scene'], sample['scene']) <= 8]
    reviewed = {**state, 'reviewed': True}
    if len(matches) >= 2:
        claims = [{k:v for k,v in item.items() if k != 'scene'} for item in [*matches,sample]]
        return reviewed, claims
    if alternatives:
        samples = [*history[-7:], sample]
        if len(samples) == 8:
            same_view = [old['input_revision'] for old in samples if old['view'] == sample['view']
                         and distance(old['scene'], sample['scene']) <= 8]
            if len(same_view) >= 4:
                return reviewed, {
                    'control_request_sequence': [{k:v for k,v in item.items() if k != 'scene'} for item in samples],
                    'similar_view_input_revisions': same_view,
                    'alternative_ready_work': list(alternatives),
                }
    else:
        samples = [*history[-4:], sample]
    return {**state, 'samples': samples}, None


class ControlReview:
    def __init__(self, planner, *, review_sequences=False, placement_photos=False):
        self.planner = planner
        self.state = planner.output / 'control_review_state.json'
        self.review_sequences = review_sequences
        self.placement_photos = None
        if placement_photos:
            from .placement_photos import PlacementPhotos
            self.placement_photos = PlacementPhotos()
            planner.control_placement_memory = self.placement_photos

    def claim(self, name, arguments, body):
        obs = body.get('observation') or {}
        revision = obs.get('revision')
        if (name not in ('act', 'look') or type(revision) is not int or type(arguments.get('revision')) is not int
                or revision != arguments['revision'] + 1 or obs.get('observation_mode') != 'rgb_only'
                or revision != (self.planner.observation or {}).get('revision')):
            return None
        sample = None
        if accepted(body) and body.get('evidence_id') and recorded_request(body.get('effect') or {}):
            selected = selection(arguments, body)
            if selected:
                coords, frame = selected
                for (metadata, _), part in zip(self.planner.labeled_frames, self.planner.images):
                    if metadata['image_ref'] == frame['image_ref']:
                        with Image.open(io.BytesIO(base64.b64decode(part.data))) as rgb:
                            sample = {**coords, 'scene': signature(rgb)}
                        break
        plan = self.planner.plan or {}
        work = plan.get('execution', {}).get('active')
        alternatives = ()
        if self.review_sequences:
            alternatives = [n['id'] for n in plan.get('nodes', []) if n['id'] != work and not n['after']]
        with self.state.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = json.loads(self.state.read_text()) if self.state.is_file() else {}
            new, matches = advance(old, revision, work, sample, alternatives=alternatives)
            if new != old:
                write_json(self.state, new)
        return matches

    def advise(self, body, matches):
        if isinstance(matches, dict):
            evidence, guidance = matches, SEQUENCE_GUIDANCE
        else:
            evidence, guidance = {'similar_control_requests': matches}, GUIDANCE
        earlier = []
        if self.placement_photos:
            placement, earlier = self.placement_photos.context(self.planner)
            if placement:
                evidence = {**evidence, **placement}
                guidance += (' The earlier photos show the most recent placement request during this work. '
                             'Compare where the item came to rest with the current scene. Explain any occlusion '
                             'or intervening change that affects what you can establish.')
        return AccessReview(self.planner).advise(body, evidence=evidence, earlier_images=earlier,
                                                 guidance=guidance, event='control_review')
