import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings, invalid
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from .contract import SCHEMA, build_prompt, parse_decision, result_event

FLAGS = ["--mode", "--sandbox", "--input-format", "--output-format", "--json-schema"]
DENY = frozenset({"command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)",
                  "mcp(*)", "read_url(*)", "execute_url(*)"})
# The rule set that also lets Antigravity take over a step: commands, web, MCP and unsandboxed
# actions stay denied; file access is left to Antigravity's own default, where the workspace is
# allowed and anything outside it asks (from 1.5.14), which headless mode refuses.
EDIT_DENY = DENY - {"read_file(*)", "write_file(*)"}
EDIT_MIN_VERSION = (1, 5, 14)
WORKSPACE_EXTENSIONS = (".agents/hooks.json", ".agents/mcp_config.json", ".agents/plugins")


def settings_profile(home: Path | None = None) -> str:
    """'planning' (no file access at all), 'editing' (workspace files only) or '' (not safe)."""
    google_home = (home or Path.home()) / ".gemini"
    try:
        settings = json.loads((google_home / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        permissions = settings["permissions"]
        deny = permissions["deny"]
        allow = permissions.get("allow", [])
        if not all(isinstance(rules, list) and all(isinstance(rule, str) for rule in rules)
                   for rules in (deny, allow)):
            return ""
        hooks = google_home / "config" / "hooks.json"
        if (hooks.exists() or hooks.is_symlink()) and json.loads(hooks.read_text(encoding="utf-8")) != {}:
            return ""
    except (OSError, AttributeError, TypeError, KeyError, ValueError):
        return ""
    if DENY.issubset(deny):
        return "planning"
    opened = (settings.get("allowNonWorkspaceAccess") is True
              or settings.get("toolPermission") in {"always-proceed", "proceed-in-sandbox"}
              or any(rule.split("(")[0] in {"command", "unsandboxed", "mcp", "read_url", "execute_url"}
                     or rule in {"read_file(*)", "write_file(*)"} for rule in allow))
    return "editing" if EDIT_DENY.issubset(deny) and not opened else ""


def apply_rules(profile: str, home: Path | None = None) -> str:
    """Merge NightShift's deny rules for 'planning' or 'editing' into Antigravity's settings,
    keeping every other setting, and return the profile that results. The rules also apply
    when the person uses Antigravity themselves, so this only runs when they ask for it."""
    if profile not in {"planning", "editing"}:
        raise ValueError(profile)
    path = (home or Path.home()) / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        permissions = settings.setdefault("permissions", {})
        deny = permissions.setdefault("deny", [])
        if not isinstance(deny, list):
            raise TypeError
    except (ValueError, TypeError, AttributeError) as exc:
        raise NightShiftError(f"Antigravity's {path} isn't in the expected format; fix or remove it first.",
                              "configuration") from exc
    rules = DENY if profile == "planning" else EDIT_DENY
    permissions["deny"] = [*deny, *sorted(rules - set(deny))]
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name("settings.json.nightshift")
    staged.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    staged.chmod(0o600)
    staged.replace(path)
    result = settings_profile(home)
    if not result:
        raise NightShiftError("NightShift's rules were added, but Antigravity still allows more than an unattended "
                              "night permits (global hooks in ~/.gemini/config/hooks.json, or allow rules for "
                              "commands, the web or files outside the project).", "configuration")
    return result


def version_at_least(text: str, minimum: tuple[int, ...]) -> bool:
    import re
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return bool(found) and tuple(int(part) for part in found.groups()) >= minimum


class AntigravityArchitect(Architect):
    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.checked = False

    def check(self, cwd: Path) -> None:
        args = self.settings.args
        if len(args) % 2 or any(flag not in {"--model", "--effort"} or not value or value.startswith("-")
                               for flag, value in zip(args[::2], args[1::2])):
            raise invalid("Antigravity args must be flag/value pairs for model or effort.")
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]])
        self.checked = True

    def check_permissions(self) -> None:
        # Use the vendor's own rules without changing the user's CLI preferences.
        profile = settings_profile()
        if profile == "editing" and not self.edit_version_ok():
            profile = ""
        if not profile:
            raise NightShiftError(
                "Antigravity needs NightShift's deny rules in ~/.gemini/antigravity-cli/settings.json and no "
                "global lifecycle hooks. See the NightShift setup guide.", "permission",
            )

    def edit_version_ok(self) -> bool:
        if not hasattr(self, "_edit_version_ok"):
            with TemporaryDirectory(prefix="nightshift-agy-") as directory:
                result = self.runner.run([self.settings.executable, "--version"], Path(directory), 15)
            self._edit_version_ok = result.ok and version_at_least(result.stdout + result.stderr, EDIT_MIN_VERSION)
        return self._edit_version_ok

    def decide(self, request: ArchitectRequest) -> Decision:
        output = self.complete(build_prompt(request), SCHEMA)
        try:
            return parse_decision(output)
        except (TypeError, ValueError) as exc:
            raise NightShiftError("Antigravity returned no valid structured decision.", "protocol") from exc

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = ()) -> object:
        self.last_tokens = None
        with TemporaryDirectory(prefix="nightshift-agy-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            self.check_permissions()
            message = {"event": "user", "message": {"content": prompt}}
            keyring_env = {key: os.environ[key] for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
                           if key in os.environ}
            result = self.runner.run([
                self.settings.executable, "--mode", "plan", "--sandbox",
                "--input-format", "stream-json", "--output-format", "stream-json",
                "--json-schema", json.dumps(schema), *self.settings.args,
            ], cwd, self.settings.timeout_seconds, input_text=json.dumps(message) + "\n", env=keyring_env)
        if not result.ok:
            raise adapter_failure(result, "Antigravity")
        try:
            envelope = result_event(result.stdout, "event")["result"]
            from ..tokens import from_envelope
            self.last_tokens = from_envelope(envelope)
            if envelope["status"] != "SUCCESS":
                raise adapter_failure(result, "Antigravity")
            answer = envelope.get("structured_output") or envelope.get("response")
            return json.loads(answer) if isinstance(answer, str) else answer
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Antigravity returned no valid structured answer.", "protocol") from exc
