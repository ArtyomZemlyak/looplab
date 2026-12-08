"""Optional upstream pack for cooperative checkpoints and managed bases."""

from .checkpoints import CheckpointHistory
from .promotion import current_base, promote_base

__all__ = ["CheckpointHistory", "current_base", "promote_base"]
