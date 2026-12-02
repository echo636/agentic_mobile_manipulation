"""Memory derived from delivered RGB pixels and the robot's own image selections."""
import base64
from collections import deque
import hashlib
import io
import math

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat

INSPECT_TOOL = {
    'name': 'inspect_target',
    'description': 'Magnify a point you choose in a current RGB image without moving. Coordinates in act always refer to a full current view.',
    'inputSchema': {'type': 'object', 'properties': {
        'revision': {'type': 'integer', 'minimum': 0}, 'image_ref': {'type': 'string'},
        'point': {'type': 'array', 'items': {'type': 'number', 'minimum': 0, 'maximum': 1},
                  'minItems': 2, 'maxItems': 2}},
        'required': ['revision', 'image_ref', 'point'], 'additionalProperties': False},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}

SENSOR_INSTRUCTION = """
A returned action means the request was processed. Use current RGB to judge which object changed, what was released where, and the resulting material state. The hand signal, when available, reports occupancy.
"""
EVIDENCE_INSTRUCTION = """
Ordinary replies show the front, back, left and right camera views. You may magnify a point in any current view with inspect_target or retrieve an earlier robot image by reference. The base can reposition during manipulation.
"""
RELEASE = {'release', 'place_inside', 'place_on_top', 'place_next_to', 'place_under', 'attach', 'hang'}
PROCESS = {'cut', 'wipe', 'sweep', 'spray', 'spread', 'soak', 'vacuum', 'pour', 'scoop', 'fold'}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def valid_point(p):
    return (isinstance(p, (list, tuple)) and len(p) == 2 and
            all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in p))


