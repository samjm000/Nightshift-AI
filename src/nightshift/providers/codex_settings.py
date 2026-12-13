"""The shared, restricted Codex CLI configuration used by planning and takeovers."""
from __future__ import annotations

import os
import re
import tomllib

from ..config import ArchitectSettings, invalid

_PROVIDER = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_SECRET_ENV = re.compile(r"token|secret|pass(?:word|wd)?|api[_-]?key|credential", re.I)
_KEY_PATH = re.compile(r"^(model_provider|model_providers\.([A-Za-z][A-Za-z0-9_-]*)\.(name|base_url|env_key|wire_api|query_params|http_headers|auth\.command|auth\.args))$")
# Codex reads auth as a program and its arguments, as in the user's own ~/.codex/config.toml:
# [model_providers.elm.auth] command = "/usr/bin/security", args = [...].
_KEYCHAIN_PROGRAM = "/usr/bin/security"
_KEYCHAIN_ARGS = ["find-generic-password", "-s", "elm-api-key", "-w"]


def _parse_config(value: str) -> tuple[str, object]:
    if "\n" in value or "\r" in value or "\0" in value:
        raise invalid("Codex --config must be one TOML key=value pair.")
    key, separator, raw = value.partition("=")
    key, raw = key.strip(), raw.strip()
    match = _KEY_PATH.fullmatch(key)
    if not separator or not match or not raw:
        raise invalid(f"Codex --config key is not allowed: {key or '(empty)'}.")
    try:
        parsed = tomllib.loads(f"{key} = {raw}")
    except tomllib.TOMLDecodeError as exc:
        raise invalid(f"Codex --config for {key} must use a TOML value.") from exc
    value_parsed = parsed
    for part in key.split("."):
        value_parsed = value_parsed[part]
    if key == "model_provider" and (not isinstance(value_parsed, str) or not _PROVIDER.fullmatch(value_parsed)):
        raise invalid("Codex model_provider must be a provider name.")
    if match.group(3) in {"name", "base_url", "env_key", "wire_api"} and not isinstance(value_parsed, str):
        raise invalid(f"Codex --config {key} must be a string.")
    if match.group(3) in {"query_params", "http_headers"} and (
            not isinstance(value_parsed, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                       for k, v in value_parsed.items())):
        raise invalid(f"Codex --config {key} must be a string mapping.")
    if match.group(3) == "env_key" and (
            not _ENV_NAME.fullmatch(value_parsed) or not _SECRET_ENV.search(value_parsed)):
        raise invalid("Codex env_key must name a secret environment variable, such as ELM_API_KEY.")
    if (match.group(3) == "auth.command" and value_parsed != _KEYCHAIN_PROGRAM) or (
            match.group(3) == "auth.args" and value_parsed != _KEYCHAIN_ARGS):
        raise invalid("Codex auth is restricted to the elm-api-key macOS Keychain lookup "
                      f"({_KEYCHAIN_PROGRAM} {' '.join(_KEYCHAIN_ARGS)}).")
    return key, value_parsed


def settings_info(settings: ArchitectSettings) -> dict:
    """Validate args and return the configured provider and its permitted credential source."""
    args = settings.args
    provider = None
    env_key = None
    command_auth = False
    seen = set()
    provider_names = set()
    model_seen = False
    index = 0
    while index < len(args):
        flag = args[index]
        if flag not in {"--model", "--config"} or index + 1 >= len(args):
            raise invalid("Codex args support --model <id> and restricted --config key=value pairs only.")
        value = args[index + 1]
        if not value or value.startswith("-"):
            raise invalid(f"Codex {flag} needs a value.")
        if flag == "--model":
            if model_seen:
                raise invalid("Configure at most one Codex --model.")
            if len(value) > 200:
                raise invalid("Codex model ID is too long.")
            model_seen = True
        else:
            key, parsed = _parse_config(value)
            if key in seen:
                raise invalid(f"Configure Codex setting {key} only once.")
            seen.add(key)
            if key == "model_provider":
                provider = parsed
            else:
                match = _KEY_PATH.fullmatch(key)
                provider_names.add(match.group(2))
                if key.endswith(".env_key"):
                    env_key = parsed
                elif key.endswith(".auth.command"):
                    command_auth = True
        index += 2
    auth_keys = {key for key in seen if key.endswith((".auth.command", ".auth.args"))}
    if auth_keys and len(auth_keys) != 2:
        raise invalid("Codex Keychain auth needs both auth.command and auth.args.")
    if provider_names and (not provider or provider_names != {provider}):
        raise invalid("Codex model_providers settings must match the configured model_provider.")
    if env_key and command_auth:
        raise invalid("Use either Codex env_key or the restricted Keychain auth.command, not both.")
    return {"provider": provider, "env_key": env_key, "command_auth": command_auth,
            "custom": bool(provider and provider != "openai")}


