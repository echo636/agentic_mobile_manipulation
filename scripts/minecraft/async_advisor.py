"""Nonblocking Minecraft MCP adapter. Run with PYTHONPATH set to the frozen advisor release."""
import argparse
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from advisor_ordering import OrderedRequest

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from pydantic import ConfigDict

from manipulation_agent.agent.planning_subagent import PlanningSubagent, PLANNER_TOOL, UPDATE_PLAN_TOOL
from manipulation_agent.clients.planner import CodexPlannerRequest
from manipulation_agent.records import now, write_json

HERE = Path(__file__).resolve()
GUIDANCE = """
After initialize, request a background remaining-work DAG with plan_task, then immediately
continue useful player actions from the current screen. A pending ticket needs no polling or
waiting. Advice is delivered on a subsequent tool receipt. Compare its originating revision
and suggested work against your current RGB, inventory and actions already taken. Use
update_plan with advice_id and reviewed_revision to reconcile it: report already completed
nodes with observed evidence, edit work or dependencies as needed, and select a remaining
ready node. During a later consultation, keep the active graph and edit only what needs to
change. Update your selected work at work boundaries. Ask for a new plan when useful.
Finish from observed task completion; an outstanding consultation need not delay finish.
"""


def catalog():
    start, update = deepcopy(PLANNER_TOOL), deepcopy(UPDATE_PLAN_TOOL)
    start['description'] = ('Request advice in the background and continue playing. A repeat returns '
                            'the existing pending or ready ticket. refresh=true replaces a ready proposal.')
    start['inputSchema']['properties']['refresh'] = {'type': 'boolean'}
    update['description'] += (' To reconcile a ready proposal include its advice_id and the current '
                              'reviewed_revision. An existing plan changes only through explicit edits.')
    update['inputSchema']['properties'].update(advice_id={'type': 'string'},
                                              reviewed_revision={'type': 'integer'})
    return [start, update]


def worker(path):
    data = json.loads(path.read_text())
    path.unlink()
    folder = path.parent
    request = CodexPlannerRequest(output=folder, provider=data['provider'], gateway=data['gateway'])
    if data.get('advisor_ordering'):
        request = OrderedRequest(request, data['advisor_ordering'], folder)
    planner = PlanningSubagent(instruction=data['instruction'], model=data['model'], effort=data['effort'],
                               capabilities=data['capabilities'], request=request, output=folder)
    try:
        planner.plan = data['plan']
        planner.observation = data['observation']
        planner.images = [types.ImageContent(**part) for part in data['images']]
        planner.labeled_frames = data['labels']
        planner.feedback.extend(data['feedback'])
        planner.feedback_count = data['feedback_count']
        planner.action_seconds = data['action_seconds']
        planner.elapsed_robot_seconds = data['elapsed_robot_seconds']
        planner.hand = data['hand']
        write_json(folder/'result.json', planner.consult(data['progress']))
    finally:
        planner.events.close()


