"""NightShift's own editor for the local model: one request to the inference server for the plan's
edits as structured search-and-replace blocks, applied by NightShift with the same code as an open
architect's takeover edits. No Aider: nothing to install, no re-ask loop spending the attempt's time
when a block doesn't match (the architect hears why and plans again), and edits that slip on
whitespace still apply."""
import json
import os
import re
import time
from dataclasses import replace
from pathlib import Path

from ..errors import NightShiftError
from ..git_manager import safe_path
from ..inference.lmstudio import request_json, server_root
from ..process import Result
from ..providers.base import Plan
from .aider import AiderExecutor, tab_indented
from .architect import EDIT_RETRIES, EDIT_SCHEMA, EditRounds, problem_report, with_files

SYSTEM = (
    "You are a careful code editor. You change files exactly as the instructions say, and nothing else. "
    "You answer only with JSON in the format asked for."
)
EDIT_RULES = (
    "Return the change as edits. Each edit names one of the files above in path, a search text copied "
    "exactly from that file, and the text to put in its place in replace. Keep each search short: two to "
    "six whole lines that appear only once in the file, copied character for character, never a whole "
    "function or docstring; make several small edits rather than one large one. Edits to the same file "
    "apply in order. To create a new file, or to rewrite a short file completely, give an empty search "
    "and the whole content as replace. Don't edit files that aren't listed, and don't run commands. Put "
    "one short sentence describing the change in summary. If nothing needs changing, return no edits and "
    "say why in summary."
)


def edit_prompt(plan: Plan, worktree: Path) -> str:
    tabbed = [name for name in plan.files if tab_indented(worktree / name)]
    lines = ["Files you may edit:", *(f"- {name}" for name in plan.files), "", "What to do:",
             plan.instructions.strip()]
    if tabbed:
        lines += ["", f"Indent with tab characters, never spaces, in: {', '.join(tabbed)}. "
                      "Copy the existing indentation exactly."]
    lines += ["", EDIT_RULES]
    # No reference files: the local model's context holds the plan's files and little more.
    return with_files("\n".join(lines), plan, worktree, "Here are the files as they are now.", references=False)


def parse_answer(text: str) -> dict | None:
    """The JSON object in the model's reply, also when it wraps it in a code fence or prose."""
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1] if "{" in text else ""):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


