from __future__ import annotations

import ipaddress
import os
import re
import shlex
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from urllib.parse import urlsplit

from .errors import NightShiftError

ARCHITECT_LABELS = {
    "claude": "Claude Code", "codex": "OpenAI Codex", "agy": "Google Antigravity",
    "grok": "Grok Build", "mock": "Mock",
}
DEFAULT_LOCAL_URL = "http://127.0.0.1:1234/v1"


@dataclass
class Project:
    repository: str = ""
    protected_branch: str = "main"
    source_ref: str = ""


@dataclass
class ArchitectSettings:
    provider: str = "mock"
    timeout_seconds: int = 900
    executable: str = "claude"
    args: list[str] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    providers: dict = field(default_factory=dict)
    # Share of each plan's 5-hour and weekly limits to leave alone, by architect, e.g.
    # {"claude": {"five_hour": 10, "weekly": 20}}; unset windows keep 5%.
    reserves: dict = field(default_factory=dict)

    def preferred(self) -> list[str]:
        return self.order or [self.provider]

    def for_provider(self, name: str) -> ArchitectSettings:
        executable = name
        args = []
        if name == self.provider:
            executable = self.executable if self.executable != "claude" else name
            args = self.args
        defaults = {"executable": executable, "args": args, "timeout_seconds": self.timeout_seconds}
        return replace(self, provider=name, **(defaults | self.providers.get(name, {})))


@dataclass
class ExecutorSettings:
    provider: str = "mock"
    model: str = ""
    base_url: str = DEFAULT_LOCAL_URL
    timeout_seconds: int = 900
    executable: str = "aider"
    args: list[str] = field(default_factory=list)
    # lmstudio, ollama or openai; detected when the model is found. Ollama needs its own route.
    server: str = ""
    # Sampling temperature; negative leaves the model's default.
    temperature: float = -1.0
    # Context window in tokens asked of Ollama; 0 uses NightShift's default (16k), not Ollama's 4k.
    context_window: int = 0
    # How the local model's edits are made: nightshift (NightShift asks the model for structured
    # edits and applies them itself) or aider (the Aider command-line tool, as before).
    editor: str = "nightshift"


@dataclass
class Execution:
    # Attempts the local model gets per step, then how many the architect gets to write the
    # change itself (0 turns the takeover off) before the step is given up.
    max_attempts: int = 5
    architect_takeover: int = 2
    # When an architect's written attempt fails: False keeps the same architect on the step, so it
    # builds on what it learned; True passes the next attempt to the next architect that can edit.
    rotate_writers: bool = False
    max_tasks_per_run: int = 5
    max_runtime_minutes: int = 360
    auto_commit: bool = True
    # After the night: push the overnight branch to origin, and optionally open a draft pull request.
    auto_push: bool = False
    pull_request: bool = False
    # Before a night starts, the architect reviews the whole queue for the local model: "auto" or "off".
    night_plan: str = "auto"
    # After a night, the architect reviews what kept going wrong and suggests fixes: "auto" or "off".
    night_review: str = "auto"


@dataclass
class Validation:
    commands: list = field(default_factory=list)
    timeout_seconds: int = 300


@dataclass
class Reporting:
    output_directory: str = "./nightshift-reports"


@dataclass
class Benchmarking:
    # Electricity price per kWh in your currency, and the machine's typical draw while working.
    # Both 0 means no cost estimate; a measured NVIDIA GPU draw is used where available.
    tariff_per_kwh: float = 0.0
    currency: str = "£"
    machine_watts: float = 0.0
    badges: bool = True


@dataclass
class Config:
    project: Project = field(default_factory=Project)
    architect: ArchitectSettings = field(default_factory=ArchitectSettings)
    executor: ExecutorSettings = field(default_factory=ExecutorSettings)
    execution: Execution = field(default_factory=Execution)
    validation: Validation = field(default_factory=Validation)
    reporting: Reporting = field(default_factory=Reporting)
    benchmarking: Benchmarking = field(default_factory=Benchmarking)


# max_attempts 0 runs architects only: no local model, the architects write every change.
ZERO_ALLOWED = {"context_window", "architect_takeover", "max_attempts"}


def invalid(message: str) -> NightShiftError:
    return NightShiftError(message, "configuration")


def validate_architect_order(order: list[str], executor_provider: str) -> None:
    if any(not isinstance(name, str) or name not in ARCHITECT_LABELS for name in order) or len(set(order)) != len(order):
        raise invalid(f"architect.order must contain unique providers: {', '.join(ARCHITECT_LABELS)}.")
    if len(order) > 1 and "mock" in order and executor_provider != "mock":
        raise invalid("Include mock in a fallback queue only with the mock executor.")


def yaml_module():
    try:
        import yaml
    except ImportError as exc:
        raise NightShiftError("Install the PyYAML dependency.", "dependency") from exc
    return yaml


def command_args(command: str | list[str]) -> list[str]:
    if isinstance(command, str):
        try:
            command = shlex.split(command)
        except ValueError as exc:
            raise invalid(f"Invalid validation command: {exc}") from exc
    if not isinstance(command, list) or not command or not all(
        isinstance(arg, str) and arg and "\0" not in arg for arg in command
    ):
        raise invalid("Validation commands must be nonempty strings or argv lists.")
    if any(arg in {";", "&", "&&", "|", "||", ">", ">>", "<", "2>"} for arg in command):
        raise invalid("Validation commands must use direct argv without shell operators.")
    return command


