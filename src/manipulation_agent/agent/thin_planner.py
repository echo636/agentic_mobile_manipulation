"""Ultra-thin zero-domain-assumption adapter over TaskGraphSession (pure Harness, CPU-only).

Strictly real-robot deployable and domain-neutral:
  - Zero simulator imports, zero private state access, zero domain vocabulary.
  - Compiles a compact, ergonomic model-facing JSON/DSL (~420 tok schema) directly into
    `TaskGraphSession.update_and_solve(...)` so all five emergent optimal scheduling modes
    (asynchronous passive overlap, capacity batching & return consolidation, minimum-reset
    ordering, bounded-buffer deadlock-breaking, and value-of-information observation
    scheduling) remain intact while slashing schema and output token overhead by ~4-5x.
  - Formats the solver output into an ultra-compact append-only JSON reply (~80-150 tok)
    that preserves high KV cache hit rates.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from ..contracts import SkillError
from .task_graph_planner import TaskGraphSession

THIN_PLANNER_TOOL: dict[str, Any] = {
    'name': 'plan_schedule',
    'description': (
        'Solve/update a general precondition & cost-aware spatiotemporal schedule (0 steps, 0 robot time). '
        'Inputs: here, hand, locations (id or {id,cap,place_pre}), travel (["A-B:sec" or "A->B:sec"]), '
        'vars ({k: bool|num|str|"unknown"|{domain,probs}}), entities ([{id,loc,movable,cap,size,place_pre}]), '
        'ops ([{id,loc,pre,eff,dur,hand,passive,passive_eff,resolves,repeatable,status,started_at_s}]), '
        'goals ({at:{e:L}, vars:[...], empty_hand}), done/started/remove_ops/remove_entities/reset.'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'properties': {
            'here': {'type': ['string', 'null']},
            'hand': {'type': ['string', 'null']},
            'locations': {'type': ['array', 'null'], 'maxItems': 32},
            'travel': {'type': ['array', 'null'], 'maxItems': 100, 'items': {'type': 'string'}},
            'vars': {'type': ['object', 'null']},
            'entities': {'type': ['array', 'null'], 'maxItems': 60, 'items': {'type': 'object'}},
            'ops': {'type': ['array', 'null'], 'maxItems': 60, 'items': {'type': 'object'}},
            'goals': {'type': ['object', 'null']},
            'done': {'type': ['array', 'null'], 'items': {'type': 'string'}},
            'started': {'type': ['array', 'null'], 'items': {'type': 'string'}},
            'remove_ops': {'type': ['array', 'null'], 'items': {'type': 'string'}},
            'remove_entities': {'type': ['array', 'null'], 'items': {'type': 'string'}},
            'reset': {'type': ['boolean', 'null']},
        },
    },
}

THIN_PLANNER_INSTRUCTION = (
    'Spatiotemporal planner (0 action steps, 0 robot time): when a task involves multiple locations, '
    'passive waiting durations, bounded capacities/batching, or precondition/ordering constraints, call '
    'plan_schedule once you know the layout or rough travel estimates (and pass done/started or newly '
    'observed facts on updates) to obtain a globally time- and travel-optimal step order before walking '
    'back and forth.'
)

_TRAVEL_RE = re.compile(r'^\s*([^\s:->]+)\s*(->|-)\s*([^\s:->]+)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*$')
_KNOWN_RE = re.compile(r'^\s*known\s*\(\s*([^\s()]+)\s*\)\s*$', re.IGNORECASE)
_AT_PRED_RE = re.compile(r'^\s*(?:at|loc)\s*\(\s*([^\s(),]+)\s*\)\s*(==|!=|=)\s*(.+?)\s*$', re.IGNORECASE)
_IN_PRED_RE = re.compile(r'^\s*in\s*\(\s*([^\s(),]+)\s*,\s*([^\s(),]+)\s*\)\s*$', re.IGNORECASE)
_HOLDING_RE = re.compile(r'^\s*holding\s*\(\s*([^\s(),]+)\s*\)\s*$', re.IGNORECASE)
_AT_SIGN_RE = re.compile(r'^\s*([^\s@!<>=]+)\s*@\s*(==|!=|=)?\s*([^\s@!<>=]+)\s*$')
_AT_EFF_RE = re.compile(r'^\s*(?:at|loc)\s*\(\s*([^\s(),]+)\s*\)\s*=\s*(.+?)\s*$', re.IGNORECASE)
_PRED_RE = re.compile(r'^\s*([^\s!<>=]+)\s*(==|!=|<=|>=|<|>|=)\s*(.+?)\s*$')
_EFF_RE = re.compile(r'^\s*([^\s+:<>=]+)\s*(\+=|=|max=|min=)\s*(.+?)\s*$', re.IGNORECASE)

PLAN_SKETCH_TOOL: dict[str, Any] = {
    'name': 'record_plan',
    'description': (
        'Save or update your concise plain-text global execution schedule (0 action steps, 0 robot time, no solver). '
        'Pass a short numbered plan covering parallel timed processes, room/location loop order, and batching; '
        'your latest plan stays pinned in view without bloating history.'
    ),
    'inputSchema': {
        'type': 'object',
        'additionalProperties': False,
        'required': ['plan'],
        'properties': {
            'plan': {'type': 'string', 'maxLength': 1500},
        },
    },
}


def _parse_scalar(raw: str) -> tuple[str, Any]:
    """Return (typed_key, typed_value) for TaskGraphSession predicate/effect dicts."""
    s = raw.strip()
    if (len(s) >= 2) and ((s[0] == s[-1] == '"') or (s[0] == s[-1] == "'")):
        return 'label', s[1:-1]
    low = s.lower()
    if low == 'true':
        return 'flag', True
    if low == 'false':
        return 'flag', False
    try:
        v = float(s)
        iv = int(round(v))
        return 'value', iv if abs(v - iv) <= 1e-9 else v
    except ValueError:
        return 'label', s


def parse_predicate_expr(expr: Any) -> dict[str, Any]:
    if isinstance(expr, dict):
        return deepcopy(expr)
    if not isinstance(expr, str) or not expr.strip():
        raise SkillError('invalid_task_graph_input', f'Invalid predicate expression: {expr!r}')
    km = _KNOWN_RE.match(expr)
    if km:
        return {'var': km.group(1), 'op': 'known'}
    am = _AT_PRED_RE.match(expr)
    if am:
        eid, raw_op, raw_val = am.group(1), am.group(2), am.group(3)
        tkey, tval = _parse_scalar(raw_val)
        return {'var': f'entity:{eid}.location', 'op': 'ne' if raw_op == '!=' else 'eq', tkey: tval}
    im = _IN_PRED_RE.match(expr)
    if im:
        eid, dst = im.group(1), im.group(2)
        return {'var': f'entity:{eid}.location', 'op': 'eq', 'label': dst.strip('"\'')}
    hm = _HOLDING_RE.match(expr)
    if hm:
        return {'var': 'hand', 'op': 'eq', 'label': hm.group(1).strip('"\'')}
    sm = _AT_SIGN_RE.match(expr)
    if sm:
        eid, raw_op, dst = sm.group(1), sm.group(2) or '==', sm.group(3)
        return {'var': f'entity:{eid}.location', 'op': 'ne' if raw_op == '!=' else 'eq', 'label': dst.strip('"\'')}
    m = _PRED_RE.match(expr)
    if not m:
        raise SkillError(
            'invalid_task_graph_input',
            f'Predicate {expr!r} must look like "var=true", "var>=2", "at(e)==L", "e@L", or "known(var)".',
        )
    var, raw_op, raw_val = m.group(1), m.group(2), m.group(3)
    op_map = {'=': 'eq', '==': 'eq', '!=': 'ne', '<=': 'le', '<': 'lt', '>=': 'ge', '>': 'gt'}
    tkey, tval = _parse_scalar(raw_val)
    return {'var': var, 'op': op_map[raw_op], tkey: tval}


def parse_effect_expr(expr: Any) -> dict[str, Any]:
    if isinstance(expr, dict):
        return deepcopy(expr)
    if not isinstance(expr, str) or not expr.strip():
        raise SkillError('invalid_task_graph_input', f'Invalid effect expression: {expr!r}')
    am = _AT_EFF_RE.match(expr)
    if am:
        eid, raw_val = am.group(1), am.group(2)
        tkey, tval = _parse_scalar(raw_val)
        return {'var': f'entity:{eid}.location', 'op': 'set', tkey: tval}
    sm = _AT_SIGN_RE.match(expr)
    if sm and (sm.group(2) in (None, '=')):
        eid, dst = sm.group(1), sm.group(3)
        return {'var': f'entity:{eid}.location', 'op': 'set', 'label': dst.strip('"\'')}
    m = _EFF_RE.match(expr)
    if not m:
        raise SkillError(
            'invalid_task_graph_input',
            f'Effect {expr!r} must look like "var=true", "var+=1", "at(e)=L", or "e@L".',
        )
    var, raw_op, raw_val = m.group(1), m.group(2).lower(), m.group(3)
    op_map = {'=': 'set', '+=': 'add', 'max=': 'max', 'min=': 'min'}
    tkey, tval = _parse_scalar(raw_val)
    return {'var': var, 'op': op_map[raw_op], tkey: tval}


def parse_travel_edge(edge: Any) -> dict[str, Any]:
    if isinstance(edge, dict):
        return deepcopy(edge)
    if not isinstance(edge, str):
        raise SkillError('invalid_task_graph_input', f'Travel edge must be "A-B:secs" or "A->B:secs", got {edge!r}')
    m = _TRAVEL_RE.match(edge)
    if not m:
        raise SkillError(
            'invalid_task_graph_input',
            f'Travel edge {edge!r} must match "A-B:secs" (bidirectional) or "A->B:secs" (directed).',
        )
    u, arrow, v, cost = m.group(1), m.group(2), m.group(3), float(m.group(4))
    return {
        'from_location': u,
        'to_location': v,
        'cost_s': cost,
        'bidirectional': (arrow == '-'),
    }


def expand_thin_arguments(args: dict[str, Any]) -> dict[str, Any]:
    """Translate compact `plan_schedule` arguments into `TaskGraphSession.update_and_solve` schema."""
    if not isinstance(args, dict):
        raise SkillError('invalid_task_graph_input', 'Arguments must be a JSON object.')
    graph: dict[str, Any] = {}
    if args.get('here') is not None:
        graph['agent_location'] = args['here']
    if args.get('hand') is not None:
        graph['hand_entity'] = args['hand']

    if args.get('locations') is not None:
        locs = []
        for item in args['locations']:
            if isinstance(item, str):
                locs.append({'id': item})
            elif isinstance(item, dict):
                row: dict[str, Any] = {'id': item['id']}
                if item.get('cap') is not None or item.get('capacity') is not None:
                    row['capacity'] = item.get('cap') if item.get('cap') is not None else item.get('capacity')
                pre = item.get('place_pre') if item.get('place_pre') is not None else item.get('place_preconditions')
                if pre is not None:
                    row['place_preconditions'] = [parse_predicate_expr(p) for p in pre]
                locs.append(row)
            else:
                raise SkillError('invalid_task_graph_input', f'Invalid location entry: {item!r}')
        graph['locations'] = locs

    if args.get('travel') is not None:
        graph['travel_cost'] = [parse_travel_edge(e) for e in args['travel']]

    if args.get('vars') is not None:
        raw_vars = args['vars']
        if not isinstance(raw_vars, dict):
            raise SkillError('invalid_task_graph_input', 'vars must be an object mapping variable name to value.')
        sv_list = []
        for k, v in raw_vars.items():
            if isinstance(v, dict):
                entry: dict[str, Any] = {'name': str(k)}
                if 'domain' in v and v['domain'] is not None:
                    dom = v['domain']
                    if dom and all(isinstance(x, str) for x in dom):
                        entry['label_domain'] = list(dom)
                    else:
                        entry['domain'] = list(dom)
                    entry['unknown'] = True
                if 'label_domain' in v and v['label_domain'] is not None:
                    entry['label_domain'] = list(v['label_domain'])
                    entry['unknown'] = True
                probs = v.get('probs') if v.get('probs') is not None else v.get('probabilities')
                if probs is not None:
                    entry['probabilities'] = list(probs)
                if 'unknown' in v and v['unknown'] is not None:
                    entry['unknown'] = bool(v['unknown'])
                for sk in ('value', 'flag', 'label'):
                    if sk in v and v[sk] is not None:
                        entry[sk] = v[sk]
                sv_list.append(entry)
            elif v == 'unknown' or v == '?':
                sv_list.append({'name': str(k), 'unknown': True})
            elif isinstance(v, bool):
                sv_list.append({'name': str(k), 'flag': v, 'unknown': False})
            elif isinstance(v, (int, float)):
                sv_list.append({'name': str(k), 'value': v, 'unknown': False})
            else:
                sv_list.append({'name': str(k), 'label': str(v), 'unknown': False})
        graph['state_vars'] = sv_list

    if args.get('entities') is not None:
        ents = []
        for ent in args['entities']:
            if not isinstance(ent, dict) or not ent.get('id'):
                raise SkillError('invalid_task_graph_input', f'Invalid entity entry: {ent!r}')
            row = {'id': ent['id']}
            loc = ent.get('loc') if 'loc' in ent else ent.get('location')
            if loc is not None:
                row['location'] = loc
            row['movable'] = True if ent.get('movable') is None else bool(ent['movable'])
            cap = ent.get('cap') if ent.get('cap') is not None else ent.get('capacity')
            if cap is not None:
                row['capacity'] = cap
            if ent.get('size') is not None:
                row['size'] = ent['size']
            pre = ent.get('place_pre') if ent.get('place_pre') is not None else ent.get('place_preconditions')
            if pre is not None:
                row['place_preconditions'] = [parse_predicate_expr(p) for p in pre]
            ents.append(row)
        graph['entities'] = ents

    if args.get('ops') is not None:
        ops = []
        for op in args['ops']:
            if not isinstance(op, dict) or not op.get('id'):
                raise SkillError('invalid_task_graph_input', f'Invalid operation entry: {op!r}')
            row: dict[str, Any] = {'id': op['id']}
            loc = op.get('loc') if 'loc' in op else op.get('location')
            if loc is not None:
                row['location'] = loc
            pre = op.get('pre') if op.get('pre') is not None else op.get('preconditions')
            if pre is not None:
                row['preconditions'] = [parse_predicate_expr(p) for p in pre]
            eff = op.get('eff') if op.get('eff') is not None else op.get('effects')
            if eff is not None:
                row['effects'] = [parse_effect_expr(e) for e in eff]
            peff = op.get('passive_eff') if op.get('passive_eff') is not None else op.get('passive_effects')
            if peff is not None:
                row['passive_effects'] = [parse_effect_expr(e) for e in peff]
            dur = op.get('dur') if op.get('dur') is not None else op.get('active_duration_s')
            if dur is not None:
                row['active_duration_s'] = dur
            hand = op.get('hand') if op.get('hand') is not None else op.get('occupies_hand')
            if hand is not None:
                row['occupies_hand'] = bool(hand)
            passive = op.get('passive') if op.get('passive') is not None else op.get('passive_duration_s')
            if passive is not None:
                row['passive_duration_s'] = passive
            res = op.get('resolves') if op.get('resolves') is not None else op.get('resolves_unknowns')
            if res is not None:
                row['resolves_unknowns'] = list(res)
            if op.get('repeatable') is not None:
                row['repeatable'] = bool(op['repeatable'])
            if op.get('status') is not None:
                row['status'] = op['status']
            if op.get('started_at_s') is not None:
                row['started_at_s'] = op['started_at_s']
            ops.append(row)
        graph['operations'] = ops

    if args.get('goals') is not None:
        g_in = args['goals']
        if not isinstance(g_in, dict):
            raise SkillError('invalid_task_graph_input', 'goals must be an object.')
        g_out: dict[str, Any] = {}
        if g_in.get('at') is not None:
            if not isinstance(g_in['at'], dict):
                raise SkillError('invalid_task_graph_input', 'goals.at must map entity_id to location.')
            g_out['entity_locations'] = [
                {'entity_id': str(eid), 'location': str(dst)} for eid, dst in g_in['at'].items()
            ]
        if g_in.get('vars') is not None:
            g_out['predicates'] = [parse_predicate_expr(p) for p in g_in['vars']]
        if g_in.get('empty_hand') is not None:
            g_out['require_empty_hand'] = bool(g_in['empty_hand'])
        graph['goals'] = g_out

    return {
        'graph': graph or None,
        'completed_operations': args.get('done'),
        'started_passive_operations': args.get('started'),
        'remove_operations': args.get('remove_ops'),
        'remove_entities': args.get('remove_entities'),
        'reset': args.get('reset'),
    }


def _fmt_step(s: dict[str, Any]) -> str:
    idx = s.get('step_index', '')
    kind = s.get('kind', 'step')
    op_id = s.get('op_id') or kind
    loc = s.get('location')
    frm = s.get('from_location')
    trav = s.get('travel_cost_s') or 0.0
    t0 = s.get('start_time_s')
    t1 = s.get('end_time_s')
    t_str = f' [{t0:.0f}->{t1:.0f}s]' if isinstance(t0, (int, float)) and isinstance(t1, (int, float)) else ''
    mv_str = f' (move {frm}->{loc} {trav:.0f}s)' if trav and frm and loc and frm != loc else ''
    if kind == 'wait_passive' or kind == 'wait':
        w = s.get('wait_duration_s')
        w_str = f' {w:.0f}s' if isinstance(w, (int, float)) else ''
        return f'{idx}. {op_id}{w_str}{t_str}'
    pr = s.get('passive_ready_time_s')
    pr_str = f' (ready@{pr:.0f}s)' if isinstance(pr, (int, float)) else ''
    loc_str = f' @{loc}' if loc else ''
    return f'{idx}. {op_id}{loc_str}{mv_str}{t_str}{pr_str}'


def compact_plan_reply(raw: dict[str, Any]) -> dict[str, Any]:
    """Compress `TaskGraphSession.update_and_solve` output to ~80-150 tokens."""
    plan = raw.get('plan')
    pub = raw.get('public_status') or {}
    if not isinstance(plan, dict):
        return {
            'ok': True,
            'clock_s': pub.get('episode_robot_time_s', 0.0),
            'plan': None,
            'note': 'Provide locations/entities/ops/goals to compute a schedule.',
        }
    steps = [_fmt_step(s) for s in (plan.get('ordered_steps') or [])]
    out: dict[str, Any] = {
        'ok': True,
        'status': plan.get('status'),
        'complete': bool(plan.get('complete')),
        'clock_s': plan.get('starting_clock_s', pub.get('episode_robot_time_s', 0.0)),
        'est_remaining_s': plan.get('estimated_remaining_s'),
        'travel_s': plan.get('total_travel_cost_s'),
        'idle_wait_s': plan.get('total_idle_wait_s'),
        'steps': steps,
        'next': steps[0] if steps else None,
    }
    if plan.get('replan_after_observation'):
        out['replan_after_obs'] = True
    branches = plan.get('contingent_branches') or []
    if branches:
        out['branches'] = [
            {
                'obs': b.get('observation'),
                'prob': b.get('probability'),
                'est_remaining_s': b.get('estimated_remaining_s'),
                'steps': [_fmt_step(s) for s in (b.get('ordered_steps') or [])[:8]],
            }
            for b in branches[:4]
        ]
    if plan.get('assumptions'):
        out['assumptions'] = list(plan['assumptions'])[:3]
    return out


def thin_planner_catalog(catalog: list[dict[str, Any]], *, enabled: bool = False) -> list[dict[str, Any]]:
    if not enabled:
        return catalog
    existing = {spec['name'] for spec in catalog}
    out = [deepcopy(spec) for spec in catalog]
    if THIN_PLANNER_TOOL['name'] not in existing:
        out.append(deepcopy(THIN_PLANNER_TOOL))
    return out


def plan_sketch_catalog(catalog: list[dict[str, Any]], *, enabled: bool = False) -> list[dict[str, Any]]:
    if not enabled:
        return catalog
    existing = {spec['name'] for spec in catalog}
    out = [deepcopy(spec) for spec in catalog]
    if PLAN_SKETCH_TOOL['name'] not in existing:
        out.append(deepcopy(PLAN_SKETCH_TOOL))
    return out


def _diagnose_incomplete_graph(expanded: dict[str, Any]) -> str | None:
    graph = expanded.get('graph')
    if not isinstance(graph, dict):
        return None
    produced: set[str] = set()
    for sv in graph.get('state_vars') or []:
        if isinstance(sv, dict) and sv.get('name'):
            produced.add(str(sv['name']))
    for op in graph.get('operations') or []:
        if not isinstance(op, dict):
            continue
        for eff in (*(op.get('effects') or []), *(op.get('passive_effects') or [])):
            if isinstance(eff, dict) and eff.get('var'):
                produced.add(str(eff['var']))
    missing_preds: list[str] = []
    for op in graph.get('operations') or []:
        for p in (op.get('preconditions') or []) if isinstance(op, dict) else []:
            v = str(p.get('var', '')) if isinstance(p, dict) else ''
            if v and not v.startswith('entity:') and v != 'hand' and v not in produced and v not in missing_preds:
                missing_preds.append(v)
    for p in ((graph.get('goals') or {}).get('predicates') or []):
        v = str(p.get('var', '')) if isinstance(p, dict) else ''
        if v and not v.startswith('entity:') and v != 'hand' and v not in produced and v not in missing_preds:
            missing_preds.append(v)
    if missing_preds:
        return f'Unproduced vars in pre/goals (check spelling or add producer op): {missing_preds[:6]}'
    return 'Check preconditions/cycle or entity constraints; keep only relevant entities.'


def solve_thin_schedule(session: TaskGraphSession, arguments: dict[str, Any]) -> dict[str, Any]:
    expanded = expand_thin_arguments(arguments)
    raw = session.update_and_solve(expanded)
    reply = compact_plan_reply(raw)
    if not reply.get('complete') and reply.get('status') == 'partial_or_blocked':
        diag = _diagnose_incomplete_graph(expanded)
        if diag:
            reply['hint'] = diag
    return reply
