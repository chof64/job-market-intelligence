import difflib
import os

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Env prefixes owned by this app. Vars under these prefixes that look like
# typos of known settings fail fast instead of being silently ignored.
_TYPO_PREFIXES = (
    "LLM_",
    "CORS_",
    "DATABASE_",
    "TINYFISH_",
    "INGEST_",
    "ANALYSIS_",
    "SESSION_",
    "COMPACTION_",
)

# Default TinyFish API hosts. Single copy: field defaults, resolved_*
# fallbacks, and providers/tinyfish.py all use these.
DEFAULT_TINYFISH_SEARCH_BASE_URL = "https://api.search.tinyfish.ai"
DEFAULT_TINYFISH_FETCH_BASE_URL = "https://api.fetch.tinyfish.ai"


def _typo_prefix(key: str) -> str | None:
    """Return the owned app prefix for key, if any."""
    for prefix in _TYPO_PREFIXES:
        if key.startswith(prefix):
            return prefix
    return None


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    app_name: str = "Job Market Intelligence API"
    cors_origins: str = ""

    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    # Max time from one provider call's start to its first streamed token.
    # Covers connection plus server thinking; slow or cold models fail fast
    # with a clear error instead of hanging the turn.
    llm_ttft_timeout_seconds: float = Field(default=30.0, gt=0)
    # Max gap between streamed tokens within one provider call. Steady
    # streams of any length stay alive; only true stalls abort.
    llm_stream_idle_timeout_seconds: float = Field(default=15.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)
    # Generous safety cap for one streamed chat turn. Heartbeats keep
    # slow-but-alive turns going; this only aborts truly stuck work.
    chat_stream_timeout_seconds: float = Field(default=300.0, gt=0)
    # Interval between SSE heartbeat pings on /chat/stream. Must stay well
    # under the frontend's 30s idle timeout so healthy turns never look stalled.
    chat_stream_heartbeat_seconds: float = Field(default=10.0, gt=0)
    # Max /chat requests per minute per client IP (all chat routes share one
    # budget). Counted globally in Postgres when a database is configured.
    chat_rate_limit_per_minute: int = Field(default=60, ge=1)
    # Honor X-Forwarded-For for client IPs. Enable only behind a proxy that
    # sets it; otherwise clients could spoof their way around rate limits.
    trust_proxy_headers: bool = False

    # Direct Postgres connection string, used for migrations/DDL. Empty means
    # no database (unless DATABASE_POOLED_URL is set): the app runs with an
    # in-memory checkpointer and no pool.
    database_url: str = ""
    # Optional server-side-pooled Postgres connection string (e.g. Supabase
    # pooler), used for normal operations. Empty means fall back to
    # DATABASE_URL.
    database_pooled_url: str = ""
    database_pool_min_size: int = Field(default=1, ge=1)
    database_pool_max_size: int = Field(default=10, ge=1)

    # TinyFish web search (TinySearch) and page fetch (TinyFetch) tools.
    # Empty API key means unconfigured: the web tools are not registered.
    tinyfish_api_key: str = ""
    tinyfish_search_base_url: str = DEFAULT_TINYFISH_SEARCH_BASE_URL
    tinyfish_fetch_base_url: str = DEFAULT_TINYFISH_FETCH_BASE_URL
    # Client-side timeout for one TinySearch/TinyFetch HTTP call. Fetch
    # tolerates slow pages (110s per-URL backend budget, 120s CDN ceiling),
    # so this stays generous; per-URL impatience comes from
    # tinyfish_per_url_timeout_ms, which fails slow pages fast as per-URL
    # "timeout" errors while the rest of the batch still returns.
    tinyfish_timeout_seconds: float = Field(default=150.0, gt=0)
    # Wall-clock budget per URL inside one fetch call, in milliseconds
    # (API range 1..110000).
    tinyfish_per_url_timeout_ms: int = Field(default=30000, ge=1, le=110000)
    # Max search results handed to the model per web_search call.
    tinyfish_max_results: int = Field(default=8, ge=1, le=50)
    # Max URLs per fetch_pages call (API allows at most 10).
    tinyfish_max_urls: int = Field(default=5, ge=1, le=10)
    # Max characters of extracted page text per fetched URL.
    tinyfish_max_chars: int = Field(default=6000, ge=500)
    # Per-minute web-tool budgets (TinyFish Hobby limits). All turns share one
    # process-wide budget per resource; exhausted calls fail fast with a
    # structured error instead of burning API quota.
    tinyfish_search_per_minute: int = Field(default=30, ge=1)
    tinyfish_fetch_urls_per_minute: int = Field(default=150, ge=1)

    # Background job-board ingestion scheduler (only active when a database is configured).
    ingest_enabled: bool = True
    ingest_interval_hours: float = Field(default=24.0, gt=0)
    ingest_max_pages: int = Field(default=10, ge=1, le=200)
    ingest_page_delay_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    ingest_timeout_seconds: float = Field(default=30.0, gt=0)
    ingest_max_retries: int = Field(default=2, ge=0, le=10)

    # Background enrichment & market analysis scheduler (only active when a database is configured).
    analysis_enabled: bool = True
    analysis_enrich_interval_hours: float = Field(default=1.0, gt=0)
    analysis_enrich_batch_size: int = Field(default=200, ge=1, le=1000)
    analysis_enrich_max_batches: int = Field(default=50, ge=1, le=1000)
    analysis_fx_refresh_enabled: bool = True
    analysis_fx_refresh_hours: float = Field(default=24.0, gt=0)
    analysis_rollup_interval_hours: float = Field(default=24.0, gt=0)
    analysis_stale_posting_days: int = Field(default=14, ge=1, le=365)
    analysis_min_salary_sample: int = Field(default=5, ge=1, le=100)
    analysis_min_skill_pair_count: int = Field(default=3, ge=1, le=50)

    # Unlisted chat thread retention (only active when a database is configured).
    # Threads idle past this window are deleted with their messages and
    # LangGraph checkpoints; any fetch or new turn counts as interaction.
    session_retention_days: float = Field(default=7.0, gt=0)
    session_cleanup_interval_hours: float = Field(default=24.0, gt=0)

    # Conversation compaction: fold old turns into a rolling summary so long
    # threads stop resending raw history on every turn. The UI keeps full
    # history from the database; compaction only trims what the model sees.
    compaction_enabled: bool = True
    # Compact when stored history exceeds this estimate (or the message cap).
    compaction_trigger_tokens: int = Field(default=8000, ge=1)
    # Most recent user turns kept verbatim; older turns become the summary.
    compaction_keep_last_turns: int = Field(default=2, ge=1)
    # Upper bound for the rolling summary itself.
    compaction_summary_max_tokens: int = Field(default=1000, ge=1)
    # Backstop: compact past this many stored messages even under the token
    # trigger (many tiny turns still cost per-message overhead).
    compaction_max_messages: int = Field(default=24, ge=1)

    @field_validator("database_url", "database_pooled_url")
    @classmethod
    def _validate_database_url(cls, value: str, info: ValidationInfo) -> str:
        """Strip the URL and reject non-empty values with a non-Postgres scheme."""
        stripped = value.strip()
        if stripped and not stripped.startswith(("postgresql://", "postgres://")):
            raise ValueError(
                f"{info.field_name.upper()} must start with postgresql:// or postgres://."
            )
        return stripped

    @model_validator(mode="after")
    def _validate_pool_bounds(self) -> "Settings":
        """Reject pool sizing where the minimum exceeds the maximum."""
        if self.database_pool_min_size > self.database_pool_max_size:
            raise ValueError("DATABASE_POOL_MIN_SIZE must not exceed DATABASE_POOL_MAX_SIZE.")
        return self

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_prefixed_vars(cls, data: object) -> object:
        """Fail fast on env vars that look like typos, e.g. LLM_TIMEOU_SECONDS.

        The environment source only reads known fields, so a typo'd env var
        would otherwise be silently ignored and the default used instead.
        (Typos inside the .env file are already rejected by extra="forbid".)
        Vars with no close match to a known setting are left alone so foreign
        LLM_*/CORS_* vars from other tools don't block startup.
        """
        known = {name.upper() for name in cls.model_fields}
        # Compare suffixes within the same prefix so shared names like
        # MAX_RETRIES or TIMEOUT_SECONDS suggest the right prefixed setting.
        by_prefix: dict[str, dict[str, str]] = {}
        for name in sorted(known):
            prefix = _typo_prefix(name)
            if prefix is not None:
                by_prefix.setdefault(prefix, {})[name[len(prefix) :]] = name

        unknown = sorted(
            key
            for key in {k.upper() for k in os.environ}
            if _typo_prefix(key) is not None and key not in known
        )
        hints: list[str] = []
        for key in unknown:
            prefix = _typo_prefix(key)
            assert prefix is not None
            candidates = by_prefix.get(prefix, {})
            match = difflib.get_close_matches(
                key[len(prefix) :], sorted(candidates), n=1, cutoff=0.6
            )
            if match:
                hints.append(f"{key} (did you mean {candidates[match[0]]}?)")
        if hints:
            raise ValueError(f"Unknown config variable(s): {', '.join(hints)}")
        return data

    @property
    def cors_origin_list(self) -> list[str]:
        """Return configured CORS origins as a cleaned list."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def llm_configured(self) -> bool:
        """Return whether an LLM API key is configured."""
        return bool(self.llm_api_key.strip())

    @property
    def resolved_llm_base_url(self) -> str:
        """Return the effective OpenAI-compatible base URL."""
        return self.llm_base_url.strip() or "https://api.openai.com/v1"

    @property
    def database_configured(self) -> bool:
        """Return whether a Postgres database URL is configured."""
        return bool(self.database_url.strip() or self.database_pooled_url.strip())

    @property
    def resolved_database_url(self) -> str:
        """Return the direct Postgres connection string, for migrations/DDL."""
        return self.database_url.strip() or self.database_pooled_url.strip()

    @property
    def resolved_pooled_database_url(self) -> str:
        """Return the pooled connection string for normal operations.

        Falls back to DATABASE_URL when DATABASE_POOLED_URL is unset.
        """
        return self.database_pooled_url.strip() or self.database_url.strip()

    @property
    def tinyfish_configured(self) -> bool:
        """Return whether a TinyFish API key is configured."""
        return bool(self.tinyfish_api_key.strip())

    @property
    def resolved_tinyfish_search_base_url(self) -> str:
        """Return the effective TinySearch base URL."""
        return self.tinyfish_search_base_url.strip() or DEFAULT_TINYFISH_SEARCH_BASE_URL

    @property
    def resolved_tinyfish_fetch_base_url(self) -> str:
        """Return the effective TinyFetch base URL."""
        return self.tinyfish_fetch_base_url.strip() or DEFAULT_TINYFISH_FETCH_BASE_URL
