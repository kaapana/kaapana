from pydantic import NonNegativeInt, PositiveInt
from pydantic_settings import BaseSettings

from app.helm.client import CHANGE_TIMEOUT_S, CHECK_TIMEOUT_S, GRACE_S


class Settings(BaseSettings):
    DATABASE_URL: str
    AII_SERVICE_URL: str = "http://aii-service.services.svc:8080"
    # These are the time limits of helm in seconds. The helm module explains them and provides the defaults.
    HELM_CHANGE_TIMEOUT_S: PositiveInt = CHANGE_TIMEOUT_S
    HELM_CHECK_TIMEOUT_S: PositiveInt = CHECK_TIMEOUT_S
    HELM_GRACE_S: NonNegativeInt = GRACE_S
    MAX_CHART_FILE_BYTES: int = 2 * 1024 * 1024
    MAX_UNPACKED_CHART_BYTES: int = 32 * 1024 * 1024
    MAX_CHART_FILE_ENTRIES: int = 2000


settings = Settings()
