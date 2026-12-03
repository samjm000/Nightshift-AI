import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings, invalid
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from .contract import SCHEMA, build_prompt, parse_decision

FLAGS = ["--print", "--output-format", "--json-schema", "--tools", "--strict-mcp-config",
         "--mcp-config", "--setting-sources", "--permission-mode", "--no-session-persistence",
         "--disable-slash-commands"]
OPTIONS = {"--model", "--effort", "--fallback-model", "--max-budget-usd"}


class ClaudeArchitect(Architect):
    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.checked = False

    def check(self, cwd: Path):
        args = self.settings.args
        if len(args) % 2 or any(flag not in OPTIONS or not value or value.startswith("-")
                                for flag, value in zip(args[::2], args[1::2])):
            raise invalid("Claude args must be flag/value pairs for model, effort, fallback model or max budget.")
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]])
        self.checked = True

    def decide(self, request: ArchitectRequest) -> Decision:
        prompt = build_prompt(request)
        with TemporaryDirectory(prefix="nightshift-claude-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            command = [
                self.settings.executable, "--print", "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
                "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--setting-sources", "", "--permission-mode", "plan", "--no-session-persistence",
                "--disable-slash-commands", *self.settings.args,
            ]
            result = self.runner.run(command, cwd, self.settings.timeout_seconds, input_text=prompt)
        if not result.ok:
            raise adapter_failure(result, "Claude")
        try:
            response = json.loads(result.stdout)
            if not isinstance(response, dict):
                raise ValueError
            if response.get("is_error"):
                raise adapter_failure(result, "Claude")
            return parse_decision(response["structured_output"])
        except (KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Claude returned no valid structured decision.", "protocol") from exc
