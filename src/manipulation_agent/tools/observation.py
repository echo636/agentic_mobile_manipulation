from .base import register
from ..contracts import object_schema, INT

@register("initialize", "Receive the prepared episode's current four RGB views. Call once before acting; each look or act returns the next observation. Repeated calls return the current snapshot without resetting the episode or taking another capture.", object_schema({}))
def initialize(ctx):
    return ctx.initialize()

@register("observe", "Receive fresh RGB camera images. No object list, labels, distance, depth or state truth. Old image refs expire.", object_schema({}))
def observe(ctx):
    return {"observation": ctx.refresh()}

@register("look", "Turn the robot in place and return new front/back/left/right RGB views. Positive yaw turns left; negative yaw turns right.", object_schema({
    "yaw_degrees": {"type": "number", "minimum": -90, "maximum": 90}, "revision": INT}))
def look(ctx, yaw_degrees, revision, pitch_degrees=None):
    # pitch_degrees exists only in the minecraft-domain look schema (tools/minecraft_domain.py).
    if pitch_degrees is None:
        return ctx.perform("look", None, revision, yaw_degrees=yaw_degrees)
    return ctx.perform("look", None, revision, yaw_degrees=yaw_degrees, pitch_degrees=pitch_degrees)
