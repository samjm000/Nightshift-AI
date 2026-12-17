import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ExecutorSettings, invalid
from ..errors import NightShiftError
from ..git_manager import safe_path
from ..inference.lmstudio import list_models, model_details, server_root
from ..process import Result, Runner, adapter_failure, require_flags
from ..providers.base import Plan
from .base import Executor

FIXED_ARGS = [
    "--no-git", "--no-auto-commits", "--no-dirty-commits", "--yes-always", "--no-auto-lint",
    "--no-auto-test", "--no-suggest-shell-commands", "--no-detect-urls", "--no-analytics",
    "--no-check-update", "--no-gui", "--no-watch-files",
    # Each run has a fresh home folder, so Aider would show its release notes, and --yes-always
    # accepts its offers to open documentation pages: both open a browser window every attempt.
    "--no-show-release-notes", "--no-show-model-warnings",
    "--map-tokens", "0", "--env-file", os.devnull,
    "--input-history-file", os.devnull, "--chat-history-file", os.devnull,
]
OPTIONS = {"--edit-format", "--encoding"}
OLLAMA_CONTEXT = 16_384
# Characters per token in source code, measured on GDScript with gemma (2.3); lower than prose.
CHARS_PER_TOKEN = 2.2
# How fast a local model reads a prompt and writes its reply, in tokens a second: a 12B model on
# an Apple-silicon Mac mini measured about 400 and 15. Set lower, so the budget errs on the safe side.
READ_TOKENS_PER_SECOND = 300
WRITE_TOKENS_PER_SECOND = 12
# The share of an attempt's time limit a plan may plan to use.
TIME_SHARE = 0.75


# Aider's own prompt, in tokens, and room for a plan's instructions when working out a budget.
PROMPT_TOKENS = 3_000
INSTRUCTION_TOKENS = 1_500


# NightShift asks Aider for search-and-replace edits unless told otherwise. Aider's own choice for
# models it doesn't know is whole files, which a local model writing about 15 tokens a second
# can't finish for a 30 KB file in an attempt; gemma 12B edited one correctly in 20 seconds this way.
DEFAULT_EDIT_FORMAT = "diff"


def edit_args(args: list[str]) -> list[str]:
    return args if "--edit-format" in args[::2] else ["--edit-format", DEFAULT_EDIT_FORMAT, *args]


def reply_share(args: list[str]) -> float:
    """How much of each file the reply repeats: all of it in whole-file format, a fraction in a
    diff format."""
    pairs = dict(zip(args[::2], args[1::2]))
    return 1.0 if pairs.get("--edit-format", DEFAULT_EDIT_FORMAT) == "whole" else 0.3


def needed_tokens(args: list[str], file_bytes: int, instruction_chars: int) -> int:
    """The context Aider needs: its own prompt, the instructions, the files, and the reply."""
    return int(PROMPT_TOKENS + instruction_chars / CHARS_PER_TOKEN
               + file_bytes / CHARS_PER_TOKEN * (1 + reply_share(args)))


def file_budget(args: list[str], window: int, timeout: int = 0) -> int:
    """The most file text, in bytes, a plan can hand a model: what fits its context window and,
    given a time limit, what it can read and write back within it. For a small model writing
    whole files, the time is usually the tighter of the two."""
    reply = reply_share(args)
    fixed = PROMPT_TOKENS + INSTRUCTION_TOKENS
    by_context = (window - fixed) / (1 + reply) * CHARS_PER_TOKEN
    if not timeout:
        return max(0, int(by_context))
    seconds = timeout * TIME_SHARE - fixed / READ_TOKENS_PER_SECOND
    by_time = seconds / ((1 / READ_TOKENS_PER_SECOND + reply / WRITE_TOKENS_PER_SECOND) / CHARS_PER_TOKEN)
    return max(0, int(min(by_context, by_time)))


def shown_names(worktree: Path, names: list[str]) -> dict[str, str]:
    """Without Git, Aider names files relative to the folder they share, so a plan whose files are
    all in scripts/arena/ shows main.gd. Each planned path with the name Aider shows for it, or
    nothing when they're the same."""
    paths = [(worktree / name).resolve() for name in names]
    root = paths[0].parent if len(paths) == 1 else Path(os.path.commonpath(paths)) if paths else None
    if root is None or root == worktree.resolve():
        return {}
    return {name: path.relative_to(root).as_posix() for name, path in zip(names, paths)}


def aider_message(worktree: Path, names: list[str], instructions: str) -> str:
    """The plan in the names Aider shows. A model told to edit scripts/arena/main.gd while Aider
    shows main.gd writes its edit to scripts/arena/scripts/arena/main.gd, a new file, so every
    planned path in the instructions becomes the name Aider shows."""
    shown = shown_names(worktree, names)
    for name in sorted(shown, key=len, reverse=True):
        instructions = re.sub(rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)", shown[name], instructions)
    note = f"Name files in your edits exactly as: {', '.join(shown.values())}.\n" if shown else ""
    tabbed = [shown.get(name, name) for name in names if tab_indented(worktree / name)]
    if tabbed:
        note += (f"Indent with tab characters, never spaces, in: {', '.join(tabbed)}. "
                 "Copy the existing indentation exactly.\n")
    return "Edit only the explicitly provided files. Do not run commands.\n" + note + instructions


def tab_indented(path: Path) -> bool:
    from ..indentation import style
    try:
        if not path.is_file() or path.is_symlink():
            return False
        with path.open("rb") as file:
            return style(file.read(64_000).decode("utf-8", errors="replace")) == "tabs"
    except OSError:
        return False


