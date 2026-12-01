"""Adapt a Minecraft episode to the BEHAVIOR agent_steps.html public replay schema."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from behavior_display import render_replay_shell


def payload(entry):
    for text in entry.get("text_blocks", []):
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def render(episode, trace, timings, admitted, motor, messages):
    numbers = {s["request_id"]: s["number"] for s in admitted}
    by_call = {e["call_id"]: e for e in trace if e["kind"] == "tool_call"}
    replies = {e["call_id"]: payload(e) for e in trace if e["kind"] == "tool_result"}
    views = {}
    for entry in trace:
        if entry["kind"] != "tool_result":
            continue
        obs = replies[entry["call_id"]].get("observation") or {}
        for im in obs.get("images", []):
            views[im["image_ref"]] = (obs.get("revision"), obs.get("capture"))

    transcript = []
    for entry in sorted([*trace, *messages], key=lambda e:e["source_line"]):
        number = numbers.get(entry.get("call_id"))
        if entry["kind"] == "assistant":
            number = next((s["number"] for s in admitted
                           if by_call[s["request_id"]]["source_line"] > entry["source_line"]), None)
        transcript.append({**entry, "step": number, "sequence": len(transcript)+1})

    def observation(images):
        revision, capture = views[images[0]["image_ref"]]
        return {"revision": revision, "capture": capture, "images": images}

    steps = []
    for a in admitted:
        call = by_call[a["request_id"]]
        info = timings[call["step"]]
        steps.append(dict(index=a["number"], agent_step=a["number"], is_motor_action=True,
                          tool=a["tool"], arguments=call["arguments"], result=replies[a["request_id"]],
                          request_id=a["request_id"], before=observation(a["before"]), after=observation(a["after"]),
                          status="passed" if a["ok"] else "failed", tool_seconds=info.get("tool_seconds"),
                          model_messages=[{"text":e["text"]} for e in transcript
                                          if e["kind"]=="assistant" and e["step"]==a["number"]],
                          model_reasoning_summaries=[], new_observation=a["before"]!=a["after"],
                          minecraft_motor=[motor[i] for i in a["motor_events"]], minecraft_time=a["t"]))
    data = dict(run_id=episode["id"], config={"task":episode["title"]+" · "+episode["tier"]+" · "+episode["id"]},
                model="gpt-6.2-sol", instruction=episode["raw_instruction"], steps=steps,
                model_transcript=transcript, has_public_trace=True, model_final_messages=[],
                evaluation_offline_only={"task_success":episode.get("passed", True),"result":episode["result"]}, video=None,
                minecraft_video=episode.get("replay_video"), rgb_only=True, discrete_camera_review=True)
    embedded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return (render_replay_shell(embedded, title=data["config"]["task"], back_url=episode.get("overview", "../../?page=overview"))
            .replace("BEHAVIOR · EPISODE REPLAY", "MINECRAFT · EPISODE REPLAY", 1)
            .replace("ROBOT VIEW", "PLAYER VIEW", 1).replace("<h2>机器人视角</h2>", "<h2>玩家视角</h2>", 1)
            .replace("</body>", '<script src="../../episode_tools.js"></script></body>'))
