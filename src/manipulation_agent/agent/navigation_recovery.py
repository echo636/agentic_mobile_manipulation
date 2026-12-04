"""Give the actor a second visual opinion when its navigation revisits the same views."""
from .action_outcome import accepted
import fcntl
import json
from ..records import write_json
from .subagent_review import AccessReview, REVIEW_SCHEMA

GUIDANCE = """The robot's current surrounding views resemble those before several navigation attempts. Check whether the active work already can proceed from here. If travel is still needed, identify a genuinely different intermediate viewpoint on exposed ground that can show another approach. Use the other current cameras and the recent selections to distinguish changing the viewpoint from choosing another pixel through the same apparent opening. Suggest one current image_ref and normalized point when the images support a move, and a landmark to check afterwards. If no safe waypoint is visible, suggest a different observation. Treat the planned route, an apparent opening and any proposed cause of obstruction as hypotheses. The actor chooses all actions."""


ROUTE_GUIDANCE = """Alongside your immediate observation advice, decide whether the selected work assumes an approach that keeps failing. Return route_method=null if the goal is already within reach, if changing approach would violate the user’s requirements, or if the evidence is insufficient. Otherwise provide a short temporary travel subgoal: what different view to seek, how to recognize passage, and when to resume the original work. Keep the destination, payload, timing and other task constraints. The method will be attached to this DAG node across actions. Put pixel coordinates and frame-specific instructions only in observation_action."""
ROUTE_SCHEMA = {
    **REVIEW_SCHEMA,
    "required": [*REVIEW_SCHEMA["required"], "route_method"],
    "properties": {**REVIEW_SCHEMA["properties"], "route_method": {"type": ["string", "null"]}},
}


class NavigationRecovery:
    def __init__(self, planner, *, repair=False):
        self.repair = repair
        self.planner = planner
        self.path = planner.output / "last_navigation_recovery.json"

    def claim(self, name, arguments, body, previous_camera=None):
        if name != "act" or arguments.get("primitive") != "navigate_to" or not (accepted(body) or body.get('outcome') == 'failed'):
            return None
        evidence = (body.get("effect") or {}).get("visual_navigation_progress")
        revision = (body.get("observation") or {}).get("revision")
        if not evidence or type(revision) is not int or arguments.get("revision") != revision - 1:
            return None
        work = ((self.planner.plan or {}).get("execution") or {}).get("active")
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            old = json.loads(self.path.read_text()) if self.path.is_file() else {}
            last = old.get("revision", -1)
            if revision <= last or old.get("work") == work and last >= evidence["since_action"] - 1:
                return None
            write_json(self.path, {"work": work, "revision": revision})
        return evidence

    def advise(self, body, progress):
        plan = self.planner.plan or {}
        work = (plan.get("execution") or {}).get("active")
        node = next((n for n in plan.get("nodes", []) if n.get("id") == work), None)
        context = {"active": work, "work": (node or {}).get("work")}
        if self.repair and node and node.get("route_method"):
            context["current_approach"] = node["route_method"]
        extra = {"schema": ROUTE_SCHEMA} if self.repair else {}
        advice = AccessReview(self.planner).advise(body, evidence={
            "visual_navigation_progress": progress,
            "actor_reported_plan": context,
        }, guidance=GUIDANCE + (" " + ROUTE_GUIDANCE if self.repair else ""),
           event="navigation_recovery", **extra)
        if not self.repair or not advice or not node or not advice.get("route_method"):
            return advice
        method = advice["route_method"].strip()
        if (self.planner.plan is not plan or (self.planner.observation or {}).get("revision") != advice["revision"]
                or node.get("route_method") == method):
            return advice
        updated = {**plan, "version": plan["version"] + 1,
                   "nodes": [{**n, "route_method": method} if n["id"] == work else n for n in plan["nodes"]]}
        write_json(self.planner.output / "plan.json", updated)
        self.planner.plan = updated
        self.planner.events.append({"kind": "navigation_route_updated", "revision": advice["revision"],
                                    "plan_version": updated["version"], "node": work,
                                    "work": node["work"], "route_method": method})
        return advice
