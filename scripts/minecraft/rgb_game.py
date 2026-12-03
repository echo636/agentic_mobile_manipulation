"""One isolated world. Stdio exposes only RGB, ordinary player feedback and an opaque frame reference."""
import argparse
import base64
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import uuid

from PIL import ImageDraw

from rgb_camera import gui, pick_pixel, scene
from run_trial import Child, HERE, cuberite_world, dump


# Positive integration control. Existing scheduling work orders stay in cases.json.
HANDOFF_CONTROL = dict(id='single_delivery',home=8,jobs=[
    dict(station='home',x=8,output='diamond',count=1,skill='carried')
])


# MCU-turbo simple/smelt_beef: retain the public instruction and starting resources.
# A local server-inventory criterion tracks retrieval; the official judge evaluates video.
MCU_BEEF = dict(id='mcu_simple_smelt_beef',home=8,jobs=[],score='cooked_beef_inventory')


def send(value):
    print(json.dumps(value,separators=(',',':')),flush=True)


def main(args):
    work=args.output.resolve()
    work.mkdir(parents=True,exist_ok=False)
    world=work/'server'
    world.mkdir()
    (work/'frames').mkdir()
    cases=[*json.loads((HERE/'cases.json').read_text()),HANDOFF_CONTROL,MCU_BEEF]
    if args.case.startswith('dispatch_priority_'):
        from dispatch_orders import priority_dispatch
        cases.append(priority_dispatch(args.case.removeprefix('dispatch_priority_')))
    elif args.case.startswith('dispatch_'):
        from dispatch_orders import load_dispatch_cases
        cases.extend(load_dispatch_cases())
    case=next(c for c in cases if c['id']==args.case)
    required={j['output']:j['count'] for j in case['jobs']}
    instruction='Deliver '+', '.join(f'{n} {item}' for item,n in required.items())+' to the chest immediately beside your original spawn. Other chests hold supplies. Furnaces accept recipes and continue operating while you are elsewhere.'
    inventory_score=case.get('score')=='cooked_beef_inventory'
    if inventory_score:
        required={'cooked_beef':1}
        instruction='Smelt raw food items to create cooked food using a furnace.'
    if args.case=='single_delivery':
        instruction='Deliver one diamond to the chest immediately beside your original spawn.'
    if any(j['skill']=='smelt' for j in case['jobs']):
        instruction+=' Available recipes are cobblestone to stone and sand to glass, ten seconds per item with coal as fuel.'
    if case.get('score') == 'dispatch':
        required = {'accepted_waves': len(case['waves'])}
    instruction=case.get('instruction',instruction)
    cuberite_world(args.install.resolve(),world,case,measure_work=args.measure_work)
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    server=player=None
    rec=dict(status='running',case=args.case,source=args.source,seed=301,protocol='1.12.2',
             measure_work=args.measure_work,backend='Cuberite #445',host=socket.gethostname(),python=sys.executable,node=shutil.which('node'),
             gpu=None,unit=os.environ.get('TRIAL_UNIT'),started=time.time(),pid=os.getpid(),output=str(work))
    dump(work/'validation.json',rec)
    def score():
        server.send('trialscore')
        marker='MC_INVENTORY ' if inventory_score else 'MC_CHEST '
        tick,extra,*counts=map(int,server.until(marker).rsplit(marker,1)[1].split())
        return tick,extra,counts
    def state():
        row=player.stdout.readline()
        while row and not row.startswith('VIS '):
            errors.write(row);errors.flush()
            row=player.stdout.readline()
        if not row: raise RuntimeError('Player exited; see player.log')
        return json.loads(row[4:])
    def apply(cmd):
        player.stdin.write(json.dumps(cmd)+'\n');player.stdin.flush()
        return state()
    direct = False
    anchor=None
    errors=(work/'player.log').open('w')
    try:
        server=Child(['./Cuberite','--no-output-buffering','-p',str(port)],world,work/'server.log')
        server.until('Startup complete')
        client_args=['node',str(HERE/'rgb_client.js'),str(port)]
        if args.record_replay: client_args.append(str(work/'player-samples.jsonl'))
        player=subprocess.Popen(client_args,stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,stderr=errors,text=True,bufsize=1)
        rec.update(server_pid=server.proc.pid,player_pid=player.pid)
        assert state()['spawn']
        server.send('trialprepare');server.until('MC_FIXTURE_READY')
        player.stdin.write('ready\n');player.stdin.flush()
        obs=state()
        begin,extra,initial=score()
        if extra or any(initial): raise ValueError('Goal already present before first action')
        rec.update(start_tick=begin)
        if inventory_score:
            rec.update(evaluation_protocol='mcu_smelt_beef_cuberite_inventory_proxy',
                       initial_items=dict(zip(required,initial)), minimum_items=required)
        else:
            rec.update(initial_delivery=initial)
        dump(work/'validation.json',rec)
        started=time.monotonic()
        first_world_age=obs.get('worldAge')
        revision=0
        feedback='Ready.'
        while True:
            window=obs['window']
            img,picks=gui(window,args.assets) if window else scene(
                obs,args.assets,anchor,player_views=args.player_views or direct,player_aim=direct)
            if direct and not window:
                x, y = img.width // 4, img.height // 4
                draw = ImageDraw.Draw(img)
                draw.line((x-5,y,x+5,y), fill='white')
                draw.line((x,y-5,x,y+5), fill='white')
            ref=f'{revision:04d}-{uuid.uuid4().hex[:10]}'
            path=work/'frames'/(ref+'.jpg')
            img.save(path,quality=91)
            public=dict(image_ref=ref,revision=revision,view='window' if window else 'first_person',
                        inventory=obs['inventory'],feedback=feedback,walked=round(obs['walked'],2))
            if direct: public['hotbar'] = obs['hotbar']
            if args.player_views or direct: public['walking_seconds']=obs['walkingTicks']/20
            age=obs.get('worldAge')
            if isinstance(age,int):
                if first_world_age is None: first_world_age=age
                public['game_seconds']=max(0,age-first_world_age)/20
            if revision==0: public['instruction']=instruction
            frame=dict(observation=public,jpeg=base64.b64encode(path.read_bytes()).decode('ascii'))
            if revision == 0: frame['supports_player_clock']=True
            send(frame)
            # A planning request can read the player's public clock without capturing
            # or replacing the last action image, changing revision, or moving the player.
            while True:
                line=sys.stdin.readline()
                if not line: raise RuntimeError('Controller disconnected')
                msg=json.loads(line)
                cmd=msg['kind']
                if cmd != 'read_world_age': break
                age=apply({'kind':cmd}).get('worldAge')
                elapsed=max(0,age-first_world_age)/20 if isinstance(age,int) and isinstance(first_world_age,int) else None
                send({'player_clock_s':elapsed})
            with (work/'events.jsonl').open('a') as f:
                f.write(json.dumps(dict(t=time.time(),public=public,action=msg))+'\n')
            if cmd=='abort': raise RuntimeError('Controller infrastructure error: '+msg['reason'][:200])
            try:
                if msg.get('image_ref')!=ref or msg.get('revision')!=revision:
                    raise ValueError('Stale frame reference')
                if cmd=='finish': break
                if cmd == 'enable_direct' and revision == 0:
                    direct = True
                    rec['control'] = 'direct'
                    obs = apply({'kind': 'observe'})
                elif direct:
                    if cmd == 'gui_click':
                        if not window: raise ValueError('Open a window before clicking a slot')
                        slot = int(pick_pixel(picks, msg['point']))
                        if slot < 0: raise ValueError('Click the inside of a visible slot')
                        if msg['button'] not in ('left','right','shift_left'): raise ValueError('Unknown button')
                        button = 'shift' if msg['button'] == 'shift_left' else msg['button']
                        obs = apply(dict(kind='click', slot=slot, windowId=window['id'], button=button))
                    elif cmd == 'escape' and window:
                        obs = apply({'kind': 'close'})
                    elif cmd == 'wait' or (not window and cmd in (
                            'keys','mouse_move','mouse_left','mouse_right','hotbar')):
                        obs = apply({k: v for k, v in msg.items() if k not in ('revision', 'image_ref')})
                    else:
                        raise ValueError('Input unavailable on this screen')
                elif cmd=='target':
                    if window: raise ValueError('World point requires a world view')
                    target=pick_pixel(picks,msg['point']).tolist()
                    if target[0]==-32768: raise ValueError('Pixel hit sky or caption')
                    anchor=target
                elif cmd=='end_skill':
                    obs=apply({'kind':'close' if window else 'observe'})
                    anchor=None
                elif cmd in ('approach','use'):
                    if anchor is None: raise ValueError('No target was selected')
                    obs=apply(dict(kind=cmd,xyz=anchor))
                elif cmd=='click':
                    if not window: raise ValueError('Window is closed')
                    clicks=msg['clicks']
                    if not isinstance(clicks,list) or not clicks: raise ValueError('No GUI clicks')
                    for click in clicks:
                        idx=int(pick_pixel(picks,click['point']))
                        if idx<0 or click['button'] not in ('left','right','shift'): raise ValueError('Invalid slot or button')
                        if not obs['window'] or obs['window']['id']!=window['id']: raise ValueError('GUI layout changed')
                        obs=apply(dict(kind='click',slot=idx,windowId=window['id'],button=click['button']))
                        if obs.get('error'): break
                elif cmd=='look':
                    degrees=msg['yaw_degrees']
                    if window or not -90<=degrees<=90: raise ValueError('Invalid camera turn')
                    obs=apply(dict(kind='look',radians=math.radians(degrees)))
                elif cmd=='walk':
                    if window: raise ValueError('Window is open')
                    if msg['direction'] not in ('North','South','East','West'): raise ValueError('Invalid heading')
                    ticks=int(msg['ticks'])
                    if not 1<=ticks<=80: raise ValueError('A single movement accepts 1 to 80 ticks')
                    yaw={'North':0,'South':math.pi,'East':-math.pi/2,'West':math.pi/2}[msg['direction']]
                    obs=apply(dict(kind='walk',yaw=yaw,ticks=ticks))
                elif cmd=='wait':
                    ticks=int(msg['ticks'])
                    if not 1<=ticks<=600: raise ValueError('A single wait accepts 1 to 600 ticks')
                    obs=apply(dict(kind='wait',ticks=ticks))
                elif cmd in ('close','observe'): obs=apply(dict(kind=cmd))
                else: raise ValueError('Unknown command')
                feedback=obs.pop('error',None) or cmd+' completed'
            except (ValueError,KeyError,TypeError) as e:
                feedback='Rejected: '+str(e)
            revision+=1
        rec.update(finish_received=True,frames=revision+1)
    except Exception as e:
        rec['error']=str(e)
    finally:
        if 'start_tick' in rec and server and server.proc.poll() is None:
            try:
                end,extra,counts=score()
                if inventory_score:
                    passed=counts[0]>=required['cooked_beef']
                    rec['final_items']=dict(zip(required,counts))
                else:
                    passed=not extra and counts==list(required.values())
                    rec.update(delivery=counts,expected=list(required.values()),unexpected_items=extra)
                rec.update(passed=passed,
                           end_tick=end,elapsed_ticks=end-begin,elapsed_s=time.monotonic()-started,walked=obs['walked'],
                           status='passed' if passed else 'failed')
            except Exception as e: rec['scoring_error']=str(e)
        if rec['status']=='running': rec['status']='blocked'
        if player and player.poll() is None:
            try: player.stdin.write('{"kind":"quit"}\n');player.stdin.flush();player.wait(timeout=4)
            except (BrokenPipeError,subprocess.TimeoutExpired): player.kill();player.wait()
        if server: server.close('stop')
        errors.close()
        rec['finished']=time.time()
        dump(work/'validation.json',rec)
        send({'validation':rec})


if __name__=='__main__':
    p=argparse.ArgumentParser()
    for k in ('output','install','assets'): p.add_argument('--'+k,type=Path,required=True)
    for k in ('case','source'): p.add_argument('--'+k,required=True)
    p.add_argument('--measure-work',action='store_true',help='Record private furnace progress and delivery timing for offline analysis')
    p.add_argument('--player-views',action='store_true')
    p.add_argument('--record-replay',action='store_true',help='Record timestamped first-person player state independently of decisions')
    main(p.parse_args())
