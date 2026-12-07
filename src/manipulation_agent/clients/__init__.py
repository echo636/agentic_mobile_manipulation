"""Pluggable CLI policies sharing setup, execution budgets and public event records."""
from .codex import CodexAdapter
from .claude import ClaudeAdapter
from .agy import AgyAdapter
from .opencode import OpenCodeAdapter
from .kimi import KimiAdapter
from .types import ClientConfig, ClientCapability, PreparedProject, ClientRunResult, CanonicalEvent


def get_adapter(name: str):
    adapters = {"codex": CodexAdapter, "claude": ClaudeAdapter, "opencode": OpenCodeAdapter, "kimi": KimiAdapter, "agy": AgyAdapter}
    if name not in adapters:
        raise ValueError(f"Unsupported client: {name}")
    return adapters[name]()
