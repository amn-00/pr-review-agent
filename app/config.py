from functools import lru_cache
from typing import Literal

from pydantic import PostgresDsn, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """The only setting migrations need, so `alembic upgrade` runs without GitHub secrets.

    Field names map to env vars case-insensitively: `database_url` reads DATABASE_URL.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: PostgresDsn = PostgresDsn(
        "postgresql+asyncpg://postgres:postgres@localhost:5432/pr_review"
    )


class Settings(DatabaseSettings):
    """Everything the API and worker need. All of it comes from env vars (or .env)."""

    environment: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    redis_url: RedisDsn = RedisDsn("redis://localhost:6379/0")

    # GitHub App. No defaults: the app must not start without them.
    github_app_id: str
    # PEM contents. Escaped "\n" sequences are allowed so the key fits on one line in .env.
    github_app_private_key: SecretStr
    github_webhook_secret: SecretStr

    groq_api_key: SecretStr
    # Both must support strict structured outputs (json_schema); the gpt-oss models do.
    # The main model runs the correctness and security lanes; the small one runs
    # maintainability. Each model has its own Groq rate limits, so splitting adds capacity.
    groq_model: str = "openai/gpt-oss-120b"
    groq_small_model: str = "openai/gpt-oss-20b"

    # Semgrep needs a few hundred MB of memory and its own install (see the Dockerfile), so
    # it is off unless asked for. Ruff always runs.
    semgrep_enabled: bool = False

    # The verification agent checks each finding before it's posted (on GROQ_MODEL). Off means
    # pipeline only: every finding that passes aggregation is posted, as before Phase 4.
    agent_enabled: bool = True

    # Run the arq worker inside the API process. Render's free tier has no background workers,
    # so prod runs one process. Locally, docker-compose runs the worker as its own container.
    run_worker_in_api: bool = False

    @field_validator("github_webhook_secret")
    @classmethod
    def _secret_not_empty(cls, secret: SecretStr) -> SecretStr:
        # An empty secret is a key anyone can sign webhooks with.
        if not secret.get_secret_value():
            raise ValueError("must not be empty")
        return secret

    def github_private_key_pem(self) -> str:
        return self.github_app_private_key.get_secret_value().replace("\\n", "\n")


@lru_cache
def get_settings() -> Settings:
    return Settings()
