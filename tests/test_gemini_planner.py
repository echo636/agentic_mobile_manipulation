import json
from unittest.mock import patch

import pytest

from manipulation_agent.clients.gemini_planner import GeminiPlannerRequest, gemini_body


def payload():
    return dict(model='test-model', reasoning={'effort':'high'}, instructions='Observe the scene.',
                input=[{'content':[{'type':'input_text','text':'camera front'},
                                   {'type':'input_image','image_url':'data:image/jpeg;base64,abcdef'}]}],
                text={'format':{'schema':{'type':'object','properties':{'next':{'type':'array','items':{'type':'string'}}},'required':['next']}}})


def test_camera_and_schema():
    data = payload()
    body = gemini_body(data)
    assert body['contents'][0]['parts'] == [{'text':'camera front'},{'inlineData':{'mimeType':'image/jpeg','data':'abcdef'}}]
    assert body['generationConfig']['responseJsonSchema'] == data['text']['format']['schema']


@pytest.mark.parametrize('response,accepted', [({'candidates':[{'finishReason':'STOP','content':{'parts':[
    {'thought':True,'text':'discard-me'},{'text':'{"next": []}'}]}}]},True),
    ({'candidates':[{'finishReason':'MAX_TOKENS'}]},False),
    ({'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':'{}'}]}}]},False)])
def test_gemini_answer(tmp_path,monkeypatch,response,accepted):
    import httpx
    monkeypatch.setenv('MAS_GEMINI_PLANNER_KEY','test-only')
    request=GeminiPlannerRequest(output=tmp_path,gateway='https://example.invalid')
    async def post(client,url,**kwargs):
        assert url.endswith('/models/test-model:generateContent') and 'tools' not in kwargs['json']
        return httpx.Response(200,json=response)
    with patch.object(httpx.AsyncClient,'post',post):
        if accepted:
            out=request(payload())
            assert json.loads(out['output'][0]['content'][0]['text'])=={'next':[]}
            assert 'discard-me' not in ''.join(p.read_text() for p in tmp_path.glob('calls/*/*.json'))
        else:
            with pytest.raises((ValueError,RuntimeError)):
                request(payload())
    assert json.loads(next(tmp_path.glob('calls/*/client_result.json')).read_text())['status']==('completed' if accepted else 'failed')

def test_invalid_optional_timing_preserves_the_actual_robot_plan(tmp_path, monkeypatch):
    import httpx
    from manipulation_agent.agent.advisor_ordering import OrderedRequest
    from manipulation_agent.agent.planning_subagent import PLAN_SCHEMA, parse_plan

    data = payload()
    data['text']['format'] = {'name':'remaining_work','schema':PLAN_SCHEMA}
    plan = dict(nodes=[dict(id='put_away',work='Put the object away.',after=[])], next=['put_away'],memory=[])
    monkeypatch.setenv('MAS_GEMINI_PLANNER_KEY','test-only')
    async def malformed_cost(client,url,**kwargs):
        value=json.dumps({**plan,'cost_model':'takes a while'})
        return httpx.Response(200,json={'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':value}]}}]})
    client=GeminiPlannerRequest(output=tmp_path,gateway='https://example.invalid')
    with patch.object(httpx.AsyncClient,'post',malformed_cost):
        response=OrderedRequest(client,'solver',tmp_path)(data)
        assert parse_plan(response)==plan
        assert json.loads(next(tmp_path.glob('ordering/*.json')).read_text())['selected']=='model'
        plan['nodes'][0]['after']='invalid'
        with pytest.raises(ValueError):
            OrderedRequest(client,'solver',tmp_path)(data)
