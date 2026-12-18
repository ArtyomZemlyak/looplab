"""Universal multi-agent review, arbitration, and primary-source verification pack."""

from .panel import (
    FINDING_SCHEMA,
    LITERATURE_OUTPUT_SCHEMA,
    SCHEMA_VERSION,
    PanelConfig,
    ReviewPanel,
    ReviewQueue,
    RoleArtifact,
    RoleProfile,
    build_role_output_schema,
    cycle_id,
    deep_research,
    overlaps,
    role_output_verifier,
    verify_source,
)

PACK_ID = "pack:review"

__all__ = [
    "FINDING_SCHEMA",
    "LITERATURE_OUTPUT_SCHEMA",
    "PACK_ID",
    "PanelConfig",
    "ReviewPanel",
    "ReviewQueue",
    "RoleArtifact",
    "RoleProfile",
    "SCHEMA_VERSION",
    "build_role_output_schema",
    "cycle_id",
    "deep_research",
    "overlaps",
    "role_output_verifier",
    "verify_source",
]
