"""Respond to one live trial using its public order and player observation only."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import time

from manipulation_agent.clients import ClientConfig, CodexAdapter


INSTRUCTION = """You are the planner for a single survival-mode Minecraft workshop player.
The public order lists each workstation, its x coordinate, required product and quantity.
The shared delivery chest is at home. Fulfill every line; minimize time until all products arrive.
Only the listed operation IDs exist. A start visits its named furnace and loads all the posted raw
material and fuel. A collect visits its named station and picks up the posted products (waiting
for readiness if necessary). A deliver deposits those products at home. Furnaces run while the
player is elsewhere. One smelt takes 10 seconds per item. The requested products fit together in the player inventory.
Build the task graph from the observed order. For each operation return its location, direct
physical prerequisites, active interaction duration (use 0.5 seconds excluding walking and
waiting), and any background processing time after it returns. Locations are 'home' and the
station labels. Return operations in your preferred execution order. Use each ID exactly once."""


def run(trial_dir, local_dir):
    req = json.loads((trial_dir / "model_request.json").read_text())
    local_dir.mkdir(parents=True, exist_ok=False)
    schema_path = local_dir / "schema.json"
    fields = dict(id={"type":"string", "enum":req["skills"]}, station={"type":"string"},
                  requires={"type":"array","items":{"type":"string"}},
                  active_s={"type":"number"}, passive_s={"type":"number"})
    schema_path.write_text(json.dumps({"type":"object","additionalProperties":False,
        "properties":{"operations":{"type":"array","items":{"type":"object","additionalProperties":False,
        "properties":fields,"required":list(fields)}}},"required":["operations"]}))
    model = "gpt-6.2-sol"
    config = ClientConfig(client="codex", model=model, instruction=INSTRUCTION, mcp_command="unused",
                          mcp_args=[], output=local_dir, timeout=None, reasoning_effort="medium",
                          model_provider_profile="yyf", codex_context="minimal",isolate_client_storage=True)
    started = time.time()
    message = {"request_id":req["request_id"], "model":model, "profile":"yyf",
               "host":socket.gethostname(), "started":started}
    try:
        adapter=CodexAdapter().prepare_project(config,INSTRUCTION,[])
        out = local_dir / "answer.json"
        argv = [*adapter.argv[:-1],"--output-schema",str(schema_path.resolve()),
                "-o",str(out.resolve()),"-"]
        payload = json.dumps({"player_observation":req["observation"],"available_operations":req["skills"]})
        with (local_dir/"events.jsonl").open("w") as events, (local_dir/"stderr.log").open("w") as errors:
            proc=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=events,stderr=errors,text=True,
                                  cwd=adapter.cwd,env={**os.environ,**adapter.env_overlay})
            message["client_pid"]=proc.pid
            proc.communicate(payload)
        if proc.returncode: raise RuntimeError(f"Model CLI exited with code {proc.returncode}")
        message["operations"]=json.loads(out.read_text())["operations"]
        for line in (local_dir/"events.jsonl").read_text().splitlines():
            event=json.loads(line)
            if event["type"]=="thread.started": message["thread_id"]=event["thread_id"]
            if event["type"]=="turn.completed": message["usage"]=event.get("usage")
    except Exception as exc:
        message["error"]=str(exc)
        raise
    finally:
        message["finished"]=time.time()
        tmp=trial_dir/"model_response.tmp"
        tmp.write_text(json.dumps(message,indent=2)+"\n")
        tmp.replace(trial_dir/"model_response.json")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("trial_dir",type=Path)
    parser.add_argument("local_dir",type=Path)
    args=parser.parse_args()
    run(args.trial_dir,args.local_dir)
