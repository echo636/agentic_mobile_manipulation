"""Carry the robot's pre-close RGB from preparation to a scheduled inspection."""
from .action_outcome import accepted, recorded_request
import fcntl
import hashlib
import json
import logging

from ..records import write_json
from .placement_photos import camera_frames
from .work_place_recall import read_cached
from .work_revisits import _ancestors, _work_descriptions


def _path(planner, row):
    descriptions = _work_descriptions(planner.plan)
    work = [(row[key], descriptions.get(row[key])) for key in ('start', 'check')]
    key = hashlib.sha256(json.dumps(work).encode()).hexdigest()
    return planner.output / ('revisit-photo-' + key + '.json')


def remember_close(planner, arguments, body, before):
    plan = planner.plan or {}
    revision = arguments.get('revision')
    if (not before or not plan.get('revisits') or not accepted(body)
            or type(revision) is not int or before[0].get('revision') != revision
            or (body.get('observation') or {}).get('revision') != revision + 1
            or not recorded_request(body.get('effect') or {})):
        return
    selected = (arguments.get('target') or {}).get('image_ref')
    image = next(((meta, part) for meta, part in camera_frames(*before).values()
                  if meta['image_ref'] == selected), None)
    if image is None:
        return
    active = plan.get('execution', {}).get('active')
    parents = {node['id']: node['after'] for node in plan['nodes']}
    meta, part = image
    for row in plan['revisits']:
        if row.get('handoff_request') or row['start'] not in parents or active not in _ancestors(row['start'], parents):
            continue
        path = _path(planner, row)
        try:
            with path.with_suffix('.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if read_cached(path).get('revision', -1) < revision:
                    image_ref = {k: meta[k] for k in ('view', 'image_ref', 'mime_type', 'sha256')}
                    write_json(path, dict(revision=revision, work=active, image=image_ref, data=part.data))
        except OSError:
            logging.getLogger(__name__).warning('Earlier close-request RGB could not be saved')


def inspection(planner, arguments, body, mode, *, tool='act'):
    """Recall the preparation view at an opening and, optionally, during follow-up inspection."""
    from mcp import types
    from ..evidence_server import txt
    from .work_evidence import _review

    plan = planner.plan or {}
    active = plan.get('execution', {}).get('active')
    revision = (body.get('observation') or {}).get('revision')
    if not accepted(body) or type(revision) is not int:
        return []
    opened = (tool == 'act' and arguments.get('primitive') == 'open' and arguments.get('revision') == revision - 1
              and recorded_request(body.get('effect') or {}))
    inspected = tool == 'inspect_target' and mode == 'review-followup' and arguments.get('revision') == revision
    if not (opened or inspected):
        return []
    rows = [row for row in plan.get('revisits', ()) if active in (row['start'], row['check'])
            and row.get('handoff_request')]
    if len(rows) != 1:
        return []
    row, = rows
    start = row['handoff_request'].get('revision')
    path = _path(planner, row)
    if type(start) is not int or start >= revision or not path.is_file():
        return []
    try:
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            photo = read_cached(path)
            if not photo or photo['revision'] >= start or not photo.get('data'):
                return []
            first = photo.get('first_open')
            current = {'request': start, 'revision': revision}
            if not first:
                if not opened:
                    return []
                first = current
                photo['first_open'] = current
                write_json(path, photo)
            if first != current and (mode != 'review-followup' or first['request'] != start
                                     or revision < first['revision']):
                return []
    except OSError:
        logging.getLogger(__name__).warning('Earlier close-request RGB is unavailable')
        return []
    image = photo['image']
    label = dict(image_ref=image['image_ref'], view=image['view'], work=photo['work'],
                 basis='The view used for your earlier close request during this work. The camera may have moved.')
    parts = [txt({'earlier_close_view': label})]
    attached = (body.get('reference_image') or {}).get('image', {})
    if attached.get('sha256') != image['sha256']:
        parts.append(types.ImageContent(type='image', mimeType=image['mime_type'], data=photo['data'],
                                       _meta={'codex/imageDetail': 'original'}))
    if opened and first == current and mode in ('review', 'review-followup'):
        comparison = dict(before_close_revision=photo['revision'], after_open_revision=revision,
                          earlier_close_view=label, start_request=row['handoff_request'],
                          planned_observation=row['inspection_evidence'])
        opinion = _review(planner, row['check'], revision, 'The requested state change has occurred.',
                          comparison, earlier_photo=photo)
        if opinion['ok']:
            parts.append(txt({'planner_revisit_opinion': opinion}))
    return parts
