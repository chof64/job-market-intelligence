import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from pytest import MonkeyPatch

from api.config import Settings
from api.main import create_app


@pytest.fixture(autouse=True)
def _clean_prefixed_env(monkeypatch: MonkeyPatch) -> None:
    """Strip ambient app env vars so each test starts from defaults."""
    prefixes = (
        "LLM_",
        "CORS_",
        "DATABASE_",
        "TINYFISH_",
        "INGEST_",
        "ANALYSIS_",
        "COMPACTION_",
    )
    for key in [k for k in os.environ if k.upper().startswith(prefixes)]:
        monkeypatch.delenv(key, raising=False)


def test_valid_config_loads_defaults(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings()
    assert settings.llm_ttft_timeout_seconds == 30.0
    assert settings.llm_stream_idle_timeout_seconds == 15.0
    assert settings.llm_max_retries == 2
    assert settings.llm_temperature == 0.2
    assert create_app() is not None


def test_negative_provider_timeouts_rejected(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TTFT_TIMEOUT_SECONDS", "-5")
    with pytest.raises(ValidationError):
        Settings()
    monkeypatch.delenv("LLM_TTFT_TIMEOUT_SECONDS")
    monkeypatch.setenv("LLM_STREAM_IDLE_TIMEOUT_SECONDS", "-5")
    with pytest.raises(ValidationError):
        Settings()


def test_zero_provider_timeouts_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(llm_ttft_timeout_seconds=0)
    with pytest.raises(ValidationError):
        Settings(llm_stream_idle_timeout_seconds=0)


def test_negative_retries_rejected(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MAX_RETRIES", "-1")
    with pytest.raises(ValidationError):
        Settings()


def test_zero_retries_allowed() -> None:
    assert Settings(llm_max_retries=0).llm_max_retries == 0


def test_temperature_out_of_range_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(llm_temperature=-0.5)
    with pytest.raises(ValidationError):
        Settings(llm_temperature=2.5)


def test_env_typo_rejected_with_hint(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TTFT_TIMEOU_SECONDS", "5")
    with pytest.raises(ValidationError, match="did you mean LLM_TTFT_TIMEOUT_SECONDS"):
        Settings()


def test_short_typo_still_rejected(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGIN", "http://a.test")
    with pytest.raises(ValidationError, match="did you mean CORS_ORIGINS"):
        Settings()


def test_foreign_prefixed_var_ignored(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_FOO", "1")
    assert Settings().llm_ttft_timeout_seconds == 30.0


def test_dotenv_typo_rejected(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    tmp_path.joinpath(".env").write_text("LLM_TTFT_TIMEOU_SECONDS=5\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings()


def test_database_defaults_to_unconfigured() -> None:
    settings = Settings()
    assert settings.database_url == ""
    assert settings.database_pooled_url == ""
    assert settings.database_configured is False
    assert settings.resolved_database_url == ""
    assert settings.resolved_pooled_database_url == ""
    assert settings.database_pool_min_size == 1
    assert settings.database_pool_max_size == 10


def test_database_url_loads_from_env(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/jmi")
    settings = Settings()
    assert settings.database_configured is True
    assert settings.resolved_database_url == "postgresql://postgres:postgres@localhost:5432/jmi"
    # Pooled operations fall back to the direct URL when unset.
    assert (
        settings.resolved_pooled_database_url == "postgresql://postgres:postgres@localhost:5432/jmi"
    )


def test_blank_database_url_means_unconfigured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "   ")
    settings = Settings()
    assert settings.database_url == ""
    assert settings.database_configured is False


def test_non_postgres_database_url_rejected() -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(database_url="mysql://localhost/db")


def test_pooled_url_used_for_operations_when_set(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/jmi")
    monkeypatch.setenv("DATABASE_POOLED_URL", "postgresql://postgres:postgres@localhost:6543/jmi")
    settings = Settings()
    assert settings.database_configured is True
    assert settings.resolved_database_url == "postgresql://postgres:postgres@localhost:5432/jmi"
    assert (
        settings.resolved_pooled_database_url == "postgresql://postgres:postgres@localhost:6543/jmi"
    )


def test_blank_pooled_url_falls_back_to_direct(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/jmi")
    monkeypatch.setenv("DATABASE_POOLED_URL", "   ")
    settings = Settings()
    assert settings.database_pooled_url == ""
    assert (
        settings.resolved_pooled_database_url == "postgresql://postgres:postgres@localhost:5432/jmi"
    )


def test_pooled_url_alone_configures_database(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOLED_URL", "postgresql://postgres:postgres@localhost:6543/jmi")
    settings = Settings()
    assert settings.database_configured is True
    assert (
        settings.resolved_pooled_database_url == "postgresql://postgres:postgres@localhost:6543/jmi"
    )
    assert settings.resolved_database_url == "postgresql://postgres:postgres@localhost:6543/jmi"


def test_non_postgres_pooled_url_rejected() -> None:
    with pytest.raises(ValidationError, match="DATABASE_POOLED_URL"):
        Settings(database_pooled_url="mysql://localhost/db")


def test_pool_min_above_max_rejected() -> None:
    with pytest.raises(ValidationError, match="DATABASE_POOL_MIN_SIZE"):
        Settings(database_pool_min_size=5, database_pool_max_size=2)


def test_database_typo_rejected_with_hint(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_UR", "postgresql://localhost/db")
    with pytest.raises(ValidationError, match="did you mean DATABASE_URL"):
        Settings()


def test_pooled_url_typo_rejected_with_hint(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_POOLED_UR", "postgresql://localhost/db")
    with pytest.raises(ValidationError, match="did you mean DATABASE_POOLED_URL"):
        Settings()


def test_foreign_database_prefixed_var_ignored(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_FOO", "1")
    assert Settings().database_configured is False


def test_tinyfish_defaults_to_unconfigured() -> None:
    settings = Settings()
    assert settings.tinyfish_api_key == ""
    assert settings.tinyfish_configured is False
    assert settings.tinyfish_timeout_seconds == 150.0
    assert settings.tinyfish_per_url_timeout_ms == 30000
    assert settings.tinyfish_max_results == 8
    assert settings.tinyfish_max_urls == 5
    assert settings.tinyfish_max_chars == 6000
    assert settings.tinyfish_search_per_minute == 30
    assert settings.tinyfish_fetch_urls_per_minute == 150
    assert settings.resolved_tinyfish_search_base_url == "https://api.search.tinyfish.ai"
    assert settings.resolved_tinyfish_fetch_base_url == "https://api.fetch.tinyfish.ai"


def test_tinyfish_loads_from_env(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "[REDACTED]")
    monkeypatch.setenv("TINYFISH_MAX_URLS", "3")
    settings = Settings()
    assert settings.tinyfish_configured is True
    assert settings.tinyfish_max_urls == 3


def test_blank_tinyfish_key_means_unconfigured(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEY", "   ")
    assert Settings().tinyfish_configured is False


def test_tinyfish_bounds_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(tinyfish_max_urls=11)
    with pytest.raises(ValidationError):
        Settings(tinyfish_per_url_timeout_ms=0)
    with pytest.raises(ValidationError):
        Settings(tinyfish_timeout_seconds=0)


def test_tinyfish_typo_rejected_with_hint(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_API_KEI", "[REDACTED]")
    with pytest.raises(ValidationError, match="did you mean TINYFISH_API_KEY"):
        Settings()


def test_foreign_tinyfish_prefixed_var_ignored(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("TINYFISH_FOO", "1")
    assert Settings().tinyfish_configured is False


def test_ingest_defaults_and_env_overrides(monkeypatch: MonkeyPatch) -> None:
    defaults = Settings()
    assert defaults.ingest_enabled is True
    assert defaults.ingest_interval_hours == 24.0
    assert defaults.ingest_max_pages == 10
    assert defaults.ingest_page_delay_seconds == 1.0
    assert defaults.ingest_timeout_seconds == 30.0
    assert defaults.ingest_max_retries == 2

    monkeypatch.setenv("INGEST_ENABLED", "false")
    monkeypatch.setenv("INGEST_INTERVAL_HOURS", "12")
    monkeypatch.setenv("INGEST_MAX_PAGES", "5")
    custom = Settings()
    assert custom.ingest_enabled is False
    assert custom.ingest_interval_hours == 12.0
    assert custom.ingest_max_pages == 5


def test_ingest_bounds_and_typo_rejected(monkeypatch: MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        Settings(ingest_interval_hours=0)
    with pytest.raises(ValidationError):
        Settings(ingest_max_pages=0)
    with pytest.raises(ValidationError):
        Settings(ingest_page_delay_seconds=-1)

    monkeypatch.setenv("INGEST_INTERVAL_HOUR", "24")
    with pytest.raises(ValidationError, match="did you mean INGEST_INTERVAL_HOURS"):
        Settings()
    monkeypatch.delenv("INGEST_INTERVAL_HOUR")

    # Shared suffixes across prefixes must suggest the same-prefix setting.
    monkeypatch.setenv("INGEST_MAX_RETRIE", "3")
    with pytest.raises(ValidationError, match="did you mean INGEST_MAX_RETRIES"):
        Settings()
    monkeypatch.delenv("INGEST_MAX_RETRIE")

    monkeypatch.setenv("INGEST_TIMEOUT_SECOND", "30")
    with pytest.raises(ValidationError, match="did you mean INGEST_TIMEOUT_SECONDS"):
        Settings()


def test_analysis_defaults_overrides_bounds_and_typos(monkeypatch: MonkeyPatch) -> None:
    defaults = Settings()
    assert defaults.analysis_enabled is True
    assert defaults.analysis_enrich_interval_hours == 1.0
    assert defaults.analysis_enrich_batch_size == 200
    assert defaults.analysis_enrich_max_batches == 50
    assert defaults.analysis_fx_refresh_enabled is True
    assert defaults.analysis_fx_refresh_hours == 24.0
    assert defaults.analysis_rollup_interval_hours == 24.0
    assert defaults.analysis_stale_posting_days == 14
    assert defaults.analysis_min_salary_sample == 5
    assert defaults.analysis_min_skill_pair_count == 3

    monkeypatch.setenv("ANALYSIS_ENABLED", "false")
    monkeypatch.setenv("ANALYSIS_ENRICH_INTERVAL_HOURS", "2.5")
    monkeypatch.setenv("ANALYSIS_ENRICH_BATCH_SIZE", "100")
    monkeypatch.setenv("ANALYSIS_FX_REFRESH_ENABLED", "false")
    monkeypatch.setenv("ANALYSIS_ROLLUP_INTERVAL_HOURS", "12")
    monkeypatch.setenv("ANALYSIS_STALE_POSTING_DAYS", "21")
    monkeypatch.setenv("ANALYSIS_MIN_SALARY_SAMPLE", "8")
    monkeypatch.setenv("ANALYSIS_MIN_SKILL_PAIR_COUNT", "4")
    custom = Settings()
    assert custom.analysis_enabled is False
    assert custom.analysis_enrich_interval_hours == 2.5
    assert custom.analysis_enrich_batch_size == 100
    assert custom.analysis_fx_refresh_enabled is False
    assert custom.analysis_rollup_interval_hours == 12.0
    assert custom.analysis_stale_posting_days == 21
    assert custom.analysis_min_salary_sample == 8
    assert custom.analysis_min_skill_pair_count == 4

    with pytest.raises(ValidationError):
        Settings(analysis_enrich_interval_hours=0)
    with pytest.raises(ValidationError):
        Settings(analysis_enrich_batch_size=0)
    with pytest.raises(ValidationError):
        Settings(analysis_fx_refresh_hours=0)
    with pytest.raises(ValidationError):
        Settings(analysis_rollup_interval_hours=0)
    with pytest.raises(ValidationError):
        Settings(analysis_stale_posting_days=0)

    monkeypatch.setenv("ANALYSIS_ENRICH_BATCH_SIZ", "100")
    with pytest.raises(ValidationError, match="did you mean ANALYSIS_ENRICH_BATCH_SIZE"):
        Settings()


def test_compaction_defaults_overrides_bounds_and_typos(monkeypatch: MonkeyPatch) -> None:
    defaults = Settings()
    assert defaults.compaction_enabled is True
    assert defaults.compaction_trigger_tokens == 8000
    assert defaults.compaction_keep_last_turns == 2
    assert defaults.compaction_summary_max_tokens == 1000
    assert defaults.compaction_max_messages == 24

    monkeypatch.setenv("COMPACTION_ENABLED", "false")
    monkeypatch.setenv("COMPACTION_TRIGGER_TOKENS", "4000")
    monkeypatch.setenv("COMPACTION_KEEP_LAST_TURNS", "1")
    monkeypatch.setenv("COMPACTION_SUMMARY_MAX_TOKENS", "500")
    monkeypatch.setenv("COMPACTION_MAX_MESSAGES", "12")
    custom = Settings()
    assert custom.compaction_enabled is False
    assert custom.compaction_trigger_tokens == 4000
    assert custom.compaction_keep_last_turns == 1
    assert custom.compaction_summary_max_tokens == 500
    assert custom.compaction_max_messages == 12

    with pytest.raises(ValidationError):
        Settings(compaction_trigger_tokens=0)
    with pytest.raises(ValidationError):
        Settings(compaction_keep_last_turns=0)
    with pytest.raises(ValidationError):
        Settings(compaction_summary_max_tokens=0)
    with pytest.raises(ValidationError):
        Settings(compaction_max_messages=0)

    monkeypatch.setenv("COMPACTION_TRIGGER_TOKEN", "4000")
    with pytest.raises(ValidationError, match="did you mean COMPACTION_TRIGGER_TOKENS"):
        Settings()
    monkeypatch.delenv("COMPACTION_TRIGGER_TOKEN")

    monkeypatch.setenv("COMPACTION_FOO", "1")
    assert Settings().compaction_enabled is False
