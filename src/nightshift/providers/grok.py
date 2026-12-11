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
        output = self.complete(build_prompt(request), SCHEMA)
        try:
            return parse_decision(output)
        except (TypeError, ValueError) as exc:
            raise NightShiftError("Grok Build returned no valid structured decision.", "protocol") from exc

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = ()) -> object:
        self.last_tokens = None
        with TemporaryDirectory(prefix="nightshift-grok-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            if self.home.resolve() != self.home:
                raise NightShiftError("Use a local, non-symlinked Grok profile directory.", "permission")
            self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
            prompt_file = cwd / "prompt.txt"
            prompt_file.write_text(prompt, encoding="utf-8")
            result = self.runner.run([
                self.settings.executable, "--prompt-file", str(prompt_file), "--output-format", "streaming-messages-json",
                "--json-schema", json.dumps(schema), "--sandbox", "read-only",
                "--tools", "read_file", "--disallowed-tools", "read_file,Agent",
                *(value for tool in DENIED for value in ("--deny", tool)),
                "--no-subagents", "--disable-web-search", "--no-auto-update", *self.settings.args,
            ], cwd, self.settings.timeout_seconds, env={"GROK_HOME": str(self.home), "GROK_MEMORY": "0"})
        if not result.ok:
            raise adapter_failure(result, "Grok Build")
        try:
            envelope = result_event(result.stdout, "type")
            from ..tokens import from_envelope
            self.last_tokens = from_envelope(envelope)
            if envelope.get("is_error") or envelope.get("subtype") != "success":
                raise adapter_failure(result, "Grok Build")
            answer = envelope.get("structured_output") or envelope.get("result")
            return json.loads(answer) if isinstance(answer, str) else answer
        except (KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Grok Build returned no valid structured answer.", "protocol") from exc
