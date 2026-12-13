"""Provider-agnostic LLM client with disk cache, retries and a usage ledger.

Canonical message format (provider adapters translate it):

    {"role": "system",    "content": "..."}
    {"role": "user",      "content": "..." | [{"type": "text", "text": "..."},
                                              {"type": "image", "path": "dataset/media/x.jpg"}
                                              | {"type": "image", "media_type": "image/jpeg", "data": "<base64>"}]}
    {"role": "assistant", "content": "..." | None,
                          "tool_calls": [{"id": "...", "name": "...", "arguments": {...}}]}
    {"role": "tool",      "tool_call_id": "...", "content": "..."}

Tools: [{"name": "...", "description": "...", "input_schema": {<JSON schema>}}]

Model spec: "<provider>:<model>", e.g. "anthropic:<model-id>" or "openai:<model-id>".
Without a prefix the provider comes from LLM_PROVIDER.

Cache key = sha256(canonical JSON of {"model", "messages", "tools"}), with image paths
resolved to their bytes first so the key follows file content.

Temperature: the client targets temperature 0. OpenAI-style providers receive
``temperature=0``. Anthropic's API (version 2026-10-21, Claude 4.7+) rejects any
sampling parameter and the 2.x SDK no longer accepts it, so it is omitted there.
LLM_SEND_TEMPERATURE=auto|always|never overrides this. Reproducibility of a run comes
from the disk cache: a replay (LLM_CACHE_MODE=readonly) returns identical responses.

Every call (hit or miss) appends one JSON line to the ledger:
    ts, run_id, case_id, step, provider, model, input_tokens, output_tokens, cached,
    cache_key, attempts, latency_ms, stop_reason
On a cache hit the token counts of the original call are recorded with cached=true,
so the usage report can show both total and billed tokens.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import random
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = CODE_DIR.parent

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
RETRYABLE_NAMES = ("ratelimit", "timeout", "connection", "overloaded", "internalserver",
                   "serviceunavailable", "apiconnection")


# ----------------------------------------------------------------- config
def load_env_file(*paths: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Never overrides variables already set."""
    for p in paths:
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


load_env_file(CODE_DIR / ".env", REPO_DIR / ".env")


def _env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name)
    if not v:
        return default
    p = Path(v)
    return p if p.is_absolute() else (REPO_DIR / p)


class CacheMiss(RuntimeError):
    """Raised in readonly cache mode when a request has no cached response."""


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[dict] = field(default_factory=list)  # [{"id", "name", "arguments": dict}]
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    provider: str = ""
    model: str = ""
    cached: bool = False
    cache_key: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("cached")
        d.pop("cache_key")
        return d

    def as_message(self) -> dict:
        """Assistant message to append to the conversation for the next turn."""
        msg: dict[str, Any] = {"role": "assistant", "content": self.text or None}
        if self.tool_calls:
            msg["tool_calls"] = self.tool_calls
        return msg


# --------------------------------------------------------------- helpers
def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _resolve_image(part: dict) -> dict:
    if part.get("data"):
        return {"type": "image", "media_type": part.get("media_type") or "image/jpeg", "data": part["data"]}
    path = Path(part["path"])
    if not path.is_absolute():
        for base in (REPO_DIR, REPO_DIR / "dataset", CODE_DIR):
            if (base / path).is_file():
                path = base / path
                break
    if not path.is_file():
        raise FileNotFoundError(f"image not found: {part['path']}")
    media = part.get("media_type") or mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return {"type": "image", "media_type": media, "data": base64.b64encode(path.read_bytes()).decode("ascii")}


