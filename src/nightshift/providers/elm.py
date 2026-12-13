"""ELM (University of Edinburgh): is the key in the Keychain, and which chat models can the architect use.

The key stays in the login Keychain (service elm-api-key). NightShift reads it only to ask ELM for
its model list, holds it in memory for that one request, and never stores, logs or returns it.
Codex reads the key itself for planning and takeovers.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request

from .codex_settings import _KEYCHAIN_ARGS, _KEYCHAIN_PROGRAM, ELM_BASE_URL

KEYCHAIN_SERVICE = "elm-api-key"
# Models that can't plan code: speech, audio, embeddings, moderation, search, completions-only.
NOT_CHAT = re.compile(r"audio|tts|transcribe|realtime|whisper|embed|moderat|search|turbo-instruct|deep-research|"
                      r"auto-review", re.I)
GROUPS = (
    ("GPT-6", re.compile(r"^gpt-6")),
    ("GPT-5", re.compile(r"^gpt-5")),
    ("GPT-4", re.compile(r"^gpt-4")),
    ("OpenAI reasoning", re.compile(r"^o\d")),
    ("Claude", re.compile(r"^claude-")),
    ("Open models", re.compile(r"/")),
)


def key_stored() -> bool:
    """Whether the login Keychain holds an ELM key, without reading the key."""
    try:
        return subprocess.run([_KEYCHAIN_PROGRAM, "find-generic-password", "-s", KEYCHAIN_SERVICE],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_key() -> str:
    result = subprocess.run([_KEYCHAIN_PROGRAM, *_KEYCHAIN_ARGS], capture_output=True, text=True, timeout=10)
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("No ELM key in the login Keychain (service elm-api-key).")
    return result.stdout.strip()


def chat_models(ids: list[str]) -> list[str]:
    return sorted({model for model in ids if isinstance(model, str) and not NOT_CHAT.search(model)})


def group_models(ids: list[str]) -> list[dict]:
    """[{"label": "GPT-6", "models": [...newest first]}, ...] for the chat models only."""
    groups: dict[str, list[str]] = {label: [] for label, _ in GROUPS}
    groups["Other"] = []
    for model in chat_models(ids):
        label = next((name for name, pattern in GROUPS if pattern.search(model)), "Other")
        groups[label].append(model)
    return [{"label": label, "models": sorted(models, reverse=True)} for label, models in groups.items() if models]


def list_models(timeout: float = 15) -> list[str]:
    """The model IDs ELM offers this key. Errors never include the key."""
    request = urllib.request.Request(f"{ELM_BASE_URL}/models",
                                     headers={"Authorization": f"Bearer {_read_key()}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(1_000_000))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"ELM refused the model list (HTTP {exc.code}); check the key.") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"Couldn't reach ELM: {getattr(exc, 'reason', exc)}") from None
    items = data.get("data", []) if isinstance(data, dict) else []
    return [item.get("id") for item in items if isinstance(item, dict) and item.get("id")]
