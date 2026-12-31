"""Private namespace provisioning and Postgres-backed registry (ADR 0013)."""

from .allowlist import (
    authorize_private_namespace,
    authorize_private_record,
    caller_from_request,
    is_private_namespace_node,
    retention_days_for,
)
from .models import DEFAULT_RETENTION_DAYS, Namespace
from .provision import ProvisionError, provision_namespace
from .store import (
    InMemoryNamespaceStore,
    NamespaceStore,
    PostgresNamespaceStore,
    configure_namespace_store,
    get_namespace,
    get_namespace_store,
    list_namespaces,
    register_namespace,
    reset_namespace_store,
)
from .validation import RESERVED_SLUGS, is_reserved_slug, is_valid_slug, normalize_slug

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "RESERVED_SLUGS",
    "InMemoryNamespaceStore",
    "Namespace",
    "NamespaceStore",
    "PostgresNamespaceStore",
    "ProvisionError",
    "authorize_private_namespace",
    "authorize_private_record",
    "caller_from_request",
    "configure_namespace_store",
    "get_namespace",
    "get_namespace_store",
    "is_private_namespace_node",
    "is_reserved_slug",
    "is_valid_slug",
    "list_namespaces",
    "normalize_slug",
    "provision_namespace",
    "register_namespace",
    "reset_namespace_store",
    "retention_days_for",
]
