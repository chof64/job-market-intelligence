import difflib
import os
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Env prefixes owned by this app. Unknown vars under these prefixes are treated
# as typos (e.g. LLM_TIMEOU_SECONDS) and fail fast instead of being ignored.
_TYPO_PREFIXES = ("LLM_", "CORS_")


def _dotenv_keys(env_file: str = ".env") -> set[str]:
    """Return uppercased KEY names declared in the dotenv file, if readable."""
    try:
        text = Path(env_file).read_text(encoding="utf-8")
    except OSError:
        return set()
    keys: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip().strip("'\"")
        if key:
            keys.add(key.upper())
    return keys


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
    llm_timeout_seconds: float = Field(default=30.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_prefixed_vars(cls, data: object) -> object:
        """Fail fast on likely-typo env vars like LLM_TIMEOU_SECONDS.

        pydantic-settings only reads known fields, so a typo'd env var would
        otherwise be silently ignored and the default used instead.
        """
        known = {name.upper() for name in cls.model_fields}
        candidates = {k.upper() for k in os.environ} | _dotenv_keys()
        unknown = sorted(
            key for key in candidates if key.startswith(_TYPO_PREFIXES) and key not in known
        )
        if unknown:
            hints: list[str] = []
            for key in unknown:
                match = difflib.get_close_matches(key, sorted(known), n=1, cutoff=0.6)
                hints.append(f"{key} (did you mean {match[0]}?)" if match else key)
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
