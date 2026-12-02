"""First-person MCP client for an isolated MineExplorer game and private milestone evaluator."""
import argparse
import asyncio
import base64
import hashlib
import io
import json
import socket
from pathlib import Path
from typing import Literal
from PIL import Image
from mcp import types
from mcp.server.fastmcp import FastMCP

INSTRUCTIONS = """Play one continuous first-person Minecraft episode. Call initialize for its public objective and RGB.
Use act to hold player keys for a duration in simulation ticks. A camera delta is [pitch down, yaw right] in degrees;
it applies once at the start of a call. Attack and use are the mouse buttons. The inventory key opens the player's
inventory. Observe the resulting GUI and move the cursor with camera inputs. You may review a previous screen.
Finish when you have visual evidence of completion, or after explaining a persistent obstacle."""


INPUT_FEEDBACK = """Consecutive holds keep a button down. For a single click or key tap, use tap_keys.
game_ticks reports elapsed and remaining native steps. Choose a duration until you next need to see the screen."""


def server(address=None, root=None, *, input_feedback=False):
    app=FastMCP('mineexplorer-player',log_level='WARNING')

    input_modes = set()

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
        frame=dict(image_ref=f'{rev}-{sha[:12]}',view='front',width=w,height=h,mime_type='image/jpeg',sha256=sha)
        body['observation']=dict(revision=rev,images=[frame],observation_mode='rgb_only')
        return [types.TextContent(type='text',text=json.dumps(body)),
                types.ImageContent(type='image',mimeType='image/jpeg',data=encoded)]

    @app.tool()
    def initialize():
        """Observe the current screen and public objective without advancing the environment."""
        return present(request(dict(kind='initialize')))

    def act(intent: str, revision: int, primitive: Literal['player_input'], keys: list[str], camera: list[float], ticks: int):
        """Hold any of forward, back, left, right, jump, sprint, sneak, attack, use, drop, inventory, ESC,
        pickItem, swapHands, hotbar.1 through hotbar.9, or no keys. Camera is [pitch,yaw]. Use 1-100 ticks."""
        return present(request(dict(kind='act',intent=intent,revision=revision,keys=keys,camera=camera,ticks=ticks)))

    if input_feedback:
        @app.tool(name='act', description=act.__doc__ + """
        Optional tap_keys presses and releases those buttons once within ticks. Allow 2 ticks, or 3 if previously
        held. Put modifiers in keys to hold them throughout the tap. Attack is left click and use is right click.""")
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

    @app.tool()
    def look(revision:int):
        """Retrieve a previously observed screen by revision without advancing the game."""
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

def catalog(input_feedback=False):
    return [t.model_dump() for t in asyncio.run(server(input_feedback=input_feedback).list_tools())]

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--port',required=True,type=int)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--input-feedback', action='store_true')
    args=parser.parse_args()
    server(args.port,args.output,input_feedback=args.input_feedback).run()
