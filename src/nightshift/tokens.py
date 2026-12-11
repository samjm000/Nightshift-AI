"""How many tokens each architect call used, read from what the tools report.

Every count is normalised to {"input", "cached", "output", "total"}: input includes cached input,
and total is input plus output. A tool that doesn't report usage gives None; nothing is estimated.
"""
from __future__ import annotations

import json


def _number(value) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def normalise(input_tokens: int, cached: int, output: int) -> dict | None:
    if not (input_tokens or output):
        return None
    return {"input": input_tokens, "cached": cached, "output": output, "total": input_tokens + output}


def from_claude_usage(usage) -> dict | None:
    """Claude Code's usage block: input_tokens excludes cache reads and writes, so they're added."""
    if not isinstance(usage, dict):
        return None
    cached = _number(usage.get("cache_read_input_tokens"))
    written = _number(usage.get("cache_creation_input_tokens"))
    return normalise(_number(usage.get("input_tokens")) + cached + written, cached, _number(usage.get("output_tokens")))


def from_claude(stdout: str) -> dict | None:
    """The usage in Claude Code's result, from its JSON or stream-JSON output."""
    for line in reversed(stdout.strip().splitlines() or [stdout]):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and (event.get("type") == "result" or "usage" in event):
            return from_claude_usage(event.get("usage"))
    return None


def from_codex(stdout: str) -> dict | None:
    """Codex exec --json: each turn.completed event carries that turn's usage; turns add up."""
    input_tokens = cached = output = 0
    for line in stdout.splitlines():
        if '"turn.completed"' not in line:
            continue
        try:
            usage = json.loads(line).get("usage") or {}
        except (ValueError, AttributeError):
            continue
        input_tokens += _number(usage.get("input_tokens"))
        cached += _number(usage.get("cached_input_tokens"))
        output += _number(usage.get("output_tokens")) + _number(usage.get("reasoning_output_tokens"))
    return normalise(input_tokens, cached, output)


def from_envelope(envelope) -> dict | None:
    """Antigravity and Grok: a usage block in the result, if the tool includes one."""
    if not isinstance(envelope, dict):
        return None
    usage = envelope.get("usage") or envelope.get("usageMetadata")
    if not isinstance(usage, dict):
        return None
    input_tokens = _number(usage.get("input_tokens") or usage.get("promptTokenCount") or usage.get("prompt_tokens"))
    output = _number(usage.get("output_tokens") or usage.get("candidatesTokenCount") or usage.get("completion_tokens"))
    cached = _number(usage.get("cached_input_tokens") or usage.get("cachedContentTokenCount"))
    return normalise(input_tokens, cached, output)


def add(*counts: dict | None) -> dict | None:
    found = [count for count in counts if count]
    if not found:
        return None
    return {key: sum(count[key] for count in found) for key in ("input", "cached", "output", "total")}
