"""First-person MCP client for an isolated MineExplorer game and private milestone evaluator."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import math
import re
from collections import Counter
import socket
import time
from pathlib import Path
from typing import Literal
from PIL import Image
from mcp import types
from mcp.server.fastmcp import FastMCP

INSTRUCTIONS = """Call initialize for the task and current first-person screen. For each act, use the latest
revision and primitive="player_input". intent records what you are trying to do. The game executes the
keys, camera and ticks you supply. An ok receipt means your input was accepted. Check the new screen
to see what actually happened before deciding your next input. Use initialize to refresh a stale revision.

keys lists the buttons held together for the whole action. In hold mode, leaving a button out releases it.
Repeating a button in consecutive calls keeps it down. To press the right mouse button twice starting
with it up, send keys=["use"], then keys=[], then keys=["use"], one tick each with camera=[0,0] and
each new revision. Reading a screen between calls does not release a button. attack is left mouse,
use is right mouse, and inventory opens or closes the player's inventory.

camera=[pitch,yaw] applies one relative mouse movement on the first tick. Both deltas range from -180 to 180 degrees. In the world, [0,15] turns
15 degrees right and [-10,0] looks 10 degrees up. In an open inventory or container the mouse moves
the cursor. Choose 1–100 ticks until you next want to observe. For example, keys=["forward"], camera=[0,0],
ticks=5 holds W for five game steps and returns the final screen. You can choose a short action to check
an uncertain result, change course, or replan. Finish after observing completion or explaining a persistent obstacle."""


INPUT_FEEDBACK = """When initialize advertises tap, you can send a single right click in one act with
keys=[], tap_keys=["use"], camera=[0,0], ticks=2 if use was up. Allow 3 ticks if it was held so it
can be released before the new press. Put a held modifier in keys and the button to click in tap_keys.
Minecraft can repeat use after its cooldown while the button stays down, including within a single
call. An interaction can change the world and a later repeat can change it again before the final
screen. To interact once while walking, use keys=["forward"], tap_keys=["use"]. To keep interacting,
put use in keys. game_ticks shows elapsed and remaining steps. input_receipt reports the ticks run."""


VISUAL_CONTROL = """You may use point_input on the latest original RGB. Supply the target [x,y] in
screen pixels measured from the top left. In first person, omit cursor to turn the crosshair
toward that point. In an open GUI, supply the visible mouse cursor [x,y] to move it to a
slot or button. Use no keys to hover and inspect a tooltip, or supply the same normal
keys, taps and ticks as act. These are regular mouse movements. Check the actual crosshair,
tooltip, inventory, or changed world before treating the intended interaction as complete.
At work boundaries, carry forward what is visibly settled and the remaining public objectives."""


GUI_READBACK = """For point_input menu clicks with a measured cursor, a released mouse tap and
no held keys except optionally sneak, the adapter gives the GUI 200 ms to process the click and
advances one extra native tick with the same modifier before returning RGB. The clock includes
this tick. gui_readback reports its cost and the pre-readback image revision. A plain look
reads an existing image without advancing the game."""


def pixel_camera(width, height, target, cursor=None):
    """Translate RGB measurements into an ordinary MineRL camera input."""
    def xy(point):
        if len(point)!=2 or any(not math.isfinite(x) for x in point):
            raise ValueError('Expected a finite pixel pair [x,y].')
        x,y=point
        if not (0<=x<width and 0<=y<height):
            raise ValueError('Pixel outside the original RGB frame.')
        return x,y
    x,y=xy(target)
    if cursor is not None:
        cx,cy=xy(cursor)
        # MineStudio's native mouse translation uses 360 / 2400 degrees per pixel.
        pitch,yaw=(y-cy)*0.15,(x-cx)*0.15
    else:
        # Default Minecraft vertical field of view. Sprinting or view bob may change it.
        focal=(height/2)/math.tan(math.radians(70/2))
        dx,dy=x-width/2,y-height/2
        yaw=math.degrees(math.atan2(dx,focal))
        pitch=math.degrees(math.atan2(dy,math.hypot(focal,dx)))
    return [max(-90,min(90,pitch)),max(-180,min(180,yaw))]


REFERENCE_GUIDANCE = """An optional item_reference indexes public Minecraft material/tool compatibility and
crafting recipes by item name. It can help interpret what an interaction can physically yield. Supply names
from the task or screen. The reference has no current game state. In the game, check what actually
changed and what was acquired or consumed before recording completion."""


def reference_entry(catalog, name, page=0):
    key = name.strip().lower().removeprefix('minecraft:').replace(' ', '_')
    row = catalog['entries'].get(key)
    if row is None or page < 0:
        return dict(ok=False,error='Use a public item name and a nonnegative recipe page.')
    recipes = row.get('crafting', [])
    if page and page*4 >= len(recipes):
        return dict(ok=False,error='Recipe page out of range.',recipe_count=len(recipes))
    result = dict(ok=True,item=key,game_version=catalog['game_version'],source=catalog['source'],
                  recipe_count=len(recipes),page=page,crafting=recipes[page*4:page*4+4])
    if 'harvest_tools' in row:
        result.update(harvest_tools=row['harvest_tools'],hardness=row['hardness'])
    if 'break_ticks' in row:
        result.update(break_ticks=row['break_ticks'], break_time_source=catalog['break_time_source'])
    return result


def task_reference(catalog, task):
    """Look up whole item names in the public instruction, in order of mention."""
    entries = catalog['entries']
    phrases = {}
    for key in entries:
        words = tuple(key.split('_'))
        phrases[words] = key
        last = words[-1]
        plural = (last[:-1] + 'ies' if last.endswith('y') and last[-2:-1] not in 'aeiou'
                  else last + 'es' if last.endswith(('s', 'sh', 'ch', 'x', 'z')) else last + 's')
        phrases.setdefault((*words[:-1], plural), key)
    longest = max(map(len, phrases), default=0)
    tokens = re.findall(r"[a-z0-9]+|[^\w\s]", task.lower().replace('_', ' '))
    mentioned = {}
    i = 0
    while i < len(tokens):
        for n in range(min(longest, len(tokens)-i), 0, -1):
            key = phrases.get(tuple(tokens[i:i+n]))
            if key is None:
                continue
            mentioned[key] = entries[key]
            break
        else:
            n = 1
        i += n
    notes = {}
    for key, row in mentioned.items():
        facts = {}
        if 'break_ticks' in row:
            times = row['break_ticks']
            # The opening card stays short. The full versioned table is available by name.
            facts['break_ticks'] = {tool:value for tool,value in times.items()
                                   if tool == 'empty_hand' or tool.startswith(('wooden_', 'stone_'))
                                   or tool == 'shears'}
        if row.get('harvest_tools'):
            facts['tools_for_drops'] = row['harvest_tools']
        recipes = row.get('crafting', [])
        best_overlap = 0
        for recipe in recipes:
            ingredients = recipe.get('ingredients', []) or [
                item for line in recipe.get('grid', []) for item in line if item]
            overlap = len(mentioned.keys() & set(ingredients))
            if ingredients and (len(recipes) == 1 or overlap > best_overlap):
                facts['one_recipe'] = dict(inputs=dict(Counter(ingredients)), yields=recipe['count'])
                best_overlap = overlap
        if len(recipes) > 1:
            facts['recipe_count'] = len(recipes)
        if facts:
            notes[key] = facts
    result = dict(source=catalog['source'], version=catalog['game_version'], items=notes)
    if 'break_time_source' in catalog:
        result['break_time_source'] = catalog['break_time_source']
    return result


def planning_mining_costs(manual, arguments):
    """Price only block types the actor named in this edit of its public plan."""
    work = arguments.get('work', [])
    phrases = [arguments.get('evidence', ''), arguments.get('intent', '')]
    phrases.extend(text for row in work for text in (row.get('id', ''), row.get('basis', '')))
    matched = task_reference(manual, '. '.join(phrases))
    costs = {}
    for block in matched['items']:
        row = manual['entries'][block]
        times = row.get('break_ticks', {})
        if 'empty_hand' not in times:
            continue
        compatible = row.get('harvest_tools') or []
        # Show the common early-game choices and the first listed compatible tool for
        # blocks requiring a higher tier. These are hypothetical player choices.
        tools = [tool for tool in times if tool.startswith(('wooden_', 'stone_')) or tool == 'shears']
        if compatible and compatible[0] in times and compatible[0] not in tools:
            tools.append(compatible[0])
        options = []
        for tool in tools:
            saved = times['empty_hand'] - times[tool]
            if saved > 0:
                options.append(dict(tool=tool, break_ticks=times[tool],
                                    ticks_saved_per_block=saved,
                                    meets_harvest_tool_requirement=not compatible or tool in compatible))
        if options:
            costs[block] = dict(empty_hand_ticks=times['empty_hand'],
                                empty_hand_meets_harvest_tool_requirement=not compatible,
                                options=options)
    if not costs:
        return None
    return dict(blocks=costs, rules=manual['break_time_source'],
                comparison='For N blocks, a tool saves time if preparing and obtaining it costs fewer '
                           'than N times the ticks saved per block. Check actual inventory, reach '
                           'and the intended drop. The scheduler has no observation of these costs.')


def server(address=None, root=None, *, input_feedback=False, visual_control=False, manual=None, task_notes=False, gui_readback=False):
    app=FastMCP('mineexplorer-player',log_level='WARNING')

    if manual:
        @app.tool()
        def item_reference(name: str, page: int=0):
            """Read public mechanics for a named Minecraft item. harvest_tools lists compatible tools
            for harvesting a block; null means this table lists no requirement. Recipes use item names
            in rows or a shapeless ingredient list. Pages contain up to four alternatives."""
            return [types.TextContent(type='text',text=json.dumps(reference_entry(manual,name,page)))]

    input_modes = set()
    current = {}

    def request(body):
        if input_feedback:
            body['input_feedback'] = True
        with socket.create_connection(('127.0.0.1',address),timeout=180) as conn:
            conn.sendall((json.dumps(body)+'\n').encode())
            response=json.loads(conn.makefile('rb').readline(8*1024*1024))
        return response

    def present(body):
        encoded=body.pop('image',None)
        if encoded is None:return [types.TextContent(type='text',text=json.dumps(body))]
        blob=base64.b64decode(encoded,validate=True)
        input_modes.clear()
        input_modes.update(body.get('input_modes', []))
        rev=body['revision']
        (root/f'{rev:04}.jpg').write_bytes(blob)
        sha=hashlib.sha256(blob).hexdigest()
        with Image.open(io.BytesIO(blob)) as pic:w,h=pic.size
        current.update(revision=rev,width=w,height=h)
        frame=dict(image_ref=f'{rev}-{sha[:12]}',view='front',width=w,height=h,mime_type='image/jpeg',sha256=sha)
        body['observation']=dict(revision=rev,images=[frame],observation_mode='rgb_only')
        return [types.TextContent(type='text',text=json.dumps(body)),
                types.ImageContent(type='image',mimeType='image/jpeg',data=encoded)]

    @app.tool()
    def initialize():
        """Read the current task, RGB and revision. This does not advance time or change key states."""
        body = request(dict(kind='initialize'))
        if task_notes and manual and body.get('task'):
            body['public_item_notes'] = task_reference(manual, body['task'])
        return present(body)

    def act(intent: str, revision: int, primitive: Literal['player_input'], keys: list[str], camera: list[float], ticks: int):
        """Apply native input at the latest revision and return the screen at the end. keys is the full list
        to hold for 1–100 ticks. Repeating a held button keeps it down. In hold mode keys=[] releases all.
        Choose forward, back, left, right, jump, sprint, sneak, attack (left mouse), use (right mouse), drop,
        inventory, ESC, pickItem, swapHands or hotbar.1 through hotbar.9. camera=[pitch,yaw] is a relative
        mouse delta applied once, each component from -180 to 180 degrees. Positive pitch looks down and positive yaw turns right in the world."""
        return present(request(dict(kind='act',intent=intent,revision=revision,keys=keys,camera=camera,ticks=ticks)))

    if input_feedback:
        @app.tool(name='act', description=act.__doc__ + """
        tap_keys presses and releases its buttons once within ticks. Use distinct buttons in keys and tap_keys.
        Allow at least 2 ticks, or 3 if a tapped button was held. Held use can interact repeatedly
        before the final image. Put use in tap_keys for one interaction. Check input_receipt for release.""")
        def act_with_taps(intent: str, revision: int, primitive: Literal['player_input'], keys: list[str],
                          camera: list[float], ticks: int, tap_keys: list[str] | None = None):
            if not tap_keys:
                return act(intent, revision, primitive, keys, camera, ticks)
            if 'tap' not in input_modes:
                return present(dict(ok=False, error='Tap unavailable. Initialize to read the worker controls.'))
            return present(request(dict(kind='act', intent=intent, revision=revision, keys=keys, camera=camera,
                                        ticks=ticks, tap_keys=tap_keys)))
    else:
        app.tool()(act)

    if visual_control:
        @app.tool()
        def point_input(intent: str, revision: int, target: list[float], keys: list[str], ticks: int,
                        cursor: list[float] | None = None, tap_keys: list[str] | None = None):
            """Aim or hover at target [x,y] pixels on the latest full RGB, with ordinary player inputs.
            Include cursor=[x,y] in menus. Omit cursor in first person. Empty keys and one tick aim only.
            For one click put the button in tap_keys, using the same duration rules as act. Holding
            use in keys can trigger the interaction multiple times before the final screen."""
            if current.get('revision') != revision:
                return present(dict(ok=False,error='Initialize and measure the target on the latest frame.'))
            try:
                delta = pixel_camera(current['width'],current['height'],target,cursor)
            except ValueError as exc:
                return present(dict(ok=False,error=str(exc)))
            if tap_keys and 'tap' not in input_modes:
                return present(dict(ok=False,error='Tap is unavailable for this observation.'))
            response=request(dict(kind='act',intent=intent,revision=revision,camera=delta,keys=keys,
                                  ticks=ticks,tap_keys=tap_keys or []))
            response['requested_camera'] = delta
            first = present(response)
            receipt = response.get('input_receipt', {})
            if not (gui_readback and cursor is not None and receipt.get('released') and
                    set(tap_keys or []) in ({'attack'}, {'use'}) and set(keys) <= {'sneak'} and
                    not response.get('terminal')):
                return first
            before = response['revision']
            time.sleep(0.2)
            try:
                after = request(dict(kind='act', intent='Observe the menu after the click', revision=before,
                                     camera=[0, 0], keys=keys, ticks=1))
            except (OSError, ValueError) as exc:
                after = dict(ok=False, error=str(exc))
            if not after.get('ok'):
                body = json.loads(first[0].text)
                body['gui_readback'] = dict(ok=False, before_revision=before,
                    error='Click applied. Initialize to check the latest frame before further input.',
                    detail=after.get('error'))
                first[0] = types.TextContent(type='text', text=json.dumps(body))
                return first
            after['gui_readback'] = dict(ok=True, before_revision=before,
                                         applied_ticks=after['input_receipt']['applied_ticks'])
            after['input_receipt'] = receipt
            after['requested_camera'] = delta
            return present(after)

    @app.tool()
    def look(revision:int):
        """Read the current screen and optionally a past revision for comparison. Use the current revision for
        the next act. Looking does not turn the camera, advance time or release held buttons."""
        latest=request(dict(kind='initialize'))
        blocks=present(latest)
        if revision==latest['revision']:return blocks
        path=root/f'{revision:04}.jpg'
        if not path.is_file():return [types.TextContent(type='text',text=json.dumps(dict(ok=False,error='Unknown revision')))]
        old=path.read_bytes()
        with Image.open(io.BytesIO(old)) as img:w,h=img.size
        sha=hashlib.sha256(old).hexdigest()
        body=json.loads(blocks[0].text)
        body['reference_image']=dict(revision=revision,image=dict(image_ref=f'{revision}-{sha[:12]}',width=w,height=h,
            view='front',mime_type='image/jpeg',sha256=sha))
        blocks[0]=types.TextContent(type='text',text=json.dumps(body))
        blocks.append(types.ImageContent(type='image',mimeType='image/jpeg',data=base64.b64encode(old).decode()))
        return blocks

    @app.tool()
    def finish(reason:str):
        """End the episode and record its independently checked milestone outcome."""
        return present(request(dict(kind='finish',reason=reason)))
    return app

def catalog(input_feedback=False, visual_control=False, manual=False):
    return [t.model_dump() for t in asyncio.run(server(input_feedback=input_feedback,visual_control=visual_control,manual={'entries':{}} if manual else None).list_tools())]

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--port',required=True,type=int)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--input-feedback', action='store_true')
    parser.add_argument('--visual-control',action='store_true')
    parser.add_argument('--gui-readback',action='store_true')
    parser.add_argument('--item-reference',type=Path)
    parser.add_argument('--task-reference', action='store_true')
    args=parser.parse_args()
    if args.task_reference and not args.item_reference:
        parser.error('--task-reference requires --item-reference')
    if args.gui_readback and not (args.visual_control and args.input_feedback):
        parser.error('--gui-readback requires --visual-control and --input-feedback')
    manual=json.loads(args.item_reference.read_text()) if args.item_reference else None
    server(args.port,args.output,input_feedback=args.input_feedback,visual_control=args.visual_control,manual=manual,task_notes=args.task_reference,gui_readback=args.gui_readback).run()
