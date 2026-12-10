"""Run one Minecraft benchmark episode with Pi (@earendil-works/pi-coding-agent) + thin MCP + in-process image pruning.

Uses the EXACT unchanged MC benchmark bridge & frozen mcp_server (source_freeze_mc_thin_v2_5ee88217),
with official Pi provider auth (e.g. google-ai-ultra for Gemini 4 Neon / Carbon / Hydrogen / 3.5 Flash-Lite).

Example:
  python run_mc_pi_episode.py pi_ws2_neonmed_r1 \
    --task ../../tasks/workshop_toolkit_seed42_v2.json \
    --provider google-ai-ultra --model gemini-4-neon --thinking medium --gpu 1 --port 29691
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

E = Path('/mnt/data/home/sunyujie/robot_manipulation/experiments/mc_executor_20261208')
TOOLS = E / 'tools/pi_harness'
PI_BIN = TOOLS / 'node_modules/.bin/pi'
PI_EXT = TOOLS / 'pi_thin_mc_extension.ts'
DEFAULT_FREEZE = E / 'source_freeze_mc_thin_v2_5ee88217'
PY = '/mnt/data/home/sunyujie/miniforge3/envs/behavior/bin/python'

sys.path.insert(0, str(DEFAULT_FREEZE / 'src'))
from manipulation_agent.executors.minecraft.tasks import load_task, public_text  # noqa: E402

MINIMAL_MC_SYSTEM_PROMPT = """Complete the user's task in the Minecraft world using only the first-person screenshots, feedback and game action tools.
Start with mcp__manipulation__initialize({}) and inspect the front, back, left and right views. Targets can be selected from any current view without turning first.
For mcp__manipulation__act, use the current revision and target={image_ref: current image reference, point: [x,y]}. Coordinates run from 0 to 1, left to right and top to bottom. Select a visible part of the intended block or creature. Use navigate_to for travel and exploration.
Inspect the returned images and feedback after each action. A failed action may still have changed something; reselect from the new images before trying again.
Use wait to let timed processes progress. wait takes target=null; leave unused optional arguments null.
Before finishing, check the requested items, quantities, locations and states. Call mcp__manipulation__finish with achieved, blocked or aborted and a brief reason, then wait for closed=true.

Work autonomously through the whole instruction in this episode; nobody reads your messages or replies until you finish. Ending a turn without an accepted finish call only pauses the player, so keep calling tools instead of reporting progress. Use finish(outcome=blocked) or finish(outcome=aborted) only for a concrete obstacle that persists after materially different attempts, or when no act/look steps remain; work that merely remains to be done is not a reason to stop.

