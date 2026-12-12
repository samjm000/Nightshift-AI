"""How much of each architect's plan is used, and the reserve NightShift leaves untouched.

Subscription plans limit use over a rolling 5-hour window and a week. Claude Code reports both
on every call in its streamed output, so NightShift records them as it works, at no extra cost.
Codex writes them only to a saved session, so reading them takes one tiny prompt; that is done
at most every half hour, and on request. Antigravity doesn't report its limits.

A reserve is the share of a window to leave for yourself: with a 20% weekly reserve, NightShift
stops using that architect once 80% of the week is used and hands the work to the next one.
"""
from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

from .errors import NightShiftError

WINDOWS = ("five_hour", "weekly")
WINDOW_LABELS = {"five_hour": "5-hour", "weekly": "weekly"}
REPORTED = ("claude", "codex")
# Matches NightShift's long-standing rule: under 5% left, hand over before the plan runs dry.
DEFAULT_RESERVE = 5
MAX_RESERVE = 90
STALE_SECONDS = 30 * 60
USAGE_FILE = "usage.json"
PROBE_PROMPT = "Reply with OK only."


def now() -> float:
    return time.time()


# ---- reading what the tools report ---------------------------------------------------------------

def from_claude(stdout: str) -> dict | None:
    """The last rate_limit_event in Claude Code's stream-json output, as a snapshot."""
    snapshot = None
    for line in stdout.splitlines():
        if '"rate_limit_event"' not in line:
            continue
        try:
            info = json.loads(line).get("rate_limit_info") or {}
        except (ValueError, AttributeError):
            continue
        windows = {}
        for key, name in (("five_hour", "five_hour"), ("seven_day", "weekly")):
            window = (info.get("unifiedWindows") or {}).get(key)
            if isinstance(window, dict) and isinstance(window.get("utilization"), (int, float)):
                # Claude reports utilisation as a fraction of the window.
                windows[name] = {"used": round(100 * float(window["utilization"]), 1),
                                 "resets_at": window.get("resetsAt")}
        if windows:
            snapshot = {"windows": windows}
    return snapshot


def from_codex_session(text: str) -> dict | None:
    """The last rate_limits record in a saved Codex session (one JSON event per line)."""
    snapshot = None
    for line in text.splitlines():
        if '"rate_limits"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        limits = find_key(event, "rate_limits")
        if not isinstance(limits, dict):
            continue
        windows = {}
        for part in ("primary", "secondary"):
            window = limits.get(part)
            if not isinstance(window, dict) or not isinstance(window.get("used_percent"), (int, float)):
                continue
            minutes = window.get("window_minutes")
            name = "five_hour" if minutes == 300 else "weekly" if minutes == 10080 else None
            if name:
                windows[name] = {"used": float(window["used_percent"]), "resets_at": window.get("resets_at")}
        if windows:
            snapshot = {"windows": windows}
            if plan := limits.get("plan_type"):
                snapshot["plan"] = plan
    return snapshot


def find_key(value, key: str):
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for item in value.values():
            if (found := find_key(item, key)) is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            if (found := find_key(item, key)) is not None:
                return found
    return None


# ---- asking the tools directly --------------------------------------------------------------------

def probe(name: str, runner, executable: str = "") -> dict | None:
    """Send the smallest prompt and read the limits from the reply. Uses a sliver of the plan."""
    if name == "claude":
        with TemporaryDirectory(prefix="nightshift-usage-") as directory:
            result = runner.run([executable or "claude", "--print", "--model", "haiku", "--output-format",
                                 "stream-json", "--verbose", "--tools", "", "--strict-mcp-config", "--mcp-config",
                                 '{"mcpServers":{}}', "--setting-sources", "", "--no-session-persistence",
                                 "--disable-slash-commands", PROBE_PROMPT], Path(directory), 120)
        return from_claude(result.stdout)
    if name == "codex":
        sessions = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
        started = now() - 1
        with TemporaryDirectory(prefix="nightshift-usage-") as directory:
            # Not ephemeral: Codex only writes its limits to a saved session, which is removed after.
            runner.run([executable or "codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
                        "--json", PROBE_PROMPT], Path(directory), 120,
                       env={key: os.environ[key] for key in ("CODEX_HOME",) if key in os.environ})
        snapshot = None
        for path in sessions.glob("*/*/*/rollout-*.jsonl") if sessions.is_dir() else []:
            try:
                if path.stat().st_mtime < started:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if PROBE_PROMPT in text:
                snapshot = from_codex_session(text) or snapshot
                path.unlink(missing_ok=True)
        return snapshot
    return None


