"""Thin, model-agnostic LLM client supporting OpenAI-compatible, Anthropic, Gemini, and Mock."""

from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import json
import re
import time
from typing import Any, Callable, Protocol
import urllib.error
import urllib.parse
import urllib.request
import uuid

from better_me.config import Config
from better_me.guard import redact_secrets


_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)


def extract_inline_thinking(content: str) -> tuple[str, str]:
    """Strip inline <think>...</think> tags from model text and return (clean_content, thinking_text)."""
    if not content or "<think>" not in content.lower():
        return content, ""
    thoughts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            thoughts.append(inner)
        return ""

    cleaned = _THINK_BLOCK_RE.sub(_collect, content).strip()
    return cleaned, "\n\n".join(thoughts)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str = ""
    extra_content: dict[str, Any] | None = None


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning_content: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    raw: Any = None
    provider_meta: dict[str, Any] = field(default_factory=dict)


def normalize_usage(raw_usage: dict[str, Any] | None) -> dict[str, int]:
    """Normalize token usage into disjoint buckets: cached_input_tokens, input_tokens (uncached), output_tokens."""
    if not isinstance(raw_usage, dict):
        return {
            "cached_input_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
        }

    def _first_int(*vals: Any) -> int:
        for v in vals:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return int(v)
        return 0

    def _has_nonneg_int(val: Any) -> bool:
        return isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0

    prompt_details = raw_usage.get("prompt_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    comp_details = raw_usage.get("completion_tokens_details")
    comp_details = comp_details if isinstance(comp_details, dict) else {}

    cached_input_tokens = _first_int(
        raw_usage.get("cached_input_tokens"),
        prompt_details.get("cached_tokens"),
        raw_usage.get("prompt_cache_hit_tokens"),
        raw_usage.get("cache_read_input_tokens"),
        raw_usage.get("cachedContentTokenCount"),
        raw_usage.get("cached_tokens"),
    )

    # Disjoint uncached input calculation by provider convention:
    # - DeepSeek: prompt_cache_miss_tokens is explicitly uncached; prompt_tokens = hit + miss.
    # - OpenAI / Gemini: prompt_tokens / promptTokenCount includes cached input -> subtract cached.
    # - Anthropic / already-normalized: input_tokens is already uncached (+ optional cache_creation_input_tokens).
    if _has_nonneg_int(raw_usage.get("prompt_cache_miss_tokens")):
        input_tokens = int(raw_usage["prompt_cache_miss_tokens"])
    elif _has_nonneg_int(raw_usage.get("prompt_tokens")) or _has_nonneg_int(raw_usage.get("promptTokenCount")):
        total_prompt = _first_int(raw_usage.get("prompt_tokens"), raw_usage.get("promptTokenCount"))
        input_tokens = max(0, total_prompt - cached_input_tokens)
    else:
        raw_uncached = _first_int(raw_usage.get("input_tokens"))
        cache_write = _first_int(raw_usage.get("cache_creation_input_tokens"))
        input_tokens = raw_uncached + cache_write

    output_tokens = _first_int(
        raw_usage.get("completion_tokens"),
        raw_usage.get("output_tokens"),
        raw_usage.get("candidatesTokenCount"),
    )
    reasoning_tokens = _first_int(
        comp_details.get("reasoning_tokens"),
        raw_usage.get("thoughtsTokenCount"),
        raw_usage.get("reasoning_tokens"),
    )
    computed_total = cached_input_tokens + input_tokens + output_tokens
    raw_total = _first_int(raw_usage.get("total_tokens"), raw_usage.get("totalTokenCount"))
    total_tokens = max(computed_total, raw_total)

    return {
        "cached_input_tokens": cached_input_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


def merge_usage(acc: dict[str, int], delta: dict[str, int]) -> dict[str, int]:
    """Sum two normalized token usage dictionaries."""
    return {
        key: int(acc.get(key, 0)) + int(delta.get(key, 0))
        for key in ("cached_input_tokens", "input_tokens", "output_tokens", "reasoning_tokens", "total_tokens")
    }


class LLMClient(Protocol):
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> LLMResponse: ...


_RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504, 529}
_SENSITIVE_QUERY_KEYS = {"key", "api_key", "apikey", "token", "access_token", "secret", "client_secret"}


class LLMError(RuntimeError):
    """Structured LLM request failure (subclass of RuntimeError for full backward compatibility)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_body: str = "",
        is_network_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_body = error_body
        self.is_network_error = is_network_error


def _redact_url_secrets(url: str) -> str:
    """Mask sensitive query parameters (e.g. Gemini `?key=...`) before logging or raising errors."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return redact_secrets(url)[0]
    if not parsed.query:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    changed = False
    redacted_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        if k.lower() in _SENSITIVE_QUERY_KEYS and v:
            redacted_pairs.append((k, "[REDACTED]"))
            changed = True
        else:
            redacted_pairs.append((k, v))
    if not changed:
        return url
    safe_query = urllib.parse.urlencode(redacted_pairs, safe="[]")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, safe_query, parsed.fragment))


