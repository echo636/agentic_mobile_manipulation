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