def normalize_messages(messages: list[dict]) -> list[dict]:
    """Validate roles and resolve image paths to base64 so caching follows content."""
    out = []
    for m in messages:
        role = m.get("role")
        if role not in ("system", "user", "assistant", "tool"):
            raise ValueError(f"unsupported role {role!r}")
        m = dict(m)
        if isinstance(m.get("content"), list):
            parts = []
            for p in m["content"]:
                if isinstance(p, str):
                    parts.append({"type": "text", "text": p})
                elif p.get("type") == "image":
                    parts.append(_resolve_image(p))
                elif p.get("type") == "text":
                    parts.append({"type": "text", "text": p["text"]})
                else:
                    raise ValueError(f"unsupported content part {p.get('type')!r}")
            m["content"] = parts
        if role == "tool" and not m.get("tool_call_id"):
            raise ValueError("tool message needs tool_call_id")
        out.append(m)
    return out


def cache_key(model: str, messages: list[dict], tools: list[dict] | None) -> str:
    return hashlib.sha256(_canonical({"model": model, "messages": messages, "tools": tools or []})
                          .encode("utf-8")).hexdigest()


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status in RETRYABLE_STATUS
    name = type(exc).__name__.lower()
    return any(n in name for n in RETRYABLE_NAMES) or isinstance(exc, (TimeoutError, ConnectionError))


def _retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None)
    try:
        v = headers.get("retry-after") if headers else None
        return float(v) if v else None
    except (TypeError, ValueError):
        return None


def _text_of(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(p["text"] for p in content if p.get("type") == "text")


# -------------------------------------------------------------- providers
TEMPERATURE = 0


def _temperature_for(provider: "Provider") -> int | None:
    mode = os.environ.get("LLM_SEND_TEMPERATURE", "auto").lower()
    if mode == "always":
        return TEMPERATURE
    if mode == "never":
        return None
    return TEMPERATURE if provider.accepts_temperature else None


class Provider:
    name = "base"
    accepts_temperature = True

    def complete(self, model: str, messages: list[dict], tools: list[dict] | None,
                 max_tokens: int, timeout: float, temperature: int | None) -> LLMResponse:
        raise NotImplementedError


class AnthropicProvider(Provider):
    name = "anthropic"
    accepts_temperature = False  # rejected by API version 2026-10-21 / Claude 4.7+

    def __init__(self):
        self._client = None

    def _sdk(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise LLMError("pip install anthropic (see code/requirements.txt)") from exc
            self._client = anthropic.Anthropic(max_retries=0)  # retries are handled here
        return self._client

    @staticmethod
    def build_request(model, messages, tools, max_tokens, temperature=None) -> dict:
        system = "\n\n".join(_text_of(m["content"]) for m in messages if m["role"] == "system")
        conv: list[dict] = []

        def push(role, blocks):
            if conv and conv[-1]["role"] == role:
                conv[-1]["content"].extend(blocks)
            else:
                conv.append({"role": role, "content": list(blocks)})

        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "tool":
                push("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"],
                               "content": _text_of(m["content"]),
                               **({"is_error": True} if m.get("is_error") else {})}])
                continue
            blocks = []
            c = m.get("content")
            if isinstance(c, str) and c:
                blocks.append({"type": "text", "text": c})
            elif isinstance(c, list):
                for p in c:
                    if p["type"] == "text":
                        blocks.append({"type": "text", "text": p["text"]})
                    else:
                        blocks.append({"type": "image", "source": {"type": "base64",
                                       "media_type": p["media_type"], "data": p["data"]}})
            for tc in m.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["arguments"]})
            push(m["role"], blocks)
        req = {"model": model, "max_tokens": max_tokens, "messages": conv}
        if temperature is not None:  # only when forced via LLM_SEND_TEMPERATURE=always
            req["extra_body"] = {"temperature": temperature}
        if system:
            req["system"] = system
        if tools:
            req["tools"] = [{"name": t["name"], "description": t.get("description", ""),
                             "input_schema": t["input_schema"]} for t in tools]
        return req

    @staticmethod
    def parse_response(resp, model) -> LLMResponse:
        text, calls = [], []
        for b in resp.content:
            if b.type == "text":
                text.append(b.text)
            elif b.type == "tool_use":
                calls.append({"id": b.id, "name": b.name, "arguments": b.input})
        return LLMResponse(text="".join(text), tool_calls=calls, stop_reason=resp.stop_reason,
                           input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens,
                           provider="anthropic", model=getattr(resp, "model", model) or model)

    def complete(self, model, messages, tools, max_tokens, timeout, temperature):
        req = self.build_request(model, messages, tools, max_tokens, temperature)
        resp = self._sdk().messages.create(**req, timeout=timeout)
        return self.parse_response(resp, model)