# ---- the stored readings ----------------------------------------------------------------------------

def read_all(home: Path) -> dict:
    try:
        data = json.loads((home / USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(home: Path, name: str, snapshot: dict | None, source: str) -> None:
    if not snapshot:
        return
    data = read_all(home)
    data[name] = {**snapshot, "fetched_at": now(), "source": source}
    path = home / USAGE_FILE
    staged = path.with_name(USAGE_FILE + f".{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)
    except OSError:
        staged.unlink(missing_ok=True)


def current(home: Path, name: str) -> dict | None:
    """The latest reading, with any window whose reset time has passed counted as fresh."""
    snapshot = read_all(home).get(name)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("windows"), dict):
        return None
    windows = {}
    for window, values in snapshot["windows"].items():
        if window not in WINDOWS or not isinstance(values, dict):
            continue
        values = dict(values)
        resets = values.get("resets_at")
        if isinstance(resets, (int, float)) and resets <= now():
            values.update(used=0.0, reset=True, resets_at=None)
        windows[window] = values
    return {**snapshot, "windows": windows}


def reserves(config, name: str) -> dict:
    chosen = config.architect.reserves.get(name, {}) if isinstance(config.architect.reserves, dict) else {}
    return {window: int(chosen.get(window, DEFAULT_RESERVE)) for window in WINDOWS}


def reports_plan_limits(config, name: str) -> bool:
    """Custom Codex providers have API usage, not the user's ChatGPT plan windows."""
    if name not in REPORTED:
        return False
    if name == "codex":
        from .providers.codex_settings import settings_info
        if settings_info(config.architect.for_provider(name))["custom"]:
            return False
    return True


def at_reserve(snapshot: dict | None, reserve: dict) -> str:
    """Why this architect should be left alone now, or '' if it has room."""
    for window in WINDOWS:
        values = (snapshot or {}).get("windows", {}).get(window)
        if not values:
            continue
        left = 100 - float(values["used"])
        if left <= reserve[window]:
            when = ""
            if isinstance(values.get("resets_at"), (int, float)):
                when = f"; it resets at {datetime.fromtimestamp(values['resets_at']).strftime('%a %H:%M')}"
            return (f"{left:g}% of its {WINDOW_LABELS[window]} limit is left, within your "
                    f"{reserve[window]}% reserve{when}")
    return ""


def guard(home: Path, config, name: str, runner, executable: str = "") -> Callable[[], str]:
    """Checked before each call to an architect: refreshes a stale reading, then compares it
    with the reserve. A tool that can't be read never blocks the night."""
    def check() -> str:
        if not reports_plan_limits(config, name):
            return ""
        snapshot = current(home, name)
        if snapshot is None or now() - snapshot.get("fetched_at", 0) > STALE_SECONDS:
            try:
                record(home, name, probe(name, runner, executable), "probe")
            except (NightShiftError, OSError):
                pass
            snapshot = current(home, name)
        return at_reserve(snapshot, reserves(config, name))
    return check


def overview(home: Path, config) -> list[dict]:
    """Every architect in the queue, for the Usage screen and `nightshift usage`."""
    from .config import ARCHITECT_LABELS
    rows = []
    for name in config.architect.preferred():
        if name == "mock":
            continue
        reported = reports_plan_limits(config, name)
        snapshot = current(home, name) if reported else None
        reserve = reserves(config, name) if reported else {}
        rows.append({
            "key": name, "label": ARCHITECT_LABELS.get(name, name), "reported": reported,
            "note": "ELM: tokens counted, no plan limits" if name == "codex" and not reported else "",
            "plan": (snapshot or {}).get("plan", ""),
            "fetched_at": (snapshot or {}).get("fetched_at"),
            "windows": ({window: (snapshot or {}).get("windows", {}).get(window) for window in WINDOWS}
                        if reported else {}),
            "reserve": reserve,
            "at_reserve": at_reserve(snapshot, reserve) if reported else "",
        })
    return rows


def duration_since(moment: float) -> str:
    minutes = max(0, int((now() - moment) // 60))
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def validate(reserves_setting) -> None:
    from .config import ARCHITECT_LABELS, invalid
    if not isinstance(reserves_setting, dict):
        raise invalid("architect.reserves must map architects to reserves.")
    for name, values in reserves_setting.items():
        if name not in ARCHITECT_LABELS or not isinstance(values, dict) or set(values) - set(WINDOWS) or any(
                type(value) is not int or not 0 <= value <= MAX_RESERVE for value in values.values()):
            raise invalid(f"architect.reserves.{name} takes five_hour and weekly, each 0 to {MAX_RESERVE} (percent).")
