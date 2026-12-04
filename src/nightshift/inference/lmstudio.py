import json
import os
import shutil
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..errors import NightShiftError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP_KINDS = {401: "authentication", 403: "permission", 429: "rate_limit"}
# (host, port) -> whether this process can open a TCP connection there itself.
_DIRECT: dict[tuple[str, int], bool] = {}


def windows_curl() -> str | None:
    """Windows' curl.exe when running in WSL, whose NAT network often can't reach the LAN or Windows' localhost."""
    if not os.environ.get("WSL_DISTRO_NAME"):
        return None
    found = shutil.which("curl.exe")
    fallback = Path("/mnt/c/Windows/System32/curl.exe")
    return found or (str(fallback) if fallback.is_file() else None)


def route_through_windows(url: str) -> str | None:
    """curl.exe to use when WSL can't connect to the endpoint directly but Windows may; None to go direct."""
    curl = windows_curl()
    parts = urlsplit(url)
    if not curl or not parts.hostname:
        return None
    key = (parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    if key not in _DIRECT:
        try:
            socket.create_connection(key, 1.5).close()
            _DIRECT[key] = True
        except OSError:
            _DIRECT[key] = False
    return None if _DIRECT[key] else curl


class CurlResponse:
    """A streamed HTTP response read from Windows curl.exe, for endpoints only Windows can reach."""

    def __init__(self, curl: str, url: str, data: bytes | None, headers: dict, timeout: float):
        self._header_file = None
        command = [curl, "--silent", "--show-error", "--no-buffer", "--noproxy", "*", "--connect-timeout", "8",
                   "--max-time", str(int(timeout)), "--write-out", "%{stderr}NIGHTSHIFT_HTTP %{http_code}"]
        for name, value in headers.items():
            if name == "Authorization":
                # Keep the key out of the process list: Windows reads it from a private file.
                handle, path = tempfile.mkstemp(prefix="nightshift-")
                with os.fdopen(handle, "w") as file:
                    file.write(f"{name}: {value}\n")
                self._header_file = path
                command += ["--header", "@" + self._windows_path(path)]
            else:
                command += ["--header", f"{name}: {value}"]
        if data is not None:
            command += ["--data-binary", "@-"]
        self._process = subprocess.Popen(command + [url], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
        self._process.stdin.write(data or b"")
        self._process.stdin.close()

    @staticmethod
    def _windows_path(path: str) -> str:
        try:
            return subprocess.run(["wslpath", "-w", path], capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return path

    def __iter__(self):
        return iter(self._process.stdout)

    def read(self, limit: int = -1) -> bytes:
        return self._process.stdout.read(limit)

    def close(self) -> None:
        """Wait for curl and raise if the request failed."""
        process = self._process
        try:
            process.stdout.read()
            error = process.stderr.read().decode("utf-8", "replace")
            process.wait(timeout=10)
        finally:
            if self._header_file:
                Path(self._header_file).unlink(missing_ok=True)
        message, _, status = error.rpartition("NIGHTSHIFT_HTTP ")
        code = int(status) if status.strip().isdigit() else 0
        if code >= 400:
            raise NightShiftError(f"Inference endpoint returned HTTP {code}.", HTTP_KINDS.get(code, "inference"))
        if process.returncode or not code:
            raise NightShiftError(f"Inference endpoint unavailable (via Windows): {message.strip() or 'no response'}",
                                  "inference")


@contextmanager
def open_endpoint(url: str, data: bytes | None, headers: dict, timeout: float):
    """Yield a response to iterate or read: directly, or through Windows when only Windows can reach it."""
    curl = route_through_windows(url)
    if curl:
        try:
            response = CurlResponse(curl, url, data, headers, timeout)
        except OSError as exc:
            raise NightShiftError(f"Could not run Windows curl: {exc}", "inference") from exc
        try:
            yield response
        except BaseException:
            response._process.kill()
            response._process.wait()
            raise
        response.close()
        return
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(Request(url, data=data, headers=headers), timeout=timeout) as response:
            yield response
    except HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read(100_000)).get("error", "")
            detail = detail.get("message", "") if isinstance(detail, dict) else str(detail)
        except (OSError, ValueError, AttributeError):
            pass
        raise NightShiftError(f"Inference endpoint returned HTTP {exc.code}. {detail}".strip(),
                              HTTP_KINDS.get(exc.code, "inference")) from exc
    except (OSError, URLError) as exc:
        raise NightShiftError(f"Inference endpoint unavailable or invalid: {exc}", "inference") from exc


def request_json(url: str, api_key: str | None, timeout: float, payload: dict | None = None):
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    with open_endpoint(url, data, headers, timeout) as response:
        body = response.read(1_000_000)
    try:
        return json.loads(body)
    except ValueError as exc:
        raise NightShiftError(f"Inference endpoint returned invalid JSON: {exc}", "inference") from exc


def list_models(base_url: str, api_key: str | None = None, timeout: float = 5) -> list[str]:
    data = request_json(base_url.rstrip("/") + "/models", api_key, timeout)
    models = data.get("data") if isinstance(data, dict) else None
    if not isinstance(models, list):
        raise NightShiftError("Inference endpoint returned an invalid model list.", "inference")
    return [item["id"] for item in models if isinstance(item, dict) and isinstance(item.get("id"), str)]


LOCAL_SERVERS = {"lmstudio": "http://127.0.0.1:1234/v1", "ollama": "http://127.0.0.1:11434/v1"}


def server_root(base_url: str) -> str:
    url = urlsplit(base_url)
    return f"{url.scheme}://{url.netloc}"


def server_kind(base_url: str, api_key: str | None = None) -> str:
    """lmstudio, ollama, or openai (any other OpenAI-compatible server)."""
    probes = (("lmstudio", "/api/v1/models", "models"), ("ollama", "/api/version", "version"),
              ("lmstudio", "/api/v0/models", "data"))
    for kind, path, key in probes:
        try:
            data = request_json(server_root(base_url) + path, api_key, 3)
        except NightShiftError:
            continue
        if isinstance(data, dict) and key in data:
            return kind
    return "openai"


def discover(api_key: str | None = None) -> list[str]:
    """Local inference servers answering on their usual ports, LM Studio first."""
    found = []
    for url in LOCAL_SERVERS.values():
        try:
            list_models(url, api_key, 2)
            found.append(url)
        except NightShiftError:
            continue
    return found


def detect_loaded_model(base_url: str, api_key: str | None = None) -> str:
    """The one chat model loaded in LM Studio or Ollama (or the only model another server offers)."""
    kind = server_kind(base_url, api_key)
    if kind == "ollama":
        data = request_json(server_root(base_url) + "/api/ps", api_key, 5)
        loaded = {item["name"] for item in (data.get("models") or []) if isinstance(item, dict)
                  and isinstance(item.get("name"), str)} if isinstance(data, dict) else set()
        if not loaded:
            # Ollama loads a model on first use: accept the only one installed.
            loaded = set(list_models(base_url, api_key))
        if len(loaded) != 1:
            raise NightShiftError("Ollama has several models. Run the one you want once (ollama run MODEL), "
                                  "then try again.", "inference")
        return loaded.pop()
    if kind == "openai":
        models = list_models(base_url, api_key)
        if len(models) != 1:
            raise NightShiftError("This server offers several models; enter the model ID to use.", "inference")
        return models[0]
    return detect_lmstudio_model(base_url, api_key)


def model_details(base_url: str, model: str, api_key: str | None = None) -> dict:
    """Quantisation, context window and architecture where the server reports them; None otherwise."""
    details = {"server": None, "quantization": None, "context_window": None, "architecture": None,
               "parameters": None}
    try:
        kind = server_kind(base_url, api_key)
        details["server"] = {"lmstudio": "LM Studio", "ollama": "Ollama"}.get(kind, "OpenAI-compatible")
        if kind == "lmstudio":
            data = request_json(f"{server_root(base_url)}/api/v0/models/{model}", api_key, 5)
            details.update(quantization=data.get("quantization"), architecture=data.get("arch"),
                           context_window=data.get("loaded_context_length") or data.get("max_context_length"))
        elif kind == "ollama":
            data = request_json(server_root(base_url) + "/api/show", api_key, 5, {"model": model})
            info = data.get("details") or {}
            context = next((value for key, value in (data.get("model_info") or {}).items()
                            if key.endswith(".context_length")), None)
            details.update(quantization=info.get("quantization_level"), architecture=info.get("family"),
                           parameters=info.get("parameter_size"), context_window=context)
    except (NightShiftError, AttributeError, TypeError):
        pass
    return {key: value if isinstance(value, (str, int, float)) or value is None else str(value)
            for key, value in details.items()}


def detect_lmstudio_model(base_url: str, api_key: str | None = None) -> str:
    url = urlsplit(base_url)
    data = request_json(f"{url.scheme}://{url.netloc}/api/v1/models", api_key, 5)
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        raise NightShiftError("LM Studio returned an invalid list of loaded models.", "inference")
    loaded = set()
    for model in models:
        if not isinstance(model, dict) or model.get("type") != "llm":
            continue
        instances = model.get("loaded_instances")
        if not isinstance(instances, list):
            continue
        loaded.update(instance["id"] for instance in instances
                      if isinstance(instance, dict) and isinstance(instance.get("id"), str) and instance["id"])
    if len(loaded) != 1:
        raise NightShiftError("Load one chat model in LM Studio, then try autodetect again.", "inference")
    return loaded.pop()


def test_model(base_url: str, model: str, api_key: str | None = None) -> None:
    response = request_json(base_url.rstrip("/") + "/chat/completions", api_key, 30, {
        "model": model, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 24,
    })
    try:
        message = response["choices"][0]["message"]
        if not isinstance(message.get("content"), str) and not isinstance(message.get("reasoning_content"), str):
            raise ValueError
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise NightShiftError("The loaded model did not return a chat response.", "inference") from exc


@dataclass
class ChatResult:
    """One streamed chat reply and how fast it arrived."""
    model: str
    reply: str
    reasoning: str
    prompt_tokens: int | None
    completion_tokens: int
    counted_by: str  # "server" when the endpoint reported usage, else "chunks" (about one token each)
    first_token_seconds: float | None
    last_token_seconds: float | None
    total_seconds: float

    @property
    def tokens_per_second(self) -> float | None:
        """Decode speed: tokens after the first, over the time from first to last. None when too short to time."""
        if self.first_token_seconds is None or self.last_token_seconds is None:
            return None
        span = self.last_token_seconds - self.first_token_seconds
        if self.completion_tokens < MIN_TIMED_TOKENS or span < 0.05:
            return None
        return (self.completion_tokens - 1) / span

    def as_dict(self) -> dict:
        speed = self.tokens_per_second
        return {**asdict(self), "tokens_per_second": None if speed is None else round(speed, 2),
                "first_token_seconds": None if self.first_token_seconds is None
                else round(self.first_token_seconds, 3),
                "total_seconds": round(self.total_seconds, 3)}


MIN_TIMED_TOKENS = 10
PROBE_PROMPT = ("Write a short Python function that checks whether a string is a palindrome, "
                "ignoring case and punctuation, then explain it in two sentences.")


def stream_chat(base_url: str, model: str, messages: list[dict], api_key: str | None = None,
                max_tokens: int = 256, timeout: float = 120, on_text: Callable[[str], None] | None = None,
                clock: Callable[[], float] = perf_counter) -> ChatResult:
    """Send one streamed chat request and time it: time to first token and tokens per second."""
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True,
               "stream_options": {"include_usage": True}}
    url = base_url.rstrip("/") + "/chat/completions"
    reply, reasoning, chunks, usage, first, last = [], [], 0, None, None, None
    started = clock()
    try:
        with open_endpoint(url, json.dumps(payload).encode("utf-8"), headers, timeout) as response:
            received = 0
            for raw in response:
                received += len(raw)
                if received > 20_000_000:
                    raise NightShiftError("The model's reply was too large.", "inference")
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                if not isinstance(event, dict):
                    continue
                if isinstance(event.get("error"), (dict, str)):
                    error = event["error"]
                    message = error.get("message") if isinstance(error, dict) else error
                    raise NightShiftError(f"The model returned an error: {message}", "inference")
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                for choice in event.get("choices") or []:
                    delta = (choice.get("delta") if isinstance(choice, dict) else None) or {}
                    if not isinstance(delta, dict):
                        continue
                    text = delta.get("content") if isinstance(delta.get("content"), str) else ""
                    thought = next((delta[key] for key in ("reasoning_content", "reasoning")
                                    if isinstance(delta.get(key), str)), "")
                    if not text and not thought:
                        continue
                    last = clock() - started
                    if first is None:
                        first = last
                    chunks += 1
                    reply.append(text)
                    reasoning.append(thought)
                    if on_text and text:
                        on_text(text)
    except ValueError as exc:
        raise NightShiftError(f"The model's stream was not valid JSON: {exc}", "inference") from exc
    total = clock() - started
    if first is None:
        raise NightShiftError("The model did not stream any reply.", "inference")
    completion = usage.get("completion_tokens") if usage else None
    prompt = usage.get("prompt_tokens") if usage else None
    counted = isinstance(completion, int) and completion > 0
    return ChatResult(model=model, reply="".join(reply), reasoning="".join(reasoning),
                      prompt_tokens=prompt if isinstance(prompt, int) else None,
                      completion_tokens=completion if counted else chunks,
                      counted_by="server" if counted else "chunks",
                      first_token_seconds=first, last_token_seconds=last, total_seconds=total)
