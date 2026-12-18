"""Optional upstream pack for cooperative checkpoints, artifact pins, and managed bases."""

from .checkpoints import CheckpointHistory
from .fullstate import (
    HybridContinuationPassport,
    VerifiedCheckpointReceipt,
    can_prune_local_checkpoint,
    continuation_state,
    file_identity,
    inspect_fullstate_zip_metadata,
    select_latest_verified_checkpoint,
    validate_hybrid_continuation,
    verify_checkpoint,
)
from .pins import ArtifactPinRegistry, sha256_manifest, verify_object_store_release
from .promotion import current_base, promote_base

__all__ = [
    "ArtifactPinRegistry",
    "CheckpointHistory",
    "HybridContinuationPassport",
    "VerifiedCheckpointReceipt",
    "can_prune_local_checkpoint",
    "continuation_state",
    "current_base",
    "file_identity",
    "inspect_fullstate_zip_metadata",
    "promote_base",
    "select_latest_verified_checkpoint",
    "sha256_manifest",
    "validate_hybrid_continuation",
    "verify_checkpoint",
    "verify_object_store_release",
]
