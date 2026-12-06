"""Keep an actor's placement selection with its immediately following DAG completion report."""
from __future__ import annotations

from .action_outcome import accepted, recorded_request
import base64
import hashlib
import json
import logging
import re
from difflib import SequenceMatcher

from ..records import write_json
from .action_evidence import valid_point


PLACEMENTS = {'place_on_top', 'place_inside', 'place_next_to', 'place_under'}
GUIDANCE = ('Earlier selections belong to your own completed work. The report is your observation, '
            'and the point is where you requested a placement in the earlier image. '
            'You can recall an original with initialize(reference_image_ref). Choose action points in current views.')
DESTINATION_REVIEW = (
    "Independently locate the destination requested by the current work using the robot's cameras. "
    "Compare the earlier placement selection with the current views. Check whether that earlier "
    "place is relevant as a destination here. It could also be a source or an unrelated place. "
    "Describe the camera view and visible landmarks that distinguish the destination in words. "
    "If the place is out of view or ambiguous, say what observation could distinguish it. "
    "The earlier work report and the issued commands are unverified. The actor chooses its next action."
)
FUNCTION_WORDS = frozenset(
    'a an the of and or in into on onto at to by beside with from for through along its both all '
    'each it them their then until before after is are was were be has have'.split())


def read_cached(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logging.getLogger(__name__).warning('Prior placement evidence could not be read')
        return {}


def capture(planner, arguments, result, before):
    """The pre-action image and point are public. Processing a request does not verify placement."""
    if getattr(planner, 'work_place_recall', None) == 'approach':
        try:
            from . import approach_memory
            approach_memory.capture(planner, arguments, json.loads(result.content[0].text), before)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning('Earlier approach could not be saved: %s', type(exc).__name__)
    primitive = arguments.get('primitive')
    revision = arguments.get('revision')
    plan = planner.plan or {}
    active = plan.get('execution', {}).get('active')
    if primitive not in PLACEMENTS or not active or type(revision) is not int or not before:
        return
    observation, frames = before
    body = json.loads(result.content[0].text)
    after = body.get('observation') or {}
    if (observation.get('revision') != revision or after.get('revision') != revision + 1
            or not accepted(body) or not recorded_request(body.get('effect') or {})):
        return
    target = arguments.get('target') or {}
    if not valid_point(target.get('point')):
        return
    for meta, part in zip(observation.get('images', ()), frames):
        if meta['image_ref'] != target.get('image_ref'):
            continue
        selection = {key: meta[key] for key in ('image_ref', 'sha256', 'view', 'mime_type')}
        selection.update(primitive=primitive, point=list(target['point']), revision=revision)
        try:
            write_json(planner.output / 'last_place_selection.json', {
                'active': active, 'plan_version': plan['version'], 'selection': selection,
                'next_camera_sha256': [f['sha256'] for f in after['images']], 'data': part.data})
        except OSError:
            logging.getLogger(__name__).warning('Prior placement evidence could not be saved')
        return


def bind_completion(planner, completed, edited, records):
    plan = planner.plan or {}
    active = plan.get('execution', {}).get('active')
    observation = planner.observation or {}
    if active not in completed or active in edited:
        return
    path = planner.output / 'last_place_selection.json'
    last = read_cached(path)
    if not last or not last.get('selection'):
        return
    selection = last['selection']
    if (active != last['active'] or plan.get('version') != last['plan_version']
            or observation.get('revision') != selection['revision'] + 1
            or [f['sha256'] for f in observation.get('images', ())] != last['next_camera_sha256']):
        return
    photos = planner.output / 'place_photos'
    dest = photos / (selection['sha256'] + '.json')
    try:
        raw = base64.b64decode(last['data'], validate=True)
        if hashlib.sha256(raw).hexdigest() != selection['sha256']:
            return
        photos.mkdir(exist_ok=True)
        if not dest.is_file():
            write_json(dest, {'data': last['data']})
    except (OSError, ValueError):
        logging.getLogger(__name__).warning('Prior placement photo unavailable')
        return
    records[active]['place_selection'] = selection


def related_selection(work, candidates):
    """Require a uniquely longest match of two or more consecutive content words."""
    def tokens(value):
        return [t for t in re.findall(r'[^\W_]+', value.casefold()) if t not in FUNCTION_WORDS]

    query = tokens(work)
    ranked = [(SequenceMatcher(None, query, tokens(c['report']), autojunk=False)
               .find_longest_match().size, c) for c in candidates]
    best = max((n for n, _ in ranked), default=0)
    matches = [c for n, c in ranked if n == best and n >= 2]
    return matches[0] if len(matches) == 1 else None


def grasp_context(planner, arguments, result, mode):
    from mcp import types
    from ..evidence_server import txt

    if mode == 'approach':
        if arguments.get('primitive') == 'navigate_to':
            try:
                from . import approach_memory
                return approach_memory.recall(planner, arguments, json.loads(result.content[0].text))
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning('Earlier approach unavailable: %s', type(exc).__name__)
                return []
        mode = 'photo'
    if arguments.get('primitive') != 'grasp' or type(arguments.get('revision')) is not int:
        return []
    body = json.loads(result.content[0].text)
    if (not accepted(body) or not recorded_request(body.get('effect') or {})
            or (body.get('observation') or {}).get('revision') != arguments['revision'] + 1):
        return []
    plan = planner.plan or {}
    execution = plan.get('execution', {})
    active = next((n for n in plan.get('nodes', ()) if n['id'] == execution.get('active')), None)
    candidates = [{'work_id': key, 'report': record['evidence'], **record['place_selection']}
                  for key, record in execution.get('completed', {}).items() if 'place_selection' in record]
    if not active or not candidates:
        return []
    index = {'earlier_place_selections': candidates, 'use': GUIDANCE}
    if mode in ('photo', 'review') and not body.get('reference_image'):
        candidate = related_selection(active['work'], candidates)
        if candidate:
            path = planner.output / 'place_photos' / (candidate['sha256'] + '.json')
            data = read_cached(path).get('data')
            if isinstance(data, str):
                try:
                    valid = hashlib.sha256(base64.b64decode(data, validate=True)).hexdigest() == candidate['sha256']
                except ValueError:
                    valid = False
                if valid:
                    index['attached_earlier_image_ref'] = candidate['image_ref']
                    extra = [txt(index), types.ImageContent(type='image', mimeType=candidate['mime_type'],
                             data=data, _meta={'codex/imageDetail': 'original'})]
                    if (mode == 'review' and planner.request and body.get('evidence_id')
                            and (planner.observation or {}).get('revision') == arguments['revision'] + 1):
                        from .subagent_review import AccessReview
                        earlier = [
                            {'type': 'input_text', 'text': 'Earlier robot image for the recorded placement selection.'},
                            {'type': 'input_image', 'detail': 'original',
                             'image_url': f"data:{candidate['mime_type']};base64,{data}"},
                        ]
                        advice = AccessReview(planner).advise(body, evidence={
                            'current_work': active['work'], 'earlier_placement_selection': candidate,
                        }, earlier_images=earlier, guidance=DESTINATION_REVIEW, event='destination_review')
                        if advice and (planner.observation or {}).get('revision') == advice['revision']:
                            extra.append(txt({'destination_review': {'status': 'unverified_suggestion', **advice}}))
                    return extra
    return [txt(index)]
