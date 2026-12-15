"""Run one frozen rc5 BEHAVIOR / OmniGibson episode using our ultra-thin Pi 1.9.0 Harness.

Strict Benchmark vs Harness separation:
  - Benchmark side: 100% UNCHANGED frozen `source_route_ab_rc5_h6_vista_v4b` OmniGibson bridge
    (same tasks, same simulator, same receipts, same independent evaluator, same 6 metrics).
  - Harness side: `Pi 1.9.0` (~400 tok verbatim rc5 robot system prompt, --no-builtin-tools,
    direct stdio MCP via our pure-Harness `mcp_server.py` with crisp 512x512 JPEG + compact_receipt
    + optional act_batch, `pi.on("context")` keeping latest 1 turn's images, and `before_provider_request`
    official Gemini Interactions `resolution: default|low|medium|adaptive`).
  - Hardware safety: acquires the exact same dual `flock` GPU/slot locks on local 4090 with
    >= 18,000 MiB free VRAM check and warm `appdata_gpu{g}_slot{s}` shader cache.

Example:
  python run_behavior_pi_episode.py pi_beh_T1_hydmed_adapt_nobatch_r1 \
    --task T1 --provider google-ai-ultra --model gemini-4-hydrogen --thinking medium \
    --image-resolution adaptive --action-batch off
"""
import argparse
import fcntl
import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path('/mnt/data/home/sunyujie/robot_manipulation')
EXP = ROOT / 'experiments/behavior_thin_pi_20261211'
ROUTE_AB = ROOT / 'experiments/route_ab_team_20261115'
LOCAL_4090 = ROOT / 'experiments/route_ab_team_20261115_4090'
RC5_FROZEN = ROUTE_AB / 'source_route_ab_rc5_h6_vista_v4b'
HARNESS_SRC = ROOT / 'experiments/mc_executor_20261208/source'
PI_DIR = ROOT / 'experiments/mc_executor_20261208/tools/pi_harness'
PI_BIN = PI_DIR / 'node_modules/.bin/pi'
PI_EXT = PI_DIR / 'pi_thin_mc_extension.ts'
PY = '/mnt/data/home/sunyujie/miniforge3/envs/behavior/bin/python'

RC5_TASKS = {
    'T1': ('hot_lunch_living_l5', 180),
    'T2': ('study_guest_laundry_r7', 280),
    'T3': ('garage_garden_patio_prep_r9', 220),
    'T4': ('upstairs_study_bedrooms_exchange_r6', 180),
    'T5': ('kitchen_dining_cleanliness_restock_r7', 160),
    'T6': ('tabletop_buffer_nonmonotonic_swap_r9', 160),
    'T7': ('blind_cabinet_exact_restock_unlock_r6', 220),
    'C1': ('three_appliance_brunch_r9', 180),
    'C2': ('thaw_then_bake_two_rooms_r5', 220),
    'C3': ('dinner_burn_windows_errand_r7', 220),
    'C4': ('after_dinner_three_zone_reset_r6', 180),
}

# Exact verbatim rc5 robot minimal + basic-skills + autonomy prompt (from rc5b_ladder_solmed_T1_base_r3)
ROBOT_BASE_SYSTEM_PROMPT = """Complete the user's task using only the robot's RGB images, feedback and manipulation tools.
Start with mcp__manipulation__initialize({}) and inspect the front, back, left and right views. Targets can be selected from any current view without turning first.
For mcp__manipulation__act, use the current revision and target={image_ref: current image reference, point: [x,y]}. Coordinates run from 0 to 1, left to right and top to bottom. Select a visible part of the intended object. Use navigate_to for travel and exploration.
Inspect the returned images and feedback after each action. A failed action may still have moved or released something; reselect from the new images before trying again.
Use wait to let cooking or other timed processes progress. release and wait take target=null; leave unused optional arguments null.
Before finishing, check the requested objects, quantities, locations and states. Call mcp__manipulation__finish with achieved, blocked or aborted and a brief reason, then wait for closed=true.

After initialize, read visual-manipulation/SKILL.md through mcp__manipulation__list_skills/mcp__manipulation__read_skill. Read visual-exploration, pick-and-place and failure-recovery as needed, and visual-manipulation/references/material-actions.md before cutting or transferring material. Reread a resource only if it is no longer in context.

Work autonomously through the whole instruction in this episode; nobody reads your messages or replies until you finish. Ending a turn without an accepted finish call only pauses the robot, so keep calling tools instead of reporting progress. Use finish(outcome=blocked) or finish(outcome=aborted) only for a concrete obstacle that persists after materially different attempts, or when no act/look steps remain; work that merely remains to be done is not a reason to stop."""

