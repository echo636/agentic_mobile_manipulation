"""Run the brain and a fresh motor thread per pointed operation over a live JSON-lines game transport."""
from collections import Counter
import argparse
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from uuid import UUID

from manipulation_agent.agent.task_graph_planner import TaskGraphSession
from manipulation_agent.agent.task_notes import TaskNotes, model_planning_reply
from manipulation_agent.clients import ClientConfig, CodexAdapter
from manipulation_agent.contracts import SkillError
from manipulation_agent.clients.events import rate_limit_error


def obj(**fields):
    return {"type":"object","properties":fields,"required":list(fields),"additionalProperties":False}


def enum(*values):
    return {"type":"string","enum":list(values)}


def operation(kind,**fields):
    return obj(kind=enum(kind),**fields)


STRING={"type":"string"}
POINT={"type":"array","items":{"type":"number"},"minItems":2,"maxItems":2}
TICKS={"type":"integer"}
WALK=operation("walk",direction=enum("North","South","East","West"),ticks=TICKS)
BRAIN_SCHEMA=obj(revision=TICKS,image_ref=STRING,command={"anyOf":[
    operation("act",point=POINT,instruction=STRING),operation("schedule",graph_json=STRING),
    operation("notes",mode=enum("read","write","update","select"),content=STRING,version=TICKS),
    operation("finish",reason=STRING)]})
MOTOR_SCHEMA=obj(revision=TICKS,image_ref=STRING,command={"anyOf":[
    operation("use"),operation("approach"),operation("close"),operation("wait",ticks=TICKS),
    operation("click",clicks={"type":"array","items":obj(point=POINT,button=enum("left","right","shift"))}),
    WALK,operation("done",receipt=STRING),operation("blocked",receipt=STRING)]})
COMMON="""The attached RGB is the current observation. World frames form a 2x2 contact sheet of four first-person views at the SAME player's eye. Each panel is labeled with its viewing direction. All [u,v] are normalized to the ENTIRE attached image (origin top left), including GUI screens. Return the exact image_ref and revision you received. Inventory describes the player's own carried items. Work with only public evidence."""
BRAIN="""You plan and supervise one Minecraft survival player. Complete the user's delivery order and minimize elapsed time.
act selects a visible surface pixel and delegates a single local operation in an independent motor session. Tell the motor the intended effect, items and quantities, including which items should stay in the player's possession. Deposits and withdrawals need one act per target container; it is possible to handle several items at the same open container. You get a new observation after the session. The destination chest is identified by the user's instruction; remember its place relative to the surroundings. Similar looking supply chests can be opened and inspected. For navigation, point at a visible floor surface and delegate movement to the motor. Finish when observed evidence supports delivery.
notes stores or retrieves model-authored working memory across the episode; read with empty content, write/update with the current version (initially zero).
schedule optionally calls the project's real task graph solver with your own estimates. Use it to compare independent time-consuming work. Supply JSON with agent_location, locations:[{id}], travel_cost:[{from_location,to_location,cost_s}], operations:[{id,location,preconditions:[{var,flag:true}],effects:[{var,flag:true}],active_duration_s,passive_duration_s,repeatable:false}], goals:{predicates:[{var,flag:true}]}. Use only observed locations or public beliefs. Later graph calls may supply {graph:delta,completed_operations:[...],started_passive_operations:[...]} to update the same session. The solver returns an ordering, you still choose actual pixels and adapt to receipts."""
MOTOR="""You execute one local operation on one parent-selected surface (red outline in the world image). You have a separate session from the brain. use walks into reach if needed, faces the selected surface and opens it by normal interaction. approach only approaches, walk moves the player. A window image displays real server slot contents and player inventory. click takes a list of normal GUI clicks; each point is the center of a slot in the full image. Shift-click quickly transfers a stack. Left click picks up or sets down a stack; right click on a destination puts down one item. When splitting, return the remainder on the cursor to its source. For furnaces, there are input, fuel and output slots. Check the new RGB after changes. server slot receipts can be refreshed by closing and reopening. wait advances 1–600 game ticks. done returns a factual receipt and closes the window; blocked returns evidence to the brain when the selected target cannot serve. Choose the next control yourself."""
GRAPH_INSTRUCTIONS = """Use the shared task graph planner for this episode.
Before the first physical action, build a provisional graph from the order, your RGB and your own inventory using schedule. Mark uncertain facts as beliefs. Model only the constraints visible or given. Estimate travel and time in seconds. For delayed work use passive_duration_s and passive_effects. Put immediate effects in effects. Use separate start and collection when the player can leave a machine. Use the returned first feasible step to choose a current RGB target. Reconcile the graph after a failed operation or a changed belief. A proposed step must still be grounded in an actual visible target; the model chooses the pixel. The planner cannot manipulate anything or inspect the game.
The notes tool also accepts goal-tree-v2, and select records the model's chosen method or operation at a reconciled checkpoint."""
BRAIN_MODEL='gpt-6.2-sol'
MOTOR_MODEL='gpt-6-astra'


