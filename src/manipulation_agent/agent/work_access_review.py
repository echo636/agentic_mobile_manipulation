"""Compare openings in the same uninterrupted sequence of access attempts."""
from collections import deque

from .action_outcome import accepted
from .placement_photos import active_work, camera_frames
from .subagent_review import AccessReview, reviewed_command

GUIDANCE = (
    "Review the evidence for the currently selected work. Describe what is visible at each time, "
    "using landmarks to distinguish similar targets and locations within them. Account for actions "
    "between the observations. Identify what can be verified, what remains unresolved, and one "
    "feasible next action that would resolve it. Keep the review brief. When the suggested action "
    "selects a point, identify the current camera image_ref and normalized [x,y] on the specific "
    "visible part to select. If that part is out of view, say what would bring it into view."
)
FIELDS = ('earlier', 'current', 'uncertainty', 'suggested_action')
SCHEMA = {'type': 'object', 'additionalProperties': False,
          'properties': {k: {'type': 'string'} for k in FIELDS}, 'required': list(FIELDS)}


class WorkAccessReview:
    def __init__(self):
        self.work = None
        self.last_revision = None
        self.reset()

    def reset(self):
        self.first = None
        self.commands = deque(maxlen=40)
        self.command_count = 0
        self.opened = False
        self.closed_passes = 0
        self.reviewed = False

    def observe(self, planner, name, args, body):
        if name not in ('act', 'look'):
            return None
        work = active_work(planner.plan)
        observation = body.get('observation') or {}
        revision = observation.get('revision')
        if type(revision) is not int or args.get('revision') != revision - 1:
            return None
        if self.last_revision is not None and revision <= self.last_revision:
            return None
        if self.work != work or self.last_revision != revision - 1:
            self.reset()
        self.work, self.last_revision = work, revision
        if not work or self.reviewed:
            return None
        action = args.get('primitive') if name == 'act' else 'look'
        if action not in ('open', 'close', 'look'):
            # Later passes start a new comparison. A broad DAG node can span several rooms.
            self.reset()
            return None
        if self.first is not None:
            self.commands.append(reviewed_command(name, args, body))
            self.command_count += 1
        if action == 'look' or not accepted(body) or (body.get('effect') or {}).get('status') == 'not_executed':
            return None
        if action == 'close':
            self.closed_passes += int(self.opened)
            self.opened = False
            return None
        frames = camera_frames(observation, planner.images)
        if not frames or not body.get('evidence_id'):
            return None
        self.opened = True
        if self.first is None:
            self.first = revision, frames
            return None
        if self.closed_passes < 2:
            return None
        self.reviewed = True
        first_revision, first_frames = self.first
        content = []
        for meta, photo in first_frames.values():
            content.extend([
                {'type': 'input_text', 'text': f"Earlier {meta['view']} camera after an open request: {meta['image_ref']}."},
                {'type': 'input_image', 'image_url': f'data:{photo.mimeType};base64,{photo.data}', 'detail': 'original'},
            ])
        return {'selected_work': work, 'earlier_revision': first_revision,
                'intervening_requests': list(self.commands),
                'older_intervening_requests_omitted': self.command_count - len(self.commands)}, content

    def advise(self, planner, body, comparison):
        evidence, content = comparison
        opinion = AccessReview(planner).advise(body, evidence=evidence, earlier_images=content,
            guidance=GUIDANCE, schema=SCHEMA, event='work_access_review')
        if opinion is None:
            self.reviewed = False
            self.closed_passes = 0
        return opinion
