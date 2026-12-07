from itertools import permutations
import json

import pytest

from manipulation_agent.agent.advisor_ordering import OrderedRequest, simulate_orders


def graph():
    ids = ['a', 'b', 'collect_a', 'collect_b']
    nodes = [dict(id=k, work=k, after=[k[-1]] if k.startswith('collect') else []) for k in ids]
    rows = [dict(id=k, active_s=2, passive_s=15 if k=='b' else 0, entry='here', exit='here',
                 resource=None, basis='test') for k in ids]
    return dict(nodes=nodes, next=ids, memory=[], cost_model=dict(start_zone='here', default_transfer_s=None,
                transfers=[], evidence='test', work=rows))


def test_overlap_flip_and_travel_before_prerequisite_release():
    plan = graph()
    first = simulate_orders(plan)
    assert first['status'] == 'optimal_in_model'
    assert first['model']['estimated_s'] == 21 and first['solver']['estimated_s'] == 19
    assert first['solver']['order'][0] == 'b'
    rows = plan['cost_model']['work']
    rows[0]['passive_s'], rows[1]['passive_s'] = 15, 0
    assert simulate_orders(plan)['solver']['order'][0] == 'a'
    rows[2]['entry'] = rows[2]['exit'] = 'there'
    plan['cost_model']['default_transfer_s'] = 4
    item = simulate_orders(plan)['model']['timeline'][2]
    assert (item['transfer_s'], item['start_s'], item['wait_s']) == (4, 17, 9)


def test_shared_resource_and_independent_reference():
    plan = graph()
    rows = plan['cost_model']['work']
    rows[0].update(resource='site', passive_s=10)
    rows[1].update(resource='site')
    result = simulate_orders(plan)
    assert result['model']['timeline'][1]['start_s'] == 12
    # Independent discrete simulation of the legal orders, with one capacity-one site.
    ends = []
    for order in permutations(plan['next']):
        if any(order.index(n['id']) < order.index(p) for n in plan['nodes'] for p in n['after']):
            continue
        free = busy = 0
        done = {}
        for k in order:
            row = next(r for r in rows if r['id']==k)
            parents = next(n['after'] for n in plan['nodes'] if n['id']==k)
            while any(done[p]>free for p in parents) or (row['resource'] and free<busy):
                free += 1
            free += row['active_s']
            done[k] = free + row['passive_s']
            if row['resource']:
                busy = done[k]
        ends.append(max(done.values()))
    assert result['solver']['estimated_s'] == min(ends)


def request_for(plan, captured):
    def request(payload):
        captured.append(payload)
        return dict(output=[dict(type='message', content=[dict(type='output_text', text=json.dumps(plan))])])
    return request


def test_identical_request_distinct_treatment_and_unknown_cost(tmp_path):
    raw = dict(instructions='public', text=dict(format=dict(name='remaining_work',schema=dict(properties={}, required=[]))))
    calls = []
    plan = graph()
    plan['revisits'] = [{'launch': 'b'}]
    plan['trip_choices'] = []
    reports = []
    def run(mode):
        folder = tmp_path / str(len(reports))
        response = OrderedRequest(request_for(plan, calls), mode, folder)(raw)
        reports.append(json.loads(next((folder/'ordering').glob('*.json')).read_text()))
        return json.loads(response['output'][0]['content'][0]['text'])
    assert run('model')['next'][0]=='a'
    chosen = run('solver')
    assert chosen['next'][0]=='b' and chosen['revisits']==plan['revisits'] and chosen['trip_choices']==[]
    assert calls[0] == calls[1] and raw['text']['format']['schema']['required']==[]
    plan['cost_model']['work'][0]['active_s'] = None
    chosen = run('solver')
    assert chosen['next'][0]=='b' and chosen['revisits']==plan['revisits'] and chosen['trip_choices']==[]
    record = reports[-1]
    assert (record['selected'],record['comparison']['status'])==('solver','robust_optimal_in_model')
    # Which background job to launch first now depends on its unknown duration.
    plan['cost_model']['work'][0].update(active_s=2, passive_s=None)
    assert run('solver')['next']==plan['next']
    record = reports[-1]
    assert (record['selected'],record['comparison']['status'])==('model','ordering_unresolved')


