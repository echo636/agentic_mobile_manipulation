"""Run the shared task planner in the upstream Plancraft GUI environment."""
import argparse
import json
import os
import socket
import sys
import time
from collections import Counter, deque
from copy import deepcopy
from pathlib import Path

from plancraft.environment.planner import decompose_subgoal, get_ancestors, get_inventory_counter
from plancraft.environment.recipes import RECIPES
from plancraft.simple import PlancraftGymWrapper, get_plancraft_examples

from manipulation_agent.agent.task_graph_planner import solve_task_graph


def compile_inventory(observation, state_budget):
    target = observation["target"]
    stock = dict(get_inventory_counter(observation["inventory"]))
    ancestors = sorted({target, *get_ancestors(target)})
    recipes = [r for name in ancestors for r in RECIPES.get(name, [])]
    # Relax quantities. Absence at the fixed point proves type unreachability.
    abundant = dict.fromkeys(stock, 999)
    while True:
        prior = len(abundant)
        for recipe in recipes:
            item = recipe.result.item
            if item not in abundant and recipe.can_craft_from_inventory(abundant):
                abundant[item] = 999
        if len(abundant) == prior:
            break
    if target not in abundant:
        return None, {}, {"unreachable_type": True}

    recipes = [r for r in recipes if r.can_craft_from_inventory(abundant)]
    def key(inventory):
        return tuple(sorted(inventory.items()))

    states = {key(stock): "s0"}
    pending = deque([stock])
    operations = []
    transitions = {}
    clipped = False
    while pending:
        before = pending.popleft()
        sid = states[key(before)]
        seen = set()
        for recipe in recipes:
            if not recipe.can_craft_from_inventory(before):
                continue
            after = recipe.craft_from_inventory(before)
            signature = key(after)
            if signature in seen:
                continue
            seen.add(signature)
            if target in after:
                dest = "completed"
            else:
                if signature not in states:
                    if len(states) >= state_budget:
                        clipped = True
                        continue
                    states[signature] = f"s{len(states)}"
                    pending.append(after)
                dest = states[signature]
            op = f"r{len(operations)}"
            operations.append(dict(id=op, location="table", active_duration_s=1,
                                   preconditions={"inventory": sid}, effects={"inventory": dest}))
            transitions[op] = recipe, after
    graph = dict(agent_location="table", locations=[{"id": "table"}],
                 state_vars={"inventory": "s0"}, operations=operations,
                 goals={"predicates": {"inventory": "completed"}})
    return graph, transitions, {"states": len(states), "edges": len(operations),
                                "state_budget_hit": clipped}


def evaluate(example, state_budget):
    env = PlancraftGymWrapper(example)
    obs, _, _, _, _ = env.step()
    row = {"id": example.id, "target": obs["target"], "actions": [], "passed": False}
    graph, transitions, stats = compile_inventory(obs, state_budget)
    row.update(stats)
    if graph is None:
        stages = [None]
    else:
        if not any(op["effects"]["inventory"] == "completed" for op in graph["operations"]):
            row["outcome"] = "no_plan_in_compiled_graph"
            return row
        schedule = solve_task_graph(graph)
        if not schedule["complete"]:
            row["outcome"] = "solver_incomplete"
            return row
        stages = [transitions[s["op_id"]] for s in schedule["ordered_steps"] if s["kind"] == "operation"]
    for stage in stages:
        if stage is None:
            actions = ["impossible: recipe closure lacks a necessary material"]
        else:
            recipe, after = stage
            actions, _, _ = decompose_subgoal(deepcopy(obs["inventory"]), recipe, after)
        for action in actions:
            obs, reward, done, truncated, info = env.step(action)
            row["actions"].append(action)
            if done or truncated:
                row.update(passed=bool(reward), reward=reward, terminated=done,
                           truncated=truncated, outcome=info.get("reason"))
                return row
        if stage and get_inventory_counter(obs["inventory"]) != Counter(after):
            row["outcome"] = "slot_execution_mismatch"
            return row
    row["outcome"] = "goal_unconfirmed"
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", default="val.small")
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--state-budget", type=int, default=96)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    examples = get_plancraft_examples(args.split)[:args.count]
    args.output.mkdir(parents=True, exist_ok=False)
    counts = Counter()
    with (args.output / "episodes.jsonl").open("x") as f:
        for ex in examples:
            started = time.monotonic()
            try:
                row = evaluate(ex, args.state_budget)
            except Exception as error:
                row = dict(id=ex.id, target=ex.target, passed=False, outcome="error",
                           detail=f"{type(error).__name__}: {error}")
            row["seconds"] = round(time.monotonic()-started, 3)
            counts[row["outcome"]] += 1
            f.write(json.dumps(row) + "\n")
            f.flush()
    result = dict(split=args.split, selection="in published order", episodes=len(examples),
                  outcomes=counts, state_budget=args.state_budget, profile="symbolic_shared_planner",
                  hostname=socket.gethostname(), interpreter=sys.executable, pid=os.getpid(), gpu_uuid=None)
    (args.output / "summary.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
