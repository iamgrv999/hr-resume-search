"""LLM client returning schema-constrained JSON: Google Gemini (paid API key) or a local Ollama server.

LLM_PROVIDER picks the main one ("gemini" or "ollama"; default gemini when GEMINI_API_KEY is set, else ollama).
LLM_FALLBACK=ollama makes Ollama take over when Gemini is unreachable, out of quota or the key is wrong.
Without any working provider the app still runs with rule-based extraction only (callers catch
LLMUnavailableError).

Every caller passes a JSON schema. Gemini only supports part of JSON Schema (it ignores "maxLength"), so the
schema's string lengths and list sizes are also enforced here, on the parsed answer, for both providers.
"""

import copy
import json
import logging
import random
import time
from functools import lru_cache

from backend import config


logger = logging.getLogger(__name__)


class LLMUnavailableError(RuntimeError):
    pass


PROVIDERS = ("gemini", "ollama")


def primary_provider() -> str:
    return config.LLM_PROVIDER if config.LLM_PROVIDER in PROVIDERS else "none"


def providers() -> list[str]:
    """Providers to try, in order."""
    order = [primary_provider()]
    if config.LLM_FALLBACK in PROVIDERS and config.LLM_FALLBACK not in order:
        order.append(config.LLM_FALLBACK)
    return [p for p in order if p in PROVIDERS]


def model_name(provider: str) -> str:
    return config.GEMINI_MODEL if provider == "gemini" else config.OLLAMA_MODEL


def active_model() -> str:
    """'provider:model' of the provider that would answer now (used e.g. as a cache key)."""
    for provider in providers():
        if _provider_status(provider)["available"]:
            return f"{provider}:{model_name(provider)}"
    return "none"


def sends_data_off_server() -> bool:
    """True when CV text may leave this server (a cloud provider is configured): callers hide contact details."""
    return "gemini" in providers()


# ------------------------------------------------------------------ status

_availability: dict[str, tuple[float, bool, str]] = {}
# After a failed call the provider is skipped for this long, so the CV queue does not hammer a broken key.
_COOLDOWN = 60.0


def _cache(provider: str, available: bool, detail: str) -> tuple[bool, str]:
    _availability[provider] = (time.monotonic(), available, detail)
    return available, detail


def _mark_failed(provider: str, detail: str) -> None:
    _availability[provider] = (time.monotonic() + _COOLDOWN - 30.0, False, detail)


def _provider_status(provider: str, max_age: float = 30.0) -> dict:
    cached = _availability.get(provider)
    if cached and time.monotonic() - cached[0] < max_age:
        available, detail = cached[1], cached[2]
    elif provider == "gemini":
        available, detail = _gemini_check()
    elif provider == "ollama":
        available, detail = _ollama_check()
    else:
        available, detail = False, "no AI provider configured"
    return {"provider": provider, "model": model_name(provider), "available": available, "detail": detail}


def status(max_age: float = 30.0) -> dict:
    """{'available', 'provider', 'model', 'detail'} of the first working provider (cached for max_age seconds)."""
    order = providers()
    if not order:
        return {"available": False, "provider": "none", "model": "", "detail": "no AI provider configured "
                "(set LLM_PROVIDER and GEMINI_API_KEY in .env)"}
    first = None
    for provider in order:
        state = _provider_status(provider, max_age)
        first = first or state
        if state["available"]:
            if provider != order[0]:
                state = {**state, "detail": f"ready (fallback; {order[0]}: {first['detail']})"}
            return state
    return first


def is_available() -> bool:
    return status()["available"]


# ------------------------------------------------------------------ Gemini

@lru_cache(maxsize=4)
def _gemini_client(timeout: float):
    from google import genai
    from google.genai import types

    # The SDK's own retry is off: retries are done here so a quota error can fall back to Ollama quickly.
    return genai.Client(api_key=config.GEMINI_API_KEY,
                        http_options=types.HttpOptions(timeout=int(timeout * 1000)))


