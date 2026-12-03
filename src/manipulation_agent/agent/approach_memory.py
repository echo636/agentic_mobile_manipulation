"""Recall the approach to a previously reported placement from the robot's RGB."""
from __future__ import annotations

from .action_outcome import accepted, recorded_request
import base64
import io
import json

import numpy as np
from PIL import Image, ImageDraw, ImageOps
from mcp import types

from ..records import write_json
from .action_evidence import valid_point
from .work_place_recall import read_cached, related_selection


def thumbnail(data):
    with Image.open(io.BytesIO(base64.b64decode(data))) as image:
        return image.convert('RGB').resize((72, 72), Image.Resampling.BILINEAR)


def similarity(previous, current):
    """Match stationary surroundings across modest camera turns, excluding the hand area."""
    # Compare the same central region over offsets in the earlier frame. Absolute colour
    # and normalized contrast both matter in rooms with similar layouts.
    old = np.asarray(previous, dtype=np.float32)
    new = np.asarray(current, dtype=np.float32)[8:46, 14:58]
    norm = float(new.std(axis=(0, 1)).mean())
    if norm < 12:
        return 0.
    new_zero = new - new.mean(axis=(0, 1))
    energy = np.sqrt(np.sum(new_zero ** 2))
    best = 0.
    for y in range(2, 16, 2):
        for x in range(0, 29, 2):
            patch = old[y:y+38, x:x+44]
            centered = patch - patch.mean(axis=(0, 1))
            denominator = energy * np.sqrt(np.sum(centered ** 2))
            if denominator > 0:
                correlation = float(np.sum(new_zero * centered) / denominator)
                colour_distance = float(np.abs(patch - new).mean() / 255)
                best = max(best, correlation - colour_distance)
    return best


def matching_view(saved, frames):
    previous = thumbnail(saved)
    ranked = sorted(((similarity(previous, thumbnail(part.data)), frame['image_ref'])
                     for frame, part in frames), reverse=True)
    if len(ranked) >= 2 and ranked[0][0] >= .60 and ranked[0][0] - ranked[1][0] >= .20:
        return ranked[0][1]
    return None


def marked_pair(approach, placement):
    panel = Image.new('RGB', (880, 472), '#202124')
    draw = ImageDraw.Draw(panel)
    for column, (label, item) in enumerate((('Earlier navigation request', approach),
                                            ('Subsequent placement request', placement))):
        with Image.open(io.BytesIO(base64.b64decode(item['data']))) as source:
            picture = ImageOps.contain(source.convert('RGB'), (436, 436))
        x, y = (round(v * (n - 1)) for v, n in zip(item['point'], picture.size))
        ImageDraw.Draw(picture).ellipse((x-8, y-8, x+8, y+8), outline='#ffff00', width=3)
        panel.paste(picture, (column*440 + (440-picture.width)//2, 29))
        draw.text((column*440 + 5, 6), label + '  ' + item['image_ref'], fill='white')
    buf = io.BytesIO()
    panel.save(buf, 'JPEG', quality=90)
    return base64.b64encode(buf.getvalue()).decode('ascii')


def capture(planner, arguments, body, before):
    """Bind consecutive move and place requests within one work item to public camera bytes."""
    primitive = arguments.get('primitive')
    if primitive not in ('navigate_to', 'place_inside', 'place_on_top', 'place_under', 'place_next_to'):
        return
    plan = planner.plan or {}
    owner = plan.get('execution', {}).get('active')
    revision = arguments.get('revision')
    selected = arguments.get('target') or {}
    after = body.get('observation') or {}
    if (not owner or not before or not valid_point(selected.get('point')) or type(revision) is not int
            or before[0].get('revision') != revision or after.get('revision') != revision + 1
            or not accepted(body) or not recorded_request(body.get('effect') or {})):
        return
    frames = zip(before[0]['images'], before[1])
    source = next(((m, p) for m, p in frames if m['image_ref'] == selected.get('image_ref')), None)
    if source is None:
        return
    meta, part = source
    item = dict(image_ref=meta['image_ref'], point=list(selected['point']), data=part.data)
    latest = planner.output / 'prior_approach.json'
    if primitive == 'navigate_to':
        write_json(latest, dict(work=owner, revision=revision, selection=item))
        return
    last = read_cached(latest)
    if last.get('work') == owner and last.get('revision') == revision - 1:
        directory = planner.output / 'place_approaches'
        directory.mkdir(exist_ok=True)
        # The same still image can support several different placements.
        write_json(directory / f'{revision}.json', {
            'work': owner, 'selection_sha256': meta['sha256'], 'point': item['point'],
            'approach': last['selection'], 'panel': marked_pair(last['selection'], item)})


def recall(planner, arguments, body):
    if arguments.get('primitive') != 'navigate_to' or not accepted(body):
        return []
    obs = body.get('observation') or {}
    if obs.get('revision') != (planner.observation or {}).get('revision'):
        return []
    plan = planner.plan or {}
    execution = plan.get('execution', {})
    active = execution.get('active')
    work = next((n['work'] for n in plan.get('nodes', ()) if n['id'] == active), None)
    if not work:
        return []
    candidates = [dict(work_id=k, report=r['evidence'], **r['place_selection'])
                  for k, r in execution.get('completed', {}).items() if 'place_selection' in r]
    candidate = related_selection(work, candidates)
    if not candidate:
        return []
    key = [active, work, candidate['revision']]
    used = planner.output / 'recalled_approaches.json'
    seen = read_cached(used).get('shown', [])
    if key in seen:
        return []
    path = planner.output / 'place_approaches' / (str(candidate['revision']) + '.json')
    record = read_cached(path)
    if (record.get('selection_sha256'), record.get('point'), record.get('work')) != (
            candidate['sha256'], candidate['point'], candidate['work_id']):
        return []
    view = matching_view(record['approach']['data'], zip(obs['images'], planner.images))
    if view is None:
        return []
    note = {'earlier_approach': {'work': candidate['work_id'], 'actor_report': candidate['report'],
            'similar_current_view': view,
            'use': 'Your earlier navigation request led to the view used for the next placement. '
                   'The two yellow points mark those earlier requests. Compare the surroundings, '
                   'including the adjacent current cameras, and choose a point in a current view.'}}
    write_json(used, {'shown': [*seen, key]})
    return [types.TextContent(type='text', text=json.dumps(note)),
            types.ImageContent(type='image', mimeType='image/jpeg', data=record['panel'],
                               _meta={'codex/imageDetail': 'original'})]
