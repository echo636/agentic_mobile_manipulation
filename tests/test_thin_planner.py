"""Pure CPU unit tests for ultra-thin upper-layer planner & visual-memory rev shorthand."""
from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from manipulation_agent.agent.task_graph_planner import TaskGraphSession
from manipulation_agent.agent.thin_planner import (
    THIN_PLANNER_INSTRUCTION,
    THIN_PLANNER_TOOL,
    solve_thin_schedule,
    thin_planner_catalog,
)
from manipulation_agent.agent.vista_harness import VisualMemoryStore

REPO_ROOT = Path(__file__).resolve().parents[1]

_FORBIDDEN_DOMAIN_WORDS = [
    'timed_processes', 'timed_process', 'carriers', 'carrier',
    'appliance', 'appliances', 'microwave', 'washer', 'dryer',
    'kettle', 'tray', 'basket', 'rag', 'knife', 'soak',
    'clean_to_dirty', 'refrigerator', 'laundry', 'kiln',
    'hotdog', 'kitchen', 'bedroom', 'patio',
]


def test_thin_planner_zero_domain_words_and_compact_schema() -> None:
    src = (REPO_ROOT / 'src/manipulation_agent/agent/thin_planner.py').read_text(encoding='utf-8')
    pat = re.compile('|'.join(rf'\b{w}\b' for w in _FORBIDDEN_DOMAIN_WORDS), re.IGNORECASE)
    assert pat.search(src) is None
    assert pat.search(THIN_PLANNER_INSTRUCTION) is None
    assert pat.search(json.dumps(THIN_PLANNER_TOOL)) is None
    assert 'omnigibson' not in src.lower()
    assert 'bddl' not in src.lower()
    # Schema must stay dramatically slimmer than raw plan_task_graph (~6.6k chars)
    assert len(json.dumps(THIN_PLANNER_TOOL)) < 2600


def test_thin_planner_default_off_and_catalog() -> None:
    base = [{'name': 'act', 'inputSchema': {}}]
    assert thin_planner_catalog(base, enabled=False) == base
    enabled = thin_planner_catalog(base, enabled=True)
    assert [t['name'] for t in enabled] == ['act', 'plan_schedule']


def test_thin_planner_parallel_passive_overlap() -> None:
    sess = TaskGraphSession()
    reply = solve_thin_schedule(sess, {
        'here': 'L1',
        'travel': ['L1-L2:20'],
        'vars': {'proc_done': False, 'errand_done': False},
        'ops': [
            {'id': 'start_proc', 'loc': 'L1', 'dur': 10, 'hand': False, 'passive': 120, 'passive_eff': ['proc_done=true']},
            {'id': 'do_errand', 'loc': 'L2', 'dur': 10, 'eff': ['errand_done=true']},
        ],
        'goals': {'vars': ['proc_done=true', 'errand_done=true']},
    })
    assert reply['ok'] is True
    assert reply['complete'] is True
    assert reply['status'] == 'optimal'
    # Should start start_proc FIRST so do_errand overlaps with the 120s passive wait
    assert 'start_proc' in reply['steps'][0]
    assert reply['est_remaining_s'] <= 135.0
    assert len(json.dumps(reply)) < 600


def test_thin_planner_capacity_batching_and_incremental_done() -> None:
    sess = TaskGraphSession()
    reply = solve_thin_schedule(sess, {
        'here': 'L1',
        'travel': ['L1-L2:60'],
        'entities': [
            {'id': 'c1', 'loc': 'L1', 'movable': True, 'cap': 3},
            {'id': 'e1', 'loc': 'L1'},
            {'id': 'e2', 'loc': 'L1'},
            {'id': 'e3', 'loc': 'L1'},
        ],
        'goals': {'at': {'e1': 'L2', 'e2': 'L2', 'e3': 'L2'}, 'empty_hand': True},
    })
    assert reply['ok'] is True and reply['complete'] is True
    # Batching via movable capacity-3 entity beats 3 solo round trips (5*60 = 300s travel)
    assert reply['travel_s'] <= 65.0

    # Incremental update via done/reset
    reply2 = solve_thin_schedule(sess, {'reset': True, 'here': 'L1', 'vars': {'a': False},
                                        'ops': [{'id': 'op_a', 'loc': 'L1', 'dur': 5, 'eff': ['a=true']}],
                                        'goals': {'vars': ['a=true']}})
    assert reply2['complete'] is True
    reply3 = solve_thin_schedule(sess, {'done': ['op_a']})
    assert reply3['complete'] is True and reply3['steps'] == []