def environment(settings: ArchitectSettings) -> dict[str, str]:
    """Pass only CODEX_HOME and the configured API credential to Codex."""
    info = settings_info(settings)
    env = {name: os.environ[name] for name in ("CODEX_HOME",) if name in os.environ}
    if info["env_key"] and info["env_key"] in os.environ:
        env[info["env_key"]] = os.environ[info["env_key"]]
    return env


def credential_status(settings: ArchitectSettings) -> tuple[bool, str]:
    """Check custom-provider credentials without printing or returning a secret value."""
    info = settings_info(settings)
    if not info["custom"]:
        return True, ""
    if info["command_auth"]:
        if not os.access(_KEYCHAIN_PROGRAM, os.X_OK):
            return False, "The macOS Keychain command is unavailable."
        return True, ""
    name = info["env_key"]
    if not name:
        return False, "Custom Codex provider needs env_key or the restricted Keychain auth.command."
    if not os.environ.get(name):
        return False, f"{name} is not set."
    return True, ""


# The University of Edinburgh's ELM gateway, reached through the Codex CLI (Responses API).
ELM_BASE_URL = "https://elm.edina.ac.uk/api/v1"
ELM_DEFAULT_MODEL = "gpt-6.2-sol"
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")


def elm_args(model: str = ELM_DEFAULT_MODEL) -> list[str]:
    """Codex args that route planning and takeovers through ELM, with the key read from the
    login Keychain (service elm-api-key) by Codex itself."""
    if not _MODEL_ID.fullmatch(model):
        raise invalid("Enter an ELM model ID, such as gpt-6.2-sol.")
    return [
        "--model", model,
        "--config", 'model_provider="elm"',
        "--config", 'model_providers.elm.name="ELM"',
        "--config", f'model_providers.elm.base_url="{ELM_BASE_URL}"',
        "--config", 'model_providers.elm.wire_api="responses"',
        "--config", f'model_providers.elm.auth.command="{_KEYCHAIN_PROGRAM}"',
        "--config", "model_providers.elm.auth.args=" + "[" + ", ".join(f'"{arg}"' for arg in _KEYCHAIN_ARGS) + "]",
    ]


def provider_label(settings: ArchitectSettings) -> str | None:
    """'ELM · <model>' (or '<provider> · <model>') when Codex uses a custom provider, else None."""
    try:
        info = settings_info(settings)
    except Exception:
        return None
    if not info["custom"]:
        return None
    args = settings.args
    model = args[args.index("--model") + 1] if "--model" in args else ""
    name = "ELM" if info["provider"] == "elm" else info["provider"]
    return f"{name} · {model}" if model else name


ELM_KEY_COMMAND = 'security add-generic-password -U -s elm-api-key -a "$USER" -w'


def model_of(settings: ArchitectSettings) -> str:
    """The model the args choose, or '' for Codex's default."""
    args = list(settings.args)
    for index, arg in enumerate(args):
        if arg in {"--model", "-m"} and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1]
    return ""


def needs_structured_edits(settings: ArchitectSettings) -> bool:
    """True for open models served by name (ELM's org/model IDs): Codex has no editing tool for
    them, so their takeovers return edits for NightShift to apply."""
    return "/" in model_of(settings)