class LocalEditor(AiderExecutor):
    """The local model's editor. It keeps the Aider executor's model checks and plan-size budget;
    only how an attempt is carried out differs."""

    def check(self, worktree: Path):
        self.checked = True

    def ask(self, prompt: str, deadline: float | None = None) -> tuple[str, int, int]:
        """The model's reply text and the tokens sent and received, within the attempt's time. A
        server that answers 'unavailable' several requests running is down: that stops the night."""
        try:
            answer = self.request(prompt, deadline)
        except NightShiftError as error:
            if code := re.search(r"returned http (50[234])\b", str(error).lower()):
                self.unavailable = getattr(self, "unavailable", 0) + 1
                if self.unavailable >= UNAVAILABLE_IN_ROW:
                    raise NightShiftError(f"The local model's server answered {self.unavailable} requests in a "
                                          f"row with 'unavailable' ({code.group(1)}), so it is down.",
                                          "inference") from error
            raise
        self.unavailable = 0
        return answer

    def request(self, prompt: str, deadline: float | None = None) -> tuple[str, int, int]:
        api_key = os.environ.get("NIGHTSHIFT_INFERENCE_API_KEY")
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]
        timeout = self.runner.remaining(self.settings.timeout_seconds)
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise NightShiftError("The local model's attempt timed out.", "inference")
        if self.settings.server == "ollama":
            # Ollama's OpenAI route ignores the context size and cuts long prompts at its small default.
            options = {"num_ctx": self.settings.context_window or 16_384}
            if self.settings.temperature >= 0:
                options["temperature"] = self.settings.temperature
            response = request_json(server_root(self.settings.base_url) + "/api/chat", api_key, timeout, {
                "model": self.settings.model, "messages": messages, "stream": False,
                "format": EDIT_SCHEMA, "options": options,
            })
            if not isinstance(response, dict):
                raise NightShiftError("The local model returned no answer.", "inference")
            text = ((response.get("message") or {}).get("content")) or ""
            return text, int(response.get("prompt_eval_count") or 0), int(response.get("eval_count") or 0)
        payload = {
            "model": self.settings.model, "messages": messages, "stream": False,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "edits", "strict": True, "schema": EDIT_SCHEMA}},
        }
        if self.settings.temperature >= 0:
            payload["temperature"] = self.settings.temperature
        response = request_json(self.settings.base_url.rstrip("/") + "/chat/completions", api_key, timeout, payload)
        try:
            text = response["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise NightShiftError("The local model returned no answer.", "inference") from exc
        usage = response.get("usage") or {} if isinstance(response, dict) else {}
        return text, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)

    def implement(self, plan: Plan, worktree: Path) -> Result:
        for name in plan.files:
            safe_path(worktree, name)
        self.check_model()
        argv = ["nightshift", "local edit", self.settings.model]
        started = time.monotonic()
        # One time limit for the attempt, retries included; a repair pass in the same attempt shares it.
        deadline = getattr(self, "deadline", None) or started + self.settings.timeout_seconds
        try:
            text, sent, received = self.ask(edit_prompt(plan, worktree), deadline)
        except NightShiftError as error:
            if not attempt_failure(error):
                raise
            return Result(argv, 1, "", failure_text(error), "timed out" in str(error).lower(),
                          time.monotonic() - started)
        seconds = time.monotonic() - started
        # In Aider's words, so the night's token and speed figures read it as before.
        tokens = f"\nTokens: {sent} sent, {received} received."
        answer = parse_answer(text)
        edits = answer.get("edits") if answer else None
        if not isinstance(edits, list) or not all(isinstance(edit, dict) for edit in edits):
            return Result(argv, 1, tokens.strip(), "The local model's reply wasn't the edits asked for:\n"
                          + text[-1500:], False, seconds)
        summary = str(answer.get("summary", "")).strip()
        if not edits:
            return Result(argv, 0, (summary or "The local model made no edits.") + tokens, "", False, seconds)
        rounds = EditRounds(plan, worktree, getattr(self, "applied", None))
        rounds.apply(edits)
        timed_out = False
        for _ in range(EDIT_RETRIES if rounds.problems else 0):
            # Each request stands alone, so the retry carries the task and the edits that missed.
            prompt = with_files(rounds.retry(plan.instructions) + "\n\n" + EDIT_RULES,
                                replace(plan, files=rounds.files), worktree,
                                "Here are those files as they are now.", references=False)
            try:
                text, more_sent, more_received = self.ask(prompt, deadline)
            except NightShiftError as error:
                if not attempt_failure(error):
                    raise
                timed_out = "timed out" in str(error).lower()
                break
            sent, received = sent + more_sent, received + more_received
            answer = parse_answer(text)
            edits = answer.get("edits") if answer else None
            if not edits or not isinstance(edits, list) or not all(isinstance(edit, dict) for edit in edits):
                break
            rounds.apply(edits)
            if not rounds.problems:
                break
        seconds = time.monotonic() - started
        tokens = f"\nTokens: {sent} sent, {received} received."
        if rounds.problems:
            return Result(argv, 1, summary + tokens, problem_report(rounds.problems), timed_out, seconds)
        note = ("\n" + "\n".join(rounds.skipped)) if rounds.skipped else ""
        return Result(argv, 0, summary + note + tokens, "", False, seconds)


# HTTP errors about one request (too long for the context, out of memory on it) or a passing state
# (a model still loading, all slots busy, a gateway timing out): the next attempt may well succeed.
# Others (a missing model, a refused key) would fail every attempt, so they stop the night.
PER_REQUEST_CODES = {400, 413, 422, 500, 502, 503, 504}


# Server-unavailable answers in a row after which the server is taken to be down, not busy.
UNAVAILABLE_IN_ROW = 3


def attempt_failure(error: NightShiftError) -> bool:
    """A local-model error that fails only this attempt: the attempt's time ran out, or the server
    refused this one request (a prompt past the loaded context, an out-of-memory 500). A server
    that's down, refuses the key or has no such model stops the night, as no attempt can succeed."""
    message = str(error).lower()
    code = re.search(r"returned http (\d+)", message)
    return "timed out" in message or (error.kind == "inference" and code is not None
                                      and int(code.group(1)) in PER_REQUEST_CODES)


def failure_text(error: NightShiftError) -> str:
    if "timed out" in str(error).lower():
        return "The local model didn't answer within the attempt's time."
    return f"The local model's server refused this request: {error}"


def local_executor(settings, runner) -> AiderExecutor:
    """The local model's executor as the settings choose: NightShift's own editor, or Aider."""
    return AiderExecutor(settings, runner) if settings.editor == "aider" else LocalEditor(settings, runner)