def test_thin_planner_bounded_buffer_swap() -> None:
    sess = TaskGraphSession()
    reply = solve_thin_schedule(sess, {
        'here': 'L1',
        'locations': [
            {'id': 'L1', 'cap': 1},
            {'id': 'L2', 'cap': 1},
            {'id': 'L_buf', 'cap': 1},
        ],
        'travel': ['L1-L2:10', 'L1-L_buf:5', 'L2-L_buf:5'],
        'entities': [
            {'id': 'e1', 'loc': 'L1'},
            {'id': 'e2', 'loc': 'L2'},
        ],
        'goals': {'at': {'e1': 'L2', 'e2': 'L1'}, 'empty_hand': True},
    })
    assert reply['ok'] is True and reply['complete'] is True
    assert any('L_buf' in s for s in reply['steps'])


def test_vista_shorthand_rev_resolution() -> None:
    vm = VisualMemoryStore()
    vm.observe('initialize', {}, {
        'ok': True,
        'observation': {
            'revision': 3,
            'images': [
                {'view': 'front', 'image_ref': 'rgb-00003-front'},
                {'view': 'back', 'image_ref': 'rgb-00003-back'},
            ],
        },
    })
    assert vm._resolve_shorthand_ref('rev:3:front') == 'rgb-00003-front'
    assert vm._resolve_shorthand_ref('3:back') == 'rgb-00003-back'
    assert vm._resolve_shorthand_ref('rgb-00003-front') == 'rgb-00003-front'
    assert vm._resolve_shorthand_ref('rev:99:front') == 'rev:99:front'


