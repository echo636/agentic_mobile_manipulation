"""Run a published MineExplorer scene inside its image and retain the evaluator on the worker."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import socketserver
import time
import traceback

from PIL import Image
from benchmark_gen.milestone_checker import MilestoneChecker
from mc_server import MinecraftSim, CommandsCallback, get_frame

KEYS = ('ESC','attack','back','drop','forward','inventory','jump','left','right','pickItem',
        'sneak','sprint','swapHands','use',*(f'hotbar.{i}' for i in range(1,10)))
LIMIT = 1800  # Published evaluator default, counted in native environment steps.


class Game:
    def __init__(self, metadata, output):
        self.output = output
        self.checker = MilestoneChecker.from_metadata(str(metadata))
        scene = json.loads(metadata.read_text())
        self.goal = scene['task_text']
        self.env = MinecraftSim(action_type='env',obs_size=[128,128],render_size=[640,360],
                                seed=0,callbacks=[CommandsCallback(scene['commands'])])
        self.closed = False
        self.steps = self.revision = 0
        self.completed = {}
        self.env.reset()
        noop = self.action([], [0.,0.])
        for _ in range(20):
            self.step(noop)
        if not self.info.get('player_pos'):
            self.step(noop)
        self.checker.reset(self.info)
        self.baseline = {m['milestone_id'] for m in self.checker.check(self.info)
                         if m.get('completed') and not m.get('no_milestone')}
        self.checker.reset(self.info)
        self.trackable = {m['milestone_id'] for m in self.checker._milestones if m.get('rules')}
        if not self.trackable:
            raise ValueError('No trackable upstream milestones')
        self.started = time.time()
        self.last = self.capture()
        self.save('running')

    def step(self, action):
        obs, _, terminated, truncated, info = self.env.step(action)
        self.info = info
        self.frame = get_frame(obs,info)
        self.done = terminated or truncated

    @staticmethod
    def action(keys, camera):
        if not set(keys) <= set(KEYS) or len(camera) != 2 or abs(camera[0])>90 or abs(camera[1])>180:
            raise ValueError('Invalid native input')
        return {**{k:int(k in keys) for k in KEYS}, 'camera':camera}

    def capture(self):
        buf = io.BytesIO()
        Image.fromarray(self.frame).save(buf,format='JPEG',quality=80)
        blob=buf.getvalue()
        (self.output/f'frame-{self.revision:04d}.jpg').write_bytes(blob)
        return dict(ok=True,revision=self.revision,task=self.goal,image=base64.b64encode(blob).decode(),
                    terminal=self.done or self.steps >= LIMIT)

    def save(self,status):
        record=dict(status=status,case=self.output.name,pid=os.getpid(),host=os.uname().nodename,steps=self.steps,
                    admitted_calls=self.revision,trackable=sorted(self.trackable),completed=self.completed,
                    presatisfied=sorted(self.baseline),engine_info_keys=sorted(self.info),elapsed_s=time.time()-self.started)
        path=self.output/'validation.json'
        stage=path.with_suffix('.tmp')
        stage.write_text(json.dumps(record,indent=2))
        stage.replace(path)

    def call(self, msg):
        cmd=msg['kind']
        if cmd=='initialize':return self.last
        if cmd=='finish':
            self.closed=True
            self.save('passed' if self.trackable <= self.completed.keys() else 'failed')
            return dict(ok=True,closed=True)
        if cmd!='act' or self.last['terminal'] or msg['revision']!=self.revision:
            return dict(ok=False,revision=self.revision,error='Stale or terminal input')
        count=msg['ticks']
        if type(count)!=int or not 1 <= count <= 100:
            raise ValueError('Choose 1 to 100 simulation ticks per player input')
        # Keep keys held. One mouse movement sets a delta only on the first native step.
        for i in range(min(count,LIMIT-self.steps)):
            action=self.action(msg['keys'],msg['camera'] if i==0 else [0.,0.])
            self.step(self.checker.augment_action_with_queries(action,self.info))
            self.steps+=1
            for m in self.checker.check(self.info):
                mid=m['milestone_id']
                if m.get('completed') and mid not in self.baseline and mid in self.trackable:
                    self.completed.setdefault(mid,self.steps)
            if self.done:break
        self.revision+=1
        self.last=self.capture()
        with (self.output/'inputs.jsonl').open('a') as log:print(json.dumps(dict(at=time.time(),**msg)),file=log)
        self.save('running')
        return self.last


def main(args):
    args.output.mkdir(parents=True,exist_ok=False)
    game=Game(args.metadata,args.output)
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            msg=json.loads(self.rfile.readline(32768))
            try: reply=game.call(msg)
            except ValueError as exc: reply=dict(ok=False,error=str(exc))
            self.wfile.write((json.dumps(reply)+'\n').encode())
    try:
        with socketserver.UnixStreamServer(str(args.socket),Handler) as server:
            while not game.closed:server.handle_request()
    finally:
        game.env.close()
        args.socket.unlink(missing_ok=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    for key in ('metadata','output','socket'):parser.add_argument('--'+key,type=Path,required=True)
    args=parser.parse_args()
    try:main(args)
    except Exception as e:
        traceback.print_exc()
        if args.output.exists():
            (args.output/'infra_error.json').write_text(json.dumps(dict(error=type(e).__name__,detail=str(e)[-1200:])))
        raise
