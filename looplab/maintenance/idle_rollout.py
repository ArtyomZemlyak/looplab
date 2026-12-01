"""Rollout preflight; the caller must keep these fences through the cutover."""
from contextlib import ExitStack, contextmanager
from pathlib import Path

from looplab.core.errors import ConfigRefusal
from looplab.core.runtime_build import runtime_build_info
from looplab.maintenance.backfill_applied_params import offline_run


@contextmanager
def idle_rollout(run_dirs: list[Path], *, expected_old: str, expected_new: str):
    """Fence an operator-declared, complete run set while admissions are externally stopped."""
    if not run_dirs or expected_old == expected_new:
        raise ConfigRefusal("rollout needs explicit run coverage and two distinct build stamps")
    if runtime_build_info()["package_sha256"] != expected_old:
        raise ConfigRefusal("loaded build differs from the declared old build")
    unique = sorted({path.resolve(strict=True) for path in run_dirs})
    with ExitStack() as stack:
        for path in unique:
            if not path.is_dir():
                raise ConfigRefusal("rollout run path is not a directory")
            reason = stack.enter_context(offline_run(path, hold=True))
            if reason:
                raise ConfigRefusal(f"rollout refused: {reason}")
        yield {"old_package_sha256": expected_old, "expected_new_package_sha256": expected_new,
               "offline_run_count": len(unique)}
