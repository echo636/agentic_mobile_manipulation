"""Remember the robot's latest observed release for a later control review within the same work."""
from .action_outcome import accepted, recorded_request
import base64
import hashlib

from .action_evidence import RELEASE, valid_point


def active_work(plan):
    key = (plan or {}).get('execution', {}).get('active')
    return next(((key, n['work']) for n in (plan or {}).get('nodes', ()) if n['id'] == key), None)


def camera_frames(observation, parts):
    frames = observation.get('images', [])
    if observation.get('observation_mode') != 'rgb_only' or len(frames) != 4 or len(parts) < 4:
        return {}
    # The MCP packet carries current views first and may have a read-only reference after them.
    cameras = {f['view']: (f, p) for f, p in zip(frames, parts)}
    return cameras if cameras.keys() == {'front','right','back','left'} else {}


class PlacementPhotos:
    def __init__(self):
        self.owner = None
        self.record = None
        self.photos = ()

    def clear(self):
        self.owner = self.record = None
        self.photos = ()

    def observe(self, planner, name, arguments, body, before):
        owner = active_work(planner.plan)
        current = planner.observation or {}
        rev = current.get('revision')
        if (self.owner != owner or body.get('closed') or type(rev) is not int or
                self.record and rev < self.record['reply_revision']):
            self.clear()
        if name != 'act' or arguments.get('primitive') not in RELEASE:
            return
        # Even a failed or unobservable release supersedes evidence about the preceding release.
        self.clear()
        target = arguments.get('target') or {}
        request_rev = arguments.get('revision')
        if (not owner or not before or type(request_rev) is not int or rev != request_rev + 1
                or (body.get('observation') or {}).get('revision') != rev or not accepted(body)
                or not recorded_request(body.get('effect') or {}) or not valid_point(target.get('point'))):
            return
        old, previous_parts = before
        if old.get('revision') != request_rev:
            return
        previous = camera_frames(old, previous_parts)
        view = next((v for v,(m,_) in previous.items() if m['image_ref'] == target.get('image_ref')), None)
        after = camera_frames(current, planner.images)
        if not view or not after:
            return
        shots = [('before', request_rev, *previous[view]), ('after', rev, *after[view])]
        shots.extend(('after', rev, m, part) for v,(m,part) in after.items() if v != view)
        for _,_,meta,part in shots:
            try:
                raw = base64.b64decode(part.data, validate=True)
            except (TypeError, ValueError):
                return
            if part.mimeType != meta.get('mime_type') or hashlib.sha256(raw).hexdigest() != meta.get('sha256'):
                return
        self.owner = owner
        self.photos = shots
        self.record = {
            'work_id': owner[0], 'primitive': arguments['primitive'], 'input_revision': request_rev,
            'reply_revision': rev, 'selected_view': view, 'selected_point': list(target['point']),
            'frames': [{key: m[key] for key in ('view','image_ref','sha256')} for _,_,m,_ in shots],
        }

    def context(self, planner):
        if not self.record or self.owner != active_work(planner.plan):
            return {}, []
        content = []
        for phase, rev, meta, part in self.photos:
            content.extend([
                {'type':'input_text', 'text': f"Earlier robot {meta['view']} RGB immediately {phase} "
                    f"the placement request, revision {rev}, image {meta['image_ref']}."},
                {'type':'input_image', 'image_url':f'data:{part.mimeType};base64,{part.data}', 'detail':'original'},
            ])
        return {'previous_placement_request': self.record}, content