def _gemini_check() -> tuple[bool, str]:
    if not config.GEMINI_API_KEY:
        return _cache("gemini", False, "GEMINI_API_KEY is not set in .env")
    try:
        import google.genai  # noqa: F401
    except ImportError:
        return _cache("gemini", False, "package google-genai is not installed (pip install -r requirements.txt)")
    # No network call here: a status check every 30 s would cost requests. A failed call marks Gemini unavailable.
    return _cache("gemini", True, "ready")


# Keywords left out of the schema sent to Gemini. Length and item limits make the "constraint" Gemini builds from
# the schema too big to serve (error 400 "too many states", seen live on 5 Dec 2026 with the CV schema), so they
# are enforced after parsing instead (enforce_schema uses the original schema).
_GEMINI_DROP = ("maxLength", "minLength", "pattern", "maxItems", "minItems", "minimum", "maximum", "format")


def _gemini_schema(schema: dict, drop_enums: bool = False) -> dict:
    """Copy of the schema without keywords Gemini does not support or cannot serve (limits are enforced after
    parsing). drop_enums also turns enums into plain strings, the fallback when Gemini still finds it too big;
    callers already check enum values against the taxonomy."""
    schema = copy.deepcopy(schema)
    drop = _GEMINI_DROP + (("enum",) if drop_enums else ())

    def clean(node):
        if isinstance(node, dict):
            for key in drop:
                node.pop(key, None)
            for value in node.values():
                clean(value)
        elif isinstance(node, list):
            for value in node:
                clean(value)

    clean(schema)
    return schema


def _gemini_generate(system: str, prompt: str, schema: dict, timeout: float, max_output_tokens: int) -> dict:
    from google.genai import errors, types

    client = _gemini_client(timeout)
    generation = {
        "system_instruction": system,
        "response_mime_type": "application/json",
        "response_json_schema": _gemini_schema(schema),
        # Thinking tokens count towards this limit; minimal thinking still leaves room for the answer.
        "max_output_tokens": max_output_tokens + config.GEMINI_THINKING_HEADROOM,
    }
    if config.GEMINI_THINKING_LEVEL:
        generation["thinking_config"] = types.ThinkingConfig(thinking_level=config.GEMINI_THINKING_LEVEL.upper())
    last_error: Exception | None = None
    simplified = False
    for attempt in range(3):
        try:
            started = time.monotonic()
            response = client.models.generate_content(model=config.GEMINI_MODEL, contents=prompt,
                                                      config=types.GenerateContentConfig(**generation))
            usage = response.usage_metadata
            logger.info("Gemini call took %.1fs (%s in / %s out tokens)", time.monotonic() - started,
                        getattr(usage, "prompt_token_count", "?"), getattr(usage, "candidates_token_count", "?"))
            text = response.text
            if not text:
                reason = response.candidates[0].finish_reason if response.candidates else "no candidates"
                raise json.JSONDecodeError(f"empty answer ({reason})", "", 0)
            return json.loads(text)
        except json.JSONDecodeError as error:
            last_error = error  # usually cut off at the token limit; retry once with more room
            generation["max_output_tokens"] *= 2
            if attempt >= 1:
                break
        except errors.APIError as error:
            code = getattr(error, "code", None)
            last_error = error
            if code == 400 and "too many states" in str(error) and not simplified:
                simplified = True  # schema still too complex for Gemini: retry once without enums
                generation["response_json_schema"] = _gemini_schema(schema, drop_enums=True)
                logger.warning("Gemini found the answer schema too complex; retrying without enum lists")
                continue
            if code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt * 2 + random.random())  # rate limit / Google busy: back off and retry
                continue
            _mark_failed("gemini", f"Gemini error {code}: {getattr(error, 'message', error)}")
            raise LLMUnavailableError(f"Gemini call failed ({code}): {getattr(error, 'message', error)}") from error
        except Exception as error:  # network down, timeout, DNS, firewall
            _mark_failed("gemini", f"Gemini not reachable ({type(error).__name__})")
            raise LLMUnavailableError(f"Gemini call failed: {error}") from error
    if isinstance(last_error, json.JSONDecodeError):
        raise LLMUnavailableError(f"Gemini returned invalid JSON: {last_error}")
    _mark_failed("gemini", f"Gemini busy or out of quota: {last_error}")
    raise LLMUnavailableError(f"Gemini call failed after retries: {last_error}")