def test_no_counterfeit_proof_when_truncated_or_invalid():
    assert simulate_orders(graph(), budget=0)['status']=='budget_limited'
    assert simulate_orders(dict(next=[],nodes=[]))['status']=='empty'
    plan = graph()
    plan['next'] = plan['next'][::-1]
    with pytest.raises(ValueError):
        simulate_orders(plan)


def test_dependent_work_can_use_launch_before_its_output_is_ready():
    plan = graph()
    plan['nodes'][1]['after'] = ['a']
    rows = plan['cost_model']['work']
    rows[0]['passive_s'], rows[1]['passive_s'] = 20, 0
    blocking = simulate_orders(plan)['model']['timeline'][1]
    rows[1]['after_active'] = ['a']
    res = simulate_orders(plan)
    assert blocking['start_s']==22 and res['model']['timeline'][1]['start_s']==2
    assert res['model_choice_points'][0]['available']==['b','collect_a']
    rows[1]['after_active'] = ['missing']
    with pytest.raises(ValueError, match='subset'):
        simulate_orders(plan)


def test_unique_order_is_identified_even_if_costs_are_positive():
    plan = graph()
    for i in range(1,len(plan['nodes'])):
        plan['nodes'][i]['after'] = [plan['next'][i-1]]
    result = simulate_orders(plan)
    assert result['model_choice_points']==[]
    assert result['solver']==result['model']


def test_unknown_initial_transfer_cancels_and_keeps_absolute_time_unknown():
    plan = graph()
    plan['cost_model']['start_zone'] = 'door'
    result = simulate_orders(plan)
    assert result['status']=='robust_optimal_in_model'
    assert result['time_parameters']=={'t0':dict(source=['transfer','door','here'],min_s=0,max_s=None)}
    for arm, cost in [('model',21),('solver',19)]:
        assert result[arm]['estimated_s'] is None
        assert result[arm]['finish_time']=={'max_of':[{'constant_s':cost, 'coefficients':{'t0':1}}]}
    assert result['solver']['order'][0]=='b'
    assert 'solver' not in simulate_orders(plan, budget=0)


def test_duration_ranges_only_select_orders_that_hold_across_the_range():
    plan = graph()
    row = plan['cost_model']['work'][0]
    for value, winner in [({'min_s':0, 'max_s':2},'b'), ({'min_s':24, 'max_s':None},'a')]:
        row['passive_s'] = value
        result = simulate_orders(plan)
        assert result['status']=='robust_optimal_in_model' and result['solver']['order'][0]==winner
    row['passive_s'] = {'min_s':0,'max_s':30}
    uncertain = simulate_orders(plan)
    assert uncertain['status']=='ordering_unresolved' and 'solver' not in uncertain
    assert len(uncertain['unresolved_comparison'])==2
    for value in ({'min_s':8,'max_s':3}, -1, True, {'min_s':0}):
        row['passive_s'] = value
        with pytest.raises(ValueError):
            simulate_orders(plan)


def test_unmeasured_routes_are_directional_and_unused_routes_need_no_price():
    plan = graph()
    for row in plan['cost_model']['work']:
        row.update(entry=row['id'][-1], exit=row['id'][-1], passive_s=0)
    result = simulate_orders(plan)
    assert result['status']=='ordering_unresolved' and 'solver' not in result
    sources = {tuple(v['source']) for v in result['time_parameters'].values()}
    assert {('transfer','a','b'),('transfer','b','a'),('transfer','here','a'),('transfer','here','b')} <= sources
    # With a fixed chain only the forward transfers can occur.
    for i in range(1,4):
        plan['nodes'][i]['after']=[plan['next'][i-1]]
    costs=[('here','a'),('a','b'),('b','a')]
    plan['cost_model']['transfers']=[dict(origin=a,destination=b,seconds=3) for a,b in costs]
    exact=simulate_orders(plan)
    assert exact['status']=='optimal_in_model' and exact['solver']['estimated_s']==20


def test_same_directed_travel_cost_is_shared_on_each_visit():
    plan=graph()
    for key,row in zip(['a','b','a','b'],plan['cost_model']['work']):
        row.update(entry=key,exit=key,passive_s=0)
    for i in range(1,4):
        plan['nodes'][i]['after']=[plan['next'][i-1]]
    plan['cost_model'].update(start_zone='a',transfers=[dict(origin='b',destination='a',seconds=2)])
    result=simulate_orders(plan)
    assert result['solver']['finish_time']=={'max_of':[dict(constant_s=10,coefficients={'t0':2})]}
