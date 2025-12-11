import os
from airflow.api.common.experimental.pool import get_pool

BATCH_NAME = "batch"
AIRFLOW_WORKFLOW_DIR = "/kaapana/mounted/workflows/data"
PROCESSING_WORKFLOW_DIR = "/kaapana/mounted/data"
INSTANCE_NAME = os.getenv("INSTANCE_NAME", None)
KAAPANA_BUILD_VERSION = os.getenv("KAAPANA_BUILD_VERSION", None)
ADMIN_NAMESPACE = os.getenv("ADMIN_NAMESPACE", None)
SERVICES_NAMESPACE = os.getenv("SERVICES_NAMESPACE", None)
EXTENSIONS_NAMESPACE = os.getenv("EXTENSIONS_NAMESPACE", None)
PLATFORM_PREFIX = os.environ["PLATFORM_PREFIX"] # environ will raise KeyError if not set
DEFAULT_PROJECT_NAMESPACE = f"{PLATFORM_PREFIX}-project-admin"
PULL_POLICY_IMAGES = os.getenv("PULL_POLICY_IMAGES", "IfNotPresent")
DEFAULT_REGISTRY = os.getenv("DEFAULT_REGISTRY", None)
KAAPANA_BUILD_VERSION = os.getenv("KAAPANA_BUILD_VERSION", None)
PLATFORM_VERSION = os.getenv("PLATFORM_VERSION", None)
GPU_SUPPORT = True if os.getenv("GPU_SUPPORT", "False").lower() == "true" else False
DEV_MODE = os.getenv("DEV_MODE", "False").lower() == "true"
OIDC_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", None)
SYSTEM_USER_PASSWORD = os.getenv("SYSTEM_USER_PASSWORD")
#UPLAOD PORTAL
UPLOAD_PORTAL_PACS = os.getenv("UPLOAD_PORTAL_PACS", None)
UPLOAD_PORTAL_PORT = os.getenv("UPLOAD_PORTAL_PORT", None)
UPLAOD_PORTAL_AE_TITLE = os.getenv("UPLOAD_PORTAL_AE_TITLE", None)


# Deprecated kept for backwards compatibility
WORKFLOW_DIR = AIRFLOW_WORKFLOW_DIR
BUILD_VERSION = KAAPANA_BUILD_VERSION

try:
    GPU_COUNT = int(get_pool(name="NODE_GPU_COUNT").slots)
except Exception as e:
    GPU_COUNT = 0

try:
    CPU_CORE_COUNT = int(get_pool(name="NODE_CPU_CORES").slots)
except Exception as e:
    CPU_CORE_COUNT = 1
