"""Settings read from environment variables. Services subclass BaseServiceSettings."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class BaseServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    service_name: str = "service"
    service_version: str = "dev"
    log_level: str = "INFO"

    database_url: str | None = None
    db_pool_min: int = 1
    db_pool_max: int = 5
    db_acquire_timeout: float = 5.0
    db_pool_max_queries: int = 2000

    http_connect_timeout: float = 1.0
    http_read_timeout: float = 3.0
