from typing import Annotated, Any

from pydantic import Field, NonNegativeInt, PositiveInt
from pydantic_settings import BaseSettings

from app.helm.client import CHANGE_TIMEOUT_S, CHECK_TIMEOUT_S, GRACE_S

# Helm renders a missing chart value as an empty text, so an empty setting is a mistake in the deployment.
NonEmpty = Annotated[str, Field(min_length=1)]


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
    # The Helm API passes these settings of the platform to every chart. The first one is not called HOSTNAME, because
    # Kubernetes sets that variable to the name of the pod.
    PLATFORM_HOSTNAME: NonEmpty
    PLATFORM_PREFIX: NonEmpty
    SERVICES_NAMESPACE: NonEmpty
    ADMIN_NAMESPACE: NonEmpty
    REGISTRY_URL: NonEmpty
    BUILD_VERSION: NonEmpty
    PULL_POLICY: NonEmpty
    INTERNAL_CIDRS: list[str]
    # Charts that do not read `global.kaapana` yet find these values of the platform directly under `global`.
    LEGACY_GLOBAL: dict[str, Any]


settings = Settings()
