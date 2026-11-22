"""Photos derived from RGB delivered around the robot's own placement requests."""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import tempfile

from PIL import Image, ImageDraw

from .action_evidence import digest, load_rgb, valid_point

PLACEMENTS = {'place_inside', 'place_on_top', 'place_next_to', 'place_under', 'attach', 'hang'}
VIEWS = ('front', 'back', 'left', 'right')
PHOTO_LABEL = 'Earlier placement request. '
HELP = ('Inspecting a current point or requesting an earlier RGB also shows photos from up to two '
        'placement requests preceding that view. On a grasp reply, earlier_placement_views lists all '
        'four camera references after each placement, oldest request first. If the base moved, the '
        'destination may be in another camera.')
GRASP_HELP = 'The same placement photos accompany a grasp reply when available.'


def metadata(frame):
    return {k: frame[k] for k in ('view', 'image_ref', 'sha256')}


def jpeg(image):
    stream = io.BytesIO()
    image.save(stream, format='JPEG', quality=92)
    return stream.getvalue()


def selected_photo(frame, point):
    image = load_rgb(frame)
    x, y = (round(v * (n - 1)) for v, n in zip(point, image.size))
    draw = ImageDraw.Draw(image)
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        draw.line((x+6*dx, y+6*dy, x+17*dx, y+17*dy), fill='#ff4050', width=3)
    return jpeg(image)


def returned_photos(frames):
    canvas = Image.new('RGB', (1024, 1080), '#202124')
    draw = ImageDraw.Draw(canvas)
    for index, view in enumerate(VIEWS):
        x, y = index % 2 * 512, index // 2 * 540
        frame = frames[view]
        draw.text((x+3, y+6), 'Camera '+view+' | '+frame['image_ref'], fill='white')
        image = load_rgb(frame)
        image.thumbnail((512, 512), Image.Resampling.LANCZOS)
        canvas.paste(image, (x+(512-image.width)//2, y+28+(512-image.height)//2))
    return jpeg(canvas)


class PlacementHistory:
    def __init__(self, state_path=None, records=()):
        self.root = Path(state_path).with_suffix('.placement_photos') if state_path else None
        self.records = list(records)
        self.blobs = {}

    def store(self, blob):
        sha = digest(blob)
        if self.root is None:
            self.blobs[sha] = blob
        else:
            self.root.mkdir(parents=True, exist_ok=True)
            target = self.root / (sha + '.jpg')
            if not target.is_file():
                fd, temp = tempfile.mkstemp(dir=self.root)
                try:
                    with os.fdopen(fd, 'wb') as out:
                        out.write(blob)
                    os.replace(temp, target)
                finally:
                    Path(temp).unlink(missing_ok=True)
        return sha

    def record(self, primitive, target, previous, current, revision):
        if primitive not in PLACEMENTS or not target or not valid_point(target.get('point')):
            return
        source = previous.get(target.get('image_ref'))
        by_view = {f['view']: f for f in current}
        if source is None or by_view.keys() != set(VIEWS):
            return
        # Store only after the independently validated post-request camera packet arrived.
        # A moved camera or an advanced revision says nothing about physical release.
        self.records.append(dict(
            primitive=primitive, request_revision=revision, returned_revision=revision+1,
            point=list(target['point']), source=metadata(source), returned=[metadata(by_view[v]) for v in VIEWS],
            marked_sha256=self.store(selected_photo(source, target['point'])),
            panorama_sha256=self.store(returned_photos(by_view))))

    def preceding(self, revision):
        if type(revision) is not int:
            return []
        rows = []
        for record in reversed(self.records):
            if record['returned_revision'] <= revision:
                rows.append(record)
                if len(rows) == 2:
                    break
        return list(reversed(rows))

    def images(self, revision):
        rows, photos = [], []
        for record in self.preceding(revision):
            pair = []
            for key in ('marked_sha256', 'panorama_sha256'):
                sha = record[key]
                # Reject a corrupt persisted index before deriving a cache path.
                if len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
                    break
                try:
                    blob = (self.root/(sha+'.jpg')).read_bytes() if self.root else self.blobs[sha]
                except (KeyError, OSError):
                    break
                if digest(blob) != sha:
                    break
                pair.append(base64.b64encode(blob).decode('ascii'))
            if len(pair) == 2:
                rows.append(record)
                photos.extend(pair)
        return rows, photos