def _post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: int = 300,
    *,
    max_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = max(1, int(max_retries) + 1)
    safe_url = _redact_url_secrets(url)
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in _RETRYABLE_HTTP_CODES and attempt + 1 < attempts:
                sleep_fn(1.5 * (2**attempt))
                continue
            safe_body, _ = redact_secrets(err_body[:800])
            raise LLMError(
                f"LLM HTTP {exc.code} from {safe_url}: {safe_body}",
                status_code=int(exc.code),
                error_body=safe_body,
            ) from exc
        except (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
            if attempt + 1 < attempts:
                sleep_fn(1.5 * (2**attempt))
                continue
            safe_exc, _ = redact_secrets(str(exc))
            raise LLMError(
                f"LLM network error for {safe_url} (after {attempts} attempts): {safe_exc}",
                is_network_error=True,
            ) from exc
    raise LLMError(f"LLM network error for {safe_url}: exhausted retries", is_network_error=True)


class OpenAICompatClient:
    """Works with OpenAI, DeepSeek, Qwen, OpenRouter, Ollama, vLLM, and any /chat/completions endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        thinking: str = "",
        reasoning_effort: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.thinking = thinking
        self.reasoning_effort = reasoning_effort

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> LLMResponse:
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in (tools or [])
        ]

        outbound_messages: list[dict[str, Any]] = []
        for msg in messages:
            meta = msg.get("_provider_meta")
            if meta is None:
                outbound_messages.append(msg)
                continue
            cleaned = {k: v for k, v in msg.items() if k != "_provider_meta"}
            if isinstance(meta, dict):
                if "reasoning_details" in meta and "reasoning_details" not in cleaned:
                    cleaned["reasoning_details"] = meta["reasoning_details"]
                if "extra_content" in meta and "extra_content" not in cleaned:
                    cleaned["extra_content"] = meta["extra_content"]
            outbound_messages.append(cleaned)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": outbound_messages,
            "temperature": temperature,
        }
        if self.thinking in ("enabled", "disabled"):
            payload["thinking"] = {"type": self.thinking}
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        if openai_tools:
            payload["tools"] = openai_tools
            payload["tool_choice"] = "auto"

        raw = _post_json(url, headers, payload)
        choices = raw.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise LLMError(f"LLM returned empty or malformed choices from {url}: {str(raw)[:400]}")
        choice = choices[0].get("message") or {}
        if not isinstance(choice, dict):
            choice = {}
        raw_content = choice.get("content") or ""
        content, inline_thinking = extract_inline_thinking(raw_content)
        reasoning_parts = [p for p in (choice.get("reasoning_content") or "", inline_thinking) if p]
        reasoning_content = "\n\n".join(reasoning_parts)
        provider_meta: dict[str, Any] = {}
        if choice.get("reasoning_details") is not None:
            provider_meta["reasoning_details"] = choice["reasoning_details"]
        if isinstance(choice.get("extra_content"), dict):
            provider_meta["extra_content"] = choice["extra_content"]

        calls: list[ToolCall] = []
        for tc in choice.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if raw_args is None or raw_args == "":
                args: dict[str, Any] = {}
            elif isinstance(raw_args, dict):
                args = dict(raw_args)
            elif isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                    args = parsed_args if isinstance(parsed_args, dict) else {"_raw": raw_args}
                except json.JSONDecodeError:
                    args = {"_raw": raw_args}
            else:
                args = {"_raw": raw_args}
            extra_content = tc.get("extra_content") if isinstance(tc.get("extra_content"), dict) else None
            google_extra = extra_content.get("google") if isinstance(extra_content, dict) else None
            sig = (
                tc.get("thought_signature")
                or tc.get("thoughtSignature")
                or (google_extra.get("thought_signature") if isinstance(google_extra, dict) else "")
                or (google_extra.get("thoughtSignature") if isinstance(google_extra, dict) else "")
                or (fn.get("thought_signature") if isinstance(fn, dict) else "")
                or ""
            )
            calls.append(
                ToolCall(
                    id=tc.get("id", "call_0"),
                    name=fn.get("name", ""),
                    arguments=args,
                    thought_signature=str(sig),
                    extra_content=extra_content,
                )
            )

        return LLMResponse(
            content=content,
            tool_calls=calls,
            reasoning_content=reasoning_content,
            usage=raw.get("usage", {}),
            raw=raw,
            provider_meta=provider_meta,
        )


class AnthropicClient:
    """Native Anthropic Messages API client."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        thinking: str = "",
        reasoning_effort: str = "",
        max_tokens: int = 16384,
    ) -> None:
        self.base_url = (base_url or "https://api.anthropic.com").rstrip("/")
        self.api_key = api_key
        self.model = model
        self.thinking = thinking
        self.reasoning_effort = reasoning_effort
        self.max_tokens = max(4096, int(max_tokens))

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> LLMResponse:
        system_parts: list[str] = []
        anth_messages: list[dict[str, Any]] = []

        def _append_user_block(block: dict[str, Any]) -> None:
            if anth_messages and anth_messages[-1]["role"] == "user":
                prev_content = anth_messages[-1]["content"]
                if isinstance(prev_content, str):
                    anth_messages[-1]["content"] = [{"type": "text", "text": prev_content}, block]
                else:
                    prev_content.append(block)
            else:
                anth_messages.append({"role": "user", "content": [block]})

        for msg in messages:
            role = msg["role"]
            if role == "system":
                system_parts.append(str(msg.get("content", "")))
            elif role == "user":
                text_val = str(msg.get("content", ""))
                if anth_messages and anth_messages[-1]["role"] == "user":
                    _append_user_block({"type": "text", "text": text_val})
                else:
                    anth_messages.append({"role": "user", "content": text_val})
            elif role == "assistant":
                meta = msg.get("_provider_meta")
                raw_anth_blocks = meta.get("anthropic_blocks") if isinstance(meta, dict) else None
                if isinstance(raw_anth_blocks, list) and raw_anth_blocks:
                    anth_messages.append({"role": "assistant", "content": raw_anth_blocks})
                    continue
                blocks: list[dict[str, Any]] = []
                if msg.get("content"):
                    blocks.append({"type": "text", "text": str(msg["content"])})
                for tc in msg.get("tool_calls") or []:
                    fn = tc["function"]
                    args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                    blocks.append({"type": "tool_use", "id": tc["id"], "name": fn["name"], "input": args})
                anth_messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
            elif role == "tool":
                _append_user_block(
                    {
                        "type": "tool_result",
                        "tool_use_id": msg["tool_call_id"],
                        "content": str(msg.get("content", "")),
                    }
                )

        anth_tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in (tools or [])
        ]

        # Anthropic requires the first message to have role "user" and forbids adjacent assistant turns
        while anth_messages and anth_messages[0].get("role") != "user":
            anth_messages.pop(0)
        merged_anth: list[dict[str, Any]] = []
        for m in anth_messages:
            if merged_anth and merged_anth[-1]["role"] == "assistant" and m["role"] == "assistant":
                prev = merged_anth[-1]["content"]
                cur = m["content"]
                prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
                cur_blocks = [{"type": "text", "text": cur}] if isinstance(cur, str) else list(cur)
                merged_anth[-1]["content"] = prev_blocks + cur_blocks
            else:
                merged_anth.append(m)
        anth_messages = merged_anth

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": anth_messages,
        }
        if self.thinking == "enabled":
            effort_budgets = {"low": 2048, "medium": 8192, "high": 12288}
            target_budget = effort_budgets.get(self.reasoning_effort, min(8192, max(1024, self.max_tokens // 2)))
            budget = min(self.max_tokens - 1024, max(1024, target_budget))
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        else:
            payload["temperature"] = temperature
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if anth_tools:
            payload["tools"] = anth_tools

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        raw = _post_json(f"{self.base_url}/v1/messages", headers, payload)

        text_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        calls: list[ToolCall] = []
        raw_blocks = raw.get("content") or []
        has_thinking_blocks = False
        for block in raw_blocks:
            if block.get("type") == "text":
                text_chunks.append(block.get("text", ""))
            elif block.get("type") == "thinking":
                has_thinking_blocks = True
                reasoning_chunks.append(block.get("thinking", ""))
            elif block.get("type") == "redacted_thinking":
                has_thinking_blocks = True
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(
                        id=block.get("id", "tool_0"),
                        name=block.get("name", ""),
                        arguments=block.get("input") or {},
                    )
                )

        provider_meta = {"anthropic_blocks": list(raw_blocks)} if has_thinking_blocks else {}
        return LLMResponse(
            content="\n".join(text_chunks).strip(),
            tool_calls=calls,
            reasoning_content="\n".join(reasoning_chunks).strip(),
            usage=raw.get("usage", {}),
            raw=raw,
            provider_meta=provider_meta,
        )


class GeminiClient:
    """Native Google Gemini generateContent REST client."""

    def __init__(self, *, base_url: str, api_key: str, model: str) -> None:
        self.base_url = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")
        self.api_key = api_key
        self.model = model

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> LLMResponse:
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        call_id_to_name: dict[str, str] = {}

        def _append_user_part(part: dict[str, Any]) -> None:
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})

        for msg in messages:
            role = msg["role"]
            if role == "system":
                system_parts.append(str(msg.get("content", "")))
            elif role == "user":
                _append_user_part({"text": str(msg.get("content", ""))})
            elif role == "assistant":
                for tc in msg.get("tool_calls") or []:
                    fn = tc["function"]
                    call_id_to_name[tc["id"]] = fn["name"]
                meta = msg.get("_provider_meta")
                raw_gemini_parts = meta.get("gemini_parts") if isinstance(meta, dict) else None
                if isinstance(raw_gemini_parts, list) and raw_gemini_parts:
                    contents.append({"role": "model", "parts": raw_gemini_parts})
                    continue
                parts: list[dict[str, Any]] = []
                if msg.get("content"):
                    parts.append({"text": str(msg["content"])})
                for tc in msg.get("tool_calls") or []:
                    fn = tc["function"]
                    args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                    fc_part: dict[str, Any] = {"functionCall": {"name": fn["name"], "args": args}}
                    extra_content = tc.get("extra_content") if isinstance(tc.get("extra_content"), dict) else None
                    google_extra = extra_content.get("google") if isinstance(extra_content, dict) else None
                    sig = (
                        tc.get("thought_signature")
                        or tc.get("thoughtSignature")
                        or (google_extra.get("thought_signature") if isinstance(google_extra, dict) else "")
                        or (google_extra.get("thoughtSignature") if isinstance(google_extra, dict) else "")
                        or ""
                    )
                    if sig:
                        fc_part["thoughtSignature"] = str(sig)
                    parts.append(fc_part)
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            elif role == "tool":
                name = call_id_to_name.get(msg["tool_call_id"], msg.get("name", "tool"))
                try:
                    resp_obj = json.loads(str(msg.get("content", "{}")))
                    if not isinstance(resp_obj, dict):
                        resp_obj = {"result": resp_obj}
                except json.JSONDecodeError:
                    resp_obj = {"result": str(msg.get("content", ""))}
                _append_user_part({"functionResponse": {"name": name, "response": resp_obj}})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["parameters"],
                        }
                        for t in tools
                    ]
                }
            ]

        url = f"{self.base_url}/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        raw = _post_json(url, {"Content-Type": "application/json"}, payload)

        cand = (raw.get("candidates") or [{}])[0] or {}
        content_obj = cand.get("content") or {}
        parts = (content_obj.get("parts") if isinstance(content_obj, dict) else None) or []
        texts: list[str] = []
        thoughts: list[str] = []
        calls: list[ToolCall] = []
        for idx, part in enumerate(parts):
            if "text" in part:
                if part.get("thought"):
                    thoughts.append(part["text"])
                else:
                    clean_txt, inline_think = extract_inline_thinking(part["text"])
                    if clean_txt:
                        texts.append(clean_txt)
                    if inline_think:
                        thoughts.append(inline_think)
            elif "functionCall" in part:
                fc = part["functionCall"]
                sig = str(part.get("thoughtSignature") or part.get("thought_signature") or "")
                calls.append(
                    ToolCall(
                        id=f"gemini_call_{idx}_{uuid.uuid4().hex[:8]}",
                        name=fc.get("name", ""),
                        arguments=fc.get("args") or {},
                        thought_signature=sig,
                    )
                )

        provider_meta = {"gemini_parts": list(parts)} if parts else {}
        return LLMResponse(
            content="\n".join(texts).strip(),
            tool_calls=calls,
            reasoning_content="\n".join(thoughts).strip(),
            usage=raw.get("usageMetadata", {}),
            raw=raw,
            provider_meta=provider_meta,
        )


