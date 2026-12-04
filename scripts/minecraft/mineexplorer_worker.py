"""Run a published MineExplorer scene inside its image and retain the evaluator on the worker."""
import argparse
import base64
from collections import Counter
import io
import json
import math
import os
from pathlib import Path
import socketserver
import shutil
import tempfile
import time
import traceback

from PIL import Image
from benchmark_gen.milestone_checker import MilestoneChecker
from mc_server import MinecraftSim, CommandsCallback, get_frame

KEYS = ('ESC','attack','back','drop','forward','inventory','jump','left','right','pickItem',
        'sneak','sprint','swapHands','use',*(f'hotbar.{i}' for i in range(1,10)))
LIMIT = 1800  # Published evaluator default, counted in native environment steps.


class Game:
    def __init__(self, metadata, output, seed=0):
        self.output = output
        self.seed = seed
        self.previous_keys = set()
        self.checker = MilestoneChecker.from_metadata(str(metadata))
        scene = json.loads(metadata.read_text())
        self.goal = scene['task_text']
        commands = ['/gamerule sendCommandFeedback false', *scene['commands']]
        self.env = MinecraftSim(action_type='env',obs_size=[128,128],render_size=[640,360],
                                seed=seed,callbacks=[CommandsCallback(commands)])
        self.closed = False
        self.steps = self.revision = 0
        self.completed = {}
        self.coverage = set()
        self.mapped_location_stats = False
        self.slot_inventory = False
        self.env.reset()
        noop = self.action([], [0.,0.])
        for _ in range(20):
            self.step(noop)
        if not self.info.get('player_pos'):
            self.step(noop)
        self.checker.reset(self.info)
        available = self.scoreable()
        self.baseline = {m['milestone_id'] for m in self.checker.check(self.info)
                         if m.get('completed') and m['milestone_id'] in available and not m.get('no_milestone')}
        self.checker.reset(self.info)
        self.trackable = {m['milestone_id'] for m in self.checker._milestones if m.get('rules')}
        if not self.trackable:
            raise ValueError('No trackable upstream milestones')
        self.started = time.time()
        self.last = self.capture()
        self.save('running')

    def step(self, action):
        obs, _, terminated, truncated, info = self.env.step(action)
        # The image's MineRL handler may use xpos/ypos/zpos. The released rules
        # expect x/y/z and yaw; only translate fields the engine actually provided.
        loc = info.get('location_stats', {})
        if not info.get('player_pos') and all(k in loc for k in ('xpos','ypos','zpos','yaw')):
            info = {**info, 'player_pos':{k:float(loc[k+'pos']) for k in ('x','y','z')}}
            info['player_pos']['yaw'] = float(loc['yaw'])
            self.mapped_location_stats = True
        inventory = info.get('inventory')
        if isinstance(inventory, dict) and inventory and all(isinstance(slot, dict) and
                'type' in slot and 'quantity' in slot for slot in inventory.values()):
            counts = Counter()
            for slot in inventory.values():
                name = slot['type'].removeprefix('minecraft:')
                if name != 'air':
                    counts[name] += int(slot['quantity'])
            info = {**info, 'inventory': dict(counts)}
            self.slot_inventory = True
        self.info = info
        self.frame = get_frame(obs,info)
        self.done = terminated or truncated

    def scoreable(self):
        keys = {'inventory_has':'inventory','position_inside_box':'player_pos','position_near_with_facing':'player_pos'}
        result = set()
        for milestone in self.checker._milestones:
            required = set()
            for rule in milestone.get('rules', []):
                kind = rule['type']
                if kind.startswith('count_in_box_'):
                    required.add('voxels' if rule['params']['kind']=='block' else 'mobs')
                else:
                    required.add(keys.get(kind, kind))
            if required and required <= self.info.keys():
                result.add(milestone['milestone_id'])
        return result

    @staticmethod
    def action(keys, camera):
        unknown = set(keys) - set(KEYS)
        if unknown:
            raise ValueError('Unknown native button: ' + ', '.join(sorted(unknown)) +
                             '. Supported buttons: ' + ', '.join(KEYS))
        if (not isinstance(camera, (tuple, list)) or len(camera) != 2 or
                any(type(angle) not in (int, float) or not math.isfinite(angle)
                    or not -180 <= angle <= 180 for angle in camera)):
            raise ValueError('camera must be [delta_pitch, delta_yaw] in degrees, each from -180 to 180.')
        return {**{k:int(k in keys) for k in KEYS}, 'camera':camera}

    def capture(self):
        buf = io.BytesIO()
        Image.fromarray(self.frame).save(buf,format='JPEG',quality=80)
        blob=buf.getvalue()
        (self.output/f'frame-{self.revision:04d}.jpg').write_bytes(blob)
        return dict(ok=True,revision=self.revision,task=self.goal,image=base64.b64encode(blob).decode(),
                    terminal=self.done or self.steps >= LIMIT)

    def save(self,status):
        record=dict(status=status,case=self.output.name,seed=self.seed,pid=os.getpid(),host=os.uname().nodename,steps=self.steps,
                    admitted_calls=self.revision,missing_evidence=sorted(self.trackable-self.coverage),
                    slot_inventory=self.slot_inventory, mapped_location_stats=self.mapped_location_stats,trackable=sorted(self.trackable),completed=self.completed,
                    presatisfied=sorted(self.baseline),engine_info_keys=sorted(self.info),elapsed_s=time.time()-self.started)
        path=self.output/'validation.json'
        stage=path.with_suffix('.tmp')
        stage.write_text(json.dumps(record,indent=2))
        stage.replace(path)

    def feedback(self, frame):
        return dict(frame, input_modes=['hold','tap'],
                    game_ticks=dict(elapsed=self.steps, remaining=LIMIT-self.steps, limit=LIMIT))

    def call(self, msg):
        cmd=msg['kind']
        feedback = msg.get('input_feedback') is True
        if cmd=='initialize':
            return self.feedback(self.last) if feedback else self.last
        if cmd=='finish':
            self.closed=True
            passed = self.trackable <= self.completed.keys()
            status = 'passed' if passed else 'blocked' if self.trackable - self.coverage else 'failed'
            self.save(status)
            return dict(ok=True,closed=True)
        if cmd!='act' or self.last['terminal'] or msg['revision']!=self.revision:
            return dict(ok=False,revision=self.revision,error='Stale or terminal input')
        count=msg['ticks']
        if type(count)!=int or not 1 <= count <= 100:
            raise ValueError('Choose 1 to 100 simulation ticks per player input')
        held = msg['keys']
        taps = msg.get('tap_keys', [])
        if not isinstance(taps, list) or set(taps).intersection(held):
            raise ValueError('Use distinct held keys and tap keys.')
        self.action([*held, *taps], msg['camera'])  # validate before advancing the game
        # A fresh press needs a preceding release only if the button is already down.
        press_tick = int(bool(self.previous_keys.intersection(taps)))
        native_ticks = min(count, LIMIT-self.steps)
        if taps and native_ticks < press_tick + 2:
            raise ValueError(f'A full press and release requires {press_tick + 2} available ticks.')
        start_step = self.steps
        for i in range(native_ticks):
            keys = [*held, *taps] if taps and i == press_tick else held
            action = self.action(keys, msg['camera'] if i == 0 else [0.,0.])
            self.step(self.checker.augment_action_with_queries(action,self.info))
            self.steps+=1
            self.previous_keys = set(keys)
            available = self.scoreable()
            self.coverage.update(available)
            for m in self.checker.check(self.info):
                mid=m['milestone_id']
                if m.get('completed') and mid not in self.baseline and mid in available and mid in self.trackable:
                    self.completed.setdefault(mid,self.steps)
            if self.done:break
        self.revision+=1
        self.last=self.capture()
        with (self.output/'inputs.jsonl').open('a') as log:print(json.dumps(dict(at=time.time(),**msg)),file=log)
        with (self.output/'judge_trace.jsonl').open('a') as log:
            print(json.dumps(dict(step=self.steps, revision=self.revision, completed=self.completed,
                                  inventory=self.info.get('inventory'), position=self.info.get('player_pos')),
                             default=lambda v: v.item()),file=log)
        self.save('running')
        if feedback:
            applied = self.steps - start_step
            receipt = dict(requested_ticks=count, applied_ticks=applied)
            if taps:
                receipt.update(tap_keys=taps, pressed=applied > press_tick, released=applied > press_tick+1)
            return dict(self.feedback(self.last), input_receipt=receipt)
        return self.last


