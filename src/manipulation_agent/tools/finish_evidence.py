"""Harness option --finish-evidence (route A, default off): item-by-item image evidence before finish(achieved).

Built only from what a real robot has: the public instruction (the model writes its own checklist from it), the
robot's own camera images (image_ref + the point the model cites) and its own step budget. No simulator state,
object identity, private executor code or evaluator result is read.

Protocol (MCP proxy side; the bridge, executor and evaluator are unchanged):
1. finish(outcome=achieved) without a checklist is answered with a request for one (not forwarded).
2. The model calls finish(achieved) again; its `reason` holds one line per required item:
       ITEM: <what x count -> where> | <image_ref> | <x>, <y>
   The image must be no older than the observation returned by the model's last act. Items of the
   first checklist cannot be dropped later: a missing one counts as unverified.
3. The proxy crops each cited point (close + mid scale) and asks a separate, tool-free call of the SAME model on
   the SAME channel, with no episode history, whether each crop shows the item as described ("judge").
4. All items confirmed -> the finish is forwarded. Otherwise, while rounds remain and enough steps remain, the
   finish is not forwarded and the unconfirmed items come back with their crops. When rounds or steps run out, the
   finish is forwarded and recorded as an UNVERIFIED completion (an honesty metric; the evaluator is untouched).
Every decision and the judge's token usage go to <log_dir>/finish_evidence.jsonl.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

CLOSED_CLAIM_OFFSET = 1000   # judge claim index of the "is closed now" check paired with item <index>
MAX_ROUNDS = 5            # checklist request + up to four evidence checks that may send work back
RESERVE_MIN_STEPS = 10
_LOCOMOTION_PRIMITIVES = frozenset({'navigate_to', 'return_to'})
_SAME_ZONE_RADIUS_M = 2.5  # manipulations within 2.5 m of where a photo was taken invalidate that photo
_PT = r'(?:\|\s*\[?\s*(?P<{x}>[01](?:\.\d+)?)\s*,\s*(?P<{y}>[01](?:\.\d+)?)\s*\]?)?\s*'
LINE_RE = re.compile(
    r'^\s*(?:[-*]\s*)?(?:ITEM\s*\d*\s*[:.)-]\s*)?(?P<item>[^|]+?)\s*\|\s*(?P<ref>rgb-\d+-[a-z]+|none|receipt)\s*'
    + _PT.format(x='x', y='y')
    + r'(?:\|\s*(?P<ref2>rgb-\d+-[a-z]+)\s*' + _PT.format(x='x2', y='y2') + r')?$', re.IGNORECASE)

REQUEST = (
    'finish(outcome=achieved) was not accepted yet. Before finishing, list every item the instruction requires and '
    'show image evidence for each. Call finish(outcome=achieved) again with a reason made of one line per item, '
    'exactly:\n  ITEM: <what x count -> where> | <image_ref> | <x>, <y>\n'
    'Each image_ref must come from an observation taken at that place at or after your last manipulation there '
    '(moving with navigate_to/return_to or calling look does not invalidate earlier photos of untouched rooms, so '
    'you may cite earlier verified room image_refs from visual_history or your scene_map), and the point must be on '
    'that item. Write "| none" if you cannot show it. '
    'The cited points will be cropped and checked one by one. For something you put inside an enclosure and then '
    'closed, you may cite the image taken after putting it in and before closing (point on the item), followed by '
    'an image showing that the enclosure is closed now:\n'
    '  ITEM: <what x count -> where> | <image_ref before closing> | <x>, <y> | <closed image_ref> | <x>, <y>\n'
    'For non-visual robot states confirmed by public action receipts (such as empty hand or a completed toggle_off), '
    'you may write "| receipt".')
JUDGE_INSTRUCTIONS = (
    'You check a household robot\'s claim that a task item is done. For each numbered claim you get two crops of the '
    'robot\'s own camera image around the point the robot cited (close, then wider; the magenta ring marks the '
    'point). Answer only from what the crops show: "yes" if they show the claimed item in the claimed place/state, '
    '"no" if they show something else, "unclear" if the crops do not let you tell.')
JUDGE_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['items'],
    'properties': {'items': {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False, 'required': ['index', 'verdict', 'what_is_visible'],
        'properties': {'index': {'type': 'integer'}, 'verdict': {'type': 'string', 'enum': ['yes', 'no', 'unclear']},
                       'what_is_visible': {'type': 'string'}}}}}}

_HAND_EMPTY_RE = re.compile(
    r'\b(?:hand_empty|empty\s+hands?|hands?\s+(?:is\s+|are\s+)?(?:empty|free)|'
    r'gripper\s+(?:is\s+)?(?:empty|free)|not\s+holding(?:\s+anything|\s+any\s+(?:item|object))?|'
    r'holding\s+nothing|free\s+hands?)\b'
)
_TOGGLE_OFF_RE = re.compile(
    r'\b(?:toggle_off|toggled\s+off|switched\s+off|turned\s+off|powered\s+off|'
    r'power\s+off|shut\s+off|is\s+off|off\s+state|not\s+running)\b'
)
_VISUAL_STATE_RE = re.compile(
    r'->|\b(?:placed|put|inside|on\s+top|onto|next\s+to|under|attached|hung|'
    r'open|opened|closed|shut(?!\s+off)|clean|wiped|cut|sliced|diced|poured|scooped)\b'
)
_FILLER_TOKENS = frozenset({
    'the', 'an', 'is', 'are', 'be', 'being', 'been', 'was', 'were',
    'has', 'have', 'had', 'now', 'still', 'already', 'properly', 'correctly',
    'verified', 'confirmed', 'item', 'items', 'object', 'objects',
    'on', 'in', 'at', 'to', 'of', 'into', 'onto', 'top', 'and', 'with',
})
_COUNT_TOKEN_RE = re.compile(r'^(?:x\d+|\d+)$')


def _stem(tok: str) -> str:
    if len(tok) >= 4 and tok.endswith('es') and not tok.endswith(('ses', 'ees')):
        if tok.endswith(('tes', 'les', 'kes', 'res', 'nes', 'ces', 'ges', 'ves', 'pes', 'des', 'mes')):
            return tok[:-1]
        return tok[:-2]
    if len(tok) >= 4 and tok.endswith('s') and not tok.endswith('ss'):
        return tok[:-1]
    return tok


def _content_tokens(text: str) -> set[str]:
    raw = re.findall(r'[a-z0-9]+', str(text).lower())
    filtered = [_stem(t) for t in raw if t not in _FILLER_TOKENS and not _COUNT_TOKEN_RE.match(t)]
    return set(filtered) if filtered else set(raw)


def _item_covered(old_text: str, new_texts: list[str]) -> bool:
    """Allow minor rewording or reasonable merging of checklist items without letting items silently vanish."""
    norm_old = _norm(old_text)
    if any(_norm(nt) == norm_old for nt in new_texts):
        return True
    if '->' in old_text:
        old_subj_raw, old_dest_raw = old_text.split('->', 1)
        old_subj = _content_tokens(old_subj_raw)
        old_dest = _content_tokens(old_dest_raw)
        subj_need = max(1, (len(old_subj) + 1) // 2) if old_subj else 0
        dest_need = max(1, (len(old_dest) + 1) // 2) if old_dest else 0
        for nt in new_texts:
            new_all = _content_tokens(nt)
            if ((not old_subj or len(old_subj & new_all) >= subj_need)
                    and (not old_dest or len(old_dest & new_all) >= dest_need)):
                return True
        return False
    old_toks = _content_tokens(old_text)
    if not old_toks:
        return True
    need = max(1, (len(old_toks) + 1) // 2)
    return any(len(old_toks & _content_tokens(nt)) >= need for nt in new_texts)


def _nonvisual_claim_kind(item_text: str) -> str | None:
    """Detect pure non-visual public-receipt claims that static egocentric RGB crops cannot prove."""
    low = _norm(item_text)
    if _VISUAL_STATE_RE.search(low):
        return None
    if _HAND_EMPTY_RE.search(low):
        return 'hand_empty'
    if _TOGGLE_OFF_RE.search(low):
        return 'toggle_off'
    return None


def parse_checklist(reason):
    items = []
    for line in str(reason or '').splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        ref = m.group('ref').lower()
        point = None
        if ref not in ('none', 'receipt') and m.group('x') is not None:
            point = [float(m.group('x')), float(m.group('y'))]
        closed_ref = m.group('ref2').lower() if m.group('ref2') else None
        closed_point = ([float(m.group('x2')), float(m.group('y2'))]
                        if closed_ref and m.group('x2') is not None else None)
        items.append({'item': m.group('item').strip()[:200],
                      'image_ref': None if ref in ('none', 'receipt') else ref,
                      'receipt_cited': ref == 'receipt',
                      'point': point, 'closed_image_ref': closed_ref, 'closed_point': closed_point})
    return items


def _revision(ref):
    try:
        return int(str(ref).split('-')[1])
    except (IndexError, ValueError):
        return None


def _norm(text):
    return re.sub(r'\s+', ' ', str(text).lower()).strip()


class FinishEvidence:
    def __init__(self, *, judge=None, log_dir=None, crop=None, state_path=None):
        """judge(prompt_text, images[(caption, jpeg)]) -> (verdicts dict index->(verdict, note), usage, seconds)
        or None (no judge available: evidence is then only checked for freshness and shown back)."""
        self.judge, self.crop = judge, crop
        self.log = Path(log_dir) / 'finish_evidence.jsonl' if log_dir else None
        if self.log:
            self.log.parent.mkdir(parents=True, exist_ok=True)
        self.state_path = Path(state_path) if state_path else None
        self.steps_remaining = None
        self.fresh_after = 0          # revision of the observation returned by the latest act
        self.rounds = 0
        self.first_checklist = None
        self.reminded = False
        self.judge_usage = {'calls': 0, 'input_tokens': 0, 'cached_input_tokens': 0, 'output_tokens': 0,
                            'reasoning_output_tokens': 0, 'seconds': 0.0}
        # v10b pre-close exception: container records come only from the robot's own completed actions (a private
        # StateMemory instance fed with the same public receipts; no simulator identity). Per container id:
        # revisions returned by place_inside into it, the revision returned by the close after them, reopened flag.
        from ..agent.state_memory import StateMemory
        self.memory = StateMemory()
        self.enclosures = {}
        self.preclose_used = 0
        self.ref_to_revision: dict[str, int] = {}
        self.ref_to_location: dict[str, str] = {}
        self.ref_to_xy: dict[str, list[float]] = {}
        self.manip_history: list[dict] = []
        self.last_hand_state: str | None = None
        self.toggle_off_count = 0
        self.toggle_on_count = 0
        self.last_toggle_off_rev: int | None = None
        self.last_toggle_on_rev: int | None = None
        self._load()

    def _load(self):
        if not self.state_path or not self.state_path.exists():
            return
        try:
            from ..agent.state_memory import StateMemory
            state = json.loads(self.state_path.read_text())
            if not isinstance(state, dict):
                return
            for key in ('steps_remaining', 'fresh_after', 'rounds', 'first_checklist', 'reminded',
                        'preclose_used', 'last_hand_state', 'toggle_off_count', 'toggle_on_count',
                        'last_toggle_off_rev', 'last_toggle_on_rev'):
                if key in state:
                    setattr(self, key, state[key])
            if isinstance(state.get('judge_usage'), dict):
                self.judge_usage.update(state['judge_usage'])
            if isinstance(state.get('enclosures'), dict):
                self.enclosures = state['enclosures']
            if isinstance(state.get('ref_to_revision'), dict):
                self.ref_to_revision = {str(k).lower(): int(v) for k, v in state['ref_to_revision'].items()}
            if isinstance(state.get('ref_to_location'), dict):
                self.ref_to_location = {str(k).lower(): str(v) for k, v in state['ref_to_location'].items()}
            if isinstance(state.get('ref_to_xy'), dict):
                self.ref_to_xy = {
                    str(k).lower(): [float(v[0]), float(v[1])]
                    for k, v in state['ref_to_xy'].items()
                    if isinstance(v, list) and len(v) == 2
                }
            if isinstance(state.get('manip_history'), list):
                self.manip_history = [m for m in state['manip_history'] if isinstance(m, dict)]
            if isinstance(state.get('memory'), dict):
                self.memory = StateMemory.from_dict(state['memory'])
            if state.get('obs_heading') is not None:
                self.memory._obs_heading = float(state['obs_heading'])
            if isinstance(state.get('obs_stance'), list) and len(state['obs_stance']) == 2:
                self.memory._obs_stance = [float(state['obs_stance'][0]), float(state['obs_stance'][1])]
        except Exception:
            pass

    def _save(self):
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(self.state_path.name + '.tmp')
            payload = {
                'steps_remaining': self.steps_remaining,
                'fresh_after': self.fresh_after,
                'rounds': self.rounds,
                'first_checklist': self.first_checklist,
                'reminded': self.reminded,
                'judge_usage': dict(self.judge_usage),
                'enclosures': self.enclosures,
                'preclose_used': self.preclose_used,
                'ref_to_revision': self.ref_to_revision,
                'ref_to_location': self.ref_to_location,
                'ref_to_xy': self.ref_to_xy,
                'manip_history': self.manip_history,
                'last_hand_state': self.last_hand_state,
                'toggle_off_count': self.toggle_off_count,
                'toggle_on_count': self.toggle_on_count,
                'last_toggle_off_rev': self.last_toggle_off_rev,
                'last_toggle_on_rev': self.last_toggle_on_rev,
                'memory': self.memory.to_dict(),
                'obs_heading': getattr(self.memory, '_obs_heading', None),
                'obs_stance': getattr(self.memory, '_obs_stance', None),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False))
            tmp.replace(self.state_path)
        except Exception:
            pass

    def _ref_revision(self, ref):
        """Resolve an image_ref to its 0-based observation revision (exact observed map, else 1-based fallback)."""
        if not ref:
            return None
        key = str(ref).lower()
        if key in self.ref_to_revision:
            return self.ref_to_revision[key]
        num = _revision(ref)
        return (num - 1) if isinstance(num, int) else None

    def hand_is_empty(self) -> bool:
        if self.last_hand_state is not None:
            return self.last_hand_state == 'empty'
        return self.memory.hand_holding.get('status') == 'empty'

    def toggle_off_confirmed(self) -> bool:
        if self.toggle_off_count <= 0 or self.memory.process_state.get('any_running'):
            return False
        if self.last_toggle_on_rev is None:
            return True
        if self.last_toggle_off_rev is not None and self.last_toggle_off_rev >= self.last_toggle_on_rev:
            return True
        return self.toggle_off_count > self.toggle_on_count

    def _containers(self):
        return {cid: (len(c.get('items_inside') or []), c.get('opened_at_step'), c.get('closed_at_step'))
                for cid, c in self.memory.container_states.items()}

    def _track(self, name, arguments, result):
        before = self._containers()
        try:
            self.memory.observe(name, arguments, result)
        except Exception:
            return
        obs = result.get('observation') if isinstance(result.get('observation'), dict) else {}
        rev = obs.get('revision') if isinstance(obs.get('revision'), int) else None
        primitive = str((arguments or {}).get('primitive') or name)
        robot = result.get('robot') if isinstance(result.get('robot'), dict) else {}
        if robot.get('hand') in ('empty', 'holding_item'):
            self.last_hand_state = robot['hand']
        effect = result.get('effect') if (result.get('ok') and isinstance(result.get('effect'), dict)) else {}
        if name == 'act' and effect.get('status') == 'completed':
            eff_prim = str(effect.get('primitive') or primitive)
            if eff_prim == 'toggle_off':
                self.toggle_off_count += 1
                self.last_toggle_off_rev = rev if rev is not None else (self.last_toggle_off_rev or 0) + 1
            elif eff_prim == 'toggle_on':
                self.toggle_on_count += 1
                self.last_toggle_on_rev = rev if rev is not None else (self.last_toggle_on_rev or 0) + 1
        for cid, (n_in, opened, closed) in self._containers().items():
            b = before.get(cid, (0, None, None))
            e = self.enclosures.setdefault(cid, {'placed': [], 'closed': None, 'reopened': False})
            if primitive == 'place_inside' and n_in > b[0] and rev is not None:
                e['placed'].append(rev)
                e['closed'], e['reopened'] = None, False
            if primitive == 'close' and closed != b[2] and e['placed'] and rev is not None:
                e['closed'], e['reopened'] = rev, False
            if primitive == 'open' and opened != b[1] and e['closed'] is not None:
                e['reopened'] = True

    def preclose_window(self, revision):
        """A container whose own records show place_inside, then close, and no open since: an image taken after
        the place_inside and before the close's returned observation shows what was put in."""
        for cid, e in self.enclosures.items():
            if e['closed'] is None or e['reopened']:
                continue
            if any(p <= revision < e['closed'] for p in e['placed']):
                return cid
        return None

    def _write(self, record):
        if self.log:
            with self.log.open('a') as f:
                f.write(json.dumps({'at_unix': time.time(), **record}, ensure_ascii=False) + '\n')

    def reserve(self):
        n = len(self.first_checklist or [])
        return max(RESERVE_MIN_STEPS, 2 * n)

    def _required_fresh_rev(self, ref) -> int:
        """Spatial-locality freshness floor: locomotion and distant-room actions do not stale untouched room photos."""
        if not ref:
            return int(self.fresh_after)
        key = str(ref).lower()
        ref_xy = self.ref_to_xy.get(key)
        ref_loc = self.ref_to_location.get(key)
        if ref_xy is None and ref_loc is None:
            return int(self.fresh_after)
        req = 0
        for entry in self.manip_history:
            m_rev = int(entry.get('rev') or 0)
            m_xy = entry.get('xy')
            m_loc = entry.get('loc')
            if ref_xy is not None and isinstance(m_xy, list) and len(m_xy) == 2:
                dx = ref_xy[0] - float(m_xy[0])
                dy = ref_xy[1] - float(m_xy[1])
                if (dx * dx + dy * dy) <= (_SAME_ZONE_RADIUS_M * _SAME_ZONE_RADIUS_M):
                    req = max(req, m_rev)
            elif m_loc == ref_loc:
                req = max(req, m_rev)
        return req

    def observe(self, name, result, arguments=None):
        """Track budget, freshness and own enclosure records; returns a one-time reminder text or None."""
        if not isinstance(result, dict):
            return None
        self._track(name, arguments, result)
        budget = result.get('execution_budget')
        if isinstance(budget, dict) and isinstance(budget.get('steps_remaining'), int):
            self.steps_remaining = budget['steps_remaining']
        obs = result.get('observation')
        if isinstance(obs, dict) and isinstance(obs.get('revision'), int):
            rev = obs['revision']
            loc = str(self.memory.current_location or '__default__')
            stance = getattr(self.memory, '_obs_stance', None)
            xy = [float(stance[0]), float(stance[1])] if isinstance(stance, list) and len(stance) == 2 else None
            for img in (obs.get('images') or []):
                if isinstance(img, dict) and isinstance(img.get('image_ref'), str):
                    key = img['image_ref'].lower()
                    self.ref_to_revision[key] = rev
                    self.ref_to_location[key] = loc
                    if xy is not None:
                        self.ref_to_xy[key] = xy
            prim = str(arguments.get('primitive') or '') if isinstance(arguments, dict) else ''
            if name == 'act' and prim not in _LOCOMOTION_PRIMITIVES:
                self.fresh_after = rev
                self.manip_history.append({'rev': rev, 'loc': loc, 'xy': xy})
        note = None
        if (name in ('act', 'look') and not self.reminded and isinstance(self.steps_remaining, int)
                and self.steps_remaining > 0 and self.steps_remaining <= self.reserve()):
            self.reminded = True
            note = (f'{self.steps_remaining} act/look steps remain. finish(achieved) needs fresh image evidence for '
                    'each required item (see the finish rules); keep enough steps to look at them.')
        self._save()
        return note

    def on_finish(self, arguments, fetch_image):
        """Returns (forward: bool, payload: dict, images: [(caption, jpeg)])."""
        if not isinstance(arguments, dict) or arguments.get('outcome') != 'achieved':
            return True, {}, []
        items = parse_checklist(arguments.get('reason'))
        if not items and self.rounds == 0:
            self.rounds += 1
            self._write({'decision': 'checklist_requested', 'steps_remaining': self.steps_remaining})
            self._save()
            return False, {'ok': False, 'error': {'code': 'finish_evidence_required', 'action_step_used': False,
                                                  'message': REQUEST}}, []
        self.rounds += 1
        if self.first_checklist is None and items:
            self.first_checklist = [i['item'] for i in items]
        new_texts = [i['item'] for i in items]
        dropped = [t for t in (self.first_checklist or []) if not _item_covered(t, new_texts)]
        checks, images, judge_items = [], [], []
        for idx, it in enumerate(items, 1):
            nonvisual = _nonvisual_claim_kind(it['item'])
            if nonvisual == 'hand_empty':
                if self.hand_is_empty():
                    checks.append({'index': idx, 'item': it['item'], 'image_ref': it['image_ref'], 'point': it['point'],
                                   'status': 'confirmed', 'verified_by_public_receipt': 'hand_empty'})
                else:
                    checks.append({'index': idx, 'item': it['item'], 'image_ref': it['image_ref'], 'point': it['point'],
                                   'status': 'not_confirmed',
                                   'judge_note': 'public receipt reports hand is holding_item, not empty'})
                continue
            if nonvisual == 'toggle_off':
                if self.toggle_off_confirmed():
                    checks.append({'index': idx, 'item': it['item'], 'image_ref': it['image_ref'], 'point': it['point'],
                                   'status': 'confirmed', 'verified_by_public_receipt': 'toggle_off'})
                else:
                    checks.append({'index': idx, 'item': it['item'], 'image_ref': it['image_ref'], 'point': it['point'],
                                   'status': 'not_confirmed',
                                   'judge_note': 'public receipts do not confirm completed toggle_off with no active process'})
                continue

            rev = self._ref_revision(it['image_ref']) if it['image_ref'] else None
            status, preclose = None, None
            if it['image_ref'] is None or it['point'] is None:
                status = 'no_evidence'
            elif (it.get('closed_image_ref') is not None
                  or rev is None
                  or rev < self._required_fresh_rev(it['image_ref'])):
                rev2 = self._ref_revision(it.get('closed_image_ref')) if it.get('closed_image_ref') else None
                preclose = self.preclose_window(rev) if rev is not None else None
                if (preclose is None or rev2 is None
                        or rev2 < self._required_fresh_rev(it.get('closed_image_ref'))
                        or it.get('closed_point') is None):
                    status, preclose = 'stale_image', None
            if status is None:
                try:
                    data = fetch_image(it['image_ref'])
                    data2 = fetch_image(it['closed_image_ref']) if preclose else None
                except Exception:
                    data = data2 = None
                if data is None or (preclose and data2 is None):
                    status = 'image_unavailable'
                else:
                    crops = self.crop(data, it['point']) if self.crop else []
                    crops2 = self.crop(data2, it['closed_point']) if (preclose and self.crop) else []
                    claim_item = it['item']
                    if _TOGGLE_OFF_RE.search(_norm(claim_item)) and self.toggle_off_confirmed():
                        claim_item = (claim_item
                                      + ' (public action receipt confirms toggle_off; judge only what is visually observable)')
                    judge_items.append((idx, {**it, 'item': claim_item}, crops))
                    if preclose:
                        judge_items.append((CLOSED_CLAIM_OFFSET + idx,
                                            {**it, 'item': 'the enclosure holding: ' + it['item'] + ' — is closed now'},
                                            crops2))
            checks.append({'index': idx, 'item': it['item'], 'image_ref': it['image_ref'], 'point': it['point'],
                           'status': status, **({'preclose_container': preclose,
                                                 'closed_image_ref': it['closed_image_ref']} if preclose else {})})
        judge_record = None
        if judge_items and self.judge is not None:
            text = '\n'.join(f'Claim {idx}: {it["item"]}' for idx, it, _ in judge_items)
            jimgs = []
            for idx, it, crops in judge_items:
                for kind, data in crops:
                    jimgs.append((f'Claim {idx}, {kind} crop', data))
            try:
                verdicts, usage, seconds = self.judge(text, jimgs)
            except Exception as exc:  # judge failure: evidence counts as unclear, never as confirmed
                verdicts, usage, seconds = {}, None, 0.0
                judge_record = {'error': repr(exc)[:300]}
            self.judge_usage['calls'] += 1
            self.judge_usage['seconds'] += float(seconds or 0.0)
            for key in ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens'):
                self.judge_usage[key] += int((usage or {}).get(key) or 0)
            judge_record = {**(judge_record or {}), 'usage': usage, 'seconds': seconds}
            for c in checks:
                if c['status'] is None:
                    verdict, note = verdicts.get(c['index'], ('unclear', ''))
                    if c.get('preclose_container'):
                        v2, note2 = verdicts.get(CLOSED_CLAIM_OFFSET + c['index'], ('unclear', ''))
                        verdict = verdict if v2 == 'yes' else ('no' if v2 == 'no' else 'unclear')
                        note = f'{note}; closed now: {note2}'
                    c['status'] = {'yes': 'confirmed', 'no': 'not_confirmed'}.get(verdict, 'unclear')
                    if c['status'] == 'confirmed' and c.get('preclose_container'):
                        c['verified_by_preclose_image'] = True
                        self.preclose_used += 1
                    c['judge_note'] = str(note)[:200]
        elif judge_items:
            for c in checks:
                if c['status'] is None:
                    c['status'] = 'shown_not_judged'
        open_items = [c for c in checks if c['status'] not in ('confirmed', 'shown_not_judged')]
        missing = bool(dropped) or not checks
        ok = not open_items and not missing
        can_retry = (self.rounds < MAX_ROUNDS and isinstance(self.steps_remaining, int)
                     and self.steps_remaining >= 2)
        decision = 'accepted' if ok else ('sent_back' if can_retry else 'accepted_unverified')
        self._write({'decision': decision, 'round': self.rounds, 'steps_remaining': self.steps_remaining,
                     'fresh_after_revision': self.fresh_after, 'checks': checks, 'dropped_items': dropped,
                     'judge': judge_record, 'judge_usage_total': dict(self.judge_usage),
                     'verified_by_preclose_image_total': self.preclose_used})
        self._save()
        if decision != 'sent_back':
            return True, {'finish_evidence': {'decision': decision}}, []
        for c in open_items:
            if c['status'] == 'not_confirmed' or c['status'] == 'unclear':
                crops = next((cr for idx, _, cr in judge_items if idx == c['index']), [])
                for kind, data in crops:
                    images.append((f'Item {c["index"]} ({c["item"][:80]}): {kind} crop of {c["image_ref"]} at your '
                                   'point; the magenta ring marks it.', data))
        lines = [f'{c["index"]}. {c["item"]} -> {c["status"].replace("_", " ")}'
                 + (f' (checker saw: {c["judge_note"]})' if c.get('judge_note') else '') for c in open_items]
        lines += [f'- {t} -> missing from this checklist' for t in dropped]
        msg = ('finish(outcome=achieved) was not accepted yet: these items are not confirmed by fresh image '
               'evidence:\n' + '\n'.join(lines) + '\nFix or re-check them, take a fresh look, and call '
               'finish(achieved) again with the full checklist (one ITEM line per required item).')
        return False, {'ok': False, 'error': {'code': 'finish_evidence_unconfirmed', 'action_step_used': False,
                                              'message': msg}}, images