class ScriptedMockClient:
    """Deterministic mock LLM client for unit tests and offline dry-runs."""

    def __init__(self, responses: list[LLMResponse] | None = None) -> None:
        self._responses = list(responses) if responses is not None else []
        self.calls: list[list[dict[str, Any]]] = []

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls.append(messages)
        if self._responses:
            return self._responses.pop(0)
        return LLMResponse(content="Mock wakeup complete: no further actions needed.")


def create_llm_client(config: Config) -> LLMClient:
    if config.provider == "mock":
        return ScriptedMockClient()
    if config.provider == "anthropic":
        if not config.api_key:
            raise ValueError("Missing API key for Anthropic (set BETTER_ME_API_KEY or ANTHROPIC_API_KEY).")
        return AnthropicClient(
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model,
            thinking=config.thinking,
            reasoning_effort=config.reasoning_effort,
        )
    if config.provider == "gemini":
        if not config.api_key:
            raise ValueError("Missing API key for Gemini (set BETTER_ME_API_KEY or GEMINI_API_KEY).")
        return GeminiClient(base_url=config.base_url, api_key=config.api_key, model=config.model)
    if config.provider == "openai_compat":
        if not config.api_key and not config.is_local_model:
            raise ValueError("Missing API key for openai_compat (set BETTER_ME_API_KEY or OPENAI_API_KEY).")
        return OpenAICompatClient(
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model,
            thinking=config.thinking,
            reasoning_effort=config.reasoning_effort,
        )
    raise ValueError(f"Unsupported BETTER_ME_PROVIDER: {config.provider!r}")
