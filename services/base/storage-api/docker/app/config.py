from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the storage-api.

    The service holds no static store credentials: it forwards the caller's
    access token to each store (DICOMweb bearer / S3 web-identity token exchange).
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    dicom_wadors_endpoint: str = ""
    dicom_stowrs_endpoint: str = ""
    s3_endpoint_url: str = ""  # with scheme, e.g. http://host:9000; the token exchange (STS) is posted to it too
    s3_region: str = "us-east-1"  # SigV4 signs requests with it
    # Per store request, attempts include the first. A frozen store costs attempts x read timeout per request.
    s3_connect_timeout: float = 10
    s3_read_timeout: float = 60
    s3_max_attempts: int = 4
    max_upload_bytes: int = 10 * 1024**3


@lru_cache
def get_settings() -> Settings:
    return Settings()