class OpenAIProvider(Provider):
    """OpenAI Chat Completions; also any OpenAI-compatible endpoint via OPENAI_BASE_URL."""
    name = "openai"

    def __init__(self):
        self._client = None

    def _sdk(self):
        if self._client is None:
            try:
                import openai
            except ImportError as exc:
                raise LLMError("pip install openai (see code/requirements.txt)") from exc
            self._client = openai.OpenAI(max_retries=0, base_url=os.environ.get("OPENAI_BASE_URL") or None)
        return self._client

    @staticmethod
    def build_request(model, messages, tools, max_tokens, temperature=TEMPERATURE) -> dict:
        conv = []
        for m in messages:
            if m["role"] == "tool":
                conv.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": _text_of(m["content"])})
                continue
            c = m.get("content")
            if isinstance(c, list):
                c = [{"type": "text", "text": p["text"]} if p["type"] == "text" else
                     {"type": "image_url", "image_url": {"url": f"data:{p['media_type']};base64,{p['data']}"}}
                     for p in c]
            msg: dict[str, Any] = {"role": m["role"], "content": c}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"id": tc["id"], "type": "function",
                                      "function": {"name": tc["name"], "arguments": _canonical(tc["arguments"])}}
                                     for tc in m["tool_calls"]]
            conv.append(msg)
        # max_completion_tokens supersedes the deprecated max_tokens in openai>=1.x
        req = {"model": model, "max_completion_tokens": max_tokens, "messages": conv}
        if temperature is not None:
            req["temperature"] = temperature
        if tools:
            req["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                              "parameters": t["input_schema"]}} for t in tools]
        return req

    @staticmethod
    def parse_response(resp, model) -> LLMResponse:
        ch = resp.choices[0]
        calls = []
        for tc in ch.message.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": tc.function.arguments}
            calls.append({"id": tc.id, "name": tc.function.name, "arguments": args})
        u = resp.usage
        return LLMResponse(text=ch.message.content or "", tool_calls=calls, stop_reason=ch.finish_reason,
                           input_tokens=getattr(u, "prompt_tokens", 0) or 0,
                           output_tokens=getattr(u, "completion_tokens", 0) or 0,
                           provider="openai", model=getattr(resp, "model", model) or model)

    def complete(self, model, messages, tools, max_tokens, timeout, temperature):
        req = self.build_request(model, messages, tools, max_tokens, temperature)
        resp = self._sdk().chat.completions.create(**req, timeout=timeout)
        return self.parse_response(resp, model)


PROVIDERS: dict[str, Callable[[], Provider]] = {
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
}


def register_provider(name: str, factory: Callable[[], Provider]) -> None:
    PROVIDERS[name] = factory


def split_model(spec: str) -> tuple[str, str]:
    if ":" in spec:
        provider, model = spec.split(":", 1)
    else:
        provider, model = os.environ.get("LLM_PROVIDER", ""), spec
    if provider not in PROVIDERS:
        raise LLMError(f"unknown provider {provider!r} for model {spec!r}; known: {sorted(PROVIDERS)}")
    return provider, model


# ------------------------------------------------------------------ client
class LLMClient:
    """Thread-safe client. One instance per run; ``run_id`` tags every ledger line."""

    def __init__(self, model: str | None = None, *, run_id: str | None = None,
                 cache_dir: Path | None = None, ledger_path: Path | None = None,
                 cache_mode: str | None = None, max_retries: int | None = None,
                 timeout: float | None = None, max_tokens: int | None = None):
        self.model = model or os.environ.get("LLM_MODEL") or ""
        self.run_id = run_id or os.environ.get("LLM_RUN_ID") or \
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
        self.cache_dir = cache_dir or _env_path("LLM_CACHE_DIR", CODE_DIR / ".cache" / "llm")
        self.ledger_path = ledger_path or _env_path("LLM_LEDGER_PATH", CODE_DIR / "runs" / "usage_ledger.jsonl")
        self.cache_mode = (cache_mode or os.environ.get("LLM_CACHE_MODE") or "readwrite").lower()
        if self.cache_mode not in ("readwrite", "readonly", "off"):
            raise ValueError("cache_mode must be readwrite, readonly or off")
        self.max_retries = int(max_retries if max_retries is not None else os.environ.get("LLM_MAX_RETRIES", 5))
        self.timeout = float(timeout if timeout is not None else os.environ.get("LLM_TIMEOUT_S", 120))
        self.max_tokens = int(max_tokens if max_tokens is not None else os.environ.get("LLM_MAX_TOKENS", 4096))
        self._providers: dict[str, Provider] = {}
        self._lock = threading.Lock()

    # -------------------------------------------------------------- cache
    def _cache_file(self, key: str) -> Path:
        return self.cache_dir / key[:2] / f"{key}.json"

    def _cache_get(self, key: str) -> LLMResponse | None:
        if self.cache_mode == "off":
            return None
        p = self._cache_file(key)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None  # corrupt entry: treat as a miss and overwrite
        if data.get("key") != key:
            return None
        return LLMResponse(**data["response"], cached=True, cache_key=key)

    def _cache_put(self, key: str, resp: LLMResponse, meta: dict) -> None:
        if self.cache_mode != "readwrite":
            return
        p = self._cache_file(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_text(_canonical({"key": key, "created": _now(), "meta": meta, "response": resp.to_dict()}),
                       encoding="utf-8")
        os.replace(tmp, p)  # atomic; concurrent writers of the same key are harmless

    # ------------------------------------------------------------- ledger
    def _ledger(self, rec: dict) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock, open(self.ledger_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)

    # --------------------------------------------------------------- call
    def _provider(self, name: str) -> Provider:
        if name not in self._providers:
            self._providers[name] = PROVIDERS[name]()
        return self._providers[name]

    def complete(self, messages: list[dict], *, tools: list[dict] | None = None,
                 model: str | None = None, case_id: str | None = None, step: str | None = None,
                 max_tokens: int | None = None) -> LLMResponse:
        spec = model or self.model
        if not spec:
            raise LLMError("no model given (set LLM_MODEL or pass model=)")
        provider_name, model_id = split_model(spec)
        norm = normalize_messages(messages)
        key = cache_key(spec, norm, tools)
        t0 = time.monotonic()
        resp = self._cache_get(key)
        attempts = 0
        temperature = None
        if resp is None:
            if self.cache_mode == "readonly":
                raise CacheMiss(f"no cached response for {key} (case={case_id}, step={step})")
            provider = self._provider(provider_name)
            temperature = _temperature_for(provider)
            while True:
                attempts += 1
                try:
                    resp = provider.complete(model_id, norm, tools, max_tokens or self.max_tokens,
                                             self.timeout, temperature)
                    break
                except Exception as exc:  # noqa: BLE001 - classified below
                    if attempts > self.max_retries or not _is_retryable(exc):
                        raise
                    delay = _retry_after(exc) or min(60.0, 2 ** (attempts - 1)) * (0.5 + random.random())
                    time.sleep(delay)
            resp.cache_key = key
            self._cache_put(key, resp, {"model": spec, "case_id": case_id, "step": step,
                                        "n_messages": len(norm), "tools": [t["name"] for t in tools or []],
                                        "temperature": temperature})
        self._ledger({
            "ts": _now(), "run_id": self.run_id, "case_id": case_id, "step": step,
            "provider": provider_name, "model": model_id,
            "input_tokens": resp.input_tokens, "output_tokens": resp.output_tokens,
            "cached": resp.cached, "cache_key": key, "attempts": attempts, "temperature": temperature,
            "latency_ms": round((time.monotonic() - t0) * 1000), "stop_reason": resp.stop_reason,
        })
        return resp


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
