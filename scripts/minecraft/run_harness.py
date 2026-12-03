"""Start one ordinary Minecraft world, the shared VisionHarness/FastMCP service and native model controller."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from manipulation_agent.contracts import Budget
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.vision_harness import VisionHarness
from manipulation_agent.tools.intent import supervisor_finish_arguments
from manipulation_agent.transport import bridge
from harness_backend import DirectMinecraftBackend, FrontMinecraftBackend, MinecraftBackend

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]
FRONT_TIERS = ('advisor-off', 'advisor-on', 'advisor-async', 'actor-solver')


def serve(args, game):
    front = args.tier in FRONT_TIERS
    full = args.tier in ('a', 'ab')
    direct = args.control == 'direct'
    backend_type = DirectMinecraftBackend if direct else MinecraftBackend
    if front:
        backend_type = FrontMinecraftBackend
    backend = backend_type(args.output/'game',game)
    try:
        config = dict(task='minecraft_workshop',instruction=backend.instruction,tier=args.tier,
                      rolling_handoff_steps=args.rolling_handoff_steps if full else 0,
                      source=os.environ.get('MC_RELEASE'),model='gpt-6.2-sol',player_executor=args.control, motor=None if direct else 'gpt-6-astra')
        if args.advisor_ordering:
            config['advisor_ordering'] = args.advisor_ordering
        if args.schedule_policy:
            config['schedule_policy'] = args.schedule_policy
        recorder = Recorder(args.output/'harness',config)
        harness = VisionHarness(backend,recorder,Budget(wall_seconds=None),unbounded_episode=True,
            profile='basic-skills' if front else 'goal-tree' if full else 'minimal',goal_skill='tree' if full else 'none',
            planning_mode='task_graph' if args.tier=='ab' else 'off',rgb_reference_review=full or front,
            auxiliary_feedback=full,state_memory=full,require_tool_intent=True,unknown_entity_locations=True)
        bridge.serve(harness,0)
    finally:
        backend.close()


def episode(args, game):
    root = args.output.resolve()
    root.mkdir(parents=True,exist_ok=False)
    env={**os.environ,'MAS_CLIENT_STATE_ROOT':str(root/'model_state')}
    service_cmd=[sys.executable,'-B',str(HERE),'--serve','--control',args.control,'--output',str(root),'--tier',args.tier,'--rolling-handoff-steps',str(args.rolling_handoff_steps),'--',*game]
    if args.schedule_policy:
        service_cmd[service_cmd.index('--'):service_cmd.index('--')] = ['--schedule-policy', args.schedule_policy]
    if args.advisor_ordering:
        service_cmd[service_cmd.index('--'):service_cmd.index('--')] = ['--advisor-ordering', args.advisor_ordering]
    with (root/'service.log').open('w') as errors:
        service=subprocess.Popen(service_cmd,stdout=subprocess.PIPE,stderr=errors,text=True,env=env)
        url=None
        try:
            for line in service.stdout:
                if line.startswith('MAS_BRIDGE_READY='):
                    url=line.split('=',1)[1].strip()
                    break
            if not url: raise RuntimeError('Episode service failed to start; see service.log')
            record=json.loads((root/'harness/run.json').read_text())
            full=args.tier in ('a', 'ab')
            front=args.tier in FRONT_TIERS
            mcp=['-m','manipulation_agent.mcp_server','--bridge',url,'--max-inline-image-bytes','20000']
            if full:
                mcp+=['--click-echo','on','--finish-guard','unbounded','--guard-state',str(root/'guard.json')]
            cmd=[sys.executable,'-B',str(REPO/'scripts/run_model_controller.py'),'--environment','minecraft','--minecraft-control',args.control,
                 '--model','gpt-6.2-sol','--model-provider-profile','yyf','--reasoning-effort','low',
                 '--instruction',record['config']['instruction'],'--agent-profile','basic-skills' if front else 'goal-tree' if full else 'minimal',
                 '--goal-skill','tree' if full else 'none','--state-memory','on' if full else 'off',
                 '--planning-mode','task_graph' if args.tier=='ab' else 'off','--require-tool-intent',
                 '--autonomy-instruction','on','--codex-context','minimal','--mcp-tool-exposure','direct',
                 '--mcp-command',sys.executable,'--mcp-args-json',json.dumps(mcp),
                 '--output',str(root/'brain'),'--timeout','0','--isolate-client-storage',
                 '--resume-backoff-seconds','10','--unfinished-turn-nudges','2']
            if full:
                cmd+=['--rgb-reference-review','--rolling-handoff-steps',str(args.rolling_handoff_steps),'--handoff-progress-note','on']
            if front:
                cmd += ['--minecraft-front', '--rgb-reference-review', '--rate-limit-resumes', '0']
                # Each subprocess uses its own package even across nested MCP connections.
                cmd[cmd.index('--mcp-command') + 1] = '/usr/bin/env'
                cmd[cmd.index('--mcp-args-json') + 1] = json.dumps(
                    ['PYTHONPATH=' + str(REPO / 'src'), sys.executable, *mcp])
                if args.tier == 'actor-solver' or args.schedule_policy:
                    cmd.append('--actor-solver')
                if args.schedule_policy:
                    cmd += ['--schedule-policy', args.schedule_policy]
                if args.tier in ('advisor-on', 'advisor-async'):
                    cmd += ['--planner-release', str(args.planner_release.resolve()),
                            '--planner-model', 'gpt-6-astra', '--planner-reasoning-effort', 'xhigh']
                if args.tier == 'advisor-async':
                    cmd.append('--async-planner')
                    if args.advisor_ordering:
                        cmd += ['--advisor-ordering', args.advisor_ordering]
            with (root/'controller.log').open('w') as log:
                result=subprocess.run(cmd,stdout=log,stderr=subprocess.STDOUT,env=env)
        finally:
            if url and service.poll() is None:
                record=json.loads((root/'harness/run.json').read_text())
                if record.get('status')=='running':
                    bridge.rpc(url,'finish',supervisor_finish_arguments('Model controller exited with episode open',
                              require_intent=True),'cleanup-finish',origin='supervisor')
            service.stdout.close()
            if url: service.wait()
            elif service.poll() is None: service.terminate();service.wait()
    evaluation=json.loads((root/'game/validation.json').read_text())
    print(json.dumps(dict(case=evaluation['case'],tier=args.tier,status=evaluation['status'],
                          controller_exit=result.returncode,elapsed_s=evaluation.get('elapsed_s'))),flush=True)
    return 0 if evaluation.get('passed') and result.returncode==0 else 1


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve',action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--control',choices=('direct','motor'),default='direct')
    parser.add_argument('--tier',choices=('minimal','a','ab',*FRONT_TIERS),required=True)
    parser.add_argument('--schedule-policy',choices=('initial','rolling'))
    parser.add_argument('--advisor-ordering', choices=('model', 'solver'))
    parser.add_argument('--planner-release',type=Path)
    parser.add_argument('--rolling-handoff-steps',type=int,default=6,
                        help='Player inputs per scheduled context handoff for A and A+B (0 disables periodic handoffs).')
    parser.add_argument('game',nargs=argparse.REMAINDER)
    args=parser.parse_args()
    if args.schedule_policy and args.tier not in ('actor-solver','advisor-async'):
        parser.error('--schedule-policy requires actor-solver or advisor-async')
    if args.advisor_ordering and args.tier != 'advisor-async':
        parser.error('--advisor-ordering requires --tier advisor-async')
    if args.tier in FRONT_TIERS and args.control != 'direct':
        parser.error('The advisor comparison uses direct player inputs')
    if args.tier in ('advisor-on', 'advisor-async') and not args.serve and not args.planner_release:
        parser.error('The advisor needs the frozen planner release')
    if args.rolling_handoff_steps < 0: parser.error('--rolling-handoff-steps must be nonnegative')
    if len(args.game)<2 or args.game[0]!='--':parser.error('Supply -- GAME_COMMAND [args]')
    if args.serve: serve(args,args.game[1:])
    else: raise SystemExit(episode(args,args.game[1:]))
