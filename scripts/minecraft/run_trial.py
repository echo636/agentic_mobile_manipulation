"""Run one isolated MC protocol trial, retaining its independent server-side verdict."""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid

from plan import actions, plan

HERE = Path(__file__).resolve().parent


class Child:
    def __init__(self, argv, cwd, log, env=None):
        self.proc = subprocess.Popen(argv, cwd=cwd, env=env, text=True, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
        self.messages = queue.Queue()
        def drain():
            with log.open("w") as f:
                for line in self.proc.stdout:
                    f.write(line)
                    f.flush()
                    self.messages.put(line.strip())
            self.messages.put(None)
        self.reader = threading.Thread(target=drain, daemon=True)
        self.reader.start()

    def until(self, marker, timeout=90):
        limit = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                row = self.messages.get(timeout=None if limit is None else max(0, limit-time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"No response while waiting for {marker}")
            if row is None:
                raise RuntimeError(f"Process exited before {marker}")
            if marker in row:
                return row

    def send(self, line):
        self.proc.stdin.write(line+"\n")
        self.proc.stdin.flush()

    def close(self, message=None):
        if self.proc.poll() is None:
            if message:
                try: self.send(message)
                except BrokenPipeError: pass
            else:
                self.proc.terminate()
            try: self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.reader.join(timeout=2)


def dump(p, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2)+"\n")
    tmp.replace(p)


def cuberite_world(install, work, order, *, measure_work=False):
    for name in ("Cuberite", "crafting.txt", "furnace.txt", "items.ini", "brewing.txt", "monsters.ini",
                 "Protocol", "Prefabs"):
        (work/name).symlink_to(install/name)
    plugin=work/"Plugins/WorkshopReferee"
    plugin.mkdir(parents=True)
    if order.get("score") == "dispatch":
        from dispatch_orders import fixture_lua
        shutil.copyfile(HERE/"dispatch_referee.lua",plugin/"main.lua")
        (work/"fixture.lua").write_text(fixture_lua(order))
    else:
        shutil.copyfile(HERE/"referee.lua",plugin/"main.lua")
        jobs = [("{x=%d,skill=%s,input=%s,output=%s,count=%d}" %
                (j["x"],json.dumps(j["skill"]),json.dumps(j.get("input","")),json.dumps(j["output"]),j["count"]))
                for j in order["jobs"]]
        (work/"fixture.lua").write_text("return { home=%d, jobs={%s}, score=%s, measure_work=%s }" % (order["home"],",".join(jobs),json.dumps(order.get("score","delivery")),str(measure_work).lower()))
    (work/"settings.ini").write_text("[Server]\nDefaultViewDistance=4\n[Authentication]\nAuthenticate=0\n"
        "[Worlds]\nDefaultWorld=world\n[Plugins]\nWorkshopReferee=1\n[RCON]\nEnabled=0\n")
    (work/"webadmin.ini").write_text("[WebAdmin]\nEnabled=0\n")
    (work/"world").mkdir()
    (work/"world/world.ini").write_text("[SpawnPosition]\nX=8\nY=80\nZ=8\nPregenerateDistance=4\n"
        "[Seed]\nSeed=301\n[General]\nGamemode=0\n[Monsters]\nAnimalsOn=0\nTypes=\n"
        "[Generator]\nShapeGen=HeightMap\nHeightGen=Flat\nFlatHeight=79\nCompositionGen=SameBlock\nFinishers=\n")


def trial(args):
    order=next(x for x in json.loads((HERE/"cases.json").read_text()) if x["id"]==args.case)
    work=args.output.resolve()
    work.mkdir(parents=True,exist_ok=False)
    serverdir=work/"server"
    serverdir.mkdir()
    casepath=work/"order.json"
    dump(casepath,order)
    with socket.socket() as handle:
        handle.bind(("127.0.0.1",0))
        port=handle.getsockname()[1]
    record=dict(case=args.case,policy=args.policy,backend="Cuberite",protocol="1.12.2",seed=301,
                host=socket.gethostname(),python=sys.executable,node=shutil.which("node"),gpu=None,
                unit=os.environ.get("TRIAL_UNIT"), runner_pid=os.getpid(),output=str(work),status="running",passed=None,started=time.time(),source=args.source)
    dump(work/"validation.json",record)
    server=player=None
    started_actions=False
    try:
        cuberite_world(args.install.resolve(),serverdir,order)
        server=Child(["./Cuberite","--no-output-buffering","-p",str(port)],serverdir,work/"server.log")
        server.until("Startup complete")
        player=Child(["node",str(HERE/"client.js"),str(casepath),str(port),record["protocol"]],work,work/"client.log")
        record.update(server_pid=server.proc.pid,client_pid=player.proc.pid)
        dump(work/"validation.json",record)
        player.until('"event":"spawn"')
        server.send("trialprepare")
        server.until("MC_FIXTURE_READY")
        player.send("ready")
        obs=json.loads(player.until('"event":"observation"'))
        dump(work/"public_observation.json",obs)
        def inspect():
            server.send("trialscore")
            parts=server.until("MC_CHEST ").split("MC_CHEST ")[-1].split()
            tick,extra,*slots=map(int,parts)
            return tick,extra,slots
        begin,extra,slots=inspect()
        if extra or any(slots): raise RuntimeError("Delivery chest was not empty before the trial")
        t0=time.monotonic()
        ops=None
        record.update(initial_delivery=slots,start_tick=begin)
        if args.policy in ("model-graph","model-direct"):
            # Files are the transport for a model on a separate machine. Only public input leaves this process.
            request_id=uuid.uuid4().hex
            public_order = {key:value for key,value in order.items() if key != "id"}
            dump(work/"model_request.json",dict(request_id=request_id,observation={**obs,"order":public_order},
                 skills=sorted(op["id"] for op in actions(order))))
            response=work/"model_response.json"
            while not response.is_file():time.sleep(0.25)
            message=json.loads(response.read_text())
            if message["request_id"]!=request_id: raise ValueError("Stale model response")
            if "error" in message: raise RuntimeError(message["error"])
            ops=message["operations"]
            if sorted(op["id"] for op in ops)!=sorted(op["id"] for op in actions(order)):
                raise ValueError("Model graph does not cover the available job operations")
        schedule=plan(order,args.policy,ops)
        dump(work/"plan.json",schedule)
        execution_tick,_,_=inspect()
        execution_start=time.monotonic()
        started_actions=True
        player.send(json.dumps(schedule))
        row=json.loads(player.until('"event":"finished"', timeout=None))
        end,extra,slots=inspect()
        expected=[job["count"] for job in order["jobs"]]
        passed=slots==expected and extra==0
        record.update(status="passed" if passed else "failed", passed=passed,delivery=slots,expected=expected,
                      unexpected_items=extra,initial_delivery=[0]*len(slots),start_tick=begin,
                      execution_start_tick=execution_tick,end_tick=end,elapsed_ticks=end-begin,
                      execution_ticks=end-execution_tick,elapsed_s=time.monotonic()-t0,
                      execution_s=time.monotonic()-execution_start,walked_m=row["walked_m"],sequence=schedule["steps"])
        player.send("scored")
        player.proc.wait(timeout=10)
    except Exception as exc:
        record["error"]=f"{type(exc).__name__}: {exc}"
        if started_actions and record["passed"] is None and server.proc.poll() is None:
            try:
                end,extra,slots=inspect()
                expected=[job["count"] for job in order["jobs"]]
                record.update(passed=slots==expected and extra==0,delivery=slots,expected=expected,
                              unexpected_items=extra,end_tick=end,execution_start_tick=execution_tick,
                              elapsed_ticks=end-begin,execution_ticks=end-execution_tick,
                              elapsed_s=time.monotonic()-t0,execution_s=time.monotonic()-execution_start)
            except Exception as score_error:
                record["scoring_error"]=str(score_error)
        record["status"]="blocked" if record["passed"] is None else ("passed" if record["passed"] else "failed")
        if record["passed"] is None: raise
    finally:
        if player: player.close()
        if server: server.close("stop")
        record["finished"]=time.time()
        dump(work/"validation.json",record)
    return record


if __name__=="__main__":
    ap=argparse.ArgumentParser()
    ap.add_argument("--install",type=Path,required=True)
    ap.add_argument("--output",type=Path,required=True)
    ap.add_argument("--source",required=True)
    ap.add_argument("--case",choices=[x["id"] for x in json.loads((HERE/"cases.json").read_text())],required=True)
    ap.add_argument("--policy",choices=["serial","graph","model-graph","model-direct"],required=True)
    args=ap.parse_args()
    result=trial(args)
    print(json.dumps(result),flush=True)
    sys.exit(0 if result["passed"] else 1)
