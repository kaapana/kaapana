from functools import lru_cache
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the storage-api.

    The stores, with their credentials, timeouts and attempts, are in the store registry (``STORE_REGISTRY_FILE``,
    see ``app.registry``); storage-api acts on them with that access of its own.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://user:password@localhost:5432/storage"
    store_registry_file: str = "/etc/storage-api/stores.yaml"
    data_api_url: str = "http://data-api.services.svc/v1"
    aii_url: str = "http://aii-service.services.svc:8080"
    max_upload_bytes: int = 10 * 1024**3

    # Keycloak's discovery document names the token issuer and the JWKS URL.
    openid_config_url: Optional[str] = None
    openid_audience: str = "kaapana"
    openid_ca_file: Optional[str] = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