# ------------------------------------------------------------------ Ollama

@lru_cache(maxsize=4)
def _ollama_client(timeout: float):
    import ollama

    return ollama.Client(host=config.OLLAMA_HOST, timeout=timeout)


def _ollama_check() -> tuple[bool, str]:
    try:
        models = _ollama_client(5.0).list()
        names = {m.model for m in models.models}
        wanted = config.OLLAMA_MODEL
        available = wanted in names or f"{wanted}:latest" in names
        detail = "ready" if available else f"model not pulled; run: ollama pull {wanted}"
    except Exception as error:  # server not running / not installed
        available, detail = False, f"Ollama not reachable at {config.OLLAMA_HOST} ({type(error).__name__})"
    return _cache("ollama", available, detail)


def _ollama_generate(system: str, prompt: str, schema: dict, timeout: float, max_output_tokens: int) -> dict:
    client = _ollama_client(timeout)
    last_error: Exception | None = None
    for _ in range(2):
        try:
            started = time.monotonic()
            response = client.chat(
                model=config.OLLAMA_MODEL,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                format=schema,
                options={
                    "temperature": 0,
                    "num_ctx": config.OLLAMA_NUM_CTX,
                    "num_predict": max_output_tokens,
                },
                keep_alive="30m",
            )
            logger.info("Ollama call took %.1fs", time.monotonic() - started)
            return json.loads(response.message.content)
        except json.JSONDecodeError as error:
            last_error = error  # usually truncated output; retry once
        except Exception as error:
            _availability.pop("ollama", None)
            raise LLMUnavailableError(f"Ollama call failed: {error}") from error
    raise LLMUnavailableError(f"Ollama returned invalid JSON: {last_error}")


# ------------------------------------------------------------------ public

def enforce_schema(schema: dict, value):
    """Cut strings to maxLength and lists to maxItems, as the schema says (Gemini ignores maxLength)."""
    kind = schema.get("type")
    if kind == "object" and isinstance(value, dict):
        props = schema.get("properties", {})
        return {k: enforce_schema(props[k], v) if k in props else v for k, v in value.items()}
    if kind == "array" and isinstance(value, list):
        if "maxItems" in schema:
            value = value[: schema["maxItems"]]
        items = schema.get("items")
        return [enforce_schema(items, v) for v in value] if isinstance(items, dict) else value
    if kind == "string" and isinstance(value, str) and "maxLength" in schema:
        return value[: schema["maxLength"]].rstrip()
    return value


def generate_json(system: str, prompt: str, schema: dict, *, timeout: float | None = None,
                  max_output_tokens: int = 1500) -> dict:
    """Run one completion constrained to `schema` and return the parsed JSON (main provider, then fallback)."""
    tried: list[str] = []
    for provider in providers():
        state = _provider_status(provider)
        if not state["available"]:
            tried.append(f"{provider}: {state['detail']}")
            continue
        try:
            if provider == "gemini":
                data = _gemini_generate(system, prompt, schema, timeout or config.GEMINI_TIMEOUT, max_output_tokens)
            else:
                data = _ollama_generate(system, prompt, schema, timeout or config.OLLAMA_TIMEOUT, max_output_tokens)
            return enforce_schema(schema, data)
        except LLMUnavailableError as error:
            logger.warning("%s failed: %s", provider, error)
            tried.append(f"{provider}: {error}")
    raise LLMUnavailableError("; ".join(tried) or "no AI provider configured")
