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
        # Use the vendor's deny rules without changing the user's CLI preferences.
        google_home = Path.home() / ".gemini"
        config = google_home / "antigravity-cli" / "settings.json"
        try:
            permissions = json.loads(config.read_text(encoding="utf-8"))["permissions"]["deny"]
            if not isinstance(permissions, list) or not all(isinstance(rule, str) for rule in permissions):
                raise ValueError
            if not DENY.issubset(permissions):
                raise ValueError
        except (OSError, AttributeError, TypeError, KeyError, ValueError) as exc:
            raise NightShiftError(
                "Antigravity needs planning-only deny rules in ~/.gemini/antigravity-cli/settings.json. "
                "See the NightShift setup guide.", "permission",
            ) from exc
        hooks = google_home / "config" / "hooks.json"
        if hooks.exists() or hooks.is_symlink():
            try:
                if json.loads(hooks.read_text(encoding="utf-8")) != {}:
                    raise ValueError
            except (OSError, ValueError) as exc:
                raise NightShiftError("Antigravity global lifecycle hooks must be cleared for NightShift.",
                                      "permission") from exc

    def decide(self, request: ArchitectRequest) -> Decision:
        with TemporaryDirectory(prefix="nightshift-agy-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            self.check_permissions()
            message = {"event": "user", "message": {"content": build_prompt(request)}}
            keyring_env = {key: os.environ[key] for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR")
                           if key in os.environ}
            result = self.runner.run([
                self.settings.executable, "--mode", "plan", "--sandbox",
                "--input-format", "stream-json", "--output-format", "stream-json",
                "--json-schema", json.dumps(SCHEMA), *self.settings.args,
            ], cwd, self.settings.timeout_seconds, input_text=json.dumps(message) + "\n", env=keyring_env)
        if not result.ok:
            raise adapter_failure(result, "Antigravity")
        try:
            envelope = result_event(result.stdout, "event")["result"]
            if envelope["status"] != "SUCCESS":
                raise adapter_failure(result, "Antigravity")
            return parse_decision(envelope.get("structured_output") or envelope.get("response"))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Antigravity returned no valid structured decision.", "protocol") from exc
