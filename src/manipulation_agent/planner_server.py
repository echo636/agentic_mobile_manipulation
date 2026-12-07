"""Controller-side MCP extension: forward robot tools and add one visual planner."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from .agent.planning_subagent import PlanningSubagent, PLANNER_TOOL, UPDATE_PLAN_TOOL, READ_PLAN_TOOL
from .clients.planner import CodexPlannerRequest


async def create_server(session, planner, *, review=None, navigation_review=None, work_evidence_review=False,
                        inline_work_update=False, review_reopened_work=False, dispatch_advice=None, control_review=None,
                        background=None, work_access_review=None):
    from mcp import types
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools import Tool
    from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
    from pydantic import ConfigDict

    catalog = list((await session.list_tools()).tools)
    lock = asyncio.Lock()
    from .agent.access_photos import AccessPhotos
    access_photos = AccessPhotos()
    resume_saved_plan = planner.plan is not None
    work_turn = None
    if planner.work_boundary_handoff:
        from .agent.work_handoff import WorkTurn
        work_turn = WorkTurn(planner, handoff_partial_work=getattr(planner, 'handoff_partial_work', False))
    motor_validators = {}
    if inline_work_update:
        from jsonschema import Draft202012Validator
        from .agent.work_handoff import motor_schema, select_for_action
        for index, spec in enumerate(catalog):
            if spec.name in ('act', 'look'):
                motor_validators[spec.name] = Draft202012Validator(spec.inputSchema)
                catalog[index] = spec.model_copy(update={'inputSchema': motor_schema(spec.inputSchema, work_checkpoints=planner.work_checkpoints)})

    class Arguments(ArgModelBase):
        model_config = ConfigDict(extra='allow')

        def model_dump_one_level(self):
            return dict(self.model_extra or {})

    async def dispatch(result, update, previous, previous_nodes=()):
        if dispatch_advice and result.get('ok'):
            from .agent.dispatch_advice import advise, apply_opinion
            opinion = await asyncio.to_thread(advise, planner, dispatch_advice, result, update, previous, previous_nodes)
            return apply_opinion(planner, dispatch_advice, result, opinion)
        return result

    def public_reply(result):
        if planner.focused_handoff and planner.plan and result.get('request_handoff'):
            from .agent.focused_handoff import public_reply as focused_reply
            return focused_reply(planner.plan, result, (planner.observation or {}).get('revision'))
        return result

    def wrap(name):
        async def invoke(**arguments):
            async def call():
                nonlocal resume_saved_plan
                if work_turn and work_turn.transferred:
                    return [types.TextContent(type='text', text=json.dumps({
                        'ok': True, 'closed': False, 'message': 'Control passed to the next robot work turn.'}))]
                if name == 'read_plan':
                    return [types.TextContent(type='text', text=json.dumps(
                        {'ok': True, 'plan': planner.plan}, ensure_ascii=False))]
                if name == 'review_work' and work_evidence_review:
                    from .agent.work_evidence import review_work
                    result = await asyncio.to_thread(review_work, planner, **arguments)
                    return [types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))]
                if name == 'plan_task':
                    if background is None:
                        result = await asyncio.to_thread(planner.consult, arguments['progress'])
                    else:
                        pending = background.submit(arguments['progress'])
                        result = background.collect() or pending
                    return [types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))]
                if name == 'update_plan':
                    if planner.work_boundary_handoff:
                        arguments.setdefault('progress', '')
                    previous_plan = planner.plan or {}
                    previous_active = previous_plan.get('execution', {}).get('active')
                    result = planner.update(**{**arguments, 'allow_initial_nodes': bool(background and background.opening_work_allowed())})
                    result = await dispatch(result, arguments, previous_active, previous_plan.get('nodes', ()))
                    if work_turn:
                        result = work_turn.transfer(result, previous_active, arguments.get('partial') or ())
                    result = public_reply(result)
                    return [types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))]
                applied = None
                if name in motor_validators:
                    handoff = arguments.pop('work_update', None)
                    if handoff is not None:
                        applied = select_for_action(planner, arguments, handoff, motor_validators[name])
                        if not applied['ok']:
                            return types.CallToolResult(isError=True, content=[
                                types.TextContent(type='text', text=json.dumps(applied))])
                        if dispatch_advice == 'start-select':
                            applied = await dispatch(applied, handoff, None)
                            if applied['active'] != handoff['active']:
                                return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps({
                                    'ok': True, 'motor_dispatched': False, 'work_update': applied,
                                    'message': 'The advisor selected a different ready node. Choose your next robot command.'}))])
                if (name in {'act', 'look'} and not planner.selected_work_ready()
                        and not (background and background.opening_work_allowed())):
                    return types.CallToolResult(isError=True, content=[types.TextContent(
                        type='text', text=json.dumps({'ok': False, 'error': {
                            'code': 'plan_work_not_selected',
                            'message': ('Create your DAG with update_plan after initialize and select work. '
                                        if planner.actor_authored else
                                        'Use plan_task after initialize, then update_plan to select work. ')
                                       + 'You can edit dependencies and select work in the same update.'}}))])
                if background and name in {'act', 'look'}:
                    background.note_motor_dispatch(name)
                try:
                    result = await session.call_tool(name, arguments)
                    previous_camera = (planner.observation, planner.images) if review or navigation_review else None
                    planner.observe(name, arguments, result)
                except (Exception, asyncio.CancelledError) as exc:
                    if applied is None:
                        raise
                    # The saved selection is durable. A lost reply leaves the motor effect unknown.
                    body = {'ok': False, 'error': {'code': 'observation_unavailable',
                            'message': 'Work selection was saved. The motor outcome is unknown. Refresh the current views.'},
                            'work_update_applied': {'version': applied['version'], 'active': applied['active']}}
                    result = types.CallToolResult(isError=True, content=[types.TextContent(type='text', text=json.dumps(body))])
                    planner.observe(name, arguments, result)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    return result
                if name == 'act' and arguments.get('primitive') in ('open', 'close'):
                    try:
                        body = json.loads(result.content[0].text)
                    except (AttributeError, IndexError, ValueError):
                        body = {}
                    frames = ((frame, image) for (frame, _), image in zip(planner.labeled_frames, planner.images))
                    pair = access_photos.observe(name, arguments, body, frames)
                    if pair:
                        opinion = await asyncio.to_thread(access_photos.advise, planner, body, pair)
                        if opinion and (planner.observation or {}).get('revision') == opinion['revision']:
                            result = result.model_copy(update={'content': [*result.content, types.TextContent(
                                type='text', text=json.dumps({'planner_observation_advice': opinion}))]})
                if work_access_review and name in {'act', 'look'}:
                    body = next((json.loads(p.text) for p in result.content
                                 if p.type == 'text' and p.text.startswith('{')), {})
                    comparison = work_access_review.observe(planner, name, arguments, body)
                    if comparison:
                        advice = await asyncio.to_thread(work_access_review.advise, planner, body, comparison)
                        if advice:
                            result = result.model_copy(update={'content': [*result.content, types.TextContent(
                                type='text', text=json.dumps({'planner_observation_advice': advice}))]})
                if name == 'initialize' and work_turn:
                    resume = work_turn.receive(json.loads(result.content[0].text))
                    if resume:
                        result = result.model_copy(update={'content': [*result.content, types.TextContent(
                            type='text', text=json.dumps(resume, ensure_ascii=False))]})
                if name == 'initialize' and resume_saved_plan and not work_turn and not result.isError:
                    # A rolling rc5 handoff starts a fresh MCP process in the same episode.
                    # Return the actor's saved public work once, including partial progress.
                    saved = {k: planner.plan[k] for k in ('version', 'nodes', 'next', 'memory', 'execution')
                             if k in planner.plan}
                    result = result.model_copy(update={'content': [*result.content, types.TextContent(
                        type='text', text=json.dumps({'saved_plan': saved}, ensure_ascii=False))]})
                    resume_saved_plan = False
                if planner.review_edited_work and name == 'act':
                    from .agent.edited_work import review as review_method
                    body = json.loads(result.content[0].text)
                    opinion = await asyncio.to_thread(review_method, planner, arguments, body)
                    if opinion and (planner.observation or {}).get('revision') == opinion['revision']:
                        result = result.model_copy(update={'content': [*result.content, types.TextContent(
                            type='text', text=json.dumps({'advisor_method_review': opinion}))]})
                if planner.work_place_recall and name == 'act':
                    from .agent.work_place_recall import grasp_context
                    extra = await asyncio.to_thread(grasp_context, planner, arguments, result, planner.work_place_recall)
                    if extra:
                        result = result.model_copy(update={'content': [*result.content, *extra]})
                if review and name in {'act', 'look'}:
                    body = json.loads(result.content[0].text)
                    if review.claim(name, arguments, body, previous_camera):
                        advice = await asyncio.to_thread(review.advise, body)
                        if advice and (planner.observation or {}).get('revision') == advice['revision']:
                            result = result.model_copy(update={'content': [*result.content, types.TextContent(
                                type='text', text=json.dumps({'planner_observation_advice': advice}))]})
                scheduled_photo = []
                photo_zoom = name == 'inspect_target' and planner.revisit_close_photo == 'review-followup'
                if planner.revisit_close_photo and (photo_zoom or name == 'act' and arguments.get('primitive') == 'open'):
                    from .agent.revisit_photos import inspection
                    body = json.loads(result.content[0].text)
                    scheduled_photo = await asyncio.to_thread(inspection, planner, arguments, body, planner.revisit_close_photo, tool=name)
                    if scheduled_photo:
                        result = result.model_copy(update={'content': [*result.content, *scheduled_photo]})
                if review_reopened_work and not scheduled_photo and name == 'act' and arguments.get('primitive') == 'open':
                    from .agent.work_evidence import review_reopened_work as compare_revisit
                    body = json.loads(result.content[0].text)
                    opinion = await asyncio.to_thread(compare_revisit, planner, name, arguments, body)
                    if opinion and (planner.observation or {}).get('revision') == opinion['revision']:
                        result = result.model_copy(update={'content': [*result.content, types.TextContent(
                            type='text', text=json.dumps({'planner_revisit_opinion': opinion}))]})
                if control_review and name in {'act', 'look'}:
                    body = json.loads(result.content[0].text)
                    matches = control_review.claim(name, arguments, body)
                    if matches:
                        advice = await asyncio.to_thread(control_review.advise, body, matches)
                        if advice and (planner.observation or {}).get('revision') == advice['revision']:
                            result = result.model_copy(update={'content': [*result.content, types.TextContent(
                                type='text', text=json.dumps({'planner_observation_advice': advice}))]})
                if navigation_review and name in {'act', 'look'}:
                    body = json.loads(result.content[0].text)
                    claim = navigation_review.claim(name, arguments, body, previous_camera)
                    if claim:
                        advice = await asyncio.to_thread(navigation_review.advise, body, claim)
                        if advice and (planner.observation or {}).get('revision') == advice['revision']:
                            result = result.model_copy(update={'content': [*result.content, types.TextContent(
                                type='text', text=json.dumps({'planner_observation_advice': advice}))]})
                if name in {'act', 'look'} and (context := planner.action_context()) is not None:
                    if applied is not None:
                        context['work_update_applied'] = True
                        if 'advisor_trip' in applied and applied['active'] == context['actor_selected_work']:
                            context['advisor_trip'] = applied['advisor_trip']
                        if 'inspection_return' in applied:
                            context['inspection_return'] = applied['inspection_return']
                        if 'advisor_dispatch_opinion' in applied:
                            context['advisor_dispatch_opinion'] = applied['advisor_dispatch_opinion']
                    # Append a small work reminder; retain all original RGB,
                    # action feedback, structured content and error flags.
                    result = result.model_copy(update={'content': [*result.content,
                        types.TextContent(type='text', text=json.dumps({'plan_execution': public_reply(context)}))]})
                return result
            if name == 'finish':
                result = await call()
                if background and not getattr(result, 'isError', False):
                    for part in getattr(result, 'content', []):
                        if part.type == 'text' and part.text.startswith('{') and json.loads(part.text).get('closed'):
                            background.close()
                            break
                return result
            async with lock:
                result = await call()
                if background and name != 'plan_task' and (notice := background.collect()):
                    part = types.TextContent(type='text', text=json.dumps({'async_plan': notice}, ensure_ascii=False))
                    if isinstance(result, list):
                        return [*result, part]
                    return result.model_copy(update={'content': [*result.content, part]})
                return result
        return invoke

    graph_tools = (READ_PLAN_TOOL, UPDATE_PLAN_TOOL) if planner.actor_authored else (PLANNER_TOOL, UPDATE_PLAN_TOOL)
    if planner.work_checkpoints:
        from .agent.work_checkpoints import update_tool
        graph_tools = (PLANNER_TOOL, READ_PLAN_TOOL, update_tool(UPDATE_PLAN_TOOL))
    if planner.track_control_requests:
        from .agent.control_requests import update_tool
        if not any(spec['name'] == 'read_plan' for spec in graph_tools):
            graph_tools = (*graph_tools, READ_PLAN_TOOL)
        graph_tools = tuple(update_tool(spec) for spec in graph_tools)
    if work_evidence_review:
        from .agent.work_evidence import REVIEW_TOOL
        graph_tools = (*graph_tools, REVIEW_TOOL)
    if dispatch_advice:
        from .agent.dispatch_advice import describe_tool
        graph_tools = tuple(describe_tool(s) for s in graph_tools)
    if work_turn:
        from .agent.work_handoff import boundary_tool
        graph_tools = tuple(boundary_tool(s) if s['name'] == 'update_plan' else s for s in graph_tools)
    if background:
        from .agent.async_planner import describe_tool
        graph_tools = tuple(describe_tool(spec) for spec in graph_tools)
    catalog.extend(types.Tool(**spec) for spec in graph_tools)
    return FastMCP('manipulation-with-planner', log_level='WARNING', tools=[Tool(
        name=spec.name, description=spec.description or '', parameters=spec.inputSchema,
        fn=wrap(spec.name), is_async=True, fn_metadata=FuncMetadata(arg_model=Arguments),
        annotations=spec.annotations, meta=spec.meta) for spec in catalog])


async def run(config):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    actor_authored = config.get('actor_authored', False)
    request = None
    if not actor_authored:
        if config.get('planner_client', 'codex') == 'gemini':
            from .clients.gemini_planner import GeminiPlannerRequest
            request = GeminiPlannerRequest(output=config['output'], gateway=config['gateway'])
        else:
            request = CodexPlannerRequest(output=config['output'], provider=config['provider'], gateway=config['gateway'])
        if config.get('ordering', 'default') != 'default':
            from .agent.advisor_ordering import OrderedRequest
            request = OrderedRequest(request, config['ordering'], config['output'])
    server_args = StdioServerParameters(command=config['upstream_command'],
                                        args=config['upstream_args'], env={k:v for k,v in os.environ.items() if k != 'MAS_GEMINI_PLANNER_KEY'})
    async with stdio_client(server_args) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            catalog = (await session.list_tools()).tools
            action = next(tool for tool in catalog if tool.name == 'act')
            capabilities = action.description + '\nAvailable actions: ' + ', '.join(
                action.inputSchema['properties']['primitive']['enum'])
            planner = PlanningSubagent(instruction=config['instruction'], model=config.get('model'),
                effort=config.get('effort'), request=request, output=config['output'],
                capabilities=capabilities, actor_authored=actor_authored)
            from .agent.async_planner import AsyncPlanner
            background = AsyncPlanner(planner) if config.get('async_planner') else None
            try:
                planner.work_boundary_handoff = config.get('work_boundary_handoff', False)
                planner.handoff_partial_work = config.get('handoff_partial_work', False)
                planner.review_edited_work = config.get('review_edited_work', False)
                planner.track_control_requests = config.get('track_control_requests', False)
                if config.get('pending_start_clock'):
                    from .agent.work_revisits import PendingStartClock
                    planner.pending_start_clock = PendingStartClock()
                if config.get('revisit_command_clock'):
                    from .agent.work_revisits import RevisitCommandClock
                    planner.revisit_command_clock = RevisitCommandClock()
                planner.start_work_clock = config.get('start_work_clock', False)
                planner.work_place_recall = config.get('work_place_recall')
                if config.get('work_target_history'):
                    from .agent.work_target_history import WorkTargetHistory
                    planner.work_target_history = WorkTargetHistory(planner.output)
                planner.work_revisits = config.get('work_revisits', False)
                planner.request_handoff = config.get('request_handoff', False)
                planner.select_request_handoff = config.get('select_request_handoff', False)
                planner.focused_handoff = config.get('focused_handoff', False)
                planner.advisor_continuation = config.get('advisor_continuation', False)
                planner.revisit_close_photo = config.get('revisit_close_photo')
                planner.show_launch_options = config.get('show_launch_options', False)
                planner.prioritize_launch = config.get('prioritize_launch', False)
                planner.select_launch = config.get('select_launch', False)
                planner.return_inspection = config.get('return_inspection')
                planner.active_work_reminder = config.get('active_work_reminder', False)
                planner.retain_work_dependencies = config.get('retain_work_dependencies', False)
                review = None
                if config.get('subagent_review'):
                    from .agent.subagent_review import AccessReview, PLAN_GUIDANCE
                    planner.plan_guidance = PLAN_GUIDANCE
                    review = AccessReview(planner)
                from .agent.subagent_review import optional_plan_guidance
                planner.plan_guidance += optional_plan_guidance(config)
                planner.continue_ready_work = config.get('continue_ready_work', False)
                planner.plan_trip_handoffs = config.get('plan_trip_handoffs', False)
                if planner.plan_trip_handoffs:
                    from .agent.trip_handoff import PLANNING
                    planner.plan_guidance += PLANNING
                if planner.work_revisits:
                    from .agent.work_revisits import PLANNER_INSTRUCTION
                    planner.plan_guidance += PLANNER_INSTRUCTION
                if planner.request_handoff:
                    from .agent.work_revisits import HANDOFF_PLANNING
                    planner.plan_guidance += HANDOFF_PLANNING
                if config.get('work_checkpoints'):
                    from .agent.work_checkpoints import PLANNER_INSTRUCTION
                    planner.work_checkpoints = True
                    planner.plan_guidance += PLANNER_INSTRUCTION
                navigation_review = None
                if config.get('navigation_recovery_advisor'):
                    from .agent.navigation_recovery import NavigationRecovery
                    navigation_review = NavigationRecovery(planner, repair=config.get('navigation_route_repair', False))
                elif config.get('navigation_review'):
                    from .agent.navigation_review import NavigationReview
                    navigation_review = NavigationReview(planner, history=config.get('navigation_review_history', False))
                control_review = None
                if config.get('review_repeated_controls'):
                    from .agent.control_review import ControlReview
                    control_review = ControlReview(planner, review_sequences=config.get('review_control_sequences', False),
                                                   placement_photos=config.get('control_placement_photos', False))
                work_access_review = None
                if config.get('work_access_review'):
                    from .agent.work_access_review import WorkAccessReview
                    work_access_review = WorkAccessReview()
                server = await create_server(session, planner, review=review, navigation_review=navigation_review,
                                             background=background, work_access_review=work_access_review,
                                             control_review=control_review,
                                             dispatch_advice=config.get('dispatch_advice'),
                                             review_reopened_work=config.get('review_reopened_work', False),
                                             work_evidence_review=config.get('work_evidence_review', False),
                                             inline_work_update=config.get('inline_work_update', False))
                await server.run_stdio_async()
            finally:
                if background:
                    background.close()
                planner.events.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(json.loads(args.config.read_text())))


if __name__ == '__main__':
    main()
