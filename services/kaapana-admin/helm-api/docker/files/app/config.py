from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str
    MAX_CHART_FILE_BYTES: int = 2 * 1024 * 1024
    MAX_UNPACKED_CHART_BYTES: int = 32 * 1024 * 1024
    MAX_CHART_FILE_ENTRIES: int = 2000


settings = Settings()
