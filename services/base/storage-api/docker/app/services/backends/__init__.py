from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Dict

from app.config import get_settings
from app.registry import StoreRegistry, load_registry

from .base import StorageBackend
from .pacs import PacsBackend
from .s3 import S3Backend

_BACKENDS = {"s3": S3Backend, "pacs": PacsBackend}


@dataclass(frozen=True)
class Stores:
    """The stores of the registry, each with the backend that acts on it."""

    default_upload_store: str
    backends: Dict[str, StorageBackend]


def build_stores(registry: StoreRegistry) -> Stores:
    return Stores(registry.default_upload_store, {store.id: _BACKENDS[store.type](store) for store in registry.stores})


@lru_cache
def get_stores() -> Stores:
    return build_stores(load_registry(get_settings().store_registry_file))


def create_buckets(stores: Stores) -> None:
    for backend in stores.backends.values():
        if isinstance(backend, S3Backend) and backend.config.accepts_uploads:
            backend.create_bucket()
