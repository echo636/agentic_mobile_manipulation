from .base import register
from ..contracts import FINISH_INSTRUCTION, object_schema, STRING

@register("finish", FINISH_INSTRUCTION, object_schema({
    "outcome":{"type":"string","enum":["achieved","blocked","aborted"]},"reason":STRING}))
def finish(ctx, outcome, reason):
    return ctx.finish(outcome, reason)
