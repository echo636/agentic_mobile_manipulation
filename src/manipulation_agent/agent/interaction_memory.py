"""Recall the public image and selection *before* a manipulation.

Names originate with the actor. A name match is a search key, never an object
identity. No coordinates outside the displayed images enter this index.
"""
from __future__ import annotations

import io
import json
import logging
from pathlib import Path

from PIL import Image, ImageDraw

from ..records import write_json
from .action_evidence import crop_at, valid_point

GUIDANCE = (
    'recall_interaction retrieves pre-action RGB with your original click and neighboring views '
    'by action revision or label at zero robot time. An earlier selection may also accompany a '
    'repeated grasp label or a requested reference. These panels are historical, not action images. '
    'Labels are your own guesses. A matching label does not establish identity.'
)
TOOL = {
    'name': 'recall_interaction',
    'description': ('Review an earlier operation and where you pointed before it. Provide its returned '
                    'revision or your label (earliest exact match). Without arguments, list the index. '
                    'A remembered selection is not a verified object or location.'),
    'inputSchema': {
        'type': 'object', 'properties': {
            'revision': {'type': 'integer', 'minimum': 1},
            'label': {'type': 'string', 'minLength': 1},
        }, 'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}
VIEWS = ('front', 'right', 'back', 'left')
LOG = logging.getLogger(__name__)


def _key(value):
    return ' '.join(value.casefold().split()) if isinstance(value, str) else ''


def _panel(row, read_image):
    """Two full neighbors flank the view conceptually, not a geometric panorama."""
    view = row['view']
    index = VIEWS.index(view)
    point = row['point']
    before = row['before_revision']

    def rgb(direction):
        with Image.open(io.BytesIO(read_image(row['views'][direction]))) as img:
            return img.convert('RGB')

    original = rgb(view)
    patch, (x, y), (left, top, _, _) = crop_at(original, point, side=max(1, min(original.size) // 4))
    side, header = 432, 28
    canvas = Image.new('RGB', (side * 2, (side + header) * 2), '#161d27')
    pen = ImageDraw.Draw(canvas)
    for i, direction in enumerate((view, view, VIEWS[(index - 1) % 4], VIEWS[(index + 1) % 4])):
        x0, y0 = (i % 2) * side, (i // 2) * (side + header)
        title = ('Selected', 'Detail', 'Adjacent', 'Adjacent')[i]
        pen.text((x0 + 8, y0 + 7), f'BEFORE | rev {before} | {title} | {direction}', fill='#ffffff')
        if direction not in row['views']:
            continue
        img = original if i == 0 else patch if i == 1 else rgb(direction)
        scale = (side - 6) / max(img.size)
        tile = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                          Image.Resampling.LANCZOS)
        u, v = (side - tile.width) // 2, (side - tile.height) // 2
        if i < 2:
            # Draw on the tile, clipping at the image boundary even for corner clicks.
            px = round((x - (left if i else 0)) * (tile.width - 1) / max(1, img.width - 1))
            py = round((y - (top if i else 0)) * (tile.height - 1) / max(1, img.height - 1))
            brush = ImageDraw.Draw(tile)
            for radius, color, width in ((13, '#121212', 5), (12, '#ffe66d', 3)):
                brush.ellipse((px-radius, py-radius, px+radius, py+radius), outline=color, width=width)
        canvas.paste(tile, (x0 + u, y0 + header + v))
    out = io.BytesIO()
    canvas.save(out, format='JPEG', quality=90)
    return out.getvalue()


class InteractionMemory:
    def __init__(self, path: Path, read_image):
        self.path = path
        self.read_image = read_image
        self.rows = []
        if path.exists():
            try:
                data = json.loads(path.read_text())
                if data.get('version') == 1 and isinstance(data.get('rows'), list):
                    self.rows = data['rows']
            except (OSError, ValueError, AttributeError):
                LOG.warning('Cannot load the optional interaction index')

    def _selection(self, gallery, args, body):
        rev = args.get('revision')
        after = (body.get('observation') or {}).get('revision')
        target = args.get('target')
        primitive = args.get('primitive')
        if (type(rev) is not int or type(after) is not int or after != rev + 1
                or body.get('ok') is not True or body.get('error') or body.get('outcome') == 'failed'
                or not isinstance(primitive, str) or primitive in {'navigate_to', 'return_to', 'wait', 'look'}
                or not isinstance(target, dict) or not valid_point(target.get('point')) or not gallery.records):
            return None
        effect = body.get('effect') or {}
        if (effect.get('primitive', primitive) != primitive or effect.get('status') in {'failed', 'incomplete'}
                or (effect.get('local_adjustment') or {}).get('operation_committed') is False):
            return None
        if primitive == 'grasp' and (body.get('hand') or {}).get('state') == 'empty':
            return None
        ref = target.get('image_ref')
        if not isinstance(ref, str) or ref not in gallery.latest_refs:
            return None
        rec = gallery.records[-1]
        meta = gallery.known_refs.get(ref, {})
        view = meta.get('view')
        views = {k: v for k, v in rec['images'].items()
                 if k in VIEWS and v in gallery.latest_refs and gallery.known_refs.get(v, {}).get('revision') == rev}
        if (rec.get('revision') != rev or view not in VIEWS or views.get(view) != ref
                or (self.rows and self.rows[-1]['revision'] >= after)):
            return None
        result = dict(revision=after, before_revision=rev, primitive=primitive, image_ref=ref,
                      view=view, point=list(target['point']), views=views)
        for key in ('item_label', 'target_label'):
            value = args.get(key)
            if _key(value) and len(value) <= 40:
                result[key] = value.strip()
        return result

    @staticmethod
    def _entry(row):
        return {k: row[k] for k in ('revision', 'primitive', 'item_label', 'target_label', 'image_ref') if k in row}

    def _recall(self, row, reason):
        info = dict(reason=reason, historical=True, selection=row, labels_are_actor_supplied=True)
        try:
            data = _panel(row, self.read_image)
        except (OSError, ValueError, KeyError, TypeError, Image.DecompressionBombError):
            info['panel_available'] = False
            return info, []
        caption = (f"Historical selection before {row['primitive']} at action revision {row['revision']}. "
                   "Ring marks your click. Use current camera images for actions.")
        return info, [(caption, data)]

    def observe(self, name, args, body, gallery):
        """Called before the gallery advances. The motor has already returned."""
        if name == 'initialize' and (ref := args.get('reference_image_ref')):
            frame = (body.get('reference_image') or {}).get('image') or {}
            if frame.get('image_ref') == ref and body.get('initialized') is True:
                for row in self.rows:
                    if row['image_ref'] == ref:
                        return self._recall(row, 'selected_in_requested_reference')
        if name == 'act' and (row := self._selection(gallery, args, body)) is not None:
            self.rows.append(row)
            write_json(self.path, {'version': 1, 'rows': self.rows})
            if row['primitive'] == 'grasp' and (label := _key(row.get('item_label'))):
                for prior in self.rows[:-1]:
                    if prior['primitive'] == 'grasp' and _key(prior.get('item_label')) == label:
                        return self._recall(prior, 'earliest_same_grasp_label')
        return None, []

    def query(self, *, revision=None, label=None):
        matches = [r for r in self.rows if (revision is None or revision == r['revision'])
                   and (label is None or (_key(label) and _key(label) in
                         (_key(r.get('item_label')), _key(r.get('target_label')))))]
        body = dict(ok=True, index=[self._entry(r) for r in matches], labels_are_actor_supplied=True)
        if not matches or (revision is None and label is None):
            return body, []
        record, images = self._recall(matches[0], 'requested_interaction')
        body['interaction_history'] = record
        return body, images
