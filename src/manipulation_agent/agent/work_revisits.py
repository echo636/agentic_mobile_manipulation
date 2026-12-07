"""Advisor estimates for revisiting pending work, anchored to the actor's public report."""
from .action_outcome import accepted, recorded_request
from collections import deque
import math

PLANNER_INSTRUCTION = """
For each period of unattended work, link a start node, a later inspection node, and optionally one independent node whose first useful segment and return travel plausibly fit. Consider hand use, setup before departure, and whether inspecting interrupts the process. Give your estimate of the first informative inspection and the plausible completion range in robot seconds after the start. Leave unknown times null. Name observable change relative to a starting observation and a fallback if it is inconclusive. Use stable node IDs. A start may refer to previously reported work when replanning. Use an empty revisits list when nothing needs revisiting.
"""

ACTOR_INSTRUCTION = """
The advisor's revisits link estimated inspection times to independent work in your DAG. The elapsed time shown is measured from your report that the start node was complete. Inspect current evidence at a revisit, compare with the starting observation when needed, and keep unresolved work pending. Choose when to do independent work, revisit or stop the ongoing process, or revise the plan.
"""

_time = {'type': ['number', 'null'], 'minimum': 0}
_fields = {
    'start': {'type': 'string'}, 'check': {'type': 'string'}, 'during': {'type': ['string', 'null']},
    'first_check_s': _time, 'completion_earliest_s': _time, 'completion_latest_s': _time,
    'inspection_evidence': {'type': 'string'},
}
_SCHEMA = {'type': 'array', 'items': {'type': 'object', 'properties': _fields,
                                      'required': list(_fields), 'additionalProperties': False}}


HANDOFF_PLANNING = """
When independent work is safe even if a start request had no effect, make the start node cover observable setup and issuing the request. Put confirmation of activation and the eventual process outcome in the check node. Name the exact listed primitive in handoff_after_request. Choose useful independent work that fits the interval and a cue or provisional time for returning. At an inconclusive check, specify a feasible next action and what new evidence another inspection could provide. If leaving really requires confirmed operation, keep confirmation in the start node and set handoff_after_request to null. Use physical prerequisites for DAG edges.
"""

HANDOFF_EXECUTION = """
A request_handoff records your command. When the start node calls for setup and issuing the command, you can report that milestone with what you observed and leave verification to its check node. If setup itself is uncertain, keep it partial. Use the cameras and the request times to choose between an informative check and independent ready work.
"""

SELECTION_GUIDANCE = """
When the advisor explicitly scheduled independent work after a request, the reply may select that ready node for your next action. Your previous work and its inspection stay open. Read the selected work and the current images. You can select another node immediately if the observation, travel or timing calls for it.
"""


def plan_schema(base, *, request_handoff=False):
    revisits = _SCHEMA
    if request_handoff:
        item = _SCHEMA['items']
        fields = {**item['properties'], 'handoff_after_request': {'type': ['string', 'null']}}
        revisits = {**_SCHEMA, 'items': {**item, 'properties': fields, 'required': list(fields)}}
    return {**base, 'properties': {**base['properties'], 'revisits': revisits},
            'required': [*base['required'], 'revisits']}


