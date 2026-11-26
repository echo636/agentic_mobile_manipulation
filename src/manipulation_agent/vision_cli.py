"""Default RGB-only agent entry point. Legacy oracle probes live in cli.py."""
import argparse
import faulthandler
import json
from pathlib import Path
import signal
import traceback
from .task_objective import with_scoring_objective
from .contracts import Budget
from .runtime.deadline import EpisodeDeadline
from .records import Recorder
from .runtime.vision_harness import VisionHarness
from .transport import bridge
from .executors.omnigibson_rgb import RGBBackend
from .observations.mock_rgb import MockRGBBackend
from .agent.vision_policy import RGBResponsesPolicy
from .batch.startup_progress import startup_stage


def main():
    # Batch clocks arm privately after readiness + MCP handshake, immediately
    # before model startup. Initialization has a separate supervisor watchdog.
    deadline=EpisodeDeadline.from_env()
    faulthandler.enable();faulthandler.register(signal.SIGUSR1,all_threads=False)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--backend',choices=['mock','omnigibson'],default='omnigibson')
    p.add_argument('--arm-executor', choices=['ideal', 'astra'], default='ideal',
                   help='Astra starts a fresh gpt-6.2-astra joint-control thread for each manipulation.')
    p.add_argument('--astra-control-scope', choices=['whole-body', 'left-arm'],
                   help='Astra defaults to the whole R1 Pro. Use left-arm for the single-arm comparison.')
    p.add_argument('--astra-native-ik', action='store_true', help='Use native absolute wrist pose IK for the Astra motor.')
    p.add_argument('--astra-sensor-motor', action='store_true', help='Run navigation and manipulation from camera observations, encoders and anonymous contact, with physical grippers.')
    p.add_argument('--astra-joints-only', action='store_true',
                   help='Use direct joint positions for both arms and grippers, with planar base control.')
    p.add_argument('--astra-wrist-cameras', action='store_true', help='Compatibility flag. Astra always uses head and both wrist RGB.')
    p.add_argument('--astra-roboharness', action='store_true', help='Enable RoboHarness V2 RGB-D tracking and stock-arm grasp planning for Astra.')
    p.add_argument('--policy',choices=['serve','responses'],default='serve')
    p.add_argument('--task',default='turning_on_radio');p.add_argument('--instance',type=int,default=301)
    p.add_argument('--seed',type=int,default=0);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--instruction');p.add_argument('--inside-placement',choices=['symbolic_raycast','official_volume'],default='official_volume')
    p.add_argument('--custom-task',type=Path,help='Private frozen custom task specification; public instruction only goes to controller')
    p.add_argument('--catalog-task',type=Path,help='Frozen native BDDL instance with pinned sampling evidence; includes explicit custom definitions')
    p.add_argument('--port',type=int,default=29440);p.add_argument('--controller',default='unspecified')
    p.add_argument('--rgb-reference-review', action='store_true',
                   help='Allow initialize to retrieve a previously published RGB view beside the current snapshot.')
    p.add_argument('--agent-profile', choices=['minimal','basic-skills','goal-tree','skills','skills_inline','workflow'], default='skills')
    p.add_argument('--goal-skill',choices=['hierarchical','tree','none'],default='hierarchical')
    p.add_argument('--scheduling-mode', choices=['none','text','program'], default='none',
                   help='Harness option: strategy supplementation mode (default none)')
    p.add_argument('--planning-mode', choices=['off','task_graph'], default='off',
                   help='Harness option: general precondition and cost-aware task graph planner (default off)')
    p.add_argument('--auxiliary-feedback', choices=['off','on'], default='off',
                   help='Harness option: public hand state, actionable error hints and step refund on validation errors')
    p.add_argument('--state-memory', choices=['off','on'], default='off',
                   help='Harness option: automatic spatial and object state memory compression from public receipts')
    p.add_argument('--require-tool-intent',action='store_true',
                   help='Require a concise public intent argument on every tool call; use identically in both arms')
    p.add_argument('--record-video', action=argparse.BooleanOptionalAction, default=None,
                   help='Record a control-step timeline with explicit frame holds (default on for OmniGibson); spectator RGB stays offline')
    p.add_argument('--max-actions',type=int,default=80);p.add_argument('--max-sim-steps',type=int,default=20000)
    p.add_argument('--max-agent-steps',type=int,default=None,
                   help='Count act/look attempts; disables episode wall-time and legacy physics/call limits')
    p.add_argument('--unbounded-episode',action='store_true',
                   help='Record action counts without an episode action, physics-step or wall-time cutoff')
    p.add_argument('--wall-seconds',type=float,default=1800,
                   help='Policy execution budget after bridge readiness (default: 1800 seconds)')
    p.add_argument('--model-max-turns', type=int, default=100, help='Native Responses loop only')
    p.add_argument('--model-max-tokens', type=int, default=150000, help='Native Responses loop cumulative usage budget')
    p.add_argument('--image-history-captures', type=int, default=0,
                   help='Native loop: keep the latest N RGB captures in requests; zero preserves all. Raw records are retained.')
    a=p.parse_args()
    if a.arm_executor == 'astra' and a.backend != 'omnigibson':
        p.error('--arm-executor astra requires the OmniGibson robot')
    if a.astra_control_scope and a.arm_executor != 'astra':
        p.error('--astra-control-scope is a setting of --arm-executor astra')
    if a.arm_executor == 'astra' and a.astra_control_scope is None:
        a.astra_control_scope = 'whole-body'
    if a.astra_joints_only and (a.arm_executor != 'astra' or a.astra_control_scope != 'whole-body'):
        p.error('--astra-joints-only requires the whole-body Astra motor')
    if a.astra_sensor_motor and not a.astra_native_ik:
        p.error('--astra-sensor-motor requires --astra-native-ik')
    if a.astra_native_ik and (a.astra_control_scope != 'whole-body' or a.astra_joints_only or a.astra_roboharness):
        p.error('--astra-native-ik requires the whole-body pose motor')
    if a.astra_wrist_cameras and a.arm_executor != 'astra':
        p.error('--astra-wrist-cameras requires the Astra motor')
    if a.astra_roboharness and (a.arm_executor != 'astra' or a.astra_control_scope != 'whole-body' or a.astra_joints_only):
        p.error('--astra-roboharness requires whole-body Astra with geometry enabled')
    if a.max_agent_steps is not None:
        if a.max_agent_steps<=0:p.error('--max-agent-steps must be positive')
        a.wall_seconds=None
    if a.unbounded_episode:
        if a.max_agent_steps is not None:p.error('--unbounded-episode conflicts with --max-agent-steps')
        a.wall_seconds=None
    if a.record_video is None: a.record_video = a.backend == 'omnigibson'
    if a.catalog_task is not None:
        if a.custom_task is not None:p.error('Choose either a custom task or an official catalog instance')
        from .tasks.catalog_tasks import load_catalog_spec
        catalog = load_catalog_spec(a.catalog_task)
        if a.instruction is not None and a.instruction != catalog['public_instruction']:
            p.error('Catalog instruction must equal the frozen public final-goal description')
        a.instruction = catalog['public_instruction']
        a.task, a.instance, a.seed = catalog['task'], 0, catalog['seed']
    if a.custom_task is not None:
        custom=json.loads(a.custom_task.read_text())
        public='\n'.join([custom['public_instruction'],*custom.get('public_context',[])])
        if a.instruction is not None and a.instruction!=public:
            p.error('Custom task instruction must equal its frozen public instruction/context')
        a.instruction=public
    if a.instruction is None:
        catalog=json.loads((Path(__file__).parent/'tasks.json').read_text())
        a.instruction=catalog['tasks'].get(a.task,{}).get('instruction')
        if not a.instruction:p.error('Provide --instruction for this task')
    policy=RGBResponsesPolicy.from_env() if a.policy=='responses' else None
    if policy is not None:
        from .agent.agent_loop import LoopConfig
        LoopConfig(max_turns=a.model_max_turns, max_tokens=a.model_max_tokens,
                   image_history_captures=a.image_history_captures)
        policy.max_turns, policy.max_tokens = a.model_max_turns, a.model_max_tokens
    from .observations.motor_cameras import MOTOR_CAMERA_PATHS
    config=vars(a).copy();config['output']=str(a.output.resolve());config['observation_mode']='rgb_only'
    config['motor_rgb_views'] = list(MOTOR_CAMERA_PATHS) if a.arm_executor == 'astra' else []
    config['custom_task']=str(a.custom_task.resolve()) if a.custom_task else None
    config['catalog_task']=str(a.catalog_task.resolve()) if a.catalog_task else None
    config['validation_level']='cpu_rgb_contract_only' if a.backend=='mock' else 'rgb_simulator_requires_controller_image_evidence'
    config['episode_deadline_unix']=deadline.unix
    config['execution_clock_path']=str(deadline.clock_path) if deadline.clock_path is not None else None
    recorder=Recorder(a.output,config);backend=None;harness=None
    try:
        deadline.check()
        if a.catalog_task:
            if a.backend!='omnigibson':raise ValueError('Catalog task trials require the real simulator')
            from .executors.catalog_task import CatalogRGBBackend
            backend=CatalogRGBBackend(a.catalog_task,a.output,max_steps=a.max_sim_steps,
                                      inside_placement=a.inside_placement,record_video=a.record_video,arm_executor=a.arm_executor,astra_control_scope=a.astra_control_scope,astra_joints_only=a.astra_joints_only,astra_roboharness=a.astra_roboharness,astra_wrist_cameras=a.astra_wrist_cameras,astra_native_ik=a.astra_native_ik,astra_sensor_motor=a.astra_sensor_motor)
        elif a.custom_task:
            if a.backend!='omnigibson':raise ValueError('Custom task trials require the real simulator')
            from .executors.custom_task import CustomTaskBackend
            backend=CustomTaskBackend(a.custom_task,a.output,max_steps=a.max_sim_steps,
                                      inside_placement=a.inside_placement,record_video=a.record_video,arm_executor=a.arm_executor,astra_control_scope=a.astra_control_scope,astra_joints_only=a.astra_joints_only,astra_roboharness=a.astra_roboharness,astra_wrist_cameras=a.astra_wrist_cameras,astra_native_ik=a.astra_native_ik,astra_sensor_motor=a.astra_sensor_motor)
        else:
            backend=MockRGBBackend(a.output) if a.backend=='mock' else RGBBackend(a.task,a.instance,a.output,
                seed=a.seed,max_steps=a.max_sim_steps,inside_placement=a.inside_placement,record_video=a.record_video,
                arm_executor=a.arm_executor,astra_control_scope=a.astra_control_scope,astra_joints_only=a.astra_joints_only,astra_roboharness=a.astra_roboharness,astra_wrist_cameras=a.astra_wrist_cameras,astra_native_ik=a.astra_native_ik,astra_sensor_motor=a.astra_sensor_motor)
        backend.deadline=deadline
        with startup_stage(a.output, 'first_observation_and_harness'):
            harness=VisionHarness(backend,recorder,Budget(max_actions=a.max_actions,max_sim_steps=a.max_sim_steps,
                                                          wall_seconds=a.wall_seconds),profile=a.agent_profile,
                                  rgb_reference_review=a.rgb_reference_review,
                                  agent_step_limit=a.max_agent_steps,goal_skill=a.goal_skill,
                                  unbounded_episode=a.unbounded_episode,
                                  require_tool_intent=a.require_tool_intent,
                                  scheduling_mode=a.scheduling_mode,
                                  planning_mode=a.planning_mode,
                                  auxiliary_feedback=a.auxiliary_feedback == 'on',
                                  state_memory=a.state_memory == 'on')
        if policy:
            harness.start_standalone_clock()
            policy.run(harness,with_scoring_objective(a.instruction),image_history_captures=a.image_history_captures)
        else:bridge.serve(harness,a.port)
        return 0 if recorder.run.get('status')=='passed' else 2
    except BaseException as exc:
        (a.output/'traceback.txt').write_text(traceback.format_exc())
        recorder.event('runtime_failure',{'type':type(exc).__name__,'message':str(exc)})
        if recorder.run.get('status')=='running':
            failure={'status':'failed','task_success':None,'failure':type(exc).__name__,
                     'scoring':{'status':'not_attempted'},
                     'actions':harness.actions if harness else None,'sim_steps':backend.steps if backend else None}
            if deadline.expired:
                failure.update(timeout=True,episode_outcome='timeout',termination_reason='episode_deadline_exceeded',
                               episode_deadline_unix=deadline.unix)
            recorder.finish(failure,render=False)
        else:
            # A later transport/packaging failure cannot erase a persisted score.
            recorder.run['post_finish_failure']={'type':type(exc).__name__,'message':str(exc)}
            from .records import write_json
            write_json(a.output/'run.json',recorder.run)
        raise
    finally:
        try:
            if harness is not None:harness.finalize_recording()
        finally:
            if backend is not None:backend.close()
            elif a.backend == 'omnigibson':
                # A failing constructor never assigns backend, even if Isaac
                # already launched. Close that existing app before unwinding.
                from .batch.startup_cleanup import shutdown_partial_simulator
                cleanup = shutdown_partial_simulator()
                try:
                    recorder.event('startup_cleanup', cleanup)
                except Exception:
                    # Primary failure/traceback were persisted above. A final
                    # diagnostic write must not replace that original error.
                    pass

if __name__=='__main__':raise SystemExit(main())