def start_game(args):
    if not args.hide_chat_overlay:
        return Game(args.metadata, args.output, args.seed)

    from minestudio.simulator.minerl.env.malmo import InstanceManager

    # MineStudio copies this directory into the new client before starting Minecraft.
    # Chat must still accept server commands for the published scene to be constructed.
    original = InstanceManager.RUNTIME_DIR
    with tempfile.TemporaryDirectory(prefix='mineexplorer-display-') as runtime:
        shutil.copytree(original, runtime, dirs_exist_ok=True)
        path = Path(runtime) / 'options.txt'
        options = path.read_text().splitlines() if path.exists() else []
        options = [line for line in options if line.partition(':')[0] not in ('chatScale', 'chatVisibility')]
        path.write_text('\n'.join([*options, 'chatVisibility:0', 'chatScale:0.0']) + '\n')
        InstanceManager.RUNTIME_DIR = runtime
        try:
            return Game(args.metadata, args.output, args.seed)
        finally:
            InstanceManager.RUNTIME_DIR = original


def main(args):
    args.output.mkdir(parents=True,exist_ok=False)
    game=start_game(args)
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
    parser.add_argument('--seed', type=int, default=0, help='MineStudio environment seed')
    parser.add_argument('--hide-chat-overlay', action='store_true',
                        help='Hide chat pixels while keeping the published setup commands active')
    args=parser.parse_args()
    try:main(args)
    except Exception as e:
        traceback.print_exc()
        if args.output.exists():
            (args.output/'infra_error.json').write_text(json.dumps(dict(error=type(e).__name__,detail=str(e)[-1200:])))
        raise
