"""Minecraft environment adapter for VisionHarness. Game/referee access stays in a separate process."""
import base64
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

from PIL import Image

from manipulation_agent.contracts import SkillError
from manipulation_agent.observations.rig import DIRECTIONS
from manipulation_agent.records import now, write_json
from manipulation_agent.tools.player import DIRECT_INPUTS, configure_direct_act, configure_player_act
from rgb_policy import MOTOR, MOTOR_MODEL, MOTOR_SCHEMA, Session


class MinecraftBackend:
    configure_action_tool = staticmethod(configure_player_act)

    def __init__(self, directory, game_argv):
        self.directory = Path(directory)
        self.frames = self.directory / 'frames'
        self.frames.mkdir(parents=True)
        self.log = (self.directory/'transport.log').open('w')
        self.proc = subprocess.Popen(game_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.log, text=True, bufsize=1)
        self.robot_clock = SimpleNamespace(last_action=None)
        self.images = {}
        self.sequence = self.steps = 0
        self.last_receipt = self.last_evidence = self.verdict = None
        try:
            self.receive()
            self.instruction = self.current['instruction']
        except BaseException:
            self.close()
            raise

    def receive(self):
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError('Game transport closed. See transport.log.')
        row = json.loads(line)
        if 'validation' in row:
            self.verdict = row['validation']
            write_json(self.directory/'validation.json',self.verdict)
            return
        self.current = row['observation']
        if self.current['revision'] == 0:
            self.supports_player_clock = row.get('supports_player_clock', False)
        self.sheet = base64.b64decode(row['jpeg'],validate=True)
        self.steps = max(self.steps,round(20*self.current.get('game_seconds',0)))
        self.sheet_path = self.frames/(self.current['image_ref']+'.jpg')
        self.sheet_path.write_bytes(self.sheet)

    def public_planning_clock(self):
        if not self.supports_player_clock:
            return None
        self.proc.stdin.write('{"kind":"read_world_age"}\n')
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline())
        return reply['player_clock_s']

    def command(self, kind, **params):
        current = self.current
        msg = dict(kind=kind, revision=current['revision'], image_ref=current['image_ref'], **params)
        self.proc.stdin.write(json.dumps(msg)+'\n')
        self.proc.stdin.flush()
        self.receive()

    def store_view(self, ref, view, size, data):
        path = self.frames/(ref+'.jpg')
        if not path.exists(): path.write_bytes(data)
        self.images[ref] = path
        return dict(image_ref=ref,view=view,width=size[0],height=size[1],
                    mime_type='image/jpeg',sha256=hashlib.sha256(data).hexdigest())

    def observe(self):
        if self.current['view']!='first_person':
            raise RuntimeError('Motor returned with a window open')
        ref=self.current['image_ref']
        self.tiles={}
        with Image.open(io.BytesIO(self.sheet)) as image:
            w,h=image.width//2,image.height//2
            frames=[]
            for i,view in enumerate(getattr(self, 'world_views', DIRECTIONS)):
                x,y=(i%2)*w,(i//2)*h
                data=io.BytesIO()
                image.crop((x,y,x+w,y+h)).save(data,format='JPEG',quality=94)
                value=self.store_view(ref+'-'+view,view,(w,h),data.getvalue())
                frames.append(value)
                self.tiles[value['image_ref']]=(i%2,i//2)
        return dict(observation_mode='rgb_only',images=frames,capture=dict(capture_id=ref,
                    captured_at=now(),sim_step=self.steps,sim_time_seconds=self.current.get('game_seconds',0)))

    def image_bytes(self, ref):
        return self.images[ref].read_bytes(),'image/jpeg'

    def public_player_feedback(self, name):
        feedback={'inventory':self.current['inventory'],'walked_blocks':self.current['walked'],
                  'game_seconds':self.current.get('game_seconds')}
        if 'hotbar' in self.current: feedback['selected_hotbar_slot'] = self.current['hotbar']
        if self.last_receipt: feedback['last_operation']=self.last_receipt
        result={'player':feedback}
        if self.last_evidence and name=='act':
            result['reference_image']=self.last_evidence
        return result

    def record_motion(self, old_time, old_travel):
        end=self.current.get('game_seconds',old_time)
        self.robot_clock.last_action={'total_s':end,'delta_s':max(0,end-old_time),'clock':'player_world_age',
            'this_call':{'travel_s':max(0,self.current['walking_seconds']-old_travel),
                         'travel_m':self.last_receipt['walked_blocks']}}

    def execute_visual(self, primitive, target, max_steps, **options):
        self.last_receipt=self.last_evidence=None
        old_time=self.current.get('game_seconds',0)
        old_walked=self.current['walked']
        old_travel=self.current['walking_seconds']
        self.robot_clock.last_action={'total_s':old_time,'delta_s':0,'clock':'player_world_age'}
        if primitive=='look':
            self.command('look',yaw_degrees=options['yaw_degrees'])
            if self.current['feedback']!='look completed':
                raise SkillError('look_rotation_blocked','Unable to turn.')
            end=self.current.get('game_seconds',old_time)
            self.robot_clock.last_action.update(total_s=end,delta_s=max(0,end-old_time))
            return {}
        if primitive not in ('operate','navigate_to'): raise ValueError('Unknown player operation')
        tx,ty=self.tiles[target['image_ref']]
        u,v=target['point']
        # At the closed right/bottom edge, select the last pixel in this tile.
        with Image.open(self.sheet_path) as image:
            w,h=image.width//2,image.height//2
        point=[(tx*w+min(int(u*w),w-1)+.5)/(2*w),(ty*h+min(int(v*h),h-1)+.5)/(2*h)]
        self.command('target',point=point)
        if self.current['feedback']!='target completed':
            raise SkillError('no_surface_at_point','Pixel selected no visible surface.')
        self.sequence+=1
        # Each point delegates to a new thread. Motor terminal evidence is captured before closing the GUI.
        session=Session(self.directory,f'motor-{self.sequence:03d}',MOTOR_MODEL,MOTOR,MOTOR_SCHEMA)
        counts=Counter()
        instruction=options['instruction']
        while True:
            obs=self.current
            payload={**obs,'operation':instruction,'primitive':primitive}
            if obs['feedback']=='target completed':
                payload['feedback']='Parent selected the outlined surface. The local operation begins now.'
            if primitive=='navigate_to': payload['operation']='Walk only. '+instruction
            try:
                reply=session.decide(payload,self.sheet_path,delays=(0,10,30,60,90,120))
            except RuntimeError as exc:
                # Return the live player in a usable state even after partial GUI progress.
                # Preserve the provider failure without calling the previous click again.
                with Image.open(self.sheet_path) as image:
                    info=self.store_view(obs['image_ref'],'motor_evidence',image.size,self.sheet)
                self.last_evidence=dict(revision=obs['revision'],image=info)
                with (self.directory/'motor_errors.jsonl').open('a') as log:
                    log.write(json.dumps(dict(session=session.root.name, kind=type(exc).__name__,
                                              image_ref=obs['image_ref'], error=str(exc)))+'\n')
                self.command('end_skill')
                self.last_receipt=dict(status='unavailable',report='Motor model request failed.',
                    controls_sent=dict(counts),walked_blocks=round(self.current['walked']-old_walked,2),
                    evidence=info['image_ref'])
                self.record_motion(old_time,old_travel)
                raise SkillError('arm_client_error','Motor model service unavailable.',changed=bool(counts)) from exc
            if any(reply.get(k)!=obs[k] for k in ('revision','image_ref')):
                self.command('observe')
                continue
            cmd=reply['command']
            with (self.directory/'decisions.jsonl').open('a') as f:
                f.write(json.dumps(dict(image_ref=obs['image_ref'],revision=obs['revision'],
                    model=MOTOR_MODEL,thread=session.thread,session=session.root.name,command=cmd))+'\n')
            kind=cmd['kind']
            if kind in ('done','blocked'):
                with Image.open(self.sheet_path) as image:
                    info=self.store_view(obs['image_ref'],'motor_evidence',image.size,self.sheet)
                self.last_evidence=dict(revision=obs['revision'],image=info)
                self.command('end_skill')
                self.last_receipt=dict(status=kind,report=cmd['receipt'],controls_sent=dict(counts),
                    walked_blocks=round(self.current['walked']-old_walked,2),evidence=info['image_ref'])
                break
            if primitive=='navigate_to' and kind not in ('approach','walk','wait'):
                self.command('observe')
                self.current['feedback']='Navigation accepts approach, walk, wait or a terminal report.'
                continue
            counts[kind]+=1
            self.command(**cmd)
        self.record_motion(old_time,old_travel)
        if kind=='blocked':
            raise SkillError('arm_blocked','Local motor reported blocked.',changed=True)
        return dict(verification='motor_agent_report',motor_feedback=self.last_receipt)

    def evaluate(self):
        if self.verdict is None:
            self.command('finish')
        if 'passed' not in self.verdict:
            raise RuntimeError('Game did not produce an independent score')
        if 'evaluation_protocol' in self.verdict:
            return dict(task_success=self.verdict['passed'],protocol=self.verdict['evaluation_protocol'],
                        official_submission_eligible=False,items=self.verdict['final_items'])
        return dict(task_success=self.verdict['passed'],protocol='minecraft_workshop_delivery_chest',
                    official_submission_eligible=False,delivery=self.verdict['delivery'],
                    expected=self.verdict['expected'],unexpected_items=self.verdict['unexpected_items'])

    def provenance(self):
        return dict(name='minecraft',mode='ordinary_survival_client',views=list(DIRECTIONS),
                    transport='Minecraft Java 1.12.2',motor_model=MOTOR_MODEL)

    def close(self):
        try:
            if self.proc.poll() is None and self.verdict is None and hasattr(self,'current'):
                self.command('abort',reason='Episode service exited before normal scoring')
        finally:
            self.proc.stdin.close()
            try: self.proc.wait(timeout=12)
            except subprocess.TimeoutExpired: self.proc.terminate();self.proc.wait()
            self.proc.stdout.close()
            self.log.close()


class DirectMinecraftBackend(MinecraftBackend):
    """Translate a brain input to player controls and return the next screen."""
    configure_action_tool = staticmethod(configure_direct_act)

    def __init__(self, directory, game_argv):
        super().__init__(directory, game_argv)
        try:
            self.command('enable_direct')
            if self.current['feedback'] != 'enable_direct completed':
                raise RuntimeError('Game did not enable direct player controls')
        except BaseException:
            self.close()
            raise

    def observe(self):
        ref = self.current['image_ref']
        if self.current['view'] == 'first_person':
            return super().observe()
        view = 'window'
        with Image.open(io.BytesIO(self.sheet)) as screen:
            image = self.store_view(ref, view, screen.size, self.sheet)
        return dict(observation_mode='rgb_only', images=[image])

    def validate_action_target(self, primitive, target):
        if (primitive == 'gui_click') != (target is not None):
            raise SkillError('invalid_target', 'Select a current slot pixel for gui_click. Other inputs take null.')

    def execute_visual(self, primitive, target, max_steps, **options):
        params = options.get('player_input', {})
        if primitive == 'look':
            primitive = 'mouse_move'
            params = dict(right=-options['yaw_degrees'], down=0)
        if primitive == 'mouse_move' and params:
            params = {'right': 0, 'down': 0, **params}
        if primitive not in DIRECT_INPUTS or set(params) != set(DIRECT_INPUTS[primitive]):
            expected = ', '.join(DIRECT_INPUTS.get(primitive, ())) or 'no parameters'
            self.last_receipt = dict(status='rejected', report=f'{primitive} expects {expected}.',
                                     controls_sent={}, walked_blocks=0)
            self.robot_clock.last_action = None
            raise SkillError('player_input_rejected', self.last_receipt['report'])
        start = self.current
        params = dict(params)
        if target is not None:
            params['point'] = target['point']
        self.command(primitive, **params)
        feedback = self.current['feedback']
        ok = feedback == primitive + ' completed'
        self.last_receipt = dict(status='applied' if ok else 'rejected', report=feedback,
                                 controls_sent={primitive: 1},
                                 walked_blocks=round(self.current['walked'] - start['walked'], 3))
        self.record_motion(start['game_seconds'], start['walking_seconds'])
        if not ok:
            raise SkillError('player_input_rejected', feedback)
        return {}

    def provenance(self):
        return dict(name='minecraft', mode='direct_player_inputs', views=[*DIRECTIONS,'window'],
                    transport='Minecraft Java 1.12.2', motor_model=None)

class FrontMinecraftBackend(DirectMinecraftBackend):
    world_views = ('front',)
    capture_views = world_views
    skill_directory = Path(__file__).resolve().parent / 'player_skills'

    def provenance(self):
        return {**super().provenance(), 'views': ['front', 'window']}
