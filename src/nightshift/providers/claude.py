import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings, invalid
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from ..attachments import IMAGE_TYPES
from .contract import SCHEMA, build_prompt, parse_decision, result_event

FLAGS = ["--print", "--output-format", "--json-schema", "--tools", "--strict-mcp-config",
         "--mcp-config", "--setting-sources", "--permission-mode", "--no-session-persistence",
         "--disable-slash-commands", "--input-format", "--verbose"]
OPTIONS = {"--model", "--effort", "--fallback-model", "--max-budget-usd"}


class ClaudeArchitect(Architect):
    def __init__(self, settings: ArchitectSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.checked = False
        # Called with each reply's plan-usage reading, when NightShift is keeping track.
        self.on_usage = None

    def check(self, cwd: Path):
        args = self.settings.args
        if len(args) % 2 or any(flag not in OPTIONS or not value or value.startswith("-")
                                for flag, value in zip(args[::2], args[1::2])):
            raise invalid("Claude args must be flag/value pairs for model, effort, fallback model or max budget.")
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]])
        self.checked = True

    def decide(self, request: ArchitectRequest) -> Decision:
        output = self.complete(build_prompt(request, images_shown=bool(request.images)), SCHEMA, request.images)
        try:
            return parse_decision(output)
        except (KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Claude returned no valid structured decision.", "protocol") from exc

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = ()) -> object:
        self.last_tokens = None
        # The reply always streams: besides the result, the stream reports how much of the plan's
        # 5-hour and weekly limits are used. Pictures also need the streamed message format.
        streamed = [*(["--input-format", "stream-json"] if images else []),
                    "--output-format", "stream-json", "--verbose"]
        with TemporaryDirectory(prefix="nightshift-claude-") as directory:
            cwd = Path(directory)
            if not self.checked:
                self.check(cwd)
            command = [
                self.settings.executable, "--print",
                *streamed, "--json-schema", json.dumps(schema),
                "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--setting-sources", "", "--permission-mode", "plan", "--no-session-persistence",
                "--disable-slash-commands", *self.settings.args,
            ]
            message = message_with_images(prompt, images) if images else prompt
            result = self.runner.run(command, cwd, self.settings.timeout_seconds, input_text=message)
        if self.on_usage is not None:
            from ..usage import from_claude
            try:
                self.on_usage(from_claude(result.stdout))
            except OSError:
                pass
        if not result.ok:
            raise adapter_failure(result, "Claude")
        try:
            response = result_event(result.stdout, "type")
            if not isinstance(response, dict):
                raise ValueError
            from ..tokens import from_claude_usage
            self.last_tokens = from_claude_usage(response.get("usage"))
            if response.get("is_error"):
                raise adapter_failure(result, "Claude")
            return response["structured_output"]
        except (KeyError, TypeError, ValueError) as exc:
            raise NightShiftError("Claude returned no valid structured answer.", "protocol") from exc


def message_with_images(prompt: str, images: list[tuple[str, str]]) -> str:
    """One stream-json user message: the prompt, then each picture in order."""
    content = [{"type": "text", "text": prompt}]
    for _, path in images:
        data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
        media = IMAGE_TYPES[Path(path).suffix.lower()]
        content.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
