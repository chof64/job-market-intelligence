"""OpenAI-compatible chat model factory configured via environment variables."""

from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from api.config import Settings


class LLMConfigurationError(RuntimeError):
    """Raised when required LLM provider configuration is missing."""


def get_chat_model(
    settings: Settings | None = None,
    *,
    temperature: float | None = None,
) -> ChatOpenAI:
    """Create a configured OpenAI-compatible ChatOpenAI client."""
    resolved_settings = settings or Settings()
    if not resolved_settings.llm_configured:
        raise LLMConfigurationError(
            "LLM_API_KEY is not configured. Set LLM_API_KEY in backend/.env."
        )

    return ChatOpenAI(
        model=resolved_settings.llm_model,
        api_key=SecretStr(resolved_settings.llm_api_key.strip()),
        base_url=resolved_settings.resolved_llm_base_url,
        temperature=resolved_settings.llm_temperature if temperature is None else temperature,
        timeout=resolved_settings.llm_timeout_seconds,
        max_retries=resolved_settings.llm_max_retries,
    )
