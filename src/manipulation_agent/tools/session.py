from .base import register
from ..contracts import object_schema, STRING

@register(
    "finish",
    "End the task. Use achieved when observations confirm all requested results. "
    "If a useful action or observation can advance the remaining work, continue with it. "
    "Use blocked or aborted only when a concrete obstacle still prevents progress after "
    "materially different attempts, or the harness reports that no act/look steps remain. "
    "In reason, describe the observed result, the obstacle and what you tried, or the reported limit. "
    "Wait for closed=true before your final message.",
    object_schema({
        "outcome": {"type": "string", "enum": ["achieved", "blocked", "aborted"]},
        "reason": STRING,
    }),
)
def finish(ctx, outcome, reason):
    return ctx.finish(outcome, reason)
