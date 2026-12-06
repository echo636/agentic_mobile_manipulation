"""A second reading of actor-revised work after its first public motor observation."""
from .action_outcome import accepted, recorded_request
import hashlib
import json
import time
import uuid

from ..records import now, write_json


GUIDANCE = (
    "Review the selected work of a single mobile robot. Compare feasible ways of finishing it "
    "using the current observations, hand use, shared setup and travel. If reaching a distinct "
    "intermediate state first would save work, describe that state with an observable completion "
    "criterion that could be a separate ready node. If the current work should proceed as written, "
    "return null. Respect revised constraints and unknown capacity. You advise the actor."
)
FIELDS = {"intermediate_work": {"type": ["string", "null"]}, "reason": {"type": "string"}}


def retain_edits(previous, plan, upserts):
    """Track a changed description until it is reviewed, removed, completed or replanned."""
    old = {n["id"]: n["work"] for n in previous["nodes"]}
    remaining = {n["id"]: n["work"] for n in plan["nodes"]}
    pending = {k: v for k, v in previous.get("method_edits", {}).items() if remaining.get(k) == v["work"]}
    for node in upserts:
        key = node["id"]
        if key in old and key in remaining and old[key].strip() != remaining[key].strip():
            pending[key] = {"previous_work": old[key], "work": remaining[key], "edit_version": plan["version"]}
    if pending:
        plan["method_edits"] = pending
    else:
        plan.pop("method_edits", None)


def review(planner, arguments, body):
    plan = planner.plan or {}
    active = plan.get("execution", {}).get("active")
    edit = plan.get("method_edits", {}).get(active)
    revision = (body.get("observation") or {}).get("revision")
    if (not edit or "attempted_revision" in edit or not planner.images
            or not accepted(body) or not body.get("evidence_id")
            or not recorded_request(body.get("effect") or {})
            or type(arguments.get("revision")) is not int or type(revision) is not int
            or revision != arguments["revision"] + 1 or revision != (planner.observation or {}).get("revision")):
        return None
    packet = {"task": planner.instruction, "active": active, "previous_work": edit["previous_work"],
              "remaining_dag": plan["nodes"], "actor_progress": plan["execution"].get("progress"),
              "actor_reported_partial": plan["execution"].get("partial", {}),
              "recent_commands": [{"tool": r["tool"], "arguments": r["arguments"]} for r in planner.feedback]}
    if planner.elapsed_robot_seconds is not None:
        packet["elapsed_robot_seconds"] = planner.elapsed_robot_seconds
    content = [{"type": "input_text", "text": json.dumps(packet, ensure_ascii=False)}]
    for (_, label), frame in zip(planner.labeled_frames, planner.images, strict=True):
        content.extend([{"type": "input_text", "text": label}, {"type": "input_image", "detail": "original",
                        "image_url": f"data:{frame.mimeType};base64,{frame.data}"}])
    content.extend(planner.selection_context)
    payload = {"model": planner.model, "reasoning": {"effort": planner.effort}, "store": False,
               "instructions": GUIDANCE, "input": [{"role": "user", "content": content}],
               "text": {"format": {"name": "intermediate_work", "type": "json_schema", "strict": True,
                        "schema": {"type": "object", "properties": FIELDS,
                                   "required": list(FIELDS), "additionalProperties": False}}}}
    # The MCP server serializes these calls. Persist consumption before external I/O so a
    # lost reply or a reconnect does not repeatedly charge for the same work description.
    edits = {**plan["method_edits"], active: {**edit, "attempted_revision": revision}}
    updated = {**plan, "method_edits": edits}
    write_json(planner.output / "plan.json", updated)
    planner.plan = updated
    ref = {"call_id": str(uuid.uuid4()), "node": active, "revision": revision, "plan_version": plan["version"]}
    planner.events.append({**ref, "kind": "edited_work_request", "at": now(),
                           "request_sha256": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()})
    start = time.monotonic()
    try:
        raw = planner.request(payload)
        answer = json.loads("".join(p["text"] for m in raw["output"] if m.get("type") == "message"
                                    for p in m["content"] if p.get("type") == "output_text"))
        if (not isinstance(answer, dict) or set(answer) != set(FIELDS)
                or not isinstance(answer["reason"], str) or not answer["reason"].strip()
                or answer["intermediate_work"] is not None and
                (not isinstance(answer["intermediate_work"], str) or not answer["intermediate_work"].strip())):
            raise ValueError("Invalid edited-work review")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        planner.events.append({**ref, "kind": "edited_work_error", "at": now(),
                               "error_type": type(exc).__name__, "latency_seconds": time.monotonic()-start})
        return None
    planner.events.append({**ref, "kind": "edited_work_response", "at": now(), "advice": answer,
                           "latency_seconds": time.monotonic()-start, "usage": raw.get("usage")})
    return {"node": active, "revision": revision, "plan_version": plan["version"], **answer}
