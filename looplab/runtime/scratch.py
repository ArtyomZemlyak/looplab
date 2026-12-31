"""Re-export of LoopLab scratch directory utilities."""

from looplab.protocol.scratch import is_tmpfs_path, resolve_scratch_dir, scratch_tempdir

__all__ = [
    "is_tmpfs_path",
    "resolve_scratch_dir",
    "scratch_tempdir",
]