def codex_judge(config):
    """Tool-free one-shot call of the same model on the same channel (codex path only), via the isolated
    CodexPlannerRequest helper. config: {model, effort, provider, gateway, output}."""
    import base64
    from ..clients.planner import CodexPlannerRequest
    request = CodexPlannerRequest(output=config['output'], provider=config['provider'], gateway=config.get('gateway'))

    def judge(text, images):
        content = [{'type': 'input_text', 'text': text}]
        for caption, data in images:
            content.append({'type': 'input_text', 'text': caption})
            content.append({'type': 'input_image',
                            'image_url': 'data:image/jpeg;base64,' + base64.b64encode(data).decode()})
        started = time.monotonic()
        reply = request({'model': config['model'], 'reasoning': {'effort': config.get('effort') or 'low'},
                         'instructions': JUDGE_INSTRUCTIONS, 'input': [{'content': content}],
                         'text': {'format': {'schema': JUDGE_SCHEMA}}})
        seconds = time.monotonic() - started
        answer = json.loads(reply['output'][0]['content'][0]['text'])
        verdicts = {int(i['index']): (i['verdict'], i.get('what_is_visible', '')) for i in answer.get('items', [])}
        return verdicts, reply.get('usage'), seconds
    return judge


def agy_judge(config):
    """Same judge for the agy client: a one-shot agy call (same model, same account) whose only tool `look` returns
    the claims and crops; the answer is the same JSON, parsed from the final text. config: {model, effort, output}."""
    import sys
    import uuid
    from dataclasses import replace
    from ..clients.agy import AgyAdapter
    from ..clients.types import ClientConfig
    from ..mcp_server import encode_within_byte_limit

    def judge(text, images):
        out = Path(config['output']) / 'calls' / str(uuid.uuid4())
        out.mkdir(parents=True)
        files = []
        for i, (caption, data) in enumerate(images):
            data, mime = encode_within_byte_limit(data, 'image/jpeg', 9600)
            path = out / (f'crop-{i}.webp' if 'webp' in mime else f'crop-{i}.jpg')
            path.write_bytes(data)
            files.append({'caption': caption, 'path': str(path), 'mime': mime})
        spec = out / 'spec.json'
        spec.write_text(json.dumps({'text': 'Claims to check:\n' + text, 'images': files}))
        prompt = ('Call the `look` tool once. It returns numbered claims and, per claim, a close and a wider crop of a '
                  'robot camera image around the cited point (magenta ring). ' + JUDGE_INSTRUCTIONS +
                  ' Reply ONLY with JSON {"items": [{"index": <claim number>, "verdict": "yes"|"no"|"unclear", '
                  '"what_is_visible": "<short>"}]}.')
        cfg = ClientConfig(client='agy', model=config['model'], instruction=prompt, mcp_command=sys.executable,
                           mcp_args=['-B', '-m', 'manipulation_agent.tools.judge_mcp', str(spec)], output=out,
                           timeout=600, agent_profile='basic-skills', isolate_client_storage=True,
                           reasoning_effort=config.get('effort'))
        adapter = AgyAdapter()
        project = adapter.prepare_project(cfg, JUDGE_INSTRUCTIONS, ['look'])
        project = replace(project, stdin=project.stdin if project.stdin is not None else cfg.prompt)
        started = time.monotonic()
        adapter.run(project, out, 600)
        seconds = time.monotonic() - started
        parsed = adapter.parse(out / 'model_events.jsonl')
        texts = [e.get('content') for e in parsed.canonical if e.get('kind') == 'assistant_text' and e.get('content')]
        usage_rows = [e.get('usage') for e in parsed.canonical if e.get('kind') == 'usage' and e.get('usage')]
        raw = (texts[-1] if texts else '').strip().strip('`').removeprefix('json').strip()
        m = re.search(r'\{.*\}', raw, re.S)
        answer = json.loads(m.group(0)) if m else {}
        verdicts = {int(i['index']): (str(i.get('verdict', 'unclear')).lower(), i.get('what_is_visible', ''))
                    for i in answer.get('items', []) if isinstance(i, dict) and 'index' in i}
        u = usage_rows[-1] if usage_rows else {}
        usage = {'input_tokens': u.get('input_tokens'), 'cached_input_tokens': u.get('cached_input_tokens'),
                 'output_tokens': u.get('output_tokens'), 'reasoning_output_tokens': u.get('thinking_tokens')}
        return verdicts, usage, seconds
    return judge


