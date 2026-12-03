import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ExecutorSettings, invalid
from ..errors import NightShiftError
from ..git_manager import safe_path
from ..inference.lmstudio import list_models, server_root
from ..process import Result, Runner, adapter_failure, require_flags
from ..providers.base import Plan
from .base import Executor

FIXED_ARGS = [
    "--no-git", "--no-auto-commits", "--no-dirty-commits", "--yes-always", "--no-auto-lint",
    "--no-auto-test", "--no-suggest-shell-commands", "--no-detect-urls", "--no-analytics",
    "--no-check-update", "--no-gui", "--no-watch-files",
    "--map-tokens", "0", "--env-file", os.devnull,
    "--input-history-file", os.devnull, "--chat-history-file", os.devnull,
]
OPTIONS = {"--edit-format", "--encoding"}
OLLAMA_CONTEXT = 16_384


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
            "--model", "--openai-api-base", "--message", *args[::2],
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
            if self.settings.server == "ollama":
                environment["OLLAMA_API_BASE"] = server_root(self.settings.base_url)
            result = self.runner.run([
                self.settings.executable, *FIXED_ARGS, "--config", str(config), *self.settings.args,
                *extra_args, "--model", self.model_name(),
                "--openai-api-base", self.settings.base_url, "--message",
                "Edit only the explicitly provided files. Do not run commands.\n" + plan.instructions,
                "--", *files,
            ], worktree, self.settings.timeout_seconds, env=environment)
        if not result.ok:
            error = adapter_failure(result, "Aider")
            if error.blocks:
                error.result = result
                raise error
        return result
