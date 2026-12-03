"""Present previously observed open views to the existing DAG advisor on a repeated access sequence."""
from .action_outcome import accepted
from collections import OrderedDict

from .subagent_review import AccessReview

GUIDANCE = (
    "The robot has alternated opening and closing while trying to complete its selected work. "
    "Each earlier opening is represented by its four simultaneous robot views. The robot may have turned. Describe the visible contents, destination, "
    "or landmarks beyond the opening in each view, and which differences matter for the current goal. "
    "Use the current camera views to propose one feasible next action and what the robot should see. "
    "Keep uncertain identities tentative. The actor chooses its next action."
)

class AccessPhotos:
    def __init__(self):
        self.history = OrderedDict()
        self.last_review = -1

    def observe(self, name, args, body, frames):
        observation = body.get('observation') or {}
        revision = observation.get('revision')
        if (name != 'act' or type(revision) is not int or args.get('revision') != revision - 1
                or not accepted(body)):
            return None
        if args.get('primitive') == 'open':
            snapshot = tuple((m['view'], m['image_ref'], m['sha256'], im) for m, im in frames)
            if {view for view, _, _, _ in snapshot} != {'front', 'back', 'left', 'right'} or len(snapshot) != 4:
                return None
            for _, ref, _, _ in snapshot:
                self.history[ref] = snapshot
                self.history.move_to_end(ref)
            while len(self.history) > 96:
                self.history.popitem(last=False)
            return None
        if args.get('primitive') != 'close' or revision <= self.last_review:
            return None
        summary = (body.get('visual_history') or {}).get('recent_requests') or {}
        examples = summary.get('examples') or []
        if len(examples) != 2 or any(r.get('action') != 'open' for r in examples):
            return None
        refs = [r.get('returned_image_ref') for r in examples]
        if refs[0] == refs[1] or any(ref not in self.history for ref in refs):
            return None
        self.last_review = revision
        evidence = {'open_close_summary': summary['observation'], 'earlier_open_observations': []}
        earlier = []
        for event, ref in enumerate(refs, start=1):
            observation = []
            for view, image_ref, sha, photo in self.history[ref]:
                observation.append({'image_ref': image_ref, 'view': view, 'sha256': sha})
                earlier.extend([
                    {'type': 'input_text', 'text': f'After historical open request {event}, {view} camera: {image_ref}.'},
                    {'type': 'input_image', 'image_url': f'data:{photo.mimeType};base64,{photo.data}', 'detail': 'original'},
                ])
            evidence['earlier_open_observations'].append(observation)
        return evidence, earlier

    def advise(self, planner, body, comparison):
        evidence, earlier = comparison
        return AccessReview(planner).advise(body, evidence=evidence, earlier_images=earlier,
                                           guidance=GUIDANCE, event='access_photo_review')