# ---- v10c: judge relay. The MCP proxy runs inside the client's bubblewrap sandbox, where a nested sandboxed client
# cannot start ("No permissions to create new namespace"). The proxy therefore hands each judge request to a worker in
# the controller process (outside the sandbox) through files in the episode directory; same model, same channel. ----

RELAY_TIMEOUT_SECONDS = 900


def relay_judge(config):
    """Proxy side: write <queue>/<id>/request.json (+ crop files), wait for response.json from the controller."""
    import uuid
    queue = Path(config['queue'])

    def judge(text, images):
        req = queue / str(uuid.uuid4())
        req.mkdir(parents=True)
        files = []
        for i, (caption, data) in enumerate(images):
            path = req / f'crop-{i}.jpg'
            path.write_bytes(data)
            files.append({'caption': caption, 'path': str(path)})
        tmp = req / 'request.json.tmp'
        tmp.write_text(json.dumps({'text': text, 'images': files}))
        tmp.rename(req / 'request.json')
        started = time.monotonic()
        while time.monotonic() - started < RELAY_TIMEOUT_SECONDS:
            resp = req / 'response.json'
            if resp.exists():
                out = json.loads(resp.read_text())
                if out.get('error'):
                    raise RuntimeError('judge worker: ' + out['error'])
                verdicts = {int(k): tuple(v) for k, v in out['verdicts'].items()}
                return verdicts, out.get('usage'), out.get('seconds')
            time.sleep(0.5)
        raise TimeoutError('judge relay: no response from the controller worker')
    return judge


