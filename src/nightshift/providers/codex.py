import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..config import ArchitectSettings
from ..errors import NightShiftError
from ..process import Runner, adapter_failure, require_flags
from .base import Architect, ArchitectRequest, Decision
from .codex_sessions import CodexSessions, Session, thread_id, this_turn
from .contract import SCHEMA, build_prompt, continue_prompt, parse_decision, remembered, request_fields
from .codex_settings import environment as codex_environment, settings_info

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
        self.sessions = CodexSessions()

    def environment(self) -> dict[str, str]:
        return codex_environment(self.settings)

    def check(self, cwd: Path) -> None:
        args = self.settings.args
        settings_info(self.settings)
        require_flags(self.runner, self.settings.executable, cwd, [*FLAGS, *args[::2]], "exec")
        self.checked = True

    def decide(self, request: ArchitectRequest) -> Decision:
        if not request.session:
            output = self.complete(build_prompt(request, images_shown=bool(request.images)), SCHEMA, request.images)
        else:
            output = self.in_session(request)
        try:
            return parse_decision(output)
        except (TypeError, ValueError) as exc:
            raise NightShiftError("Codex returned no valid structured decision.", "protocol") from exc

    def in_session(self, request: ArchitectRequest) -> object:
        """Plan or review in the task's session: the first call carries the full briefing, later
        ones only what changed. A session that can't be resumed is replaced by a fresh one."""
        key = request.session
        spent = None
        if session := self.sessions.get(key):
            # A resumed review has the patch and the session's planning excerpts. A fresh
            # session below gets the full briefing, including the excerpts.
            followup = request
            if request.feedback.get("outcome") == "passed":
                followup = replace(request, excerpts={})
            try:
                output = self.complete(continue_prompt(session.sent, followup), SCHEMA, (), session=session)
                session.sent = remembered(session.sent, followup)
                return output
            except NightShiftError as error:
                self.sessions.end(key)
                if error.blocks:
                    raise
                spent = self.last_tokens
        session = self.sessions.start(key)
        try:
            output = self.complete(build_prompt(request, images_shown=bool(request.images)), SCHEMA,
                                   request.images, session=session)
        except NightShiftError:
            self.sessions.end(key)
            raise
        finally:
            self.last_tokens = add_tokens(spent, self.last_tokens)
        session.sent = request_fields(request)
        return output

    def end_task(self, task_id: str) -> None:
        self.sessions.end_task(task_id)

    def complete(self, prompt: str, schema: dict, images: list[tuple[str, str]] = (),
                 session: Session | None = None) -> object:
        if session is not None:
            return self.session_turn(prompt, schema, images, session, "read-only", session.directory)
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
                raise codex_failure(result)
            try:
                with output.open(encoding="utf-8") as file:
                    return json.loads(file.read(256_000))
            except (OSError, TypeError, ValueError) as exc:
                raise NightShiftError("Codex returned no valid structured answer.", "protocol") from exc

    def session_turn(self, prompt: str, schema: dict | None, images, session: Session, sandbox: str,
                     cwd: Path) -> object:
        """One turn in a kept session: a new session's first turn, or a resumed one. With a schema
        the answer is the parsed JSON; without one, the Codex result itself."""
        self.last_tokens = None
        if not self.checked:
            self.check(session.directory)
        runtime = session.directory / "runtime"
        turn = session.turns + 1
        output = session.directory / f"answer-{turn}.json"
        schema_args = []
        if schema is not None:
            schema_path = session.directory / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            schema_args = ["--output-schema", str(schema_path), "--output-last-message", str(output)]
        common = [
            "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--config", 'web_search="disabled"', "--config", 'approval_policy="never"',
            "--config", f"sqlite_home={json.dumps(str(runtime))}",
            "--config", f"log_dir={json.dumps(str(runtime))}",
            *(value for feature in DISABLED for value in ("--disable", feature)),
            "--json", *schema_args, *self.settings.args, *(f"--image={path}" for _, path in images),
        ]
        if session.thread:
            argv = [self.settings.executable, "exec", "resume", session.thread,
                    "--config", f"sandbox_mode={json.dumps(sandbox)}", *common, "-"]
        else:
            argv = [self.settings.executable, "exec", "--sandbox", sandbox, "--color", "never", *common, "-"]
        result = self.runner.run(argv, cwd, self.settings.timeout_seconds, input_text=prompt,
                                 env=self.environment())
        from ..tokens import from_codex
        self.last_tokens = this_turn(session, from_codex(result.stdout))
        session.thread = session.thread or thread_id(result.stdout)
        session.turns = turn
        if schema is None:
            return result
        if not result.ok:
            raise codex_failure(result)
        try:
            with output.open(encoding="utf-8") as file:
                return json.loads(file.read(256_000))
        except (OSError, TypeError, ValueError) as exc:
            raise NightShiftError("Codex returned no valid structured answer.", "protocol") from exc


def codex_failure(result) -> NightShiftError:
    """Why a Codex call failed; a timed-out call says how far it got, from the events it streamed."""
    failure = adapter_failure(result, "Codex")
    if result.timed_out:
        failure = NightShiftError(f"Codex timed out. {stream_trace(result.stdout)}", "timeout")
    return failure


def stream_trace(stdout: str) -> str:
    """A one-line account of a Codex --json event stream: what it did and the last thing it said."""
    counts: dict[str, int] = {}
    last = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        kind = item.get("type") or event.get("type") or "event"
        if event.get("type") in {"item.completed", "turn.completed", "turn.failed", "error"} or not item:
            counts[kind] = counts.get(kind, 0) + 1
        error = event.get("error") if isinstance(event.get("error"), dict) else {}
        text = event.get("message") or error.get("message") or item.get("text") or item.get("command") or ""
        if not text and "error" in str(event.get("type")):
            text = json.dumps(event)
        if text:
            last = f"{kind}: {' '.join(str(text).split())[:200]}"
    if not counts:
        return "It streamed nothing before the time ran out."
    done = ", ".join(f"{count} {kind}" for kind, count in counts.items())
    return f"It streamed {done}" + (f"; last {last}." if last else ".")


def add_tokens(first: dict | None, second: dict | None) -> dict | None:
    """Two calls' token counts together, for a call that had to be made twice."""
    if not first or not second:
        return second or first
    return {key: (first.get(key) or 0) + (second.get(key) or 0) for key in {*first, *second}}
