import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings, invalid
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from .contract import SCHEMA, build_prompt, parse_decision, result_event

FLAGS = ["--prompt-file", "--output-format", "--json-schema", "--tools", "--disallowed-tools",
         "--deny", "--sandbox", "--no-subagents", "--disable-web-search", "--no-auto-update"]
DENIED = ("Bash", "Read", "Grep", "Edit", "Write", "WebFetch", "WebSearch", "MCPTool")


class GrokArchitect(Architect):
    def __init__(self, settings: ArchitectSettings, runner: Runner, home: Path):
        self.settings = settings
        self.runner = runner
        self.home = home
        self.checked = False

    def check(self, cwd: Path) -> None:
        args = self.settings.args
        if len(args) % 2 or any(flag not in {"--model", "--effort"} or not value or value.startswith("-")
                               for flag, value in zip(args[::2], args[1::2])):
            raise invalid("Grok args must be flag/value pairs for model or effort.")
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]])
        self.checked = True

    def decide(self, request: ArchitectRequest) -> Decision:
        with TemporaryDirectory(prefix="nightshift-grok-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            if self.home.resolve() != self.home:
                raise NightShiftError("Use a local, non-symlinked Grok profile directory.", "permission")
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            prompt = cwd / "prompt.txt"
            prompt.write_text(build_prompt(request), encoding="utf-8")
            result = self.runner.run([
                self.settings.executable, "--prompt-file", str(prompt), "--output-format", "streaming-messages-json",
                "--json-schema", json.dumps(SCHEMA), "--sandbox", "read-only",
                "--tools", "read_file", "--disallowed-tools", "read_file,Agent",
                *(value for tool in DENIED for value in ("--deny", tool)),
                "--no-subagents", "--disable-web-search", "--no-auto-update", *self.settings.args,
            ], cwd, self.settings.timeout_seconds, env={"GROK_HOME": str(self.home), "GROK_MEMORY": "0"})
        if not result.ok:
            raise adapter_failure(result, "Grok Build")
        try:
            envelope = result_event(result.stdout, "type")
            if envelope.get("is_error") or envelope.get("subtype") != "success":
                raise adapter_failure(result, "Grok Build")
            return parse_decision(envelope.get("structured_output") or envelope.get("result"))
        except (KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Grok Build returned no valid structured decision.", "protocol") from exc
