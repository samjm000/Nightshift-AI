"""Architect token categories reported by provider CLIs and APIs.

Counts use uncached input, cached reads, cache writes, output (including reasoning), reasoning as a
subset of output, and total. A provider that does not report usage gives None; nothing is estimated.
"""
from __future__ import annotations

import json


def _number(value) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


FIELDS = ("input", "cached", "cache_write", "output", "reasoning", "total")


def normalise(input_tokens: int, cached: int = 0, output: int = 0, cache_write: int = 0,
              reasoning: int = 0, total: int | None = None) -> dict | None:
    """Build a complete breakdown. `input_tokens` is the provider's inclusive input count."""
    if not (input_tokens or cached or cache_write or output):
        return None
    uncached = max(0, input_tokens - cached - cache_write)
    return {"input": uncached, "cached": cached, "cache_write": cache_write, "output": output,
            "reasoning": reasoning, "total": total if total is not None else uncached + cached + cache_write + output}


def from_claude_usage(usage) -> dict | None:
    """Claude Code's usage block: input_tokens excludes cache reads and writes, so they're added."""
    if not isinstance(usage, dict):
        return None
    cached = _number(usage.get("cache_read_input_tokens"))
    written = _number(usage.get("cache_creation_input_tokens"))
    input_tokens = _number(usage.get("input_tokens")) + cached + written
    return normalise(input_tokens, cached, _number(usage.get("output_tokens")), written)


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
    input_tokens = cached = cache_write = output = reasoning = total = 0
    found = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, AttributeError):
            continue
        if not isinstance(event, dict) or event.get("type") not in {"turn.completed", "turn.failed"}:
            continue
        usage = event.get("usage") or {}
        if not isinstance(usage, dict):
            continue
        details = usage.get("input_tokens_details") or {}
        output_details = usage.get("output_tokens_details") or {}
        if not isinstance(details, dict):
            details = {}
        if not isinstance(output_details, dict):
            output_details = {}
        raw_input = _number(usage.get("input_tokens"))
        cached_count = _number(usage.get("cached_input_tokens") or details.get("cached_tokens"))
        write_count = _number(usage.get("cache_write_input_tokens") or details.get("cache_write_tokens"))
        output_count = _number(usage.get("output_tokens"))
        reasoning_count = _number(usage.get("reasoning_output_tokens") or output_details.get("reasoning_tokens"))
        input_tokens += raw_input
        cached += cached_count
        cache_write += write_count
        output += output_count
        reasoning += reasoning_count
        total += _number(usage.get("total_tokens")) or max(0, raw_input - cached_count - write_count) \
            + cached_count + write_count + output_count
        found = True
    if not found:
        return None
    return normalise(input_tokens, cached, output, cache_write, reasoning, total)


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
    cache_write = _number(usage.get("cache_write_input_tokens") or usage.get("cache_creation_input_tokens"))
    output_details = usage.get("output_tokens_details") or {}
    if not isinstance(output_details, dict):
        output_details = {}
    reasoning = _number(usage.get("reasoning_output_tokens") or output_details.get("reasoning_tokens"))
    return normalise(input_tokens, cached, output, cache_write, reasoning,
                     _number(usage.get("total_tokens")) or None)


def add(*counts: dict | None) -> dict | None:
    found = [count for count in counts if count]
    if not found:
        return None
    return {key: sum(_number(count.get(key)) for count in found) for key in FIELDS}
