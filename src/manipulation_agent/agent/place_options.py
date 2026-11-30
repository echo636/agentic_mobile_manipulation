"""Harness options --place-names and --place-return on the MCP proxy (2026-11-21, both default off).

--place-names: act and look accept an optional name_here (text, at most 40 characters): the place where the robot is
after this call gets that name in state_memory. A navigate_to whose name_here matches an existing name is merged into
that place. The name is the model's own; nothing is recognised by the harness. A wrong name never blocks the action.
--place-return: act gets the primitive return_to with option place (a name given with name_here, or a loc id from
state_memory). The proxy resolves it to the observation revision of that place's latest visit and calls the bridge
act with return_revision; poses, routes and lengths stay on the bridge. Unknown places are refused without a step.
With both off, the catalog and every call are untouched (byte-identical model-visible content).
"""
from __future__ import annotations

from copy import deepcopy

NAME_MAX = 40
NAME_SCHEMA = {
    'type': ['string', 'null'],
    'maxLength': NAME_MAX,
    'description': 'Optional short name (1-40 chars, or null) to label the robot\'s current area in state_memory.',
}
PLACE_SCHEMA = {
    'type': ['string', 'null'],
    'maxLength': NAME_MAX,
    'description': 'For primitive="return_to": a place name you gave with name_here or a loc_N id from state_memory (otherwise null).',
}
NAME_TEXT = (' Optional name_here (1-40 chars, or null) labels the area where the robot is after this call '
             'in state_memory so you can recognize or return to it later.')
RETURN_TEXT = (' Use primitive="return_to" with target=null and place="<name or loc_N>" (a name you gave with '
               'name_here or a visited loc id from state_memory) to drive straight back to that visited spot in one '
               'step; travel time is charged as usual.')
NAME_HELP = 'name_here must be text of 1 to 40 characters, for example {"name_here": "kitchen counter"}.'


TRAVEL_TEXT = ('state_memory.travel_from_here lists the measured drive (meters / robot seconds) from where the robot '
               'is now to each listed place; return_to is one call but drives the whole way.')


def place_instructions(*, names=False, ret=False, travel=False):
    """Concise generic guidance for active place naming / return_to options (empty string when all off)."""
    base = _place_instructions(names=names, ret=ret)
    if travel:
        return (base + ' ' + TRAVEL_TEXT).strip()
    return base


def _place_instructions(*, names=False, ret=False):
    if names and ret:
        return (
            'Place naming and return: when you arrive at a useful area or work spot, pass optional name_here '
            '(1-40 chars) on act or look to label that location in state_memory. '
            'To go back to any labeled or previously visited spot later in one step, call act with '
            'primitive="return_to", target=null, place="<name or loc_N>", and the latest revision.'
        )
    if names:
        return (
            'Place naming: when you arrive at a useful area or work spot, pass optional name_here '
            '(1-40 chars) on act or look to label that location in state_memory.'
        )
    if ret:
        return (
            'Place return: to go back to any previously visited location listed in state_memory in one step, '
            'call act with primitive="return_to", target=null, place="<loc_N>", and the latest revision.'
        )
    return ''


def place_catalog(catalog, *, names=False, ret=False):
    """The model-facing catalog: adds name_here / return_to+place; hides the bridge-only return_revision."""
    if not (names or ret):
        return catalog
    out = []
    for spec in catalog:
        spec = deepcopy(spec)
        props = spec.get('inputSchema', {}).get('properties', {})
        if spec['name'] in ('act', 'look') and names:
            props['name_here'] = deepcopy(NAME_SCHEMA)
            spec['description'] = spec.get('description', '') + NAME_TEXT
        if spec['name'] == 'act':
            props.pop('return_revision', None)
            if ret:
                enum = props.get('primitive', {}).get('enum')
                if isinstance(enum, list) and 'return_to' not in enum:
                    enum.append('return_to')
                props['place'] = deepcopy(PLACE_SCHEMA)
                spec['description'] = spec.get('description', '') + RETURN_TEXT
        out.append(spec)
    return out


def refusal(message):
    return {'ok': False, 'error': {'code': 'invalid_arguments', 'action_step_used': False,
                                   'world_may_have_changed': False, 'message': message}}


def prepare(name, arguments, memory, *, names=False, ret=False):
    """-> (forward_arguments, observe_arguments, name_here, early_result). Without options: unchanged."""
    if not (names or ret) or name not in ('act', 'look') or not isinstance(arguments, dict):
        return arguments, arguments, None, None
    forward = dict(arguments)
    name_here = forward.pop('name_here', None) if names else None
    place = forward.pop('place', None) if ret else None
    observe = dict(forward)
    if name == 'act' and ret and forward.get('primitive') == 'return_to':
        resolved = memory.resolve_place(place) if memory is not None else None
        if resolved is None:
            known = list(memory.named_places()) if memory is not None else []
            return forward, observe, name_here, refusal(
                'return_to needs place = a name you gave with name_here'
                + (f' ({", ".join(chr(34) + k + chr(34) for k in known[:8])})' if known else '')
                + ' or a loc id from state_memory, and target=null, e.g. {"primitive": "return_to", "target": null, '
                  '"place": "loc_3", "revision": <latest revision>}.')
        loc, revision = resolved
        forward['return_revision'] = revision
        observe = {**observe, 'primitive': 'navigate_to', 'location': loc}
    elif name == 'act' and names and forward.get('primitive') == 'navigate_to' and memory is not None:
        loc = memory.location_for_name(name_here) if isinstance(name_here, str) else None
        if loc is not None:
            observe = {**observe, 'location': loc}
    return forward, observe, name_here, None


def apply_name(result, memory, name_here):
    """After the call: bind name_here to the current place and report it (never blocks the action)."""
    if name_here is None or memory is None or not isinstance(result, dict):
        return result
    if not isinstance(name_here, str) or not name_here.strip() or len(name_here.strip()) > NAME_MAX:
        result['place_name'] = {'recorded': False, 'message': 'The name was not recorded. ' + NAME_HELP}
        return result
    error = result.get('error') if isinstance(result.get('error'), dict) else {}
    if error.get('action_step_used') is False:
        return result   # refused calls do not move the robot; nothing to name
    note = memory.name_location(memory.current_location, name_here)
    result['place_name'] = {'recorded': not note.get('ignored'), 'place': note.get('location'),
                            'name': note.get('name'), 'message': note.get('message')}
    return result


def load_memory(path):
    """The proxy state_memory saved by save_memory (rolling handoffs restart the proxy), or None."""
    import pickle
    from pathlib import Path
    try:
        with Path(path).open('rb') as stream:
            return pickle.load(stream)
    except Exception:
        return None


def save_memory(memory, path):
    import os
    import pickle
    from pathlib import Path
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    try:
        with tmp.open('wb') as stream:
            pickle.dump(memory, stream)
        os.replace(tmp, path)
    except Exception:
        pass
