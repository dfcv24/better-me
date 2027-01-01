"""Configuration loading from .env and environment variables."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


def _load_dotenv(dotenv_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _as_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _normalize_thinking(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if val in ("1", "true", "yes", "on", "enabled", "enable"):
        return "enabled"
    if val in ("0", "false", "no", "off", "disabled", "disable"):
        return "disabled"
    return ""


@dataclass(frozen=True)
class Config:
    provider: str = "openai_compat"
    model: str = "gpt-4.1"
    api_key: str = ""
    base_url: str = "https://api.openai.com/v1"
    is_local_model: bool = False
    workspace_dir: Path = Path("./workspace")
    context_limit_tokens: int = 1_000_000
    compact_threshold_tokens: int = 750_000
    temperature: float = 0.2
    thinking: str = ""
    reasoning_effort: str = ""
    enable_web_fetch: bool = False
    notify_webhook: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_relay_url: str = ""
    feishu_relay_secret: str = ""
    feishu_redirect_uri: str = "http://127.0.0.1:8765/oauth/feishu/callback"
    feishu_sync_chats: str = "*"
    feishu_extra_chat_ids: str = ""
    feishu_sync_lookback_hours: int = 24
    idle_heartbeat_max_minutes: int = 240
    wechat_enabled: bool = False
    wechat_chatvault_bin: str = ""
    wechat_chatvault_config: str = ""
    wechat_sync_lookback_hours: int = 24
    wechat_exclude_noise: bool = False
    wechat_sensitivity: str = "normal"
    brain_api_host: str = "127.0.0.1"
    brain_api_port: int = 8790
    notify_policy: str = "edge_then_fallback"
    edge_fallback_minutes: int = 5
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    bark_url: str = ""
    ntfy_url: str = ""
    ntfy_token: str = ""

    @classmethod
    def load(
        cls,
        *,
        env_file: Path | None = None,
        workspace_override: str | Path | None = None,
        provider_override: str | None = None,
        model_override: str | None = None,
    ) -> "Config":
        file_env = _load_dotenv(env_file or Path(".env"))

        def get(name: str, default: str = "") -> str:
            env_val = os.environ.get(name)
            if env_val is not None and env_val != "":
                return env_val
            file_val = file_env.get(name)
            if file_val is not None and file_val != "":
                return file_val
            return default

        def get_int(name: str, default: int) -> int:
            raw_v = get(name, "").strip()
            if not raw_v:
                return default
            try:
                return int(raw_v)
            except ValueError:
                return default

        def get_float(name: str, default: float) -> float:
            raw_v = get(name, "").strip()
            if not raw_v:
                return default
            try:
                return float(raw_v)
            except ValueError:
                return default

        env_provider = (get("BETTER_ME_PROVIDER", "openai_compat") or "openai_compat").strip().lower()
        provider = (provider_override or env_provider).strip().lower() or "openai_compat"
        provider_was_overridden = bool(provider_override and provider != env_provider)
        model = (model_override or get("BETTER_ME_MODEL", "gpt-4.1") or "gpt-4.1").strip()
        provider_key_env = {
            "openai_compat": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "gemini": "GEMINI_API_KEY",
        }.get(provider, "")
        api_key = (
            ""
            if provider == "mock"
            else (
                get("BETTER_ME_API_KEY")
                or (get(provider_key_env) if provider_key_env else "")
            )
        ).strip()

        default_base = {
            "openai_compat": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com",
            "gemini": "https://generativelanguage.googleapis.com",
            "mock": "",
        }.get(provider, "https://api.openai.com/v1")

        raw_base = "" if provider_was_overridden else get("BETTER_ME_BASE_URL", "")
        base_url = (raw_base or default_base).strip().rstrip("/")
        if provider == "mock":
            is_local = True
        else:
            is_local = _as_bool(
                get("BETTER_ME_IS_LOCAL_MODEL", "false") or "false",
                default=False,
            )
        ws_raw = (
            str(workspace_override).strip()
            if workspace_override is not None
            else (get("BETTER_ME_WORKSPACE", "./workspace").strip() or "./workspace")
        )
        if not ws_raw:
            ws_raw = "./workspace"
        context_limit_tokens = max(4000, get_int("BETTER_ME_CONTEXT_LIMIT", 1_000_000))
        compact_threshold_tokens = get_int("BETTER_ME_COMPACT_THRESHOLD", 750_000)
        if compact_threshold_tokens <= 0 or compact_threshold_tokens >= context_limit_tokens:
            compact_threshold_tokens = max(1000, int(context_limit_tokens * 0.75))
        temperature = get_float("BETTER_ME_TEMPERATURE", 0.2)
        thinking = _normalize_thinking(get("BETTER_ME_THINKING", ""))
        reasoning_effort = get("BETTER_ME_REASONING_EFFORT", "").strip().lower()
        enable_web_fetch = _as_bool(get("BETTER_ME_ENABLE_WEB_FETCH", "false"))
        notify_webhook = get("BETTER_ME_NOTIFY_WEBHOOK", "").strip()
        feishu_app_id = get("FEISHU_APP_ID", "").strip()
        feishu_app_secret = get("FEISHU_APP_SECRET", "").strip()
        feishu_relay_url = get("FEISHU_RELAY_URL", "").strip().rstrip("/")
        feishu_relay_secret = get("FEISHU_RELAY_SECRET", "").strip()
        feishu_redirect_uri = (
            get("FEISHU_REDIRECT_URI", "http://127.0.0.1:8765/oauth/feishu/callback")
            or "http://127.0.0.1:8765/oauth/feishu/callback"
        ).strip()
        feishu_sync_chats = get("FEISHU_SYNC_CHATS", "*").strip()
        feishu_extra_chat_ids = get("FEISHU_EXTRA_CHAT_IDS", "").strip()
        feishu_sync_lookback_hours = max(1, get_int("FEISHU_SYNC_LOOKBACK_HOURS", 24))
        idle_heartbeat_max_minutes = max(1, get_int("BETTER_ME_IDLE_HEARTBEAT_MAX_MIN", 240))
        wechat_enabled = _as_bool(get("BETTER_ME_WECHAT_ENABLED", "false"))
        wechat_chatvault_bin = get("BETTER_ME_WECHAT_CHATVAULT_BIN", "").strip()
        wechat_chatvault_config = get("BETTER_ME_WECHAT_CHATVAULT_CONFIG", "").strip()
        wechat_sync_lookback_hours = max(1, get_int("BETTER_ME_WECHAT_SYNC_LOOKBACK_HOURS", 24))
        wechat_exclude_noise = _as_bool(get("BETTER_ME_WECHAT_EXCLUDE_NOISE", "false"))
        wechat_sensitivity = (get("BETTER_ME_WECHAT_SENSITIVITY", "normal") or "normal").strip().lower()
        if wechat_sensitivity not in ("normal", "private", "local_only"):
            wechat_sensitivity = "normal"
        brain_api_host = (get("BETTER_ME_BRAIN_HOST", "127.0.0.1") or "127.0.0.1").strip()
        brain_api_port = max(1, min(65535, get_int("BETTER_ME_BRAIN_PORT", 8790)))
        notify_policy = (get("BETTER_ME_NOTIFY_POLICY", "edge_then_fallback") or "edge_then_fallback").strip().lower()
        if notify_policy not in ("edge_only", "edge_then_fallback", "always_external"):
            notify_policy = "edge_then_fallback"
        edge_fallback_minutes = max(0, get_int("BETTER_ME_EDGE_FALLBACK_MIN", 5))
        telegram_bot_token = get("BETTER_ME_TELEGRAM_BOT_TOKEN", "").strip()
        telegram_chat_id = get("BETTER_ME_TELEGRAM_CHAT_ID", "").strip()
        telegram_api_base = (get("BETTER_ME_TELEGRAM_API_BASE", "https://api.telegram.org") or "https://api.telegram.org").strip().rstrip("/")
        bark_url = get("BETTER_ME_BARK_URL", "").strip()
        ntfy_url = get("BETTER_ME_NTFY_URL", "").strip()
        ntfy_token = get("BETTER_ME_NTFY_TOKEN", "").strip()

        return cls(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            is_local_model=is_local,
            workspace_dir=Path(ws_raw).expanduser().resolve(),
            context_limit_tokens=context_limit_tokens,
            compact_threshold_tokens=compact_threshold_tokens,
            temperature=temperature,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            enable_web_fetch=enable_web_fetch,
            notify_webhook=notify_webhook,
            feishu_app_id=feishu_app_id,
            feishu_app_secret=feishu_app_secret,
            feishu_relay_url=feishu_relay_url,
            feishu_relay_secret=feishu_relay_secret,
            feishu_redirect_uri=feishu_redirect_uri,
            feishu_sync_chats=feishu_sync_chats,
            feishu_extra_chat_ids=feishu_extra_chat_ids,
            feishu_sync_lookback_hours=feishu_sync_lookback_hours,
            idle_heartbeat_max_minutes=idle_heartbeat_max_minutes,
            wechat_enabled=wechat_enabled,
            wechat_chatvault_bin=wechat_chatvault_bin,
            wechat_chatvault_config=wechat_chatvault_config,
            wechat_sync_lookback_hours=wechat_sync_lookback_hours,
            wechat_exclude_noise=wechat_exclude_noise,
            wechat_sensitivity=wechat_sensitivity,
            brain_api_host=brain_api_host,
            brain_api_port=brain_api_port,
            notify_policy=notify_policy,
            edge_fallback_minutes=edge_fallback_minutes,
            telegram_bot_token=telegram_bot_token,
            telegram_chat_id=telegram_chat_id,
            telegram_api_base=telegram_api_base,
            bark_url=bark_url,
            ntfy_url=ntfy_url,
            ntfy_token=ntfy_token,
        )
