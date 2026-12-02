"""Episode-local, RGB-grounded place notes and routes through earlier observations."""
from __future__ import annotations

import base64
import heapq
import io
import re
from functools import lru_cache

import numpy as np
from PIL import Image

from .action_evidence import valid_point


VIEWS = ('front', 'right', 'back', 'left')
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 180}
NAVIGATION_MEMORY_TOOLS = [
    {'name': 'remember_place',
     'description': 'Save a visually recognizable place, observed landmarks and optional area name at the current robot cameras. Distinguish similar places by their surroundings.',
     'inputSchema': {'type': 'object', 'properties': {
         'revision': {'type': 'integer'}, 'name': TEXT, 'landmarks': TEXT, 'area': TEXT},
         'required': ['revision', 'name', 'landmarks'], 'additionalProperties': False}},
    {'name': 'recall_place',
     'description': 'Search your saved places by words or place ID (empty query lists them). Ask for a place ID to see the route and earlier camera references when available.',
     'inputSchema': {'type': 'object', 'properties': {
         'query': {'type': 'string', 'maxLength': 180}, 'offset': {'type': 'integer', 'minimum': 0}},
         'additionalProperties': False}},
]
NAVIGATION_MEMORY_GUIDANCE = """
Use remember_place to mark recognizable junctions and places you expect to revisit, using visible landmarks and an area name when useful. Before a return trip or when disoriented, recall_place can search your notes and show earlier camera references along a route. An observed transition records a navigation request and a changed panorama. Inspect the current views to decide which opening is reachable. Historical image points belong only to their original camera capture.
"""


@lru_cache(maxsize=1)
def camera_samples():
    # Sample a cylindrical band from the existing 90-degree, 35-degree-down rig.
    # This uses its fixed calibration and relative camera directions only.
    yaw = np.radians(np.arange(16) * 90 / 16 - 45 + 90 / 32)
    pitch = np.radians(35)
    heights = np.radians(np.linspace(-42, -6, 8))[:, None]
    fwd = np.cos(heights) * np.cos(yaw)
    depth = fwd * np.cos(pitch) - np.sin(heights) * np.sin(pitch)
    x = np.cos(heights) * np.sin(yaw) / depth
    y = (fwd * np.sin(pitch) + np.sin(heights) * np.cos(pitch)) / depth
    return np.clip(((1-y)*31.5).round().astype(int), 0, 63), np.clip(((1+x)*31.5).round().astype(int), 0, 63)


def panorama_key(frames):
    rows, cols = camera_samples()
    by_view = {f['view']: f for f in frames}
    patches = []
    for view in VIEWS:
        raw = base64.b64decode(by_view[view]['data'])
        with Image.open(io.BytesIO(raw)) as im:
            im.draft('RGB', (96, 96))
            rgb = np.asarray(im.convert('RGB').resize((64, 64), Image.Resampling.BOX))
        patches.append(rgb[rows, cols])
    return base64.b64encode(np.concatenate(patches, axis=1).tobytes()).decode('ascii')


def pixels(key):
    return np.frombuffer(base64.b64decode(key), dtype=np.uint8).reshape(8, 64, 3).astype(np.int16)


def match_error(a, b):
    """Find a shared yaw across the rig. Three textured directions must agree."""
    # The panorama's horizontal luminance profile cheaply proposes yaw candidates.
    profile_a = a.mean(axis=(0, 2))
    profile_b = b.mean(axis=(0, 2))
    shifts = np.argsort([np.abs(profile_a - np.roll(profile_b, i)).mean() for i in range(64)])[:4]
    best = float('inf')
    for shift in shifts:
        aligned = np.roll(b, shift, axis=1)
        err = np.abs(a - aligned).reshape(8, 4, 16, 3).mean(axis=(0, 2, 3))
        # A featureless wall or two identical near-field doors cannot identify a place.
        textured = np.minimum(a.reshape(8, 4, 16, 3).std(axis=(0, 2)).mean(axis=1),
                              aligned.reshape(8, 4, 16, 3).std(axis=(0, 2)).mean(axis=1)) >= 12
        if textured.sum() >= 3:
            best = min(best, float(np.sort(err[textured])[2]))
    return best


