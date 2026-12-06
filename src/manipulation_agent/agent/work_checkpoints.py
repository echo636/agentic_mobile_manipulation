"""Actor-reported partial progress on unfinished nodes of the original planning DAG."""
from __future__ import annotations


ACTOR_INSTRUCTION = """
At a work boundary, distinguish the outcome you observed from a requirement you still need to verify. In update_plan, use partial for an unfinished node: record the observation and the remaining work or check. You can continue that node or select independent ready work in the same call. If only part of a prerequisite is needed elsewhere, you can split the work with the existing graph edits. Use read_plan to recover your saved work and evidence locally. Report a node in completed once you have evidence for its whole outcome.
"""

PLANNER_INSTRUCTION = """
The previous plan may contain partial work reported by the actor. Keep the stable id for each such unfinished node when revising the graph. Use its recorded observation and remaining check to plan the next useful work. These notes are the actor's reports.
"""


def update_tool(spec):
    """Extend a copy so other routes in the same process keep their original schema."""
    text = {'type': 'string', 'minLength': 1}
    note = {'anyOf': [text, {'type': 'array', 'minItems': 1, 'items': text}]}
    item = {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'id': {'type': 'string', 'minLength': 1},
            'observed': note,
            'remaining': note,
        },
        'required': ['id', 'observed', 'remaining'],
    }
    schema = spec['inputSchema']
    return {
        **spec,
        'description': spec['description'] + ' Optional partial entries save observations and outstanding work on unfinished nodes.',
        'inputSchema': {**schema, 'properties': {**schema['properties'], 'partial': {'type': 'array', 'items': item}}},
    }


def note_text(value):
    lines = value if isinstance(value, list) else [value]
    if not lines or not all(isinstance(line, str) and line.strip() for line in lines):
        raise ValueError('Give the observation and remaining work as text or a nonempty list of text items.')
    return '\n'.join(line.strip() for line in lines)


def pending_notes(previous, entries, remaining_nodes, revision):
    """Carry notes only for retained nodes. Completion and explicit removal retire them."""
    if not isinstance(entries, list):
        raise ValueError('Partial work must be a list of entries.')
    remaining_ids = {node['id'] for node in remaining_nodes}
    notes = {key: value for key, value in previous.items() if key in remaining_ids}
    seen = set()
    for row in entries:
        if (not isinstance(row, dict) or set(row) != {'id', 'observed', 'remaining'}
                or not isinstance(row['id'], str)):
            raise ValueError('Each partial entry needs a node id, an observation, and the remaining work.')
        key = row['id']
        observed, remaining = note_text(row['observed']), note_text(row['remaining'])
        if key in seen or key not in remaining_ids:
            raise ValueError('Use one partial entry per unfinished node with an observation and a remaining check.')
        seen.add(key)
        notes[key] = {'observed': observed, 'remaining': remaining, 'revision': revision}
    return notes
