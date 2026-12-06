from copy import deepcopy
import json

from manipulation_agent.agent import trip_handoff
from manipulation_agent.agent.planning_subagent import PLAN_SCHEMA, PlanningSubagent


def test_trip_follows_selection_and_expires_when_work_finishes(tmp_path):
    from test_planning_subagent import PLAN, response, rgb_result

    proposal = {"node": "b", "departure": "Carry the cups together once stable.",
                "onward": "Bring the empty carrier back on the return leg.",
                "switch_if": "Carry separately if the cups cannot stand on the carrier."}
    calls = []

    def request(payload):
        calls.append(payload)
        return response({**deepcopy(PLAN), "trip_choices": [proposal]})

    def session():
        p = PlanningSubagent(instruction="Serve the cups.", model="test", effort="low",
                             request=request, output=tmp_path, capabilities="robot tools")
        p.plan_trip_handoffs = True
        p.observe("initialize", {}, rgb_result(0))
        return p

    planner = session()
    result = planner.consult("Begin")
    assert result["ok"]
    assert "trip_choices" in calls[0]["text"]["format"]["schema"]["required"]
    assert "trip_choices" not in PLAN_SCHEMA["properties"]
    assert "advisor_trip" not in planner.update([], "a", "Prepare.")
    completed = [{"id": "a", "evidence": "Cups visible on tray."}]
    selected = planner.update(completed, "b", "Depart.")
    assert selected["advisor_trip"] == proposal
    assert "advisor_trip" not in planner.action_context()
    assert "advisor_trip" not in planner.update([], "b", "Still proceeding.")
    planner.events.close()

    planner = session()
    edited = {"id": "b", "work": "Deliver the cups to the upper shelf.", "after": []}
    update = planner.update([], "b", "New shelf observed.", changes={"remove": [], "upsert": [edited]})
    assert update["active"] == "b"
    assert update["advisor_trip"]["before_actor_edit"] == PLAN["nodes"][1]["work"]
    planner.update([{"id": "b", "evidence": "Both visibly on shelf."}], None, "Done.")
    assert "advisor_trips" not in json.loads((tmp_path/"plan.json").read_text())
    assert "advisor_trip" not in planner.update([], "b", "New work.", changes={"remove": [], "upsert": [edited]})
    assert len(calls) == 1
    planner.events.close()


def test_unknown_trip_or_missing_optional_advice_keeps_usable_graph():
    graph = {"nodes": [{"id": "pack", "work": "Pack.", "after": []}]}
    for rows in ([], [None, {"node": "removed"}, {"node": "pack", "departure": ""}]):
        plan = {**graph, "trip_choices": rows}
        trip_handoff.install(plan)
        assert plan == graph
