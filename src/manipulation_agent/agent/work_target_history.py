"""Recall the first public target of a repeated operation when its DAG work is replanned."""
from .action_outcome import accepted, recorded_request
import base64
import fcntl
import hashlib
import io
import json
import logging

from PIL import Image, ImageDraw, ImageOps

from ..records import write_json
from .action_evidence import crop_at, valid_point
from .placement_photos import active_work, camera_frames


def first_request_photo(source, point, returned):
    """Mark only the pre-action image. The robot may have moved before the four returns."""
    canvas = Image.new('RGB', (3 * 408, 2 * 442), '#202124')
    draw = ImageDraw.Draw(canvas)

    def panel(index, title, image):
        x, y = index % 3 * 408, index // 3 * 442
        draw.text((x + 4, y + 5), title, fill='white')
        thumb = ImageOps.contain(image, (408, 408))
        canvas.paste(thumb, (x + (408 - thumb.width) // 2, y + 27))

    def rgb(part):
        with Image.open(io.BytesIO(base64.b64decode(part.data))) as image:
            return image.convert('RGB')

    meta, part = source
    before = rgb(part)
    patch, (x, y), _ = crop_at(before, point, side=224)
    ImageDraw.Draw(before).ellipse((x - 13, y - 13, x + 13, y + 13), outline='#00ffff', width=3)
    panel(0, 'First request | ' + meta['image_ref'], before)
    panel(1, 'Original pixels around the selected point', patch)
    for index, view in enumerate(('front', 'right', 'back', 'left'), 2):
        frame, image = returned[view]
        panel(index, 'Returned | ' + frame['image_ref'], rgb(image))
    buf = io.BytesIO()
    canvas.save(buf, 'JPEG', quality=91)
    return base64.b64encode(buf.getvalue()).decode('ascii')


class WorkTargetHistory:
    def __init__(self, output):
        self.root = output / 'work_target_history'

    def _folder(self, owner):
        return self.root / hashlib.sha256(json.dumps(owner).encode()).hexdigest()

    def observe(self, planner, arguments, body, before):
        owner = active_work(planner.plan)
        rev = arguments.get('revision')
        primitive = arguments.get('primitive')
        target = arguments.get('target') or {}
        after = body.get('observation') or {}
        effect = body.get('effect') or {}
        if (not owner or not before or not accepted(body) or not primitive
                or effect.get('primitive') != primitive or not recorded_request(effect)
                or not valid_point(target.get('point')) or type(rev) is not int
                or before[0].get('revision') != rev or after.get('revision') != rev + 1):
            return
        previous = camera_frames(*before)
        source = next((f for f in previous.values() if f[0]['image_ref'] == target.get('image_ref')), None)
        returned = camera_frames(after, planner.images)
        if source is None or not returned:
            return
        folder = self._folder(owner)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / 'state.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                path = folder / 'state.json'
                state = json.loads(path.read_bytes()) if path.exists() else {'groups': {}, 'revision': -1}
                if rev <= state['revision']:
                    return
                group = state['groups'].get(primitive)
                if group is None:
                    # The input revision is episode-local and can safely name a file.
                    write_json(folder / f'{rev}.json', {
                        'data': first_request_photo(source, target['point'], returned),
                        'first_image_ref': target['image_ref'], 'first_point': target['point'],
                        'returned_refs': {v: m['image_ref'] for v, (m, _) in returned.items()}})
                    group = state['groups'][primitive] = {'first': rev, 'count': 0}
                group['count'] += 1
                state.update(revision=rev, latest=primitive)
                write_json(path, state)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning('First work target unavailable: %s', type(exc).__name__)

    def for_consultation(self, planner):
        owner = active_work(planner.plan)
        if not owner:
            return None, []
        folder = self._folder(owner)
        try:
            state = json.loads((folder / 'state.json').read_bytes())
            primitive = state['latest']
            group = state['groups'][primitive]
            if group['count'] < 2:
                return None, []
            photo = json.loads((folder / f"{group['first']}.json").read_bytes())
        except (OSError, ValueError, KeyError):
            return None, []
        data = photo.pop('data')
        evidence = {'work': owner[0], 'primitive': primitive, 'requests': group['count'],
                    'first_request_revision': group['first'], 'latest_request_revision': state['revision'], **photo}
        label = (f"First {primitive} request during this work. The point marks the earlier selection. "
                 "The four return views were taken after that request, possibly from a different pose. "
                 "Compare visible landmarks and effects with the current robot views when assessing "
                 "how many distinct targets were involved and what remains.")
        return evidence, [{'type': 'input_text', 'text': label},
                          {'type': 'input_image', 'detail': 'original', 'image_url': 'data:image/jpeg;base64,' + data}]