def validate_endpoint(base_url: str) -> None:
    try:
        endpoint = urlsplit(base_url)
        endpoint_port = endpoint.port
    except ValueError as exc:
        raise invalid("Invalid inference URL.") from exc
    if (endpoint.scheme not in {"http", "https"} or not local_host(endpoint.hostname)
            or endpoint.username is not None or endpoint.query or endpoint.fragment
            or endpoint_port == 0 or endpoint.path.rstrip("/") != "/v1"):
        raise invalid("Use a local OpenAI-compatible URL ending in /v1: this computer (127.0.0.1) or a "
                      "private network address such as 192.168.x.x or 10.x.x.x.")


def local_host(host: str | None) -> bool:
    """This machine or a private network, as a literal address so DNS can't redirect it elsewhere."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return address.is_loopback or (address.is_private and not address.is_unspecified)


def validate_executor(settings: ExecutorSettings) -> None:
    validate_endpoint(settings.base_url)
    if settings.server not in {"", "lmstudio", "ollama", "openai"}:
        raise invalid("executor.server must be lmstudio, ollama or openai.")
    if settings.temperature > 2:
        raise invalid("executor.temperature must be at most 2.")
    if settings.editor not in {"nightshift", "aider"}:
        raise invalid("executor.editor must be nightshift or aider.")
    if settings.provider == "aider" and not re.fullmatch(r"[A-Za-z0-9_.:/@+-]+", settings.model):
        raise invalid("Set executor.model to the server's exact model ID.")


def load(path: Path) -> Config:
    yaml = yaml_module()
    try:
        raw = yaml.safe_load(path.read_text())
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise invalid(f"Could not read {path}: {exc}") from exc
    config = Config()
    if not isinstance(raw, dict) or set(raw) - {item.name for item in fields(config)}:
        raise invalid("Configuration must be a mapping with known sections.")
    for section, values in raw.items():
        target = getattr(config, section)
        if not isinstance(values, dict):
            raise invalid(f"{section} must be a mapping.")
        for key, value in values.items():
            if key in {item.name for item in fields(target)} and type(getattr(target, key)) is float \
                    and type(value) is int:
                value = float(value)
            if key not in {item.name for item in fields(target)} or type(value) is not type(getattr(target, key)):
                raise invalid(f"Unknown or invalid setting {section}.{key}.")
            if type(value) is int and (value < 0 or (value == 0 and key not in ZERO_ALLOWED)):
                raise invalid(f"{section}.{key} must be positive.")
            if type(value) is float and key != "temperature" and value < 0:
                raise invalid(f"{section}.{key} must not be negative.")
            if isinstance(value, str) and "\0" in value:
                raise invalid(f"{section}.{key} contains a NUL character.")
            setattr(target, key, value)
    for adapter, choices in ((config.architect, ARCHITECT_LABELS), (config.executor, {"mock", "aider"})):
        if adapter.provider not in choices or not adapter.executable.strip():
            raise invalid("Invalid adapter provider or executable.")
        if any(not isinstance(arg, str) or "\0" in arg for arg in adapter.args):
            raise invalid("Adapter args must be strings.")
    validate_architect_order(config.architect.preferred(), config.executor.provider)
    if config.execution.night_plan not in ("auto", "off"):
        raise invalid("execution.night_plan must be auto or off.")
    if config.execution.night_review not in ("auto", "off"):
        raise invalid("execution.night_review must be auto or off.")
    from .usage import validate as validate_reserves
    validate_reserves(config.architect.reserves)
    for name, options in config.architect.providers.items():
        if name not in ARCHITECT_LABELS or name == "mock" or not isinstance(options, dict):
            raise invalid("architect.providers requires a mapping for a supported real architect.")
        for key, value in options.items():
            valid = (
                (key == "executable" and isinstance(value, str) and bool(value.strip()) and "\0" not in value)
                or (key == "timeout_seconds" and type(value) is int and value > 0)
                or (key == "args" and isinstance(value, list)
                    and all(isinstance(arg, str) and "\0" not in arg for arg in value))
            )
            if not valid:
                raise invalid(f"Invalid setting architect.providers.{name}.{key}.")
    if config.execution.max_attempts > 20 or config.execution.architect_takeover > 5:
        raise invalid("Use at most 20 local attempts and 5 architect takeover attempts per step.")
    if config.execution.max_attempts == 0 and config.execution.architect_takeover == 0:
        raise invalid("With no local attempts (architects only), allow at least 1 architect attempt per step.")
    if config.execution.pull_request and not config.execution.auto_push:
        raise invalid("execution.pull_request needs execution.auto_push: the branch must be pushed first.")
    if config.execution.auto_push and not config.execution.auto_commit:
        raise invalid("execution.auto_push needs execution.auto_commit.")
    if not config.project.protected_branch or config.project.protected_branch.startswith(("-", "nightshift/")):
        raise invalid("Invalid protected branch.")
    if not config.reporting.output_directory.strip():
        raise invalid("Set reporting.output_directory to a directory.")
    validate_executor(config.executor)
    config.validation.commands = [command_args(command) for command in config.validation.commands]
    return config


def save(path: Path, config: Config) -> None:
    yaml = yaml_module()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(yaml.safe_dump(asdict(config), sort_keys=False))
    os.replace(temporary, path)
