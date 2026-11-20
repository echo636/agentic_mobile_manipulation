"""Ask for one observation suggestion when several navigation attempts keep yielding similar RGB."""
import base64
import fcntl
import io
import json

from PIL import Image, ImageOps

from ..records import write_json
from .action_evidence import distance, signature
from .subagent_review import AccessReview


VIEWS = ('front', 'right', 'back', 'left')
GUIDANCE = """Review the actor's recent navigation attempts against its selected work. The four camera views have remained similar across several requests. Compare the earlier and current images. Explain a visible cue that distinguishes plausible interpretations and propose a feasible observation or action that would test one. Say how the result would change the next decision. Treat the actor's description of its location and intended destination as hypotheses. You have the same robot observations as the actor and cannot move it or edit its plan."""


class NavigationReview:
    def __init__(self, planner):
        self.planner = planner
        self.path = planner.output / 'navigation_review_state.json'

    def sample(self, observation):
        frames = observation['images']
        if len(frames) != 4 or {f['view'] for f in frames} != set(VIEWS):
            return None
        delivered = {f['image_ref']: part for (f, _), part in
                     zip(self.planner.labeled_frames, self.planner.images)}
        signatures = {}
        strip = Image.new('RGB', (4 * 160, 160))
        for f in frames:
            part = delivered.get(f['image_ref'])
            if part is None:
                return None
            with Image.open(io.BytesIO(base64.b64decode(part.data))) as image:
                signatures[f['view']] = signature(image)
                thumb = ImageOps.contain(image.convert('RGB'), (160, 160))
            x = 160 * VIEWS.index(f['view']) + (160 - thumb.width) // 2
            strip.paste(thumb, (x, (160 - thumb.height) // 2))
        buffer = io.BytesIO()
        strip.save(buffer, 'JPEG', quality=85)
        return {'signatures': signatures, 'strip': base64.b64encode(buffer.getvalue()).decode(),
                'images': [f['sha256'] for v in VIEWS for f in frames if f['view'] == v]}

    def claim(self, name, args, body):
        observation = body.get('observation') or {}
        revision = observation.get('revision')
        if (body.get('ok') is not True or not body.get('evidence_id') or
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
        first, anchor = claim
        earlier = [{'type': 'input_text', 'text':
                    f'Earlier robot RGB after navigation, revision {first}. Left to right: front, right, back, left.'},
                   {'type': 'input_image', 'image_url': 'data:image/jpeg;base64,' + anchor['strip'],
                    'detail': 'original'}]
        return AccessReview(self.planner).advise(
            body, evidence={'similar_navigation_revisions': list(range(first, first + 4)),
                            'earlier_rgb_sha256': anchor['images']},
            earlier_images=earlier, guidance=GUIDANCE, event='navigation_review')
