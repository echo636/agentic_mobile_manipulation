"""Carry the advisor's proposed journey through a local edit or a work handoff."""

PLANNING = """
For work that moves the robot between places, compare the complete itineraries through the last required delivery or return. Include what travels on each leg, where a carrier will be needed next, and whether access needs a free hand. If more work for the same destination will become ready at the origin, compare leaving now with finishing nearby work and combining the load. Weigh any extra waiting and handling against the extra journey. Use the robot's observations and known timing. Keep an unknown release time or capacity conditional. Add an entry to the top-level trip_choices list when this decision affects the journey. Set its node field to the departure work id. Give the proposed outgoing load and route, the onward or return leg, and the observation that would justify a specific alternative. Leave trip_choices empty for purely local work.
"""

ACTING = """
When you select travel work, advisor_trip recalls the departure and onward legs proposed for that node. Compare the plan with the current load, access and other pending work before departing. If circumstances changed, choose the feasible itinerary and keep its remaining pickups and deliveries in the DAG.
"""


def schema(base):
    fields = {key: {"type": "string"} for key in ("node", "departure", "onward", "switch_if")}
    choices = {"type": "array", "items": {"type": "object", "properties": fields,
               "required": list(fields), "additionalProperties": False}}
    return {**base, "properties": {**base["properties"], "trip_choices": choices},
            "required": [*base["required"], "trip_choices"]}


def install(plan):
    """Associate advice with the work the advisor actually described."""
    work = {node["id"]: node["work"] for node in plan["nodes"]}
    proposals = {}
    for entry in plan.pop("trip_choices", ()) or ():
        if not isinstance(entry, dict):
            continue
        node = entry.get("node")
        fields = ("departure", "onward", "switch_if")
        if (isinstance(node, str) and node in work and node not in proposals
                and all(isinstance(entry.get(k), str) and entry[k].strip() for k in fields)):
            proposals[node] = {k: entry[k] for k in fields}
            proposals[node]["proposed_for"] = work[node]
    if proposals:
        plan["advisor_trips"] = proposals


def retain(plan):
    """Completion and removal retire the trip, even if a later edit reuses the id."""
    if "advisor_trips" in plan:
        existing = {node["id"] for node in plan["nodes"]}
        plan["advisor_trips"] = {k: v for k, v in plan["advisor_trips"].items() if k in existing}
        if not plan["advisor_trips"]:
            del plan["advisor_trips"]


def selected(plan):
    active = plan.get("execution", {}).get("active")
    trip = plan.get("advisor_trips", {}).get(active)
    if not trip:
        return {}
    current = next(node["work"] for node in plan["nodes"] if node["id"] == active)
    advice = {"node": active, **{k: trip[k] for k in ("departure", "onward", "switch_if")}}
    if current != trip["proposed_for"]:
        advice["before_actor_edit"] = trip["proposed_for"]
    return {"advisor_trip": advice}