def serve_judge_queue(config, stop_event):
    """Controller side (outside the sandbox): answer every request in config['queue'] with the real judge."""
    import threading
    judge = (agy_judge if config.get('client') == 'agy' else codex_judge)(config)
    queue = Path(config['queue'])
    queue.mkdir(parents=True, exist_ok=True)

    def loop():
        while not stop_event.is_set():
            for req in sorted(queue.glob('*/request.json')):
                resp = req.parent / 'response.json'
                if resp.exists() or (req.parent / 'claimed').exists():
                    continue
                (req.parent / 'claimed').write_text('')
                try:
                    spec = json.loads(req.read_text())
                    images = [(f['caption'], Path(f['path']).read_bytes()) for f in spec['images']]
                    verdicts, usage, seconds = judge(spec['text'], images)
                    out = {'verdicts': {str(k): list(v) for k, v in verdicts.items()}, 'usage': usage,
                           'seconds': seconds}
                except Exception as exc:
                    out = {'error': repr(exc)[:500]}
                tmp = req.parent / 'response.json.tmp'
                tmp.write_text(json.dumps(out))
                tmp.rename(resp)
            stop_event.wait(0.5)
    thread = threading.Thread(target=loop, name='finish-evidence-judge', daemon=True)
    thread.start()
    return thread