def _reading(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _work_descriptions(graph):
    completed = graph.get('execution', {}).get('completed', {})
    return {**{key: entry.get('work') for key, entry in completed.items() if isinstance(entry, dict)},
            **{node['id']: node.get('work') for node in graph.get('nodes', [])}}


def install(plan, previous):
    """Keep the usable DAG even when an optional estimate references missing work."""
    # A fresh advisor graph supplies its own schedule.
    plan.pop('prior_check_requests', None)
    nodes = {n['id'] for n in plan['nodes']}
    completed = plan.get('execution', {}).get('completed', {})
    old_anchors = (previous or {}).get('reported_revisit_starts', {})
    previous = previous or {}
    old_work = _work_descriptions(previous)
    new_work = _work_descriptions(plan)
    attempts = {(r['start'], r['check']): r
                for r in previous.get('revisits', []) if r.get('handoff_request')}
    previously_completed = previous.get('execution', {}).get('completed', {})
    checked = set()
    usable = []
    for row in plan.get('revisits', []):
        start, check, during = row['start'], row['check'], row['during']
        if (check not in nodes or check == start or check in checked or
                start not in nodes and start not in completed):
            continue
        cleaned = {**row, 'during': during if during in nodes - {start, check} else None}
        if not cleaned['during'] and 'handoff_after_request' in cleaned:
            cleaned['handoff_after_request'] = None
        # A receipt comes only from robot feedback. Preserve it across an equivalent replan.
        cleaned.pop('handoff_request', None)
        cleaned.pop('recheck', None)
        prior = attempts.get((start, check))
        if prior and 'recheck' in prior:
            # After the intervening work is done the advisor can omit its launch command.
            # The actor's outstanding inspection still belongs to the original request.
            primitive = row.get('handoff_after_request')
            compatible = (primitive == prior['handoff_request']['primitive'] or
                          (primitive is None and cleaned['during'] is None))
            if not compatible or (start in previously_completed and start in nodes):
                prior = None
        elif prior and row.get('handoff_after_request') != prior.get('handoff_after_request'):
            prior = None
        if prior and all(old_work.get(key) and old_work[key] == new_work.get(key) for key in (start, check)):
            cleaned['handoff_request'] = prior['handoff_request']
            if 'recheck' in prior:
                cue = prior['recheck']
                milestone = cue.get('after_work')
                cleaned['recheck'] = ({'due': True} if milestone and
                                      (milestone not in nodes or old_work.get(milestone) != new_work.get(milestone)
                                       or plan.get('execution', {}).get('active') != milestone) else dict(cue))
        for name in ('first_check_s', 'completion_earliest_s', 'completion_latest_s'):
            if not _reading(row[name]):
                cleaned[name] = None
        low, high = cleaned['completion_earliest_s'], cleaned['completion_latest_s']
        if low is not None and high is not None and high < low:
            cleaned['completion_earliest_s'] = cleaned['completion_latest_s'] = None
        usable.append(cleaned)
        checked.add(check)
    plan['revisits'] = usable
    plan['reported_revisit_starts'] = {r['start']: old_anchors[r['start']] for r in usable
                                       if r['start'] in old_anchors and r['start'] in completed}


def record_handoff(plan, name, arguments, body):
    """Anchor the first matching public request while its start work is selected."""
    primitive = arguments.get('primitive')
    if (name != 'act' or not primitive or not accepted(body)
            or not recorded_request(body.get('effect') or {})):
        return None
    active = plan.get('execution', {}).get('active')
    rows = plan.get('revisits', ())
    matching = [r for r in rows if active == r['start'] and r.get('handoff_after_request') == primitive
                and not r.get('handoff_request')]
    if not matching:
        return None
    clock = body.get('elapsed_robot_seconds')
    observation = body.get('observation') or {}
    anchor = {'primitive': primitive, 'revision': observation.get('revision'),
              'reply_robot_s': clock if _reading(clock) else None}
    return {**plan, 'revisits': [{**row, 'handoff_request': anchor} if row in matching else row
                                 for row in rows]}


def select_requested_work(previous, updated):
    """Select a single advisor-nominated ready node at its first matching public request."""
    anchored = {row['check'] for row in previous['revisits'] if row.get('handoff_request')}
    new = [row for row in updated['revisits'] if row.get('handoff_request') and row['check'] not in anchored]
    choices = {row['during'] for row in new}
    if len(choices) != 1 or any(row.get('first_check_s') == 0 for row in new):
        return updated
    selected = choices.pop()
    if not any(n['id'] == selected and not n['after'] for n in updated['nodes']):
        return updated
    old = updated['execution']
    selection = {'previous_work': old['active'], 'selected': selected,
                 'receipt_revision': new[0]['handoff_request']['revision'],
                 'outstanding_checks': [row['check'] for row in new]}
    execution = {**old, 'active': selected, 'selection_source': 'advisor_request_handoff',
                 'request_selection': selection}
    execution.pop('selection_at_start', None)
    return {**updated, 'version': updated['version'] + 1, 'execution': execution, 'next': [selected]}


def _ancestors(node_id, parents):
    found = set()
    pending = [node_id]
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(parents[current])
    return found


def _handoff_commands(plan, row, revision):
    """Recover the latest matching and opposing public requests made under this work."""
    first = row['handoff_request']
    start = first['primitive']
    opposite = {'toggle_on': 'toggle_off', 'toggle_off': 'toggle_on',
                'open': 'close', 'close': 'open'}.get(start)
    if not opposite or type(first.get('revision')) is not int:
        return {'request': first}
    starts = [first]
    opposing = None
    for group in ('pending_control_requests', 'actor_control_observations'):
        for receipt in plan.get(group, ()):
            op = receipt.get('primitive')
            step = receipt.get('receipt_revision')
            if (op not in (start, opposite) or receipt.get('selected_work') not in (row['start'], row['check'])
                    or type(step) is not int or step <= first['revision']
                    or (type(revision) is int and step > revision)):
                continue
            stamp = {'primitive': op, 'revision': step, 'reply_robot_s': receipt.get('reply_robot_s')}
            if op == start:
                starts.append(stamp)
            elif opposing is None or step > opposing['revision']:
                opposing = stamp
    starts.sort(key=lambda stamp: stamp['revision'])
    last = starts[-1]
    result = {'request': last}
    if last is not first:
        result['first_request'] = first
    if opposing:
        result['opposing_request'] = opposing
    first_in_series = next((r for r in starts if opposing is None or r['revision'] > opposing['revision']), None)
    if first_in_series and first_in_series['revision'] != last['revision']:
        result['repeated_request_since_revision'] = first_in_series['revision']
        result['series_first_reply_robot_s'] = first_in_series.get('reply_robot_s')
    if len(result) > 1:
        result['clock_basis'] = ('Times come from your control requests on this work. Repeating a request can '
                                 'leave a running process unchanged. Use the images to judge which control each reached.')
    return result


def handoff_context(plan, clock, revision=None):
    """Expose a ready alternative and keep the outstanding return visible across work switches."""
    nodes = {n['id']: n for n in plan.get('nodes', ())}
    execution = plan.get('execution', {})
    active = execution.get('active')
    requests = plan.get('pending_control_requests', ())
    latest = requests[-1] if requests else {}
    offers = []
    for r in plan.get('revisits', ()):
        anchor = r.get('handoff_request')
        if not anchor or r['check'] not in nodes:
            continue
        start = r['start']
        resume = nodes[start] if start in nodes else nodes[r['check']]
        offer = {'start': start, **_handoff_commands(plan, r, revision), 'outstanding_check': r['check'],
                 'look_for': r['inspection_evidence']}
        note = execution.get('partial', {}).get(start) if start in nodes else None
        if (active == start and note and note.get('remaining') and type(revision) is int
                and latest.get('receipt_revision') == revision and latest.get('selected_work') == start
                and latest.get('primitive') == anchor['primitive'] and type(note.get('revision')) is int
                and type(anchor.get('revision')) is int and anchor['revision'] <= note['revision'] < revision):
            offer['inspect_on_return'] = {
                'selectable_work': start if not resume['after'] else None,
                'actor_remaining': note['remaining'],
                'latest_request_revision': revision,
                'purpose': 'You issued the same command during this work again after saving that note. '
                           'Compare the selections and the current images. If the effect is unclear, '
                           'consider an informative observation or independent ready work.',
            }
        else:
            offer.update(return_to=resume['id'], return_ready=not resume['after'])
        request = offer['request']
        since = request.get('reply_robot_s')
        if _reading(clock) and _reading(since) and clock >= since:
            elapsed = round(clock - since, 1)
            offer['seconds_since_request_reply'] = elapsed
            estimate = r.get('first_check_s')
            opposing = offer.get('opposing_request')
            if _reading(estimate) and (opposing is None or opposing['revision'] < request['revision']):
                offset = round(estimate - elapsed, 1)
                if 'repeated_request_since_revision' not in offer:
                    offer['estimated_seconds_until_first_look'] = offset
                else:
                    early = offer['series_first_reply_robot_s']
                    if _reading(early) and early <= since:
                        offer['estimated_first_look_offset_range_s'] = [round(early + estimate - clock, 1), offset]
                        offer['clock_basis'] += ' The inspection offsets are relative to now, from the first and latest request in this series.'
        during = nodes.get(r['during'])
        if active in (start, r['check'], None):
            if during and not during['after']:
                offer['independent_ready_work'] = {'id': during['id'], 'work': during['work']}
            else:
                candidates = [n for n in nodes.values() if not n['after'] and n['id'] not in (start, r['check'])]
                parents = {key: n['after'] for key, n in nodes.items()}
                upstream = _ancestors(during['id'], parents) if during else set()
                prerequisites = [n for n in candidates if n['id'] in upstream]
                if candidates:
                    offer['other_ready_work'] = {
                        'basis': 'Ready prerequisites of the suggested work.' if prerequisites
                                 else 'Ready in the remaining DAG. Estimate travel and return time before choosing.',
                        'nodes': [{'id': n['id'], 'work': n['work']} for n in prerequisites or candidates],
                    }
        offers.append(offer)
    context = {'request_handoff': offers} if offers else {}
    history = []
    for previous in plan.get('prior_check_requests', ()):
        if active not in (previous['start'], previous['edited_check']):
            continue
        entry = dict(previous)
        since = entry['request'].get('reply_robot_s')
        if _reading(since) and _reading(clock) and clock >= since:
            entry['seconds_since_request_reply'] = round(clock - since, 1)
        history.append(entry)
    if history:
        context['before_check_edit'] = {
            'records': history,
            'basis': "Your earlier command receipt and the advisor's estimate before you edited the check. "
                     "Use the current view to decide if that estimate still applies.",
        }
    return context


def launch_options(plan):
    """Relate currently ready work to the advisor's proposed background starts."""
    parents = {node['id']: node['after'] for node in plan['nodes']}
    ready = [key for key, after in parents.items() if not after]
    if len(ready) < 2:
        return {}
    options = []
    enabling = set()
    revisits = plan.get('revisits', [])
    process_starts = {row['start'] for row in revisits}
    for revisit in revisits:
        start = revisit['start']
        if start not in parents:
            continue
        ancestors = _ancestors(start, parents)
        roots = [node for node in ready if node in ancestors]
        if not roots:
            continue
        enabling.update(roots)
        during = revisit['during']
        options.append({'start': start, 'check': revisit['check'], 'ready_to_enable_start': roots,
                        'prior_process_starts': sorted((ancestors & process_starts) - {start}),
                        'advisor_suggested_during': during if during in parents and during not in ancestors else None})
    if not options or all(len(option['ready_to_enable_start']) == len(ready) for option in options):
        return {}
    return {'launch_options': {
        'processes': options, 'other_ready': [node for node in ready if node not in enabling],
        'basis': "Dependencies from the advisor's graph. Compare starting unattended work early with "
                 "taking nearby work on the way, including setup and return travel. Choose the next ready node."
    }}


def initial_segment(plan, *, prioritize_launch, select_launch=False):
    options = launch_options(plan)
    if not options:
        return plan, {}
    choices = options['launch_options']
    proposed = plan['next']
    choices['advisor_proposed_segment'] = list(proposed)
    if prioritize_launch or select_launch:
        roots = {key for row in choices['processes'] for key in row['ready_to_enable_start']}
        first = next((key for key in proposed if key in roots), None)
        if first is not None and first != proposed[0]:
            # This node is already ready. Moving only it cannot violate a precedence edge.
            plan = {**plan, 'next': [first, *(key for key in proposed if key != first)],
                    'initial_segment_order': {'source': 'ready prerequisite for background work',
                                              'advisor_next': list(proposed)}}
        if select_launch and first is not None and not plan.get('execution'):
            plan = {**plan, 'execution': {'active': first, 'completed': {},
                                          'basis': 'ready work from the advisor opening segment'}}
            choices['selected_work'] = first
            choices['selection_guidance'] = ('This ready work is currently selected. You control the next action '
                                            'and may select different ready work with update_plan.')
    return plan, options


def advance(plan, done, edited, clock, revision):
    """Called only on an accepted update. Edits retire obsolete scheduling advice."""
    nodes = {n['id'] for n in plan['nodes']}
    # An outstanding command remains part of the robot's history even when the
    # actor rewrites its inspection. Keep it separate from current instructions.
    historical = [r for r in plan.get('prior_check_requests', ())
                  if r['edited_check'] in nodes - edited and r['start'] not in edited]
    for row in plan.get('revisits', ()):
        if (row.get('handoff_request') and row['check'] in nodes & edited
                and row['start'] not in edited):
            historical.append({'start': row['start'], 'edited_check': row['check'],
                               **_handoff_commands(plan, row, revision),
                               'original_first_check_s': row['first_check_s'],
                               'original_completion_range_s': [row['completion_earliest_s'], row['completion_latest_s']],
                               'original_inspection_evidence': row['inspection_evidence']})
    if historical:
        plan['prior_check_requests'] = historical
    else:
        plan.pop('prior_check_requests', None)
    pending = [r for r in plan.get('revisits', []) if r['check'] in nodes
               and r['start'] not in edited and r['check'] not in edited]
    plan['revisits'] = [{**r, 'during': r['during'] if r['during'] in nodes - edited else None}
                        for r in pending]
    starts = {r['start'] for r in pending}
    anchors = {key: v for key, v in plan.get('reported_revisit_starts', {}).items() if key in starts}
    for key in starts.intersection(done):
        anchors[key] = {'revision': revision, 'robot_s': clock if _reading(clock) else None}
    plan['reported_revisit_starts'] = anchors


RETURN_GUIDANCE = """
At a work handoff, inspection_return identifies an inspection you left unfinished. Read active in the accepted update for the current selection. You can choose another ready node before moving.
"""


def inspection_return(plan, pending, checks, mode, *, inline_motor):
    proposed = plan['execution']['active']
    check = pending['check']
    # An inline selection already accompanies a specific motor command.
    if mode == 'select' and proposed is not None and proposed not in checks and not inline_motor:
        plan['execution']['active'] = check
        plan['execution']['selection_source'] = 'deferred_inspection'
        plan['next'] = [check]
    return {'inspection_return': {**pending, 'actor_proposed': proposed,
            'selected': plan['execution']['active'],
            'basis': 'You left this inspection pending and reported the intervening work complete.'}}


def return_after_work(current, plan, done, edited, ready, mode, *, inline_motor=False):
    """Offer a deferred inspection when the actor finishes the work it switched to."""
    previous = current.get('execution', {}).get('active')
    proposed = plan['execution']['active']
    anchors = plan.get('reported_revisit_starts', {})
    checks = {row['check']: row['start'] for row in plan.get('revisits', ())
              if row['start'] in anchors and row['check'] in ready}
    pending = plan.pop('deferred_inspection', None)
    if (pending and previous == pending['after_work'] and previous not in edited
            and checks.get(pending['check']) == pending['start']):
        if previous in done:
            return inspection_return(plan, pending, checks, mode, inline_motor=inline_motor)
        if proposed == previous:
            plan['deferred_inspection'] = pending

    if (previous in checks and proposed in ready and proposed not in checks
            and checks[previous] in current.get('reported_revisit_starts', {})):
        plan['deferred_inspection'] = {'start': checks[previous], 'check': previous, 'after_work': proposed}
        return {'deferred_inspection': plan['deferred_inspection']}
    return {}


def _command_stamp(name, arguments, body, previous_revision, previous_clock):
    observation = body.get('observation') or {}
    revision = observation.get('revision')
    clock = body.get('elapsed_robot_seconds')
    if (type(previous_revision) is not int or type(arguments.get('revision')) is not int
            or previous_revision != arguments['revision'] or type(revision) is not int
            or revision != previous_revision + 1 or observation.get('observation_mode') != 'rgb_only'
            or not _reading(previous_clock) or not _reading(clock) or clock < previous_clock
            or not accepted(body)):
        return None
    return {'command': arguments['primitive'] if name == 'act' else name, 'revision': revision,
            'request': previous_clock, 'reply': clock}


class PendingStartClock:
    """Time the robot's own control attempts while it is still working on a DAG start."""

    def __init__(self):
        self.owner = None
        self.last_observation = None
        self.controls = {}

    def reset(self):
        self.owner = self.last_observation = None
        self.controls.clear()

    def select(self, plan):
        plan = plan or {}
        active = plan.get('execution', {}).get('active')
        owner = None
        if active and any(row['start'] == active for row in plan.get('revisits', ())):
            owner = next(((active, node['work']) for node in plan['nodes'] if node['id'] == active), None)
        if self.owner != owner:
            self.reset()
            self.owner = owner

    def observe(self, plan, name, arguments, body, previous_revision, previous_clock):
        if name == 'initialize' or body.get('closed'):
            self.reset()
            return
        self.select(plan)
        if not self.owner or name not in ('act', 'look'):
            return
        stamp = _command_stamp(name, arguments, body, previous_revision, previous_clock)
        if stamp is None:
            self.reset()
            return
        if self.last_observation != (previous_revision, previous_clock):
            self.controls.clear()
        self.last_observation = (stamp['revision'], stamp['reply'])
        command = stamp['command']
        if (command in ('open', 'close', 'toggle_on', 'toggle_off')
                and recorded_request(body.get('effect') or {})):
            group = self.controls.setdefault(command, {'first': stamp, 'count': 0})
            group.update(last=stamp, count=group['count'] + 1)

    def context(self, start, revision, clock):
        if (not self.controls or not self.owner or start != self.owner[0]
                or self.last_observation != (revision, clock)):
            return {}

        def ages(stamp):
            return {'input_revision': stamp['revision'] - 1,
                    'requested_s_ago': round(clock - stamp['request'], 1),
                    'reply_s_ago': round(clock - stamp['reply'], 1)}

        rows = [{'command': command, 'count': group['count'], 'first': ages(group['first']),
                 **({'last': ages(group['last'])} if group['count'] > 1 else {})}
                for command, group in self.controls.items()]
        return {'control_attempt_times': rows,
                'time_basis': 'Robot seconds since your own requests and replies in this work. '
                              'Selections can concern different controls. Device state and processing time are unverified.'}


class RevisitCommandClock:
    """Keep a bounded suffix of commands timed by consecutive public RGB observations."""

    def __init__(self):
        self.commands = deque(maxlen=8)

    def observe(self, name, arguments, body, previous_revision, previous_clock):
        if name == 'initialize' or body.get('closed'):
            self.commands.clear()
            return
        if name not in ('act', 'look'):
            return
        stamp = _command_stamp(name, arguments, body, previous_revision, previous_clock)
        if stamp is None:
            self.commands.clear()
            return
        if self.commands:
            last = self.commands[-1]
            if last['revision'] != previous_revision or last['reply'] != previous_clock:
                self.commands.clear()
        self.commands.append(stamp)

    def offsets(self, anchor, revision, clock):
        if not self.commands or self.commands[-1]['revision'] != revision or self.commands[-1]['reply'] != clock:
            return []
        return [
            {'command': row['command'], 'input_revision': row['revision'] - 1,
             'request_s': round(row['request'] - anchor['robot_s'], 1),
             'reply_s': round(row['reply'] - anchor['robot_s'], 1)}
            for row in self.commands
            if row['revision'] > anchor['revision'] and row['request'] >= anchor['robot_s']
        ]


def context(plan, clock, revision, command_clock=None, pending_start_clock=None):
    ready = {n['id'] for n in plan['nodes'] if not n['after']}
    execution = plan.get('execution', {})
    rows = []
    for advice in plan.get('revisits', []):
        start = advice['start']
        anchor = plan.get('reported_revisit_starts', {}).get(start)
        if anchor is None and start != execution.get('active') and start not in execution.get('completed', {}):
            continue
        row = dict(advice)
        if row['during'] not in ready:
            row['during'] = None
        row['start_reported'] = start in execution.get('completed', {})
        row['robot_s_since_start_report'] = None
        if pending_start_clock is not None and not row['start_reported'] and start == execution.get('active'):
            row.update(pending_start_clock.context(start, revision, clock))
        if (anchor and type(revision) is int and type(anchor['revision']) is int and revision >= anchor['revision']
                and _reading(clock) and _reading(anchor['robot_s']) and clock >= anchor['robot_s']):
            row['robot_s_since_start_report'] = round(clock - anchor['robot_s'], 1)
            if command_clock is not None and advice['check'] == execution.get('active'):
                offsets = command_clock.offsets(anchor, revision, clock)
                if offsets:
                    row['recent_command_times_since_start_report'] = offsets
                    row['command_time_basis'] = (
                        'Robot seconds since your start report at each command request and reply. '
                        'The physical change can occur within the command. Actual process duration is unknown.'
                    )
            if anchor.get('public_start_work_requests'):
                from .start_work_clock import CLOCK_BASIS
                row['public_start_work_requests'] = anchor['public_start_work_requests']
                row['clock_basis'] = CLOCK_BASIS
        rows.append(row)
    return {'advisor_revisit_estimates': rows} if rows else {}