def test_thin_planner_scales_to_16_op_multi_wave_passive_dag() -> None:
    """16-op multi-wave passive DAG must solve fast (<5s) with high passive overlap (no no-op loops)."""
    import time

    s = TaskGraphSession()
    t0 = time.monotonic()
    reply = solve_thin_schedule(s, {
        'here': 'S3',
        'travel': [
            'N1-N2:5', 'N2-N3:5', 'N3-N4:5', 'N4-N5:5',
            'S1-S2:5', 'S2-S3:5', 'S3-S4:5', 'S4-S5:5',
            'N1-S1:4', 'N2-S2:4', 'N3-S3:4', 'N4-S4:4', 'N5-S5:4',
        ],
        'ops': [
            {'id': 'op1', 'loc': 'N1', 'dur': 12, 'eff': ['v1=true']},
            {'id': 'op2', 'loc': 'N2', 'pre': ['v1=true'], 'dur': 12, 'eff': ['v2=true']},
            {'id': 'op3', 'loc': 'S3', 'pre': ['v2=true'], 'dur': 10, 'eff': ['v3=true'], 'passive': 40, 'passive_eff': ['p3=true']},
            {'id': 'op4', 'loc': 'S2', 'pre': ['v2=true'], 'dur': 10, 'passive': 40, 'passive_eff': ['p4=true']},
            {'id': 'op5', 'loc': 'S1', 'pre': ['v2=true'], 'dur': 12, 'passive': 120, 'passive_eff': ['p5=true']},
            {'id': 'op6', 'loc': 'N3', 'pre': ['v3=true'], 'dur': 16, 'passive': 80, 'passive_eff': ['p6=true']},
            {'id': 'op7', 'loc': 'N5', 'dur': 15, 'eff': ['v7=true']},
            {'id': 'op8', 'loc': 'S5', 'dur': 6, 'eff': ['v8=true']},
            {'id': 'op9', 'loc': 'N3', 'pre': ['p6=true', 'v8=true'], 'dur': 8, 'eff': ['v9=true'], 'passive': 90, 'passive_eff': ['p9=true']},
            {'id': 'op10', 'loc': 'S3', 'pre': ['v9=true'], 'dur': 10, 'eff': ['v10=true']},
            {'id': 'op11', 'loc': 'N4', 'pre': ['v10=true'], 'dur': 12, 'eff': ['v11=true']},
            {'id': 'op12', 'loc': 'N3', 'pre': ['v11=true'], 'dur': 6, 'passive': 85, 'passive_eff': ['p12=true']},
            {'id': 'op13', 'loc': 'S1', 'pre': ['p5=true'], 'dur': 8, 'passive': 60, 'passive_eff': ['p13=true']},
            {'id': 'op14', 'loc': 'N3', 'pre': ['p9=true', 'p12=true'], 'dur': 6, 'eff': ['v14=true']},
            {'id': 'op15', 'loc': 'S1', 'pre': ['p13=true'], 'dur': 6, 'eff': ['v15=true']},
            {'id': 'op16', 'loc': 'S3', 'pre': ['p3=true', 'p4=true', 'v7=true', 'v14=true', 'v15=true'], 'dur': 10, 'eff': ['done=true']},
        ],
        'goals': {'vars': ['done=true']},
    })
    elapsed = time.monotonic() - t0
    assert elapsed < 5.0
    assert reply['ok'] is True and reply['complete'] is True
    assert len(reply['steps']) == 16
    assert (reply.get('idle_wait_s') or 0.0) <= 15.0


def test_thin_planner_shorthand_and_inert_entity_pruning() -> None:
    """at(e)==L, e@L, explicit entity writers, and unreferenced movable entities must solve cleanly."""
    from manipulation_agent.agent.thin_planner import PLAN_SKETCH_TOOL, parse_effect_expr, parse_predicate_expr

    assert parse_predicate_expr('at(x)==L1') == {'var': 'entity:x.location', 'op': 'eq', 'label': 'L1'}
    assert parse_predicate_expr('x@L1') == {'var': 'entity:x.location', 'op': 'eq', 'label': 'L1'}
    assert parse_effect_expr('at(x)=L2') == {'var': 'entity:x.location', 'op': 'set', 'label': 'L2'}
    assert parse_effect_expr('x@L2') == {'var': 'entity:x.location', 'op': 'set', 'label': 'L2'}

    s = TaskGraphSession()
    reply = solve_thin_schedule(s, {
        'here': 'L1',
        'locations': ['L1', 'L2'],
        'travel': ['L1-L2:10'],
        'entities': [
            {'id': 'e1', 'loc': 'L1', 'movable': True},
            {'id': 'inert1', 'loc': 'L1', 'movable': True},
            {'id': 'inert2', 'loc': 'L2', 'movable': True},
        ],
        'ops': [
            {'id': 'prep', 'loc': 'L1', 'pre': ['at(e1)==L1'], 'dur': 5, 'passive': 30, 'passive_eff': ['ready=true']},
            {'id': 'deliver', 'loc': 'L2', 'pre': ['ready=true'], 'dur': 5, 'eff': ['at(e1)=L2']},
        ],
        'goals': {'at': {'e1': 'L2'}, 'vars': ['ready=true']},
    })
    assert reply['ok'] is True and reply['complete'] is True
    # Explicit entity writer must NOT be bypassed by raw pick/place before ready=true!
    assert reply['steps'][0].startswith('1. prep')
    assert any('deliver' in st for st in reply['steps'])
    assert not any('inert' in st for st in reply['steps'])
    assert PLAN_SKETCH_TOOL['name'] == 'record_plan'
