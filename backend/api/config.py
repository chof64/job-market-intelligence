import difflib
import os

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Env prefixes owned by this app. Vars under these prefixes that look like
# typos of known settings fail fast instead of being silently ignored.
_TYPO_PREFIXES = ("LLM_", "CORS_")


def _strip_typo_prefix(key: str) -> str:
    """Return key without its app prefix, for typo similarity comparison."""
    for prefix in _TYPO_PREFIXES:
        if key.startswith(prefix):
            return key[len(prefix) :]
    return key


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
    llm_timeout_seconds: float = Field(default=15.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)
    # Total budget for one chat turn, including every LLM call and tool step.
    # Must stay under the frontend's 60s request timeout so slow turns surface
    # the server's error instead of a client-side timeout nobody reads.
    chat_turn_timeout_seconds: float = Field(default=55.0, gt=0)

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
        # Compare the part after the shared prefix: the prefix itself inflates
        # similarity scores (LLM_FOO looks like LLM_MODEL) and causes false hits.
        suffixed = {_strip_typo_prefix(name): name for name in sorted(known)}
        unknown = sorted(
            key
            for key in {k.upper() for k in os.environ}
            if key.startswith(_TYPO_PREFIXES) and key not in known
        )
        hints: list[str] = []
        for key in unknown:
            match = difflib.get_close_matches(
                _strip_typo_prefix(key), sorted(suffixed), n=1, cutoff=0.6
            )
            if match:
                hints.append(f"{key} (did you mean {suffixed[match[0]]}?)")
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
