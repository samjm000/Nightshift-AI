import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings, invalid
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from .contract import SCHEMA, build_prompt, parse_decision

FLAGS = ["--json", "--sandbox", "--ephemeral", "--ignore-user-config", "--ignore-rules",
         "--skip-git-repo-check", "--disable", "--config", "--output-schema", "--output-last-message", "--color",
         "--image"]
DISABLED = ("shell_tool", "shell_snapshot", "hooks", "apps", "plugins", "multi_agent", "multi_agent_v2",
            "remote_plugin", "image_generation")


class CodexArchitect(Architect):
    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.checked = False

    @staticmethod
    def environment() -> dict[str, str]:
        return {name: os.environ[name] for name in ("CODEX_HOME",) if name in os.environ}

    def check(self, cwd: Path) -> None:
        args = self.settings.args
        if args and (len(args) != 2 or args[0] != "--model" or not args[1] or args[1].startswith("-")):
            raise invalid("Codex args support only --model and its model ID.")
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]], "exec")
        self.checked = True

    def decide(self, request: ArchitectRequest) -> Decision:
        output = self.complete(build_prompt(request, images_shown=bool(request.images)), SCHEMA, request.images)
        try:
            return parse_decision(output)
        except (TypeError, ValueError) as exc:
            raise NightShiftError("Codex returned no valid structured decision.", "protocol") from exc

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = ()) -> object:
        self.last_tokens = None
        with TemporaryDirectory(prefix="nightshift-codex-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            output = cwd / "decision.json"
            runtime = cwd / "runtime"
            runtime.mkdir(mode=0o700)
            schema_file = schema_path = cwd / "schema.json"
            schema_file.write_text(json.dumps(schema), encoding="utf-8")
            result = self.runner.run([
                self.settings.executable, "exec", "--sandbox", "read-only", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--color", "never",
                "--config", 'web_search="disabled"', "--config", 'approval_policy="never"',
                "--config", f"sqlite_home={json.dumps(str(runtime))}",
                "--config", f"log_dir={json.dumps(str(runtime))}",
                *(value for feature in DISABLED for value in ("--disable", feature)),
                # --json streams events with each turn's token usage; the answer still goes to output.
                "--json", "--output-schema", str(schema_path), "--output-last-message", str(output),
                *self.settings.args, *(f"--image={path}" for _, path in images), "-",
            ], cwd, self.settings.timeout_seconds, input_text=prompt,
                env=self.environment())
            from ..tokens import from_codex
            self.last_tokens = from_codex(result.stdout)
            if not result.ok:
                raise adapter_failure(result, "Codex")
            try:
                with output.open(encoding="utf-8") as file:
                    return json.loads(file.read(256_000))
            except (OSError, TypeError, ValueError) as exc:
                raise NightShiftError("Codex returned no valid structured answer.", "protocol") from exc
