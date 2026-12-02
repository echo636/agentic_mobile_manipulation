"""Reissue one archived public visual consultation and shadow-score two orders without a game."""
import argparse
import hashlib
import json
from pathlib import Path

from advisor_ordering import OrderedRequest
from manipulation_agent.agent.planning_subagent import PLAN_SCHEMA, parse_plan
from manipulation_agent.clients.planner import CodexPlannerRequest
from manipulation_agent.observations.boundary import labeled_rgb_images


def reconstruct(event, actor_events):
    context = event['context']
    observation = context['observation']
    labels = list(labeled_rgb_images(observation))
    if not labels or [frame for frame, _ in labels] != event['image_refs']:
        raise ValueError('Cannot reconstruct all original frames')
    content = [{'type':'input_text', 'text':json.dumps(context, ensure_ascii=False)}]
    # The delivered pixels may be WebP even if the original frame metadata records JPEG.
    with actor_events.open() as stream:
        for line in stream:
            item = json.loads(line).get('item', {})
            blocks = (item.get('result') or {}).get('content') or []
            bodies = [json.loads(b['text']) for b in blocks
                      if b['type']=='text' and b['text'].startswith('{')]
            if not any(body.get('observation') == observation for body in bodies):
                continue
            images = [b for b in blocks if b['type']=='image']
            for (_, label), image in zip(labels, images, strict=True):
                content.extend([dict(type='input_text', text=label), dict(type='input_image',
                    image_url='data:'+image['mimeType']+';base64,'+image['data'], detail='original')])
            break
        else:
            raise ValueError('Missing matching public RGB receipt')
    payload = dict(model=event['model'], instructions=event['instructions'],
        reasoning={'effort':event['effort']}, store=False, input=[dict(role='user', content=content)],
        text={'format':dict(type='json_schema', name='remaining_work', strict=True, schema=PLAN_SCHEMA)})
    if hashlib.sha256(json.dumps(payload).encode()).hexdigest() != event['request_sha256']:
        raise ValueError('Reconstructed request differs from archived public request')
    return payload


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('events', 'actor-events', 'output'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--call-id', required=True)
    args = parser.parse_args()
    with args.events.open() as stream:
        event = next(item for line in stream if (item := json.loads(line)).get('kind') == 'planner_request'
                     and item['call_id'] == args.call_id)
    payload = reconstruct(event, args.actor_events)
    args.output.mkdir(exist_ok=False, parents=True)
    (args.output/'source.json').write_text(json.dumps(dict(kind='archived_public_consultation',
        events=str(args.events), actor_events=str(args.actor_events), call_id=args.call_id, source_revision=
        event['context']['observation']['revision'], input_sha256=event['request_sha256'],
        frame_refs=event['image_refs'], model=event['model'], effort=event['effort'], provider='yyf'), indent=2))
    request = CodexPlannerRequest(output=args.output, provider='yyf', gateway=None)
    parse_plan(OrderedRequest(request, 'solver', args.output)(payload))
