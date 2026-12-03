"""Prepare public tool calls, exact client image attachments and motor clicks for an episode gallery."""
import argparse
import base64
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from gallery_native import render


def read(path):
    return json.loads(path.read_text())


def records(path):
    with path.open() as stream:
        for line in stream:
            yield json.loads(line)


def dump(path, record):
    tmp = path.with_suffix(".next")
    tmp.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(path)


def action_sequence(server, calls, receipts, trace, timings, motors, front_only=False):
    """Bind model observations to admitted actions and to motor turns inside each call."""
    admits = {r["request_id"]: r["step"] for r in server if r["kind"] == "agent_step_admitted"}
    issued = {r["call_id"]: r for r in trace if r["kind"] == "tool_call"}
    results = {r["call_id"]: r for r in trace if r["kind"] == "tool_result"}
    time_by_call = {e["call_id"]: timings[e["step"]]["t"] for e in issued.values() if "step" in e}
    steps, before, inventory, linked = [], [], [], set()
    directions = {"front", "back", "left", "right"}
    for call in calls:
        key = call["request_id"]
        reply = receipts[key]
        public = reply["result"]
        expected = {im["image_ref"] for im in (public.get("observation") or {}).get("images", [])}
        after = [im for im in results[key]["images"] if im["image_ref"] in expected]
        player = public.get("player", {})
        if key in admits:
            target = call["arguments"].get("target") or {}
            ref = target.get("image_ref")
            if ref and not any(im["image_ref"] == ref for im in before):
                # A stale-reference rejection preserves the actual observation and the failed call.
                error = public.get("error")
                if public["ok"] or not isinstance(error, dict) or error.get("code") != "stale_image_ref":
                    raise ValueError(f"Missing selected observation in step {admits[key]}")
            def complete(images):
                labels = [im["view"] for im in images]
                return labels == ["window"] or (labels == ["front"] if front_only else len(labels) == 4 and set(labels) == directions)
            if not complete(before) or not complete(after):
                raise ValueError(f"Incomplete step observations for {key}")
            start, end = [datetime.fromisoformat(rec["at"]).timestamp() for rec in (call, reply)]
            indices = [idx for idx, (stamp, _) in motors.items() if start <= stamp <= end]
            if linked.intersection(indices):
                raise ValueError("A motor turn belongs to multiple agent steps")
            linked.update(indices)
            steps.append(dict(number=admits[key], tool=call["name"], request_id=key, t=time_by_call[key],
                              before=before, after=after, before_inventory=inventory,
                              after_inventory=player.get("inventory"), motor_events=indices,
                              ok=public["ok"], error=public.get("error"), receipt=player.get("last_operation")))
        if after:
            before = after
        if "inventory" in player:
            inventory = player["inventory"]
    if linked != set(motors) or [s["number"] for s in steps] != list(range(1, len(admits)+1)):
        raise ValueError("Incomplete or unordered agent step sequence")
    return steps