def crop_at(image, point, side=112):
    w, h = image.size
    x, y = (round(point[0] * (w - 1)), round(point[1] * (h - 1)))
    left = min(max(0, x - side // 2), max(0, w - side))
    top = min(max(0, y - side // 2), max(0, h - side))
    box = (left, top, min(w, left + side), min(h, top + side))
    return image.crop(box), (x, y), box


def png(im):
    out = io.BytesIO()
    im.save(out, format='PNG')
    return out.getvalue()


def load_rgb(frame):
    return Image.open(io.BytesIO(base64.b64decode(frame['data']))).convert('RGB')


def sample(frame, point, primitive, revision):
    rgb = load_rgb(frame)
    crop, pixel, box = crop_at(rgb, point)
    context = rgb.copy()
    context.thumbnail((176, 176), Image.Resampling.LANCZOS)
    return dict(view=frame['view'], image_ref=frame['image_ref'], sha256=frame['sha256'],
                point=list(point), pixel=list(pixel), box=list(box), primitive=primitive, revision=revision,
                context=base64.b64encode(png(context)).decode('ascii'),
                crop=base64.b64encode(png(crop)).decode('ascii'))


def signature(rgb):
    # Luminance of both the scene and the neighbourhood surrounding the selected pixel.
    return list(rgb.convert('L').resize((16, 16), Image.Resampling.BOX).tobytes())


def distance(left, right):
    return sum(abs(a-b) for a, b in zip(left, right)) / len(left)


def similar_action_views(previous, current, selection):
    """Compare delivered pixels, including a small target that disappears in a full-view average."""
    old = {frame['view']: frame for frame in previous.values()}
    if not old or set(old) != {frame['view'] for frame in current}:
        return False

    def similar(left, right, size):
        a = left.convert('L').resize(size, Image.Resampling.BOX)
        b = right.convert('L').resize(size, Image.Resampling.BOX)
        return ImageStat.Stat(ImageChops.difference(a, b)).mean[0] <= 2

    for frame in current:
        before, after = load_rgb(old[frame['view']]), load_rgb(frame)
        if before.size != after.size or not similar(before, after, (32, 32)):
            return False
        if selection and frame['view'] == selection['view']:
            box = tuple(selection['box'])
            old_patch, new_patch = before.crop(box), after.crop(box)
            if not similar(old_patch, new_patch, (24, 24)):
                return False
            # A few changing coloured pixels can be diluted in the mean, even inside a crop.
            delta = ImageChops.difference(old_patch.resize((28, 28), Image.Resampling.BOX),
                                          new_patch.resize((28, 28), Image.Resampling.BOX))
            if max(peak for _, peak in delta.filter(ImageFilter.BoxBlur(1)).getextrema()) > 12:
                return False
    return True


def repeated_access(history):
    if len(history) < 4:
        return False
    a, b, c, d = list(history)[-4:]
    if not (a['primitive'] == c['primitive'] != b['primitive'] == d['primitive']
            and len({v['view'] for v in (a, b, c, d)}) == 1):
        return False
    separation = min(distance(a['scene'], b['scene']), distance(c['scene'], d['scene']))
    pairs = ((a, c), (b, d))
    drift = max(distance(first['scene'], again['scene']) for first, again in pairs)
    if separation < 2 or drift > 8:
        return False
    if all(math.dist(first['point'], again['point']) <= .045 and
           distance(first['area'], again['area']) <= 13 for first, again in pairs):
        return True
    # A large moving panel can be selected at different pixels on each visit.
    # Compare signed changed tiles in camera coordinates. Reject global brightness
    # shifts, changes in a different part of the image, and poor phase separation.
    if drift > separation / 3:
        return False
    def changed_tiles(first, second):
        return {(i, y > x) for i, (x, y) in enumerate(zip(first['scene'], second['scene']))
                if abs(y - x) >= 16}
    first_change = changed_tiles(a, b)
    next_change = changed_tiles(c, d)
    footprint = first_change | next_change
    return (2 <= len(footprint) <= len(a['scene']) * .7 and
            len(first_change & next_change) >= .7 * len(footprint))


def clean_sample(row):
    return {k: v for k, v in row.items() if k not in ('crop','context')}


def append_access_views(panel, frames, point, before_label):
    """Show the selected camera before and after a request, marking only the original point."""
    size, header = 512, 32
    canvas = Image.new('RGB', (2 * size, panel.height + header + size), '#202124')
    canvas.paste(panel, ((canvas.width - panel.width) // 2, 0))
    draw = ImageDraw.Draw(canvas)
    for index, (label, frame) in enumerate(zip((before_label, 'View returned after request'), frames)):
        rgb = load_rgb(frame)
        rgb.thumbnail((size, size), Image.Resampling.LANCZOS)
        left = index * size + (size - rgb.width) // 2
        top = panel.height + header + (size - rgb.height) // 2
        canvas.paste(rgb, (left, top))
        draw.text((index * size + 4, panel.height + 6), label + ' | ' + frame['image_ref'], fill='white')
        if index == 0:
            x = left + round(point[0] * (rgb.width - 1))
            y = top + round(point[1] * (rgb.height - 1))
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                draw.line((x + 4*dx, y + 4*dy, x + 11*dx, y + 11*dy), fill='#ff4050', width=2)
    return canvas, [{k: f[k] for k in ('view','image_ref','sha256')} for f in frames]


class EvidenceMemory:
    def __init__(self, state=None, *, retain_release_selections=False, earlier_close_views=False,
                 immediate_access_views=False):
        state = state or {}
        self.retain_release_selections = retain_release_selections
        self.earlier_close_views = earlier_close_views
        self.immediate_access_views = immediate_access_views
        self.access_before = state.get('access_before') if immediate_access_views else None
        self.grasp = state.get('grasp')
        self.previous_pickup = state.get('previous_pickup') if retain_release_selections else None
        self.unmeasured_release = state.get('unmeasured_release') if retain_release_selections else None
        if not retain_release_selections and state.get('unmeasured_release'):
            self.grasp = None
        self.processed = deque(state.get('processed', []), maxlen=2)
        self.last = state.get('last')
        self.revision = state.get('revision', -1)
        access = state.get('access', [])
        if not earlier_close_views:
            access = [{k: v for k, v in row.items() if k != 'close_views'} for row in access]
        self.access = deque(access, maxlen=13 if earlier_close_views else 8)
        self.occupancy = state.get('occupancy', 'unavailable')
        self.similar_command = state.get('similar_command')
        self.similar_count = state.get('similar_count', 0)

    def state(self):
        saved = dict(grasp=self.grasp, processed=list(self.processed), last=self.last,
                     access=list(self.access), occupancy=self.occupancy, revision=self.revision,
                     similar_command=self.similar_command, similar_count=self.similar_count)
        if self.unmeasured_release:
            saved['unmeasured_release'] = self.unmeasured_release
        if self.previous_pickup:
            saved['previous_pickup'] = self.previous_pickup
        if self.access_before:
            saved['access_before'] = self.access_before
        return saved

    def observation(self, hand):
        self.occupancy = hand
        if hand == 'empty':
            self.grasp = None
            self.unmeasured_release = None
            self.previous_pickup = None

    def action(self, primitive, target, previous, current, revision, hand):
        src = previous.get((target or {}).get('image_ref'))
        row = None
        if src and valid_point(target.get('point')):
            row = sample(src, target['point'], primitive, revision)
        # Appearance is useful for recovering the pickup selection. Material changes
        # can succeed repeatedly while leaving almost the entire image unchanged.
        compare = primitive == 'grasp' or (primitive in RELEASE and not self.retain_release_selections)
        similar = hand == 'unavailable' and compare and similar_action_views(previous, current, row)
        if primitive == 'grasp' and similar:
            self.similar_count = self.similar_count + 1 if self.similar_command == primitive else 1
            self.similar_command = primitive
        else:
            self.similar_command, self.similar_count = None, 0
        if (primitive == 'grasp' and row and hand != 'empty' and self.occupancy != 'holding'
                and (hand == 'holding' or not self.grasp or self.unmeasured_release or not similar)):
            # A newer selection alone cannot establish that the gripper changed contents.
            if self.retain_release_selections and hand == 'unavailable' and self.grasp:
                self.previous_pickup = {'selection': self.grasp, 'release': self.unmeasured_release}
            else:
                self.previous_pickup = None
            self.grasp = row
            self.unmeasured_release = None
        if self.grasp and hand == 'unavailable' and primitive in RELEASE:
            if self.retain_release_selections:
                self.unmeasured_release = dict(primitive=primitive, revision=revision, selection=row)
                self.previous_pickup = None
            elif not similar:
                self.grasp = None
        self.observation(hand)
        if row and primitive in PROCESS:
            self.processed.append(row)
        self.revision = revision
        self.last = row
        self.access_before = None
        if self.earlier_close_views:
            while self.access and revision - self.access[0]['revision'] > 12:
                self.access.popleft()
        if row and primitive in {'open', 'close'}:
            rgb = load_rgb(src)
            area, _, _ = crop_at(rgb, row['point'], side=256)
            entry = dict(primitive=primitive, view=row['view'], point=row['point'],
                         revision=revision, scene=signature(rgb), area=signature(area), selection=row)
            if self.immediate_access_views:
                after = next(f for f in current if f['view'] == src['view'])
                self.access_before = {
                    'frame': {k: src[k] for k in ('view', 'image_ref', 'sha256', 'data')},
                    'returned_ref': after['image_ref'], 'returned_sha256': after['sha256']}
            if self.earlier_close_views and primitive == 'close':
                after = next(f for f in current if f['view'] == src['view'])
                entry['close_views'] = [{k: f[k] for k in ('view','image_ref','sha256','data')} for f in (src, after)]
            self.access.append(entry)

    def panel(self, current, inspection=None, *, draw_image=True, jpeg=False):
        rows = []
        def add(role, row):
            if row and not any(row['image_ref'] == r['image_ref'] and row['point'] == r['point'] for _, r in rows):
                rows.append((role, row))
        add('Your inspection point', inspection)
        between = None
        if self.previous_pickup and self.occupancy == 'unavailable':
            add('Previous pickup request', self.previous_pickup['selection'])
            between = self.previous_pickup['release']
            if between:
                add('Release between pickups', between['selection'])
        add('Earlier grasp request' if self.occupancy == 'unavailable' or self.unmeasured_release else 'Grasp selection', self.grasp)
        if self.last and self.last['primitive'] not in PROCESS:
            add('Last ' + self.last['primitive'] + ' selection', self.last)
        if self.unmeasured_release:
            add('Earlier release target', self.unmeasured_release['selection'])
        access = list(self.access)
        current_access = bool(self.last and self.last['primitive'] in {'open', 'close'} and access)
        recent = [r for r in access if self.revision - r['revision'] < 8] if current_access else []
        cycling = (len(recent) >= 4 and recent[-1]['revision'] - recent[-4]['revision'] == 3
                   and repeated_access(recent))
        repeated = []
        if cycling:
            # The last opposite command began in the phase the current command tried to restore.
            add('Earlier access selection', recent[-2].get('selection'))
        elif recent:
            last = recent[-1]
            repeated = [r for r in recent if r.get('selection') and r['primitive'] == last['primitive']
                        and r['view'] == last['view'] and distance(r['scene'], last['scene']) <= 4]
            if len(repeated) >= 3:
                add('Earlier access selection', repeated[0].get('selection'))
        for row in reversed(self.processed):
            if self.revision - row['revision'] <= 3:
                add('Prior ' + row['primitive'] + ' selection', row)
        if not rows:
            return {}, None
        by_view = {frame['view']: frame for frame in current.values()}
        descriptors = [dict(label=role, original=clean_sample(row),
                            current={key: by_view[row['view']][key] for key in ('image_ref', 'sha256', 'view')})
                       for role, row in rows]
        panel = self._draw_rows(rows, by_view) if draw_image else None
        comparison = None
        if draw_image and self.earlier_close_views and (cycling or len(repeated) >= 3):
            earlier = next((entry for entry in access if entry.get('close_views')
                            and 0 < self.revision - entry['revision'] <= 12), None)
            if earlier:
                panel, frames = append_access_views(panel, earlier['close_views'], earlier['point'],
                                                   'Before earlier close request')
                comparison = dict(revision=earlier['revision'], point=earlier['point'], frames=frames,
                    interpretation='Earlier close request in the preceding twelve steps. Compare the fixture and viewpoint with the current images.')
        immediate = None
        if draw_image and self.access_before and current_access:
            request = self.last
            after = by_view[request['view']]
            if (after['image_ref'] == self.access_before['returned_ref'] and
                    after['sha256'] == self.access_before['returned_sha256']):
                frames = (self.access_before['frame'], after)
                panel, frames_meta = append_access_views(panel, frames, request['point'],
                                                        'Before your ' + request['primitive'] + ' request')
                immediate = dict(revision=request['revision'], primitive=request['primitive'],
                                 point=request['point'], frames=frames_meta)
        info = dict(rows=descriptors)
        data = None
        if draw_image:
            if jpeg:
                stream = io.BytesIO()
                panel.save(stream, 'JPEG', quality=92, subsampling=0)
                data = stream.getvalue()
                info['mime_type'] = 'image/jpeg'
            else:
                data = png(panel)
            info.update(sha256=digest(data), interpretation='Marks identify your original selection. The right column shows the current camera view. Choose action coordinates in the current full-size images.')
        if comparison:
            info['earlier_close_comparison'] = comparison
        if immediate:
            info['latest_access_comparison'] = immediate
        if between:
            info['release_between_pickups'] = {k: between[k] for k in ('primitive', 'revision')}
        if self.unmeasured_release:
            info['unmeasured_release'] = dict(
                primitive=self.unmeasured_release['primitive'], revision=self.unmeasured_release['revision'],
                message='The pickup image records an earlier request. Hand occupancy was unmeasured after the release request.')
        if self.similar_command == 'grasp' and self.similar_count >= 2:
            info['repeated_similar_images'] = dict(command=self.similar_command, count=self.similar_count,
                message='You made consecutive grasp requests with similar before and after images. Hand occupancy is unmeasured. Compare the earlier pickup selection with the current views before choosing your next action.')
        if cycling:
            info['repeated_access'] = dict(revisions=[r['revision'] for r in recent[-4:]],
                message='Your alternating access commands have revisited similar views twice. Compare the visible changes and the locations you tried. What changed toward the goal? Inspect from another view or revise the plan if more evidence is needed.')
        elif len(repeated) >= 3:
            info['recent_access_requests'] = dict(command=repeated[-1]['primitive'], view=repeated[-1]['view'],
                selections=[{'revision': r['revision'], 'image_ref': r['selection']['image_ref'], 'point': r['point']}
                            for r in repeated],
                message='These requests used the same command from similar camera views. Compare your earlier selections and the visible effects before choosing the next action.')
        return info, data

    @staticmethod
    def _draw_rows(rows, by_view):
        thumb, header = 176, 28
        panel = Image.new('RGB', (thumb * 3, (thumb + header) * len(rows)), '#202124')
        draw = ImageDraw.Draw(panel)
        current_thumbnails = {}
        for i, (role, row) in enumerate(rows):
            ref = by_view[row['view']]
            if row['view'] not in current_thumbnails:
                overview = load_rgb(ref)
                overview.thumbnail((thumb, thumb), Image.Resampling.LANCZOS)
                current_thumbnails[row['view']] = overview
            overview = current_thumbnails[row['view']]
            past = Image.open(io.BytesIO(base64.b64decode(row['crop']))).convert('RGB')
            y = i * (thumb + header)
            draw.text((3, y+2), 'Original view', fill='white')
            if row.get('context'):
                context = Image.open(io.BytesIO(base64.b64decode(row['context']))).convert('RGB')
                ox, oy = (thumb-context.width)//2, y+header+(thumb-context.height)//2
                panel.paste(context, (ox, oy))
                x = ox+round(row['point'][0]*(context.width-1))
                cy = oy+round(row['point'][1]*(context.height-1))
                draw.ellipse((x-5,cy-5,x+5,cy+5), outline='#ff4050', width=2)
            draw.text((thumb+3, y+2), role, fill='white')
            draw.text((3, y+14), row['image_ref'], fill='white')
            draw.text((thumb+3, y+14), 'Selected patch', fill='white')
            draw.text((2*thumb+3, y+2), 'Current full view', fill='white')
            draw.text((2*thumb+3, y+14), ref['image_ref'], fill='white')
            panel.paste(past.resize((thumb, thumb), Image.Resampling.NEAREST), (thumb, y+header))
            x = thumb + (row['pixel'][0]-row['box'][0]+.5) * thumb/past.width
            cy = y+header + (row['pixel'][1]-row['box'][1]+.5) * thumb/past.height
            for dx, dy in ((0,1), (0,-1), (1,0), (-1,0)):
                draw.line((x+dx*8, cy+dy*8, x+dx*13, cy+dy*13), fill='#ff4050', width=2)
            panel.paste(overview, (2*thumb + (thumb-overview.width)//2, y+header + (thumb-overview.height)//2))
        return panel