BATCH_ADDON = (
    "\n\nEfficiency (mcp__manipulation__act_batch): when multiple deterministic atomic actions are safe to chain "
    "without intermediate visual inspection (e.g. navigate_to a visible container then open/close/toggle_on \"front_center\", "
    "or toggle_on + wait), you may chain them in one act_batch call. Stop the batch whenever you need to see newly exposed "
    "objects or verify a grasp/placement."
)

THIN_MEMORY_ADDON = (
    "\n\nUpper-layer visual memory & working ledger (0 action steps, 0 robot time):"
    "\n- mcp__manipulation__inspect_views: zoom into any small, distant, or ambiguous item on the newest frame "
    "(returns high-detail crop with full-image [x,y] coordinate grid) OR compare up to 4 archived/current frames "
    "side-by-side without walking back or reopening closed enclosures. Pass exact image_refs (via visual_history) "
    "or shorthand `rev:<N>:<view>` using any prior receipt's rev."
    "\n- mcp__manipulation__update_notes / read_notes: maintain concise Markdown in `scene_map` (observed areas, "
    "enclosure contents with exact counts/types, key rev/image_ref bookmarks) and `working` (numbered goal checklist "
    "`[ ]`/`[x]` and active timed processes with `t=...`). Update at key milestones; before calling finish, cross-check "
    "every item in `working` against fresh RGB or archived inspect_views."
)

THIN_PLANNER_ADDON = (
    "\n\nUpper-layer spatiotemporal planner (0 action steps, 0 robot time):"
    "\n- mcp__manipulation__plan_schedule: once you have surveyed the main locations and objects, call "
    "plan_schedule BEFORE executing long multi-room transfers or passive waiting loops so you get a globally "
    "time- and travel-optimal order (e.g. `{here:\"L1\", travel:[\"L1-L2:20\"], entities:[{id:\"c1\",loc:\"L1\",cap:3},"
    "{id:\"e1\",loc:\"L1\"}], ops:[{id:\"op1\",loc:\"L1\",dur:10,hand:false,passive:120,passive_eff:[\"v=true\"]}], "
    "goals:{at:{\"e1\":\"L2\"}, vars:[\"v=true\"], empty_hand:true}}`). Update with `done`/`started` or new "
    "discoveries when major branches change."
)

PLANNER_NUDGE_ADDON = (
    "\n- Planning checkpoint: as soon as the main locations, stations, and timed steps are known (either from the "
    "task briefing right after initialize() or after your initial survey), call mcp__manipulation__plan_schedule "
    "ONCE (coarse ~8-16 phase ops with rough travel/passive seconds; only declare entities actually constrained by "
    "goals/ops; predicates/effects accept `var=true`, `at(e)==L`, or `e@L`; if an item must satisfy a state before "
    "moving to its destination, model moving it as an op with `pre` + `eff: [\"at(e)=dst\"]` or `place_pre`) BEFORE "
    "starting multi-location execution or waiting loops, and follow its time- and travel-optimal order."
)

PLAN_SKETCH_ADDON = (
    "\n\nUpper-layer global plan sketch (0 action steps, 0 robot time, no solver):"
    "\n- mcp__manipulation__record_plan: as soon as the main locations, stations, and timed steps are known (either "
    "from the task briefing right after initialize() or after your initial survey), call record_plan ONCE with a "
    "concise numbered global execution schedule (maximizing parallel passive process overlap, minimizing room-to-room "
    "backtracking, and batching carries) BEFORE starting multi-location execution or waiting loops. Your latest plan "
    "stays pinned in view; update it only if major phases change."
)

