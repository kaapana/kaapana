from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DATABASE_URL: str = "postgresql://user:password@localhost:5432/data"
    ARTIFACTS_DIR: str = "./artifacts"

    MAX_SORT_RESULT_SIZE: int = 5000

    # Keycloak's discovery document names the token issuer and the JWKS URL.
    OPENID_CONFIG_URL: str | None = None
    OPENID_AUDIENCE: str = "kaapana"
    OPENID_CA_FILE: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
