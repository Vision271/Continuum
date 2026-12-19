"""Host-independent HTTP inference clients."""

from dataclasses import dataclass, field
import json
import math
import re
from typing import Sequence
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .protocols import LLMBackend

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def validate_url(url: str) -> None:
    """Allow HTTPS or loopback HTTP without credentials, query, or fragment."""
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "\\?#" for ch in url):
        raise ValueError("inference URL contains a forbidden character")
    target = urlsplit(url)
    host = target.hostname
    if (not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?", target.netloc)
            or (target.scheme != "https" and not (target.scheme == "http" and host in _LOOPBACK))):
        raise ValueError("inference URL must be HTTPS or loopback HTTP without userinfo")
    # urlsplit checks the port format and range only on access.
    if target.port == 0:
        raise ValueError("inference URL requires a nonzero port")


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(url: str, key: str | None, payload: dict, timeout: float) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    request = Request(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers)
    if urlsplit(url).hostname in _LOOPBACK:
        opener = build_opener(_NoRedirects(), ProxyHandler({}))
    else:
        opener = build_opener(_NoRedirects())
    limit = 16 * 1024 * 1024
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("inference response exceeds size limit")
    return json.loads(raw)


def _validate_call(model: str, timeout: float) -> None:
    if not model.strip() or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("model and positive finite timeout required")


def _ordered(rows: list, size: int, field_name: str) -> list:
    result = [None] * size
    for row in rows:
        index = row["index"]
        if type(index) is not int or not 0 <= index < size or result[index] is not None:
            raise ValueError("invalid inference response index")
        result[index] = row[field_name]
    if any(item is None for item in result):
        raise ValueError("incomplete inference response")
    return result


@dataclass(frozen=True)
class OpenAIEmbedder:
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    revision: str = "1"
    timeout: float = 1.5

    def __post_init__(self) -> None:
        validate_url(self.base_url)
        _validate_call(self.model, self.timeout)

    @property
    def space(self) -> str:
        return json.dumps((self.base_url.rstrip("/"), self.model, self.revision), separators=(",", ":"))

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        response = _post(self.base_url.rstrip("/") + "/embeddings", self.api_key,
                         {"model": self.model, "input": list(texts)}, self.timeout)
        return _ordered(response["data"], len(texts), "embedding")


@dataclass(frozen=True)
class HTTPReranker:
    endpoint: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    timeout: float = 0.8

    def __post_init__(self) -> None:
        validate_url(self.endpoint)
        _validate_call(self.model, self.timeout)

    def score(self, query: str, documents: Sequence[str]) -> Sequence[float]:
        response = _post(self.endpoint, self.api_key, {
            "model": self.model, "query": query, "documents": list(documents), "top_n": len(documents),
        }, self.timeout)
        return _ordered(response["results"], len(documents), "relevance_score")


@dataclass(frozen=True)
class OpenAILLMBackend(LLMBackend):
    base_url: str
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        validate_url(self.base_url)

    def complete(self, prompt: str, *, model: str, effort: str | None = None,
                 timeout: float = 60.0) -> str:
        _validate_call(model, timeout)
        payload = {"model": model, "messages": [{"role": "user", "content": prompt}]}
        if effort is not None:
            payload["reasoning_effort"] = effort
        response = _post(self.base_url.rstrip("/") + "/chat/completions", self.api_key, payload, timeout)
        try:
            text = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ValueError("inference response does not contain a completion") from exc
        if not isinstance(text, str):
            raise ValueError("inference completion must be text")
        return text