class TemporaryProviderError(RuntimeError):
    pass


class Session:
    def __init__(self,root,name,model,instructions,schema,*,observation_instructions=COMMON):
        self.root=root/name
        self.root.mkdir()
        self.model=model
        self.schema=self.root/'command-schema.json'
        self.schema.write_text(json.dumps(schema))
        self.adapter=CodexAdapter()
        cfg=ClientConfig('codex',model,'','unused',[],self.root,timeout=None,reasoning_effort='low',
                         model_provider_profile='yyf',codex_context='minimal',isolate_client_storage=True)
        self.project=self.adapter.prepare_project(cfg,observation_instructions+'\n'+instructions,[])
        self.thread=None
        self.turn=0

    def decide(self,obs,img,delays=(0,10,30,60,90)):
        for attempt,delay in enumerate(delays,1):
            if delay: time.sleep(delay)
            try: return self.request(obs,img)
            except TemporaryProviderError:
                with (self.root/'provider_waits.jsonl').open('a') as log:
                    log.write(json.dumps(dict(at=time.time(),turn=self.turn,thread=self.thread,
                        image_ref=obs.get('image_ref'),next_wait_s=delays[attempt] if attempt<len(delays) else None))+'\n')
                if attempt==len(delays): raise

    def request(self,obs,img):
        self.turn+=1
        folder=self.root/f'turn-{self.turn:03d}'
        folder.mkdir()
        prompt=json.dumps(obs,ensure_ascii=False)
        (folder/'input.json').write_text(prompt)
        p=self.adapter.prepare_resume(self.project,self.thread,prompt) if self.thread else self.project
        offset=-2 if self.thread else -1
        result=folder/'answer.json'
        argv=[*p.argv[:offset],'--output-schema',str(self.schema),'--output-last-message',str(result),
              '--image',str(img),*p.argv[offset:]]
        started=time.time()
        with (folder/'events.jsonl').open('w') as events,(folder/'cli.log').open('w') as log:
            proc=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=events,stderr=log,text=True,cwd=p.cwd)
            proc.communicate(prompt)
        terminal=None
        for line in (folder/'events.jsonl').read_text().splitlines():
            e=json.loads(line)
            if e['type']=='thread.started':
                thread=str(UUID(e['thread_id']))
                if self.thread and thread!=self.thread: raise RuntimeError('Unexpected model thread change')
                self.thread=thread
            if e['type'] in ('turn.completed','turn.failed','error'):terminal=e
        (folder/'call.json').write_text(json.dumps(dict(model=self.model,thread=self.thread,pid=proc.pid,
            host=socket.gethostname(),image=img.name,started=started,finished=time.time(),exit=proc.returncode,terminal=terminal.get("type") if terminal else None)))
        if proc.returncode and terminal and rate_limit_error([terminal]):
            raise TemporaryProviderError(f'{self.model} temporarily unavailable in {folder.name}')
        if proc.returncode or not result.is_file() or not self.thread:
            raise RuntimeError(f'{self.model} inference failed in {folder.name} (exit {proc.returncode})')
        return json.loads(result.read_text())


