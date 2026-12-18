"""Optional publish pack for multi-mirror publication bundles, registry chains, and bounded memory."""

from .governance import (
    BUG_PROOFS,
    DEFAULT_KNOWLEDGE_TYPES,
    DEFAULT_TRANSITIONS,
    PublicationBundleCoordinator,
    PublicationBundleStatus,
    RegistryConflict,
    RegistryJournal,
    publication_draft,
    sync_mirrors,
    update_memory,
    verify_attachments,
)

PACK_ID = "pack:publish"

__all__ = [
    "BUG_PROOFS",
    "DEFAULT_KNOWLEDGE_TYPES",
    "DEFAULT_TRANSITIONS",
    "PACK_ID",
    "PublicationBundleCoordinator",
    "PublicationBundleStatus",
    "RegistryConflict",
    "RegistryJournal",
    "publication_draft",
    "sync_mirrors",
    "update_memory",
    "verify_attachments",
]
