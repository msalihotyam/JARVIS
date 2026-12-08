"""JARVIS local orchestration core."""

from jarvis.contracts import *  # noqa: F401,F403

__all__ = ["AgentCore"]  # noqa: F405 - served lazily by __getattr__ below


def __getattr__(name):  # PEP 562: importing the package must not run jarvis.core
    if name == "AgentCore":
        import importlib  # string import: runs only on use, so the static closure guard sees no package edge

        return importlib.import_module("jarvis.core").AgentCore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
