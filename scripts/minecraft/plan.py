"""Translate a public workshop order to the existing domain-independent solver."""
import json
import sys

from manipulation_agent.agent.task_graph_planner import solve_task_graph


def actions(order):
    """Skill costs are priors in seconds; game execution uses container receipts."""
    result = []
    for job in order["jobs"]:
        station = job["station"]
        stages = ["start", "collect", "deliver"] if job["skill"] == "smelt" else ["collect", "deliver"]
        prior = None
        for stage in stages:
            name = f"{stage}_{station}"
            result.append(dict(id=name, station="home" if stage == "deliver" else station,
                               requires=[] if prior is None else [prior], active_s=0.5,
                               passive_s=10 * job["count"] if stage == "start" else 0))
            prior = name
    return result


def solve(order, operators):
    places = {"home": order["home"], **{job["station"]: job["x"] for job in order["jobs"]}}
    def flag(action):
        return {"var": action, "flag": True}

    graph = {
        "agent_location": "home",
        "locations": [{"id": p} for p in places],
        "travel_cost": [{"from_location": p, "to_location": q, "cost_s": abs(x-y)/4.3}
                        for p,x in places.items() for q,y in places.items() if p != q],
        "operations": [
            {"id": op["id"], "location": op["station"], "active_duration_s": op["active_s"],
             "passive_duration_s": op["passive_s"], "repeatable": False,
             "preconditions": [flag(name) for name in op["requires"]], "effects": [flag(op["id"])]}
            for op in operators],
        "goals": {"predicates": [flag("deliver_" + job["station"]) for job in order["jobs"]]},
    }
    answer = solve_task_graph(graph)
    if not answer["complete"] or answer["search_truncated"]:
        raise ValueError("Incomplete task graph schedule")
    return {"steps": [s["op_id"] for s in answer["ordered_steps"] if s["kind"] == "operation"],
            "predicted_seconds": answer["estimated_finish_clock_s"], "graph": graph}


def plan(order, policy, operators=None):
    ops = actions(order) if operators is None else operators
    if policy in ("serial", "model-direct"):
        return {"steps": [op["id"] for op in ops]}
    return solve(order, ops)


if __name__ == "__main__":
    order = json.load(sys.stdin)
    print(json.dumps(plan(order, sys.argv[1])))
