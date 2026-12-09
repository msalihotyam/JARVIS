"""JARVIS local orchestration core."""

from jarvis.contracts import *  # noqa: F401,F403

__all__ = ["AgentCore"]  # noqa: F405 - served lazily by __getattr__ below


def __getattr__(name):  # PEP 562: importing the package must not run jarvis.core
    if name == "AgentCore":
        # runs only on use; a static import so AST import walkers still see the package edge
        from jarvis.core import AgentCore

        return AgentCore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
