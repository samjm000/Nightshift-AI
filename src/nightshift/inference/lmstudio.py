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


def detect_loaded_model(base_url: str, api_key: str | None = None) -> str:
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
