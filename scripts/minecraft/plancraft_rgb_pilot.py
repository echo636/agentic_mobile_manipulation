"""Run a single visual brain in an official Plancraft instance using its native action grammar."""
import argparse
import json
import os
from pathlib import Path
import socket
import sys
import time

from PIL import Image
from plancraft.simple import PlancraftGymWrapper, get_plancraft_examples
from rgb_policy import BRAIN_MODEL, STRING, Session, obj
from manipulation_agent.records import write_json


def run(args):
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    os.environ['MAS_CLIENT_STATE_ROOT'] = str(root / 'model_state')
    env = PlancraftGymWrapper(get_plancraft_examples(args.split)[args.index], use_text_inventory=False)
    observation, *_ = env.step()
    record = dict(status='running', split=args.split, index=args.index, id=env.example.id,
                  objective=observation['text'], model=BRAIN_MODEL, motor=None, policy='single_visual_brain',
                  clock='official discrete actions', max_steps=env.max_steps, host=socket.gethostname(),
                  python=sys.executable, pid=os.getpid(), gpu_uuid=None, started=time.time())
    write_json(root/'validation.json', record)
    interface = ('Use the attached current Plancraft crafting-table image and public task text. '
                 'The 3x3 grid is [A1] to [C3] in row-major order, output is [0], '
                 'inventory is [I1] to [I36] in row-major order. Submit one native action per turn.')
    grammar = '\n'.join(f'{a.prompt_description}. {a.prompt_format_example}' for a in env.actions)
    try:
        session = Session(root, 'brain', BRAIN_MODEL, grammar, obj(action=STRING),
                          observation_instructions=interface)
        with (root/'steps.jsonl').open('x') as steps:
            while True:
                frame = root/f'screen-{env.current_step:03d}.png'
                Image.fromarray(observation['image']).save(frame)
                reply = session.decide(dict(objective=record['objective'], feedback=observation['text']), frame)
                observation, reward, done, truncated, info = env.step(reply['action'])
                print(json.dumps(dict(before=frame.name, action=reply['action'], reward=reward,
                                      done=done, truncated=truncated, info=info)), file=steps, flush=True)
                if done or truncated:
                    if 'image' in observation:
                        Image.fromarray(observation['image']).save(root/'terminal.png')
                    record.update(status='passed' if reward else 'failed', reward=reward, steps=env.current_step,
                                  reason=info.get('reason'), truncated=truncated, thread=session.thread)
                    break
    except Exception as exc:
        record.update(status='blocked', error=type(exc).__name__, detail=str(exc))
        raise
    finally:
        record['elapsed_s'] = round(time.time()-record['started'], 3)
        write_json(root/'validation.json', record)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--split', default='val.small')
    p.add_argument('--index', type=int, default=0)
    p.add_argument('--output', type=Path, required=True)
    run(p.parse_args())