PI_V5_COORD_ADDON = (
    "\n- Division of roles (avoid duplication): use record_plan ONCE for the global execution order; use update_notes "
    "strictly for a brief dynamic `[ ]`/`[x]` goal checklist, `t=...` active timers, and discovered hidden container "
    "counts (do NOT copy the plan into notes). Before calling finish, verify every `[ ]`/`[x]` item via fresh RGB or "
    "inspect_views."
)


def _health(url: str):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return json.loads(opener.open(url + '/healthz', timeout=5).read())
    except Exception:
        return None


def _stop(proc, grace=30):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=grace)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except Exception:
            pass


def _pick_free_port(lo=21500, hi=24900):
    for _ in range(200):
        port = random.randint(lo, hi)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                continue
    raise RuntimeError('No free port found')


def _acquire_4090_slot(preferred_gpu: int | None, min_free_mib: int = 18000):
    """Acquire dual nested flock on local 4090 (identical protocol to run_route_ab_episode.py)."""
    out = subprocess.check_output(
        ['nvidia-smi', '--query-gpu=index,uuid,memory.free', '--format=csv,noheader,nounits'],
        text=True,
    )
    gpu_rows = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(',')]
        if len(parts) >= 3:
            gpu_rows.append((int(parts[0]), parts[1], int(parts[2])))
    gpu_rows.sort(key=lambda x: -x[2])
    if preferred_gpu is not None and preferred_gpu >= 0:
        gpu_rows = [r for r in gpu_rows if r[0] == preferred_gpu]

    for g, uuid, free_mib in gpu_rows:
        if free_mib < min_free_mib:
            continue
        for slot in (3, 2, 1):
            tl = Path(f'/tmp/sunyujie_simulator_gpu{g}_slot{slot}.lock')
            el = LOCAL_4090 / f'sunyujie_simulator_gpu{g}_slot{slot}.lock'
            f1 = tl.open('a+')
            try:
                fcntl.flock(f1.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                f1.close()
                continue
            f2 = el.open('a+')
            try:
                fcntl.flock(f2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                f2.close()
                fcntl.flock(f1.fileno(), fcntl.LOCK_UN)
                f1.close()
                continue
            appdata = LOCAL_4090 / f'appdata_gpu{g}_slot{slot}'
            tmpdir = LOCAL_4090 / f'tmp_gpu{g}_slot{slot}'
            appdata.mkdir(parents=True, exist_ok=True)
            tmpdir.mkdir(parents=True, exist_ok=True)
            return {
                'gpu': g, 'slot': slot, 'gpu_uuid': uuid, 'gpu_free_mib': free_mib,
                'appdata': appdata, 'tmpdir': tmpdir, 'locks': (f1, f2),
            }
    raise RuntimeError(f'No free 4090 GPU/slot with >= {min_free_mib} MiB VRAM (preferred_gpu={preferred_gpu})')


def _release_slot(slot_info):
    if not slot_info:
        return
    for fh in slot_info.get('locks') or ():
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            fh.close()
        except Exception:
            pass


def parse_pi_usage(events_path: Path) -> dict:
    input_tok = cached_tok = cache_write_tok = output_tok = reasoning_tok = total_tok = 0
    peak_context_tok = 0
    assistant_turns = tool_calls = tool_errors = 0
    api_errors = []
    if not events_path.is_file():
        return {}
    for line in events_path.read_text(errors='replace').splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        et = ev.get('type')
        if et == 'message_end':
            msg = ev.get('message') or {}
            if msg.get('role') == 'assistant':
                assistant_turns += 1
                u = msg.get('usage') or {}
                inp = int(u.get('input') or 0)
                cr = int(u.get('cacheRead') or 0)
                cw = int(u.get('cacheWrite') or 0)
                out = int(u.get('output') or 0)
                reas = int(u.get('reasoning') or 0)
                tot = int(u.get('totalTokens') or (inp + cr + cw + out))
                turn_ctx = inp + cr + cw
                if turn_ctx > peak_context_tok:
                    peak_context_tok = turn_ctx
                input_tok += turn_ctx
                cached_tok += cr
                cache_write_tok += cw
                output_tok += out
                reasoning_tok += reas
                total_tok += tot
                if msg.get('stopReason') == 'error' and msg.get('errorMessage'):
                    api_errors.append(str(msg.get('errorMessage'))[:300])
        elif et == 'tool_execution_end':
            tool_calls += 1
            if ev.get('isError'):
                tool_errors += 1
    uncached = max(0, input_tok - cached_tok)
    eq_in = round(uncached + 0.1 * cached_tok)
    eq_total = round(uncached + 0.1 * cached_tok + 6.0 * output_tok)
    return {
        'input_tokens': input_tok,
        'cached_input_tokens': cached_tok,
        'cache_write_tokens': cache_write_tok,
        'uncached_input_tokens': uncached,
        'eq_billable_input_tokens': eq_in,
        'eq_total_cost_tokens': eq_total,
        'cache_hit_rate': round(cached_tok / input_tok, 4) if input_tok > 0 else 0.0,
        'peak_context_tokens': peak_context_tok,
        'avg_uncached_per_turn': round(uncached / assistant_turns, 1) if assistant_turns > 0 else 0.0,
        'output_tokens': output_tok,
        'reasoning_tokens': reasoning_tok,
        'total_tokens': total_tok,
        'assistant_turns': assistant_turns,
        'tool_calls': tool_calls,
        'tool_errors': tool_errors,
        'api_errors': api_errors[-5:],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('name')
    ap.add_argument('--task', required=True, help='rc5 task alias (T1..T7, C1..C4) or path to custom task.json')
    ap.add_argument('--provider', default='google-ai-ultra')
    ap.add_argument('--model', default='gemini-4-hydrogen')
    ap.add_argument('--thinking', default='medium', choices=('off', 'minimal', 'low', 'medium', 'high', 'xhigh'))
    ap.add_argument('--image-resolution', default='adaptive', choices=('default', 'low', 'medium', 'adaptive', 'adaptive_high'))
    ap.add_argument('--hoist-images', choices=('off', 'on'), default='off',
                    help='Hoist latest images to trailing user_input for immutable append-only KV prefix + genuine mixed resolution')
    ap.add_argument('--ultra-compact', choices=('off', 'on'), default='off',
                    help='Slim permanent observation receipts to ~15 tokens while keeping image_refs in ephemeral trailing user_input')
    ap.add_argument('--view-diff', choices=('off', 'on'), default='off',
                    help='Omit pixel-unchanged side/back views (front always kept) via real-robot RGB ViewDiffTracker')
    ap.add_argument('--keep-latest-images', type=int, default=1)
    ap.add_argument('--action-batch', choices=('off', 'on'), default='off')
    ap.add_argument('--thin-memory', choices=('off', 'on'), default='off',
                    help='Upper-layer A: high-detail hoisted inspect_views + visual_history + dual scene_map/working notes')
    ap.add_argument('--thin-planner', choices=('off', 'on'), default='off',
                    help='Upper-layer B: ultra-thin zero-domain spatiotemporal schedule planner (plan_schedule)')
    ap.add_argument('--pin-notes', choices=('off', 'on'), default='off',
                    help='Pin latest self-authored scene_map/working and plan_schedule ephemerally alongside latest RGB (0 prefix bloat)')
    ap.add_argument('--planner-nudge', choices=('off', 'on'), default='off',
                    help='Ephemeral 1-line reminder to call plan_schedule once main locations/stations are known (0 prefix mutation)')
    ap.add_argument('--plan-sketch', choices=('off', 'on'), default='off',
                    help='Option B zero-solver ablation: ephemeral reminder + pinned plain-text record_plan (0 solver, 0 prefix mutation)')
    ap.add_argument('--finish-guard', choices=('off', 'on'), default='on')
    ap.add_argument('--max-agent-steps', type=int, default=0, help='0 = use rc5 task default')
    ap.add_argument('--unfinished-turn-nudges', type=int, default=2)
    ap.add_argument('--gpu', type=int, default=-1, help='-1 = auto-pick freest 4090 GPU')
    ap.add_argument('--episode-wall-seconds', type=int, default=3600)
    a = ap.parse_args()

    chk = subprocess.run([str(PI_BIN), 'auth', 'check', '--provider', a.provider, '--json'],
                         capture_output=True, text=True, timeout=30)
    if chk.returncode != 0:
        raise SystemExit(f"Pi provider '{a.provider}' not ready: {chk.stdout.strip() or chk.stderr.strip()}")

    b1k_entry = None
    if a.task in RC5_TASKS:
        input_dir, default_steps = RC5_TASKS[a.task]
        task_path = (ROUTE_AB / 'inputs' / input_dir / 'task.json').resolve()
        task_alias = a.task
        spec = json.loads(task_path.read_text())
        instruction = '\n'.join([spec['public_instruction'], *spec.get('public_context', [])])
    elif a.task.upper().startswith('B1K-'):
        suite = json.loads((ROUTE_AB / 'benchmark_suite_30_rc4_20261127.json').read_text())
        code = a.task.upper()
        matches = [t for t in suite.get('tasks', []) if str(t.get('code', '')).upper() == code]
        if not matches:
            raise SystemExit(f"Unknown B1K code {a.task!r} in benchmark_suite_30_rc4_20261127.json")
        b1k_entry = matches[0]
        task_path = None
        task_alias = code
        default_steps = int(b1k_entry.get('recommended_max_agent_steps') or 140)
        spec = {'id': f"{code}:{b1k_entry['task']}"}
        instruction = str(b1k_entry['instruction'])
    else:
        task_path = Path(a.task).resolve()
        default_steps = 180
        task_alias = task_path.parent.name
        spec = json.loads(task_path.read_text())
        instruction = '\n'.join([spec['public_instruction'], *spec.get('public_context', [])])
    max_steps = a.max_agent_steps or default_steps

    out = EXP / 'runs' / a.name
    out.mkdir(parents=True, exist_ok=False)
    sess_dir = out / 'pi_sessions'
    sess_dir.mkdir()

    slot_info = _acquire_4090_slot(None if a.gpu < 0 else a.gpu)
    port = _pick_free_port()
    url = f'http://127.0.0.1:{port}'

    arm_name = (
        f"pi_thin_{'batch' if a.action_batch == 'on' else 'nobatch'}_{a.image_resolution}"
        f"{'_hoist' if a.hoist_images == 'on' else ''}"
        f"{'_uc' if a.ultra_compact == 'on' else ''}"
        f"{'_vdiff' if a.view_diff == 'on' else ''}"
        f"{'_mem' if a.thin_memory == 'on' else ''}"
        f"{'_plan' if a.thin_planner == 'on' else ''}"
        f"{'_pin' if a.pin_notes == 'on' else ''}"
        f"{'_pnudge' if a.planner_nudge == 'on' else ''}"
        f"{'_sketch' if a.plan_sketch == 'on' else ''}"
    )
    record = {
        'name': a.name,
        'started_at_unix': time.time(),
        'task_alias': task_alias,
        'task_id': spec.get('id') or task_alias,
        'task_file': str(task_path) if task_path is not None else f"b1k:{b1k_entry['task']}:inst{b1k_entry.get('b1k_instance', 301)}:seed{b1k_entry.get('b1k_seed', 0)}",
        'sim_host': '4090',
        'gpu': slot_info['gpu'],
        'slot': slot_info['slot'],
        'gpu_uuid': slot_info['gpu_uuid'],
        'gpu_free_mib': slot_info['gpu_free_mib'],
        'port': port,
        'benchmark_source': str(RC5_FROZEN),
        'harness_source': str(HARNESS_SRC),
        'client': 'pi',
        'provider': a.provider,
        'model': a.model,
        'effort': a.thinking,
        'arm': arm_name,
        'arm_label_zh': (
            f"Pi 超薄 BEHAVIOR 版（380 tok 原版提示词 + 仅留最新 {a.keep_latest_images} 轮图 + "
            f"视觉分辨率={a.image_resolution} + act_batch={a.action_batch} + finish_guard={a.finish_guard}）"
        ),
        'keep_latest_images': a.keep_latest_images,
        'image_resolution': a.image_resolution,
        'hoist_images': a.hoist_images,
        'ultra_compact': a.ultra_compact,
        'view_diff': a.view_diff,
        'action_batch': a.action_batch,
        'thin_memory': a.thin_memory,
        'thin_planner': a.thin_planner,
        'pin_notes': a.pin_notes,
        'planner_nudge': a.planner_nudge,
        'plan_sketch': a.plan_sketch,
        'finish_guard': a.finish_guard,
        'max_agent_steps': max_steps,
        'status': 'starting',
    }

    def persist():
        (out / 'record.json').write_text(json.dumps(record, indent=1, ensure_ascii=False, default=str) + '\n')

    persist()
    bridge = pi_proc = None
    events_path = out / 'pi_events.jsonl'
    stderr_path = out / 'pi_stderr.log'
    prune_stats = out / 'pi_prune_stats.jsonl'

    try:
        # 1. Launch 100% UNCHANGED frozen rc5 OmniGibson bridge
        up = LOCAL_4090 / 'upstream'
        bridge_env = {
            **os.environ,
            'OMNIGIBSON_GPU_ID': str(slot_info['gpu']),
            'MAS_GPU_UUID': slot_info['gpu_uuid'],
            'OMNIGIBSON_APPDATA_PATH': str(slot_info['appdata']),
            'TMPDIR': str(slot_info['tmpdir']),
            'OMNIGIBSON_HEADLESS': '1',
            'OMNIGIBSON_DATA_PATH': str(up / 'datasets'),
            'OMNI_KIT_ACCEPT_EULA': 'YES',
            'MAS_LOCAL_MANIPULATION': '1',
            'MAS_VIDEO_RENDER_STRIDE': '3',
            'NVIDIA_TF32_OVERRIDE': '0',
            'OMP_NUM_THREADS': '4',
            'OMP_WAIT_POLICY': 'PASSIVE',
            'MKL_NUM_THREADS': '4',
            'OPENBLAS_NUM_THREADS': '4',
            'PYTHONPATH': ':'.join([
                str(RC5_FROZEN / 'src'),
                str(up / 'OmniGibson'),
                str(up / 'bddl3'),
                str(up / 'joylo'),
            ]),
            'PYTHONUNBUFFERED': '1',
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        bridge_cmd = [
            PY, '-B', '-u', '-m', 'manipulation_agent.vision_cli',
            '--backend', 'omnigibson', '--policy', 'serve',
            *(
                [
                    '--task', str(b1k_entry['task']),
                    '--instance', str(b1k_entry.get('b1k_instance', 301)),
                    '--seed', str(b1k_entry.get('b1k_seed', 0)),
                    '--instruction', instruction,
                ]
                if b1k_entry is not None
                else ['--custom-task', str(task_path)]
            ),
            '--output', str(out / 'run'),
            '--port', str(port),
            '--agent-profile', 'basic-skills',
            '--goal-skill', 'none',
            '--scheduling-mode', 'none',
            '--planning-mode', 'off',
            '--state-memory', 'off',
            '--auxiliary-feedback', 'off',
            '--argument-tolerance', 'on',
            '--max-agent-steps', str(max_steps),
            '--controller', f'pi:{a.provider}/{a.model}',
        ]
        record['bridge_command'] = bridge_cmd
        with (out / 'bridge.log').open('x') as blog:
            bridge = subprocess.Popen(
                bridge_cmd, cwd=RC5_FROZEN, env=bridge_env,
                stdout=blog, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        record['bridge_pid'] = bridge.pid
        persist()

        t0 = time.monotonic()
        while not (_health(url) or {}).get('ready'):
            if bridge.poll() is not None or time.monotonic() - t0 > 1500:
                raise RuntimeError(f'OmniGibson bridge failed to become ready (rc={bridge.poll()})')
            time.sleep(3)
        record.update(phase='bridge_ready', bridge_ready_seconds=round(time.monotonic() - t0, 1))
        persist()

        # 2. Launch Pi 1.9.0 with pure-Harness thin MCP server (thin_images + compact_receipts + optional act_batch)
        mcp_args = [
            '-B', '-m', 'manipulation_agent.mcp_server', '--bridge', url,
            '--argument-tolerance', 'on',
            '--thin-images', 'on',
            '--compact-receipts', 'on',
            '--image-detail', 'auto',
            '--action-batch', a.action_batch,
            '--view-diff-dedup', a.view_diff,
        ]
        if a.finish_guard == 'on':
            mcp_args += ['--finish-guard', 'on', '--guard-state', str(out / 'finish_guard_state.json')]
        if a.thin_memory == 'on':
            mcp_args += [
                '--vista-visual-memory', 'on',
                '--vista-notes', 'on',
                '--vista-state-dir', str(out / 'vista_state'),
            ]
        if a.thin_planner == 'on':
            mcp_args += ['--thin-planner', 'on']
        if a.plan_sketch == 'on':
            mcp_args += ['--plan-sketch', 'on']

        pi_env = {
            **os.environ,
            'MC_PI_MCP_CMD': PY,
            'MC_PI_MCP_ARGS_JSON': json.dumps(mcp_args),
            'MC_PI_PYTHONPATH': str(HARNESS_SRC / 'src'),
            'MC_PI_KEEP_LATEST_IMAGES': str(a.keep_latest_images),
            'MC_PI_IMAGE_RESOLUTION': '' if a.image_resolution == 'default' else a.image_resolution,
            'MC_PI_HOIST_IMAGES': a.hoist_images,
            'MC_PI_ULTRA_COMPACT': a.ultra_compact,
            'MC_PI_PIN_NOTES': a.pin_notes,
            'MC_PI_PLANNER_NUDGE': a.planner_nudge,
            'MC_PI_SKETCH_NUDGE': a.plan_sketch,
            'MC_PI_PRUNE_STATS_FILE': str(prune_stats),
        }
        sys_prompt = (
            ROBOT_BASE_SYSTEM_PROMPT
            + (BATCH_ADDON if a.action_batch == 'on' else '')
            + (THIN_MEMORY_ADDON if a.thin_memory == 'on' else '')
            + (THIN_PLANNER_ADDON if a.thin_planner == 'on' else '')
            + (PLANNER_NUDGE_ADDON if (a.thin_planner == 'on' and a.planner_nudge == 'on') else '')
            + (PLAN_SKETCH_ADDON if a.plan_sketch == 'on' else '')
            + (PI_V5_COORD_ADDON if (a.thin_memory == 'on' and a.plan_sketch == 'on') else '')
        )

        t1 = time.monotonic()
        record.update(phase='controller_running')
        persist()

        nudges_left = a.unfinished_turn_nudges
        prompt_text = instruction
        is_continue = False

        while True:
            cmd = [
                str(PI_BIN),
                '--provider', a.provider,
                '--model', a.model,
                '--thinking', a.thinking,
                '--mode', 'json',
                '-p',
                '--session-dir', str(sess_dir),
                '--no-builtin-tools',
                '--no-extensions',
                '-e', 'builtin:mcp',
                '-e', str(PI_EXT),
                '--no-skills',
                '--no-prompt-templates',
                '--no-themes',
                '--no-context-files',
                '--system-prompt', sys_prompt,
            ]
            if is_continue:
                cmd.append('--continue')
            cmd += ['--', prompt_text]

            with events_path.open('a') as evf, stderr_path.open('a') as errf:
                pi_proc = subprocess.Popen(
                    cmd, cwd=out, env=pi_env, stdout=evf, stderr=errf,
                    stdin=subprocess.DEVNULL, start_new_session=True,
                )
                last_ev_size = events_path.stat().st_size if events_path.exists() else 0
                last_ev_ts = time.monotonic()
                while pi_proc.poll() is None:
                    time.sleep(3)
                    cur_ev_size = events_path.stat().st_size if events_path.exists() else 0
                    if cur_ev_size != last_ev_size:
                        last_ev_size = cur_ev_size
                        last_ev_ts = time.monotonic()
                    elif time.monotonic() - last_ev_ts > 360:
                        record['stream_stall_recoveries'] = int(record.get('stream_stall_recoveries') or 0) + 1
                        persist()
                        _stop(pi_proc, grace=15)
                        break
                    if bridge.poll() is not None:
                        _stop(pi_proc, grace=15)
                        break
                    if time.monotonic() - t1 > a.episode_wall_seconds:
                        record['runner_wall_stop'] = True
                        _stop(pi_proc, grace=15)
                        break

            state = _health(url)
            if not state or state.get('closed') or record.get('runner_wall_stop') or nudges_left <= 0:
                break
            nudges_left -= 1
            is_continue = True
            prompt_text = (
                'The episode is still open and nobody reads replies until finish() is accepted. '
                'Continue calling the manipulation tools until the task is complete, then call mcp__manipulation__finish.'
            )

        record.update(
            phase='cleanup',
            controller_exit_code=pi_proc.returncode if pi_proc else None,
            controller_wall_seconds=round(time.monotonic() - t1, 2),
        )
        persist()

        state = _health(url)
        if state and not state.get('closed'):
            record['supervisor_intervention'] = True
            body = json.dumps({
                'name': 'finish',
                'arguments': {'outcome': 'aborted', 'reason': 'Pi controller ended without closing the episode.'},
                'request_id': 'episode-supervisor-finish',
                'origin': 'supervisor',
            }).encode()
            req = urllib.request.Request(url + '/call', data=body, headers={'Content-Type': 'application/json'})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=300) as resp:
                (out / 'supervisor_finish.json').write_text(json.dumps(json.load(resp), indent=1) + '\n')

        try:
            bridge.wait(timeout=300)
        except subprocess.TimeoutExpired:
            record['bridge_cleanup_timeout'] = True
            _stop(bridge)
        record['status'] = 'completed'
    except BaseException as exc:
        record.update(status='failed', failure_type=type(exc).__name__, failure=str(exc)[:800])
        _stop(pi_proc)
        _stop(bridge)
    finally:
        _release_slot(slot_info)
        run_path = out / 'run/run.json'
        if run_path.exists():
            run = json.loads(run_path.read_text())
            record.update({k: run.get(k) for k in (
                'task_success', 'agent_steps', 'actions', 'wall_seconds',
                'robot_time_seconds', 'travel_distance_m', 'manipulation_seconds',
                'wait_seconds', 'agent_outcome', 'finish_reason',
            )})
            record['goal_details'] = (run.get('evaluation') or {}).get('goal_details')
        try:
            sys.path.insert(0, str(HARNESS_SRC / 'src'))
            from manipulation_agent.reporting.efficiency_table import six_metrics
            if run_path.exists():
                record['six_metrics'] = six_metrics(out / 'run', out)
        except Exception as exc:
            record['metrics_error'] = f'{type(exc).__name__}: {exc}'
        record['token_usage'] = parse_pi_usage(events_path)
        record['phase'] = 'terminal'
        record['finished_at_unix'] = time.time()
        persist()

    sm = record.get('six_metrics') or {}
    rt = (sm.get('robot_time') or {}) if isinstance(sm.get('robot_time'), dict) else {}
    print(json.dumps({
        'name': record['name'],
        'task': record['task_alias'],
        'status': record.get('status'),
        'task_success': record.get('task_success'),
        'agent_steps': record.get('agent_steps'),
        'failed_steps': sm.get('failed_steps'),
        'robot_time_seconds': rt.get('robot_time_seconds', record.get('robot_time_seconds')),
        'travel_distance_m': rt.get('travel_distance_m', record.get('travel_distance_m')),
        'wall_seconds': record.get('wall_seconds'),
        'tool_wall_seconds': sm.get('tool_wall_seconds'),
        'agent_outcome': record.get('agent_outcome'),
        'token_usage': record.get('token_usage'),
    }, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
