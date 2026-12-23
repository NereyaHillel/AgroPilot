from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE = Path(__file__).resolve().parent / ".env"


class Settings(BaseSettings):
    """Everything but the timeout is required. A missing value stops startup, naming the variable."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    registry_url: str = Field(min_length=1)
    planner_url: str = Field(min_length=1)
    database_url: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    aws_region: str = Field(min_length=1)
    upstream_timeout_seconds: float = Field(default=10.0, gt=0)
    # Langfuse tracing: off unless both keys are set.
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    langfuse_tracing_environment: str = "development"

    @field_validator("registry_url", "planner_url")
    @classmethod
    def _drop_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")
