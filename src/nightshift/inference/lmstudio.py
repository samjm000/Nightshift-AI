import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..errors import NightShiftError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(url: str, api_key: str | None, timeout: float, payload: dict | None = None):
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = Request(url, data=data, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(1_000_000))
    except HTTPError as exc:
        kind = {401: "authentication", 403: "permission", 429: "rate_limit"}.get(exc.code, "inference")
        raise NightShiftError(f"Inference endpoint returned HTTP {exc.code}.", kind) from exc
    except (OSError, URLError, ValueError) as exc:
        raise NightShiftError(f"Inference endpoint unavailable or invalid: {exc}", "inference") from exc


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