def run(root,game_argv,planning):
    root.mkdir(parents=True,exist_ok=False)
    os.environ['MAS_CLIENT_STATE_ROOT']=str(root/'state')
    (root/'frames').mkdir()
    backend_log=(root/'transport.log').open('w')
    game=subprocess.Popen(game_argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=backend_log,text=True,bufsize=1)
    def write(cmd):
        game.stdin.write(json.dumps(cmd)+'\n');game.stdin.flush()
    def receive():
        line=game.stdout.readline()
        if not line: raise RuntimeError('Game transport closed; inspect transport.log')
        return json.loads(line)
    def act(cmd):
        write(cmd)
        return receive()
    instructions = BRAIN if planning=='optional' else BRAIN+'\n'+GRAPH_INSTRUCTIONS
    brain=Session(root,'brain',BRAIN_MODEL,instructions,BRAIN_SCHEMA)
    motor=None
    notes=TaskNotes(root)
    planner=TaskGraphSession()
    target=None
    intent=last_receipt=None
    skill_count=0
    motor_controls=Counter()
    start_walked=0.
    try:
        row=receive()
        while 'validation' not in row:
            obs=row['observation']
            img=(root/'frames'/(obs['image_ref']+'.jpg')).resolve()
            img.write_bytes(base64.b64decode(row['jpeg'],validate=True))
            if 'game_seconds' in obs:
                planner.observe_public_action('observe', {}, {'robot_time': {'total_s': obs['game_seconds']}})
            policy=motor or brain
            user={**obs,**({'operation':intent} if motor else {'last_receipt':last_receipt})}
            if motor and obs['feedback']=='target completed':
                user['feedback']='Parent selected the outlined surface. The local operation begins now.'
            proposed=policy.decide(user,img)
            ref={'revision':obs['revision'],'image_ref':obs['image_ref']}
            if any(proposed.get(k)!=v for k,v in ref.items()):
                row=act(dict(kind='observe',**ref));row['observation']['feedback']='Rejected stale reference; copy both values from this new observation'
                continue
            cmd=proposed['command']
            with (root/'decisions.jsonl').open('a') as f:
                f.write(json.dumps(dict(**ref,session=policy.root.name,thread=policy.thread,model=policy.model,command=cmd))+'\n')
            if cmd['kind']=='act':
                row=act(dict(kind='target',point=cmd['point'],**ref))
                if row['observation']['feedback']=='target completed':
                    skill_count+=1
                    motor_controls.clear()
                    start_walked=obs['walked']
                    intent=cmd['instruction']
                    target=dict(point=cmd['point'],**ref)
                    motor=Session(root,f'motor-{skill_count:03d}',MOTOR_MODEL,MOTOR,MOTOR_SCHEMA)
            elif cmd['kind']=='schedule':
                try:
                    graph=json.loads(cmd['graph_json'])
                    if not isinstance(graph,dict): raise ValueError('Expected a graph object')
                    patch=graph if any(k in graph for k in ('graph','completed_operations','started_passive_operations','remove_operations','remove_entities','reset')) else {'graph':graph}
                    solved=planner.update_and_solve(patch)
                    with (root/'schedules.jsonl').open('a') as log:
                        log.write(json.dumps(dict(**ref,request=patch,result=solved))+'\n')
                    answer=solved['plan']
                    if answer is None: raise ValueError('No operations in current graph')
                    last_receipt=dict(complete=answer['complete'],steps=[s['op_id'] for s in answer['ordered_steps']],
                                      estimated_s=answer['estimated_finish_clock_s'])
                except (ValueError,KeyError,TypeError,RuntimeError,SkillError) as exc:
                    last_receipt={'planner_error':str(exc)}
                row=act(dict(kind='observe',**ref))
            elif cmd['kind']=='notes':
                try:
                    if cmd['mode']=='read': last_receipt=notes.read()
                    else:
                        method={'write':notes.write,'update':notes.update,'select':notes.select}[cmd['mode']]
                        last_receipt=method(cmd['content'],cmd['version'],request_id=obs['image_ref'],
                                            revision=obs['revision'],agent_step=skill_count)
                    last_receipt=model_planning_reply(last_receipt)
                except SkillError as exc: last_receipt={'notes_error':str(exc)}
                row=act(dict(kind='observe',**ref))
            elif cmd['kind'] in ('done','blocked'):
                evidence=dict(controls_sent=dict(motor_controls),
                              walked_blocks=round(obs['walked']-start_walked,2),image_ref=obs['image_ref'])
                last_receipt={'operation':intent,**cmd,'execution':evidence}
                notes.record_action('act',dict(intent=intent,target=target),
                                    dict(ok=cmd['kind']=='done',effect={'report':cmd['receipt'],**evidence},evidence_id=obs['image_ref']),skill_count)
                row=act(dict(kind='end_skill',**ref))
                motor=None
            else:
                if motor: motor_controls[cmd['kind']]+=1
                row=act({**cmd,**ref})
        record={**row['validation'],'planning_mode':planning}
    except Exception as exc:
        try:
            write(dict(kind='abort',reason=str(exc)))
            row=receive()
            if 'validation' in row:(root/'validation.json').write_text(json.dumps(row['validation'],indent=2))
        except (OSError,ValueError,RuntimeError): pass
        raise
    finally:
        game.stdin.close()
        try:game.wait(timeout=15)
        except subprocess.TimeoutExpired:game.terminate();game.wait()
        game.stdout.close()
        backend_log.close()
    (root/'validation.json').write_text(json.dumps(record,indent=2))
    return record


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--planning',choices=('optional','task-graph'),default='optional')
    parser.add_argument('game',nargs=argparse.REMAINDER)
    args=parser.parse_args()
    if not args.game or args.game[0]!='--':parser.error('Supply -- GAME_COMMAND [arguments]')
    result=run(args.output.resolve(),args.game[1:],args.planning)
    print(json.dumps(result),flush=True)
    raise SystemExit(0 if result['status']=='passed' else 1)
