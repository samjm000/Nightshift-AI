from pathlib import Path

from ..config import ArchitectSettings, invalid
from ..process import Runner
from .antigravity import AntigravityArchitect
from .base import Architect
from .claude import ClaudeArchitect
from .codex import CodexArchitect
from .grok import GrokArchitect
from .mock import MockArchitect


def architect_for(name: str, config: ArchitectSettings, runner: Runner, home: Path) -> Architect:
    settings = config.for_provider(name)
    match name:
        case "mock":
            return MockArchitect()
        case "claude":
            return ClaudeArchitect(settings, runner)
        case "codex":
            return CodexArchitect(settings, runner)
        case "agy":
            return AntigravityArchitect(settings, runner)
        case "grok":
            return GrokArchitect(settings, runner, home / "provider-homes" / "grok")
        case _:
            raise invalid(f"Unsupported architect: {name}")
