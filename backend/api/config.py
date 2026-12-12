from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Job Market Intelligence API"
    cors_origins: str = "http://localhost:5173"

    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.2
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 2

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
    def llm_base_url_host(self) -> str:
        """Return the host portion of the configured LLM base URL without credentials."""
        raw = self.resolved_llm_base_url
        candidate = raw if "://" in raw else f"https://{raw}"
        netloc = urlparse(candidate).netloc
        host = netloc.rsplit("@", 1)[-1].strip()
        return host or "invalid-url"
