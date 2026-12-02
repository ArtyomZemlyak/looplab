"""Bounded readiness probe for optional machine-local FUSE/geesefs fixtures under `/home/jovyan/data`."""
from __future__ import annotations

import threading
from pathlib import Path


def optional_host_path_ready(path: Path | str, *, is_dir: bool = False, timeout_s: float = 2.0) -> bool:
    """Check whether an optional host path exists without hanging forever on a wedged FUSE mount."""
    target = Path(path)
    box: dict[str, bool] = {}

    def _probe() -> None:
        try:
            box["ok"] = target.is_dir() if is_dir else target.exists()
        except OSError:
            box["ok"] = False

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout=timeout_s)
    return bool(not t.is_alive() and box.get("ok"))


def optional_host_call(fn, *, timeout_s: float = 5.0):
    """Run an optional FUSE fixture read with a hard join bound; returns `(ok, value)`."""
    box: dict = {}

    def _run() -> None:
        try:
            box["val"] = fn()
            box["ok"] = True
        except Exception as exc:  # noqa: BLE001 — test helper forwards or skips on wedged FUSE
            box["exc"] = exc
            box["ok"] = False

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=timeout_s)
    if t.is_alive():
        return False, None
    if not box.get("ok"):
        raise box["exc"]
    return True, box["val"]