class AiderExecutor(Executor):
    def __init__(self, settings: ExecutorSettings, runner: Runner):
        self.settings = settings
        self.runner = runner
        self.checked = False

    def check(self, worktree: Path):
        args = self.settings.args
        if len(args) % 2 or any(flag not in OPTIONS or not value or value.startswith("-")
                                for flag, value in zip(args[::2], args[1::2])):
            raise invalid("Aider args must be flag/value pairs for edit format or encoding.")
        require_flags(self.runner, self.settings.executable, worktree, [
            *(arg for arg in FIXED_ARGS if arg.startswith("--")), "--config",
            "--model", "--openai-api-base", "--message", *edit_args(args)[::2],
            *(["--model-settings-file"] if self.model_settings() else []),
        ])
        self.checked = True

    def model_name(self) -> str:
        # Ollama's OpenAI-compatible route ignores the context size and silently truncates long
        # prompts at its small default, so Ollama goes through Aider's native Ollama provider.
        prefix = "ollama_chat" if self.settings.server == "ollama" else "openai"
        return f"{prefix}/{self.settings.model}"

    def model_settings(self) -> dict:
        extra = {}
        if self.settings.temperature >= 0:
            extra["temperature"] = self.settings.temperature
        if self.settings.server == "ollama":
            extra["num_ctx"] = self.settings.context_window or OLLAMA_CONTEXT
        return extra

    def check_model(self) -> None:
        models = list_models(self.settings.base_url, os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"),
                             self.runner.remaining(5))
        if self.settings.model not in models:
            raise NightShiftError("Configured model ID is absent from the inference model list.", "inference")

    def context_window(self) -> int:
        """The loaded context, asked once per night; the configured size where the server won't say."""
        if not hasattr(self, "_context_window"):
            details = model_details(self.settings.base_url, self.settings.model,
                                    os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY"))
            window = details.get("context_window")
            self._context_window = int(window) if isinstance(window, (int, float)) and window > 0 else 0
        return self._context_window or self.settings.context_window or (
            OLLAMA_CONTEXT if self.settings.server == "ollama" else 0)

    def plan_limit_bytes(self) -> int:
        window = self.context_window()
        # At least a byte: no budget at all means every plan is too large, not that none is.
        return max(1, file_budget(self.settings.args, window, self.settings.timeout_seconds)) if window else 0

    def too_large(self, plan: Plan, worktree: Path) -> str:
        limit = self.plan_limit_bytes()
        if not limit:
            return ""
        size = 0
        for name in plan.files:
            path = safe_path(worktree, name)
            if not path.is_file() and (source := operation_source(plan, name)):
                # A file the plan's own copy or move creates arrives with its source's size. A bad
                # source path is left for the operations to report to the architect.
                try:
                    path = safe_path(worktree, source)
                except NightShiftError:
                    continue
            if path.is_file():
                size += path.stat().st_size
        if size + len(plan.instructions) <= limit:
            return ""
        return (f"The plan's {len(plan.files)} files ({size // 1024} KB) are more than {self.settings.model} can "
                f"read and write back in one attempt (about {limit // 1024} KB with {self.context_window():,} "
                f"tokens of context and {self.settings.timeout_seconds // 60} minutes).")

    def implement(self, plan: Plan, worktree: Path) -> Result:
        for name in (".env", ".aider.model.settings.yml", ".aider.model.metadata.json"):
            path = worktree / name
            if path.exists() or path.is_symlink():
                raise NightShiftError(f"Aider would automatically load {name} from the worktree.", "permission")
        if not self.checked:
            self.check(worktree)
        api_key = os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY")
        self.check_model()
        files = [str(safe_path(worktree, name)) for name in plan.files]
        with TemporaryDirectory(prefix="nightshift-aider-") as directory:
            # An explicit empty mapping: newer Aider rejects /dev/null, and this still keeps any
            # .aider.conf.yml in the repository or home directory from being loaded.
            config = Path(directory) / "aider.conf.yml"
            config.write_text("{}\n", encoding="utf-8")
            extra_args = []
            if extra := self.model_settings():
                settings = Path(directory) / "model-settings.json"
                # JSON is valid YAML, which is what Aider reads.
                settings.write_text(json.dumps([{"name": self.model_name(), "extra_params": extra}]),
                                    encoding="utf-8")
                extra_args = ["--model-settings-file", str(settings)]
            environment = {
                "OPENAI_API_KEY": api_key or "local", "HOME": directory, "XDG_CONFIG_HOME": directory,
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            }
            if os.name != "nt":
                # Any page Aider still tries to open goes to a command that does nothing.
                environment["BROWSER"] = "true"
            if self.settings.server == "ollama":
                environment["OLLAMA_API_BASE"] = server_root(self.settings.base_url)
            result = self.runner.run([
                self.settings.executable, *FIXED_ARGS, "--config", str(config), *edit_args(self.settings.args),
                *extra_args, "--model", self.model_name(),
                "--openai-api-base", self.settings.base_url, "--message",
                aider_message(worktree, plan.files, plan.instructions),
                "--", *files,
            ], worktree, self.settings.timeout_seconds, env=environment)
        if not result.ok:
            error = adapter_failure(result, "Aider")
            if error.blocks:
                error.result = result
                raise error
        return result


def operation_source(plan: Plan, name: str) -> str | None:
    """The file a plan's copy or move puts at `name`, if one does (a file, or a file in a folder)."""
    for operation in reversed(plan.operations):
        if operation.get("action") not in {"copy", "move"}:
            continue
        source, target = operation.get("from", "").strip("/"), operation.get("to", "").strip("/")
        if name == target:
            return source
        if target and name.startswith(target + "/"):
            return source + name[len(target):]
    return None