def export(run, ep, output):
    root = output / "runs" / ep["id"]
    root.mkdir(exist_ok=True, parents=True)
    images_dir = output / "attachments"
    images_dir.mkdir(exist_ok=True)
    server = list(records(run / "harness/events.jsonl"))
    calls = [r for r in server if r["kind"] == "tool_call"]
    receipts = {r["request_id"]: r for r in server if r["kind"] == "tool_result"}
    timeline = [e for e in ep["events"] if e["group"] == "brain"]
    assert len(timeline) == len(calls)
    awaiting = {receipts[row["request_id"]]["id"]: (row, event["t"]) for row, event in zip(calls, timeline)
                if row["request_id"] in receipts}
    interrupted = [dict(tool=row["name"],request_id=row["request_id"],at=row["at"],
                        arguments=row["arguments"]) for row in calls if row["request_id"] not in receipts]
    calls = [row for row in calls if row["request_id"] in receipts]
    notes_path = run / "harness/task_notes.json"
    final_notes = read(notes_path) if notes_path.is_file() else {}
    trace, steps, messages = [], [], []
    for index, event in enumerate(records(run / "brain/model_events.jsonl")):
        item = event.get("item", {})
        if event.get("type") == "item.completed" and item.get("type") == "agent_message" and item.get("text"):
            messages.append(dict(kind="assistant", source="模型公开输出", source_line=index+1, text=item["text"]))
        if event.get("type") != "item.completed" or item.get("type") != "mcp_tool_call":
            continue
        name, args = item["tool"], item["arguments"]
        result = item.get("result") or {}
        blocks = result.get("content") or []
        texts = [b["text"] for b in blocks if b["type"] == "text"]
        # Calls rejected before reaching the harness have no server clock or jump link.
        try:
            delivered = json.loads(texts[0])
        except (IndexError, ValueError):
            delivered = {}
        evidence_id = delivered.get("evidence_id") if isinstance(delivered, dict) else None
        receipt = None
        common = dict(tool=name, call_id=f"model-{index}", source="模型工具接口", source_line=index+1)
        if evidence_id:
            call, t = awaiting.pop(evidence_id)
            if (name, args) != (call["name"], call["arguments"]):
                raise ValueError(f"Conflicting tool and server evidence for {evidence_id}")
            step = len(steps)
            receipt = receipts.get(call["request_id"])
            timing = dict(index=step, tool=name, t=t)
            common.update(call_id=call["request_id"], step=step, at=call["at"])
            if receipt:
                timing["tool_seconds"] = (datetime.fromisoformat(receipt["at"]) -
                                          datetime.fromisoformat(call["at"])).total_seconds()
                public = receipt["result"]
                if name == "task_notes" and public.get("ok"):
                    note = public.get("notes") or {}
                    if final_notes.get("request_id") == call["request_id"]:
                        timing["task_notes"] = final_notes
                    elif note.get("content"):
                        timing["task_notes"] = note
                    elif args.get("operation") == "write" and args.get("content"):
                        timing["task_notes"] = {**note, "content": args["content"]}
            steps.append(timing)
        trace.append(dict(kind="tool_call", arguments=args, **common))
        images = []
        label = None
        for block in blocks:
            if block["type"] == "text":
                label = re.search(r"RGB view=([^,\s]+),\s*image_ref=([^\s]+)", block["text"])
            elif block["type"] == "image":
                extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[block["mimeType"]]
                payload = base64.b64decode(block["data"], validate=True)
                digest = hashlib.sha256(payload).hexdigest()
                file = images_dir / (digest + "." + extension)
                if not file.exists():
                    file.write_bytes(payload)
                images.append(dict(view=label[1] if label else "", image_ref=label[2] if label else "",
                                   sha256=digest, verification="raw_attachment_sha256",
                                   file=str(file.relative_to(output))))
                label = None
        if receipt:
            common["at"] = receipt["at"]
        trace.append(dict(kind="tool_result", images=images, image_count=len(images), text_blocks=texts,
                          structured_content=result.get("structured_content"), error=item.get("error"),
                          status=item.get("status"), **common))
    if awaiting:
        raise ValueError(f"Unpaired server calls in {ep['id']}")
    motor = []
    decisions = run / "game/decisions.jsonl"
    direct = read(run / "harness/run.json")["config"].get("player_executor") == "direct"
    for decision in (() if direct else records(decisions)):
        if not decision.get("command"):
            continue
        ref = decision["image_ref"] + ".jpg"
        assert any(f["file"] == ref for f in ep["frames"])
        timestamps = [call["finished"] for path in (run / "game" / decision["session"]).glob("turn-*/call.json")
                      if (call := read(path))["image"] == ref and call["exit"] == 0]
        motor.append((max(timestamps), dict(image=ref, command=decision["command"], session=decision["session"])))
    events = [i for i, e in enumerate(ep["events"]) if e["group"] == "motor"]
    motor.sort(key=lambda m: m[0])
    assert len(events) == len(motor)
    motor_steps = {i: m[1] for i, m in zip(events, motor)}
    admitted = action_sequence(server, calls, receipts, trace, steps, dict(zip(events, motor)),
                               front_only=read(run / "harness/run.json").get("observation_contract") == "rgb_front_camera_v1")
    dump(root / "trace.json", dict(tool_trace=trace, steps=steps, motor=motor_steps, agent_steps=admitted, unfinished_server_calls=interrupted))
    native_page = render(ep, trace, steps, admitted, motor_steps, messages)
    temp = root / "agent_steps.next"
    temp.write_text(native_page)
    temp.replace(root / "agent_steps.html")
    return dict(id=ep["id"], tool_calls=len(trace)//2, server_calls=len(steps), agent_steps=len(admitted),
                attachments=sum(e.get("image_count", 0) for e in trace), motor_actions=len(motor))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("sources", nargs="+", type=Path)
    args = parser.parse_args()
    stats = []
    for info in read(args.archive / "index.json"):
        name = info["id"]
        source, = [folder/name for folder in args.sources if (folder/name/"harness/run.json").exists()]
        stats.append(export(source, read(args.archive/"runs"/name/"episode.json"), args.output))
    print(json.dumps(stats))
