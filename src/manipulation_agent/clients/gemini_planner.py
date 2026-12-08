"""Tool-free Gemini generateContent advisor using the same public observation as the Codex planner."""
import asyncio
import json
import os
from pathlib import Path
import time
from urllib.parse import quote, urlsplit
from uuid import uuid4

from ..records import write_json


def gemini_body(payload):
    parts = []
    for part in payload['input'][0]['content']:
        if part['type'] == 'input_text':
            parts.append({'text': part['text']})
        elif part['type'] == 'input_image':
            media, data = part['image_url'].split(',', 1)
            if media not in ('data:image/jpeg;base64', 'data:image/png;base64', 'data:image/webp;base64'):
                raise ValueError('Expected an inline robot RGB image')
            parts.append({'inlineData': {'mimeType': media[5:-7], 'data': data}})
        else:
            raise ValueError('Unknown planner input type')
    level = payload['reasoning']['effort']
    level = {'max': 'high', 'ultra': 'high', 'xhigh': 'high'}.get(level, level)
    output = payload['text']['format']
    instructions = payload['instructions']
    if output.get('name') == 'remaining_work':
        rows = []
        def fields(path, schema):
            if 'properties' in schema:
                rows.append(path + ' = ' + ', '.join(schema['properties']))
                for key, child in schema['properties'].items():
                    fields(key if path == 'root' else path + '.' + key, child)
            elif 'items' in schema:
                fields(path + '[]', schema['items'])
        fields('root', output['schema'])
        instructions += '\nJSON field locations for this request:\n' + '\n'.join(rows)
    return {'systemInstruction': {'parts': [{'text': instructions}]},
            'contents': [{'role': 'user', 'parts': parts}],
            'generationConfig': {'responseMimeType': 'application/json',
                                 'responseJsonSchema': payload['text']['format']['schema'],
                                 'thinkingConfig': {'thinkingLevel': level.upper()}}}


class GeminiPlannerRequest:
    def __init__(self, *, output, gateway):
        self.output, self.gateway = Path(output), gateway.rstrip('/')
        url = urlsplit(self.gateway)
        if (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('localhost','127.0.0.1','::1'))) or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError('Expected the Gemini API base URL')

    def __call__(self, payload):
        return self.request_cancellable(payload, None)

    def request_cancellable(self, payload, cancel):
        import httpx
        from jsonschema import Draft202012Validator, ValidationError, validate

        body = gemini_body(payload)
        key = os.environ['MAS_GEMINI_PLANNER_KEY']
        model = payload['model']
        url = self.gateway + '/v1beta/models/' + quote(model, safe='-._') + ':generateContent'
        output = self.output / 'calls' / str(uuid4())
        output.mkdir(parents=True)
        started = time.monotonic()
        meta = dict(model=model, reasoning_effort=payload['reasoning']['effort'],
                    thinking_level=body['generationConfig']['thinkingConfig']['thinkingLevel'],
                    image_count=sum('inlineData' in p for p in body['contents'][0]['parts']),
                    robot_tools_available=False, status='failed')
        async def send():
            if cancel and cancel.is_set():
                raise RuntimeError('Episode closed during consultation')
            async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=20.0), follow_redirects=False) as client:
                req = asyncio.create_task(client.post(url, json=body, headers={'x-goog-api-key': key}))
                try:
                    if cancel is not None:
                        while not req.done():
                            if cancel.is_set():
                                raise RuntimeError('Episode closed during consultation')
                            await asyncio.wait([req], timeout=0.25)
                    return await req
                finally:
                    if not req.done():
                        req.cancel()
                        await asyncio.gather(req, return_exceptions=True)
        try:
            result = asyncio.run(send())
            meta['http_status'] = result.status_code
            if not result.is_success:
                try:
                    error = result.json().get('error', {})
                    if isinstance(error, dict):
                        meta['provider_status'] = str(error.get('status', ''))[:80]
                        meta['provider_message'] = str(error.get('message', '')).replace(key, '[redacted]')[:800]
                except ValueError:
                    pass
                raise RuntimeError(f'Gemini planning provider returned HTTP {result.status_code}')
            data = result.json()
            candidate = next(iter(data.get('candidates') or []), {})
            meta['finish_reason'] = candidate.get('finishReason')
            if meta['finish_reason'] != 'STOP':
                raise RuntimeError('Gemini planner returned no complete candidate')
            answer = ''.join(p.get('text', '') for p in candidate.get('content', {}).get('parts', []) if not p.get('thought'))
            meta.update(usage=data.get('usageMetadata'), returned_model=data.get('modelVersion'))
            try:
                parsed = json.loads(answer)
            except ValueError:
                meta['output_error'] = 'invalid_json'
                raise
            schema = body['generationConfig']['responseJsonSchema']
            try:
                validate(parsed, schema)
            except ValidationError as exc:
                meta.update(output_error='schema', field_path=list(exc.absolute_path), failed_rule=exc.validator)
                write_json(output / 'invalid_answer.json', parsed)
                # The order comparison is optional. Keep all robot plan fields if only pricing is invalid.
                if payload['text']['format'].get('name') != 'remaining_work' or 'cost_model' not in schema.get('properties', {}) or not isinstance(parsed, dict):
                    raise ValueError(f'Gemini planning answer failed {exc.validator} at {list(exc.absolute_path)}') from None
                core = {k: v for k, v in parsed.items() if k != 'cost_model'}
                core_schema = {**schema, 'properties': {k: v for k, v in schema['properties'].items() if k != 'cost_model'},
                               'required': [k for k in schema['required'] if k != 'cost_model']}
                core_error = next(Draft202012Validator(core_schema).iter_errors(core), None)
                if core_error:
                    meta.update(field_path=list(core_error.absolute_path), failed_rule=core_error.validator)
                    raise ValueError(f'Gemini plan fields failed validation at {list(core_error.absolute_path)}') from None
                parsed = core
                answer = json.dumps(core, ensure_ascii=False)
                meta['ordering_input'] = 'invalid_cost_model_dropped'
            write_json(output / 'answer.json', parsed)
            meta['status'] = 'completed'
            return {'status':'completed', 'usage':meta['usage'], 'client_call':str(output),
                    'output':[{'type':'message','content':[{'type':'output_text','text':answer}]}]}
        finally:
            meta['duration_seconds'] = time.monotonic() - started
            write_json(output / 'client_result.json', meta)