Efficiency (mcp__manipulation__act_batch): prefer act_batch to chain deterministic multi-step sequences in one turn (e.g. navigate_to a chest then use "front_center"; or take/put/put_fuel on "same"; or multi-step craft chains). End a batch right after opening an unknown screen (use/inventory) so you can inspect it. Unchanged views are omitted from returned images (see unchanged_views in receipts), while all current view image_refs remain valid targets. Before calling finish(achieved), verify required items/counts (e.g. via inventory)."""


def health(url: str):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return json.loads(opener.open(url + '/healthz', timeout=5).read())
    except Exception:
        return None


def stop(proc, grace=30):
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


def parse_pi_usage(events_path: Path) -> dict:
    """Aggregate exact token & turn usage from Pi JSONL event stream."""
    input_tok = 0
    cached_tok = 0
    cache_write_tok = 0
    output_tok = 0
    reasoning_tok = 0
    total_tok = 0
    assistant_turns = 0
    tool_calls = 0
    tool_errors = 0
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
        etype = ev.get('type')
        if etype == 'message_end':
            msg = ev.get('message') or {}
            if msg.get('role') == 'assistant':
                assistant_turns += 1
                u = msg.get('usage') or {}
                # Note: in Pi Usage, input = uncached input, cacheRead = cached input, totalTokens = sum.
                inp = int(u.get('input') or 0)
                cr = int(u.get('cacheRead') or 0)
                cw = int(u.get('cacheWrite') or 0)
                out = int(u.get('output') or 0)
                reas = int(u.get('reasoning') or 0)
                tot = int(u.get('totalTokens') or (inp + cr + cw + out))
                input_tok += inp + cr + cw
                cached_tok += cr
                cache_write_tok += cw
                output_tok += out
                reasoning_tok += reas
                total_tok += tot
                if msg.get('stopReason') == 'error' and msg.get('errorMessage'):
                    api_errors.append(str(msg.get('errorMessage'))[:300])
        elif etype == 'tool_execution_end':
            tool_calls += 1
            if ev.get('isError'):
                tool_errors += 1

    return {
        'input_tokens': input_tok,
        'cached_input_tokens': cached_tok,
        'cache_write_tokens': cache_write_tok,
        'uncached_input_tokens': max(0, input_tok - cached_tok),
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
    ap.add_argument('--task', type=Path, required=True)
    ap.add_argument('--provider', default='google-ai-ultra')
    ap.add_argument('--model', default='gemini-4-neon')
    ap.add_argument('--thinking', default='medium', choices=('off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'))
    ap.add_argument('--keep-latest-images', type=int, default=1)
    ap.add_argument('--image-resolution', default='default', choices=('default', 'low', 'medium', 'adaptive'))
    ap.add_argument('--max-agent-steps', type=int, default=150)
    ap.add_argument('--unfinished-turn-nudges', type=int, default=2)
    ap.add_argument('--gpu', type=int, default=1)
    ap.add_argument('--port', type=int, default=29691)
    ap.add_argument('--episode-wall-seconds', type=int, default=3600)
    ap.add_argument('--source', type=Path, default=DEFAULT_FREEZE)
    a = ap.parse_args()

    # Check auth readiness upfront before starting LiveCraft
    chk = subprocess.run([str(PI_BIN), 'auth', 'check', '--provider', a.provider, '--json'],
                         capture_output=True, text=True, timeout=30)
    if chk.returncode != 0:
        raise SystemExit(
            f"Pi provider '{a.provider}' is not authenticated: {chk.stdout.strip() or chk.stderr.strip()}\n"
            f"Please run once: {PI_BIN} auth login {a.provider}"
        )

    source = a.source.resolve()
    out = E / 'runs' / a.name
    out.mkdir(parents=True, exist_ok=False)
    sess_dir = out / 'pi_sessions'
    sess_dir.mkdir()
    task = load_task(a.task)
    instruction = public_text(task)
    url = f'http://127.0.0.1:{a.port}'

    freeze_info = {}
    if (source / 'source_freeze.json').is_file():
        fi = json.loads((source / 'source_freeze.json').read_text())
        freeze_info = {
            'source_commit': fi.get('commit'),
            'source_freeze_id': fi.get('freeze_id'),
            'source_tree_sha256': fi.get('tree_sha256'),
            'source_dirty': False,
        }

    record = {
        'name': a.name,
        'started_at_unix': time.time(),
        'task_file': str(a.task.resolve()),
        'task_id': task['task_id'],
        'client': 'pi',
        'provider': a.provider,
        'model': a.model,
        'effort': a.thinking,
        'arm': 'pi_thin' if a.image_resolution == 'default' else f'pi_thin_{a.image_resolution}',
        'arm_label_zh': f'Pi 轻薄原生裁剪版（430 tok 提示词 + 仅留最新 {a.keep_latest_images} 轮图 + 视觉分辨率={a.image_resolution} + act_batch）',
        'keep_latest_images': a.keep_latest_images,
        'image_resolution': a.image_resolution,
        'max_agent_steps': a.max_agent_steps,
        'tool_domain': 'minecraft',
        'source': str(source),
        **freeze_info,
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
        with (out / 'bridge.log').open('x') as blog:
            bridge = subprocess.Popen(
                [str(E / 'scripts/serve_minecraft.sh'), str(a.task.resolve()), str(out / 'run'),
                 str(a.gpu), str(a.port), '--max-agent-steps', str(a.max_agent_steps),
                 '--controller', f'pi:{a.provider}/{a.model}', '--goal-skill', 'none', '--argument-tolerance', 'on'],
                stdout=blog, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True, env={**os.environ, 'MC_SOURCE': str(source)},
            )
        record['bridge_pid'] = bridge.pid
        t0 = time.monotonic()
        while not (health(url) or {}).get('ready'):
            if bridge.poll() is not None or time.monotonic() - t0 > 600:
                raise RuntimeError('bridge did not become ready')
            time.sleep(2)
        record.update(phase='bridge_ready', bridge_ready_seconds=round(time.monotonic() - t0, 1))
        persist()

        mcp_args = [
            '-B', '-m', 'manipulation_agent.mcp_server', '--bridge', url,
            '--argument-tolerance', 'on', '--thin-images', 'on',
            '--compact-receipts', 'on', '--image-detail', 'auto', '--action-batch', 'on',
        ]
        pi_env = {
            **os.environ,
            'MC_PI_MCP_CMD': PY,
            'MC_PI_MCP_ARGS_JSON': json.dumps(mcp_args),
            'MC_PI_PYTHONPATH': str(source / 'src'),
            'MC_PI_KEEP_LATEST_IMAGES': str(a.keep_latest_images),
            'MC_PI_IMAGE_RESOLUTION': '' if a.image_resolution == 'default' else a.image_resolution,
            'MC_PI_PRUNE_STATS_FILE': str(prune_stats),
        }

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
                '--system-prompt', MINIMAL_MC_SYSTEM_PROMPT,
            ]
            if is_continue:
                cmd.append('--continue')
            cmd += ['--', prompt_text]

            with events_path.open('a') as evf, stderr_path.open('a') as errf:
                pi_proc = subprocess.Popen(
                    cmd, cwd=out, env=pi_env, stdout=evf, stderr=errf,
                    stdin=subprocess.DEVNULL, start_new_session=True,
                )
                while pi_proc.poll() is None:
                    time.sleep(2)
                    if bridge.poll() is not None:
                        stop(pi_proc, grace=15)
                        break
                    if time.monotonic() - t1 > a.episode_wall_seconds:
                        record['runner_wall_stop'] = True
                        stop(pi_proc, grace=15)
                        break

            state = health(url)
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

        state = health(url)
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
            stop(bridge)
        record['status'] = 'completed'
    except BaseException as exc:
        record.update(status='failed', failure_type=type(exc).__name__, failure=str(exc)[:800])
        stop(pi_proc)
        stop(bridge)
    finally:
        run_path = out / 'run/run.json'
        if run_path.exists():
            run = json.loads(run_path.read_text())
            record.update({k: run.get(k) for k in (
                'task_success', 'agent_steps', 'actions', 'wall_seconds',
                'robot_time_seconds', 'travel_distance_m', 'manipulation_seconds',
                'wait_seconds', 'agent_outcome', 'finish_reason',
            )})
            record['goal_details'] = (run.get('evaluation') or {}).get('goal_details')
        record['token_usage'] = parse_pi_usage(events_path)
        record['phase'] = 'terminal'
        record['finished_at_unix'] = time.time()
        persist()

    print(json.dumps({
        k: record.get(k) for k in (
            'status', 'task_success', 'agent_steps', 'robot_time_seconds',
            'travel_distance_m', 'wall_seconds', 'agent_outcome', 'token_usage',
        )
    }, ensure_ascii=False, default=str))


if __name__ == '__main__':
    main()
