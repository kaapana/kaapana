from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the dicomweb-api."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    data_api_url: str = "http://data-api.services.svc/v1"
    storage_api_url: str = "http://storage-api.services.svc"


@lru_cache
def get_settings() -> Settings:
    return Settings()