class BackgroundAdvice:
    def __init__(self, config, capabilities):
        self.config = config
        self.live = PlanningSubagent(instruction=config['instruction'], model=config['model'],
            effort=config['effort'], request=None, output=config['output'], capabilities=capabilities)
        self.process = None
        self.ticket = None
        self.proposal = None
        self.notified = False
        self.closed = False

    @property
    def revision(self):
        return (self.live.observation or {}).get('revision')

    def event(self, kind, **fields):
        self.live.events.append({'at': now(), 'kind': kind, **fields})

    def poll(self):
        if self.process is None or self.process.poll() is None:
            return
        code = self.process.returncode
        self.process = None
        folder = self.live.output/'jobs'/self.ticket['id']
        (folder/'snapshot.json').unlink(missing_ok=True)
        try:
            result = json.loads((folder/'result.json').read_text()) if code == 0 else {}
        except (OSError, ValueError):
            result = {}
        if result.get('ok'):
            self.ticket['status'] = 'ready'
            self.proposal = {k: result[k] for k in ('nodes','next','memory')}
        else:
            self.ticket['status'] = 'failed'
        self.event('advisor_worker_finished', **self.ticket, returncode=code)

    def message(self):
        msg = {**self.ticket, 'current_revision': self.revision}
        if self.proposal is not None:
            msg['proposal'] = self.proposal
        return msg

    def mark_delivered(self, tool):
        if not self.notified:
            self.event('advisor_delivered', id=self.ticket['id'], revision=self.revision, tool=tool)
            self.notified = True

    def allows_action(self):
        return self.live.plan is None or self.ticket is not None or self.live.selected_work_ready()

    def start(self, progress, refresh=False):
        self.poll()
        if self.closed or self.revision is None:
            return {'ok': False, 'error': 'Initialize an open episode before requesting advice.'}
        if self.ticket and (self.ticket['status']=='pending' or self.ticket['status']=='ready' and not refresh):
            if self.ticket['status'] == 'ready':
                self.mark_delivered('plan_task')
            return {'ok': True, **self.message()}
        live = self.live
        ticket = dict(id=uuid4().hex, status='pending', source_revision=self.revision,
                      source_plan_version=(live.plan or {}).get('version', 0))
        folder = live.output/'jobs'/ticket['id']
        folder.mkdir(parents=True)
        path = folder/'snapshot.json'
        snap = {k:self.config[k] for k in ('model','effort','instruction','provider','gateway')}
        snap.update(advisor_ordering=self.config.get('advisor_ordering'), progress=progress, capabilities=live.capabilities, observation=live.observation,
                    images=[part.model_dump(mode='json') for part in live.images], labels=live.labeled_frames,
                    hand=live.hand, feedback=list(live.feedback), feedback_count=live.feedback_count,
                    action_seconds=live.action_seconds, elapsed_robot_seconds=live.elapsed_robot_seconds,
                    plan=live.plan)
        write_json(path, snap)
        # A PID namespace also owns Codex's separately sessionized children. Ending the
        # episode can retire all outstanding inference without waiting for the provider.
        cmd = ['bwrap','--die-with-parent','--unshare-pid','--as-pid-1','--bind','/','/',
               '--dev-bind','/dev','/dev','--proc','/proc','--',sys.executable,'-B',str(HERE),'--worker',str(path)]
        try:
            with (folder/'worker.log').open('wb') as log:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        except OSError:
            path.unlink(missing_ok=True)
            self.event('advisor_launch_failed', **ticket)
            return {'ok':False,'error':'Could not launch the advisor. Continue acting or retry.'}
        self.process, self.ticket, self.proposal, self.notified = proc, ticket, None, False
        self.request_feedback_count = live.feedback_count
        self.request_action_seconds = live.action_seconds
        self.event('advisor_submitted', **ticket, pid=proc.pid)
        return {'ok': True, **self.message()}

    def update(self, advice_id=None, reviewed_revision=None, **args):
        self.poll()
        if advice_id is None:
            return self.live.update(**args)
        if not self.proposal or advice_id != self.ticket['id'] or reviewed_revision != self.revision:
            return {'ok':False, 'error':'Use the ready advice ID and latest observation revision.',
                    'current_revision':self.revision}
        # Only the initial graph can be seeded from a proposal. All later proposals are
        # suggestions against the current graph, preserving intervening edits and evidence.
        previous = self.live.plan
        if previous is None:
            self.live.plan = {**deepcopy(self.proposal), 'version':0}
        try:
            result = self.live.update(**args)
        finally:
            if previous is None and (self.live.plan or {}).get('version') == 0:
                self.live.plan = None
        if result.get('ok'):
            self.event('advisor_reconciled', id=advice_id, source_revision=self.ticket['source_revision'],
                       reviewed_revision=self.revision, seeded=previous is None, plan_version=result['version'])
            self.live.feedback_count -= self.request_feedback_count
            self.live.action_seconds -= self.request_action_seconds
            while len(self.live.feedback) > self.live.feedback_count:
                self.live.feedback.popleft()
            self.ticket = self.proposal = None
        return result

    def receipt(self, name, args, reply):
        self.live.observe(name, args, reply)
        if name == 'finish' and any(p.type=='text' and p.text.startswith('{') and
                                    json.loads(p.text).get('closed') for p in reply.content):
            self.close()
            return reply
        if name in ('act','look') and (context := self.live.action_context()) is not None:
            reply = reply.model_copy(update={'content':[*reply.content, block({'plan_execution':context})]})
        self.poll()
        if self.ticket and self.ticket['status'] in ('ready','failed') and not self.notified:
            self.mark_delivered(name)
            return reply.model_copy(update={'content':[*reply.content, block({'background_advice':self.message()})]})
        return reply

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.poll()
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            (self.live.output/'jobs'/self.ticket['id']/'snapshot.json').unlink(missing_ok=True)
            self.event('advisor_cancelled', id=self.ticket['id'])
            self.process = None
        self.live.events.close()


def block(value):
    return types.TextContent(type='text', text=json.dumps(value, ensure_ascii=False))


class Arguments(ArgModelBase):
    model_config = ConfigDict(extra='allow')

    def model_dump_one_level(self):
        return dict(self.model_extra or {})


async def serve(config):
    upstream = StdioServerParameters(command=config['upstream_command'],args=config['upstream_args'],env=dict(os.environ))
    async with stdio_client(upstream) as streams, ClientSession(*streams) as session:
        await session.initialize()
        specs = list((await session.list_tools()).tools)
        act = next(t for t in specs if t.name=='act')
        primitive = act.inputSchema['properties']['primitive']
        values = primitive['enum'] if 'enum' in primitive else [primitive['const']]
        capabilities = act.description+'\nAvailable actions: '+', '.join(values)
        advice = BackgroundAdvice(config, capabilities)
        lock = asyncio.Lock()

        def wrap(name):
            async def invoke(**args):
                async with lock:
                    if advice.closed:
                        return [block({'ok':False,'closed':True})]
                    if name == 'plan_task':
                        return [block(advice.start(**args))]
                    if name == 'update_plan':
                        return [block(advice.update(**args))]
                    if name in ('act','look') and not advice.allows_action():
                        return [block({'ok':False,'error':'Select a ready node in the current graph with update_plan.'})]
                    reply = await session.call_tool(name,args)
                    return advice.receipt(name,args,reply)
            return invoke

        specs.extend(types.Tool(**s) for s in catalog())
        tools = [Tool(name=s.name, description=s.description or '', parameters=s.inputSchema,
                      fn=wrap(s.name), is_async=True, fn_metadata=FuncMetadata(arg_model=Arguments),
                      annotations=s.annotations, meta=s.meta) for s in specs]
        try:
            await FastMCP('manipulation-with-background-advisor', log_level='WARNING', tools=tools).run_stdio_async()
        finally:
            advice.close()


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--worker',type=Path)
    mode.add_argument('--config',type=Path)
    mode.add_argument('--catalog',action='store_true')
    a = p.parse_args()
    if a.catalog:
        print(json.dumps([GUIDANCE,*catalog()]))
    elif a.worker:
        worker(a.worker)
    else:
        asyncio.run(serve(json.loads(a.config.read_text())))