class NavigationMemory:
    def __init__(self, state=None):
        self.state = state if state is not None else {'views': [], 'edges': [], 'places': {}, 'cursor': None}

    def disconnect(self):
        self.state['cursor'] = None
        self.state.pop('revision', None)

    def observe(self, name, args, ok, before, after, revision):
        # Do not attach a requested history image or zoom to the robot's current location.
        refs = {f['view']: f['image_ref'] for f in after}
        if self.state.get('revision') == revision and self.state.get('latest_refs') == refs:
            return
        self.state['latest_refs'] = refs
        key = panorama_key(after)
        cursor = self.state['cursor']
        old_rev = self.state.get('revision')
        self.state['revision'] = revision
        aligned = cursor is not None and old_rev is not None and args.get('revision') == old_rev == revision - 1
        views = self.state['views']
        changed = False
        if aligned:
            # Compare against the recorded anchor to limit drift from many small moves.
            source = views[cursor]
            if key == source['key']:
                return
            distance = match_error(pixels(key), pixels(source['key']))
            if distance <= 9:
                return
            # Inf denotes insufficient multi-view texture. Neither a turn nor an
            # ambiguous observation establishes a navigation connection.
            changed = np.isfinite(distance) and distance >= 19
        next_id = len(views)
        views.append({'revision': revision, 'key': key, 'refs': refs})
        self.state['cursor'] = next_id
        target = args.get('target') or {}
        selected = before.get(target.get('image_ref')) if isinstance(target, dict) else None
        if aligned and changed and name == 'act' and ok and args.get('primitive') == 'navigate_to' and selected and valid_point(target.get('point')):
            self.state['edges'].append({
                'start': cursor, 'end': next_id, 'revision': old_rev,
                'selection': {'image_ref': selected['image_ref'], 'view': selected['view'], 'point': list(target['point'])},
                'departure': {f['view']: f['image_ref'] for f in before.values()}, 'arrival': refs})

    def remember(self, args):
        if (not isinstance(args, dict) or set(args) - {'revision','name','landmarks','area'}
                or type(args.get('revision')) is not int
                or not all(isinstance(args.get(k), str) and 0 < len(args[k].strip()) <= 180
                           for k in ('name', 'landmarks'))
                or ('area' in args and (not isinstance(args['area'], str) or not 0 < len(args['area'].strip()) <= 180))):
            return {'ok': False, 'error': 'invalid_arguments'}
        cursor = self.state['cursor']
        if cursor is None or args['revision'] != self.state.get('revision'):
            return {'ok': False, 'error': 'current_camera_required'}
        name, area = args['name'].strip(), args.get('area', '').strip()
        places = self.state['places']
        entry = next((p for p in places.values() if p['node'] == cursor and p['name'].casefold() == name.casefold()), None)
        ident = entry['id'] if entry else f'place-{len(places)+1}'
        places[ident] = dict(id=ident, node=cursor, name=name, area=area,
                             landmarks=args['landmarks'].strip(), revision=args['revision'], refs=self.state['latest_refs'])
        return {'ok': True, 'place': self.public_place(places[ident])}

    def public_place(self, p):
        return {**{k:p[k] for k in ('id','name','area','landmarks','revision')},
                'image_refs': p['refs']}

    def route(self, goal):
        cursor = self.state['cursor']
        if cursor is None:
            return {'status': 'current_camera_required'}
        if cursor == goal:
            return {'status':'same_recorded_viewpoint'}
        graph = {}
        for index, edge in enumerate(self.state['edges']):
            s, e = edge['start'], edge['end']
            graph.setdefault(s, []).append((e,index,False))
            graph.setdefault(e, []).append((s,index,True))
        def shortest(start):
            queue = [(0,start)]
            predecessors = {start:None}
            cost = {start:0}
            while queue:
                total, node = heapq.heappop(queue)
                if total != cost[node]:
                    continue
                if node == goal:
                    path = []
                    while predecessors[node] is not None:
                        node, index, reverse = predecessors[node]
                        path.append((index,reverse))
                    return path[::-1]
                for neighbor,index,reverse in graph.get(node, ()):
                    # Prefer routes seen in this direction when hop counts tie.
                    price = total + (1.1 if reverse else 1)
                    if price < cost.get(neighbor, float('inf')):
                        cost[neighbor] = price
                        predecessors[neighbor] = (node,index,reverse)
                        heapq.heappush(queue,(price,neighbor))
            return None
        path = shortest(cursor)
        localization = 'continuous_camera_history'
        if path is None or len(path) > 1:
            # Align to the goal's connected component. Compare its best candidate
            # with ALL other components too, so repeated doors cannot win by fiat.
            candidates = []
            current = pixels(self.state['views'][cursor]['key'])
            for idx, view in enumerate(self.state['views']):
                if idx != cursor:
                    err = match_error(current,pixels(view['key']))
                    if err <= 12:
                        candidates.append((err,idx))
            candidates.sort()
            ambiguous = len(candidates) > 1 and candidates[1][0] - candidates[0][0] < 3
            if candidates and not ambiguous:
                shorter = shortest(candidates[0][1])
                if shorter is not None and (path is None or len(shorter) < len(path)):
                    path = shorter
                    localization = 'visual_match_to_earlier_panorama'
            if path is None:
                return {'status': 'ambiguous_viewpoint' if ambiguous else 'no_connected_route'}
        hops = []
        for index, reverse in path[:3]:
            edge = self.state['edges'][index]
            if reverse:
                hops.append({'direction':'reverse_of_recorded_request', 'toward_earlier_views':edge['departure'],
                             'original_request_revision':edge['revision']})
            else:
                hops.append({'direction':'recorded_request', 'historical_selection':edge['selection'],
                             'earlier_arrival_views':edge['arrival'], 'original_request_revision':edge['revision']})
        return {'status':'visual_route_candidate', 'localization':localization, 'total_hops':len(path), 'first_hops':hops}

    def recall(self, args):
        query, offset = args.get('query', ''), args.get('offset', 0)
        if (set(args) - {'query', 'offset'} or not isinstance(query,str) or len(query)>180
                or type(offset) is not int or offset<0):
            return {'ok':False, 'error':'invalid_arguments'}
        places = self.state['places']
        terms = set(re.findall(r'\w+', query.casefold()))
        if query.strip() in places:
            p = places[query.strip()]
            return {'ok':True, 'place':self.public_place(p), 'route':self.route(p['node'])}
        matches = []
        for p in places.values():
            words = ' '.join([p['name'],p['area'],p['landmarks']]).casefold()
            score = sum(word in words for word in terms)
            if not terms or score:
                matches.append((score,p['revision'],p['id']))
        matches.sort(reverse=True)
        return {'ok':True,'total':len(matches),'places':[self.public_place(places[p])
                for _,_,p in matches[offset:offset+8]]}
