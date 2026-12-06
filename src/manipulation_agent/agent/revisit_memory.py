"""Link visually similar robot viewpoints to earlier public requests and source photos."""
from __future__ import annotations

import base64

import numpy as np
from PIL import Image

from .request_history import pattern_summary
from .action_evidence import load_rgb, valid_point

VIEWS = ('front', 'right', 'back', 'left')
ACTIONS = {'navigate_to', 'open', 'close', 'grasp', 'place_inside', 'place_on_top'}
LIMIT = 96


def panorama(frames):
    by_view = {f['view']: f for f in frames}
    return b''.join(load_rgb(by_view[v]).resize((8, 8), Image.Resampling.BOX).convert('RGB').tobytes()
                    for v in VIEWS)


def similar_visits(records, current):
    if not records:
        return []
    earlier = np.frombuffer(b''.join(base64.b64decode(row['rgb']) for row in records),
                            dtype=np.uint8).reshape(-1, 4, 192).astype(np.int16)
    now = np.frombuffer(current, dtype=np.uint8).reshape(4, 192)
    # A quarter turn permutes all four cameras together. Independent per-camera
    # matches could mistake two similar cupboards in different rooms for one visit.
    errors = np.stack([np.abs(earlier - np.roll(now, shift, axis=0)).mean(axis=2)
                       for shift in range(4)])
    good = (errors.mean(axis=2) <= 9) & (errors.max(axis=2) <= 17)
    return [row for row, match in zip(records, good.any(axis=0)) if match]


class RevisitMemory:
    def __init__(self, saved=None):
        self.records = list(saved or ())

    def update(self, args, effect, before, after, previous_revision):
        kind = args.get('primitive')
        if kind not in ACTIONS:
            return None
        selected = args.get('target') or {}
        ref, point = selected.get('image_ref'), selected.get('point')
        if ref not in before or not valid_point(point):
            return None
        view = before[ref]['view']
        result_ref = next(f['image_ref'] for f in after if f['view'] == view)
        starts = panorama(before.values())
        ends = panorama(after)
        matches = similar_visits(self.records, ends)
        record = dict(revision=previous_revision, action=kind, image_ref=ref, point=list(point),
                      returned_image_ref=result_ref, controller_status=effect.get('status', 'request_processed'))
        prior = [r for r in matches if previous_revision-r['revision'] >= 3 or
                 (r['action']==kind and kind in ('open', 'close') and
                  r['controller_status']=='not_executed')]
        if kind in ('open','close'):
            prior = [r for r in prior if r['action'] in ('open','close')]
        elif kind in ('grasp','place_on_top','place_inside'):
            prior = [r for r in prior if r['action'] in ('grasp','place_on_top','place_inside')]
        else:
            departures = [r for r in prior if r['action'] == 'navigate_to']
            prior = departures or prior
        self.records.append(dict(record, rgb=base64.b64encode(starts).decode('ascii')))
        self.records = self.records[-LIMIT:]
        result = {}
        if kind == 'open' and record['controller_status'] != 'not_executed':
            result['observation_scope'] = ('The request addressed the selected mechanism. Count contents from visible '
                'surfaces. Areas behind other panels or outside the view are uninspected.')
        sequence = pattern_summary(self.records)
        if sequence:
            result['recent_requests'] = sequence
        # A changing viewpoint on arrival is a useful cue to compare earlier
        # visits. Stationary retries share the paced request summary instead.
        if prior and (kind != 'navigate_to' or not similar_visits([self.records[-1]], ends)) and (
                record['controller_status'] != 'not_executed' or sequence):
            # Give an older departure as well as the most recent evidence. Do not
            # imply that identical-looking views prove object identity or success.
            examples = [prior[0], prior[-1]] if len(prior)>1 else prior
            revisions = [r['revision'] for r in examples]
            if any(r.get('shown_examples') == revisions for r in self.records[-4:-1]):
                return result or None
            self.records[-1]['shown_examples'] = revisions
            result['similar_prior_visits'] = dict(
                basis='Similar surrounding camera images. These are earlier requests, not confirmed object identities.',
                count=len(prior), examples=[{k:r[k] for k in record} for r in examples])
        return result or None
