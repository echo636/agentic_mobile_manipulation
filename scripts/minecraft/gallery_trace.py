"""Prepare public tool calls, exact client image attachments and motor clicks for an episode gallery."""
import argparse
import base64
import hashlib
import json
import re
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path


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


def signature(name, args):
    return name, json.dumps(args, sort_keys=True, separators=(",", ":"))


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
    awaiting = defaultdict(deque)
    for row, event in zip(calls, timeline):
        awaiting[signature(row["name"], row["arguments"])].append((row, event["t"]))
    notes_path = run / "harness/task_notes.json"
    final_notes = read(notes_path) if notes_path.is_file() else {}
    trace, steps = [], []
    for index, event in enumerate(records(run / "brain/model_events.jsonl")):
        item = event.get("item", {})
        if event.get("type") != "item.completed" or item.get("type") != "mcp_tool_call":
            continue
        name, args = item["tool"], item["arguments"]
        result = item.get("result") or {}
        blocks = result.get("content") or []
        texts = [b["text"] for b in blocks if b["type"] == "text"]
        # Calls rejected before reaching the harness have no server clock or jump link.
        matches = awaiting[signature(name, args)]
        receipt = None
        common = dict(tool=name, call_id=f"model-{index}", source="模型工具接口", source_line=index+1)
        if matches:
            call, t = matches.popleft()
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
    if any(awaiting.values()):
        raise ValueError(f"Unpaired server calls in {ep['id']}")
    motor = []
    for decision in records(run / "game/decisions.jsonl"):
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
    dump(root / "trace.json", dict(tool_trace=trace, steps=steps, motor=motor_steps))
    return dict(id=ep["id"], tool_calls=len(trace)//2, server_calls=len(steps),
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
