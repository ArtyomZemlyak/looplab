"""Portable SQLite journal snapshots. Only closed bytes cross the storage boundary."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from time import monotonic
from tempfile import TemporaryDirectory
from uuid import uuid4

from .migrations import get_meta
from .sqlite_store import SQLiteAuthorityStore, check_local_filesystem

_AUTHORITY = "authority.sqlite"
_LATEST = "LATEST_SNAPSHOT.json"
_MANIFEST = "snapshot_manifest.json"
_JOURNALS = {
    _AUTHORITY, "allocator.sqlite", "blades.sqlite", "publications.sqlite", "supervisor.sqlite",
    "agent_invocations.sqlite", "waves.sqlite", "wiki_sync.sqlite", "mlflow_spool",
}
_NAME = re.compile(r"snap-([a-z0-9]+)-([0-9]+)-([a-f0-9]{64})\.tar")
_PACKAGE_ROOT = str(Path(__file__).resolve().parents[3])


def _subprocess_env() -> dict[str, str]:
    existing = os.environ.get("PYTHONPATH")
    return {**os.environ, "PYTHONPATH": f"{_PACKAGE_ROOT}{os.pathsep}{existing}" if existing else _PACKAGE_ROOT}


def _allowed(name: str) -> bool:
    return name in _JOURNALS or bool(re.fullmatch(
        r"knowledge-[a-f0-9]+\.sqlite|[\w-]+_pack/(?![^/]*(?:vault|alpha|lockbox|protected))[\w.-]+\.sqlite",
        name, re.IGNORECASE,
    ))


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _verify_sqlite(path: Path) -> None:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"Invalid database {path.name}")


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if not isfinite(seconds) or seconds <= 0:
        raise ValueError("Snapshot deadline exceeded")
    return seconds


def _snapshot(source: Path, work: Path, deadline: float) -> tuple[Path, dict]:
    authority = source / _AUTHORITY
    if not authority.is_file() or authority.is_symlink():
        raise ValueError("Missing local authority")
    from ._sqlite_backup import _backup

    _backup(authority, work / _AUTHORITY, min(15000, int(_remaining(deadline) * 1000)))
    with closing(sqlite3.connect(work / _AUTHORITY)) as db:
        incarnation = get_meta(db.cursor(), "store_incarnation_id")
        seq = db.execute("SELECT COALESCE(MAX(seq),0) FROM journal_events").fetchone()[0]
    files = {}
    inputs = [*source.iterdir(), *(file for folder in source.glob("*_pack") if not folder.is_symlink()
                                 and folder.is_dir() for file in folder.glob("*.sqlite"))]
    for path in sorted(inputs):
        name = path.relative_to(source).as_posix()
        if not _allowed(name):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular local journal")
        local = work / name
        if name != _AUTHORITY:
            local.parent.mkdir(exist_ok=True)
            with (closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                          timeout=min(0.1, _remaining(deadline)))) as src,
                  closing(sqlite3.connect(local)) as dst):
                src.backup(dst, pages=128, sleep=0.02, progress=lambda *_: _remaining(deadline))
                if dst.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise ValueError("Cannot close snapshot WAL")
        _verify_sqlite(local)
        files[name] = {"size": local.stat().st_size, "sha256": _digest(local)}
    manifest = {"created_utc": datetime.now(timezone.utc).isoformat(), "store_incarnation_id": incarnation,
                "authority_cursor_seq": seq, "files": files}
    (work / _MANIFEST).write_text(json.dumps(manifest, sort_keys=True))
    archive = work / "bundle.tar"
    with tarfile.open(archive, "w") as tar:
        for name in (_MANIFEST, *files):
            tar.add(work / name, arcname=name, recursive=False)
    return archive, manifest


def _copy(source: Path, destination: Path, expected: str) -> None:
    with source.open("rb") as reader, destination.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 1024**2)
        writer.flush()
        os.fsync(writer.fileno())
    if _digest(destination) != expected:
        raise ValueError("Snapshot readback digest mismatch")


def _publish(source: Path, target: Path, digest: str, incarnation: str, seq: int, keep: int) -> str:
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f"snap-{incarnation}-{seq}-{digest}.tar"
    if not _NAME.fullmatch(name):
        raise ValueError("Invalid snapshot identity")
    part = target / (uuid4().hex + ".part")
    archive = target / name
    try:
        _copy(source, part, digest)
        os.replace(part, archive)
        if _digest(archive) != digest:
            raise ValueError("Published snapshot digest mismatch")
        with part.open("x") as stream:
            json.dump({"archive": name, "bundle_sha256": digest, "authority_cursor_seq": seq}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, target / _LATEST)
    finally:
        part.unlink(missing_ok=True)
    older = [(int(matched[2]), item) for item in target.glob(f"snap-{incarnation}-*.tar")
             if item != archive and (matched := _NAME.fullmatch(item.name))]
    for _, item in sorted(older, key=lambda row: (row[0], row[1].stat().st_mtime_ns), reverse=True)[keep - 1:]:
        item.unlink()
    return str(archive)


def _fetch(source: Path, local: Path) -> str:
    if source.is_dir():
        marker = json.loads((source / _LATEST).read_bytes())
        name = marker["archive"]
        match = _NAME.fullmatch(name)
        if not match or marker["bundle_sha256"] != match[3]:
            raise ValueError("Invalid snapshot pointer")
        source = source / name
    match = _NAME.fullmatch(source.name)
    if not match or source.is_symlink():
        raise ValueError("Expected a versioned snapshot")
    _copy(source, local, match[3])
    return match[3]


def _transfer(timeout_s: float, *args: object) -> str:
    if not isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("A finite positive transfer timeout is required")
    try:
        result = subprocess.run([sys.executable, "-m", "looplab.adapters.authority.state_backup", *map(str, args)],
                                capture_output=True, timeout=timeout_s, check=True, text=True, env=_subprocess_env())
    except subprocess.SubprocessError as exc:
        raise ValueError("Snapshot transfer or readback failed") from exc
    return result.stdout.strip()


def backup_state_bundle(
    state_dir: Path, destination: Path, *, timeout_s: float = 60, keep_last: int = 5, volatile_demo: bool = False,
) -> Path:
    import fcntl

    deadline = monotonic() + timeout_s
    source = Path(state_dir).resolve()
    check_local_filesystem(source, volatile_demo=volatile_demo, local_demo_only=True)
    if type(keep_last) is not int or keep_last < 1:
        raise ValueError("Keep at least one snapshot")
    with (source / ".snapshot.lock").open("a") as lock, TemporaryDirectory(dir=source) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Bound even blocking SQLite calls, quick_check, hashing and tar writes by the same deadline.
        meta = json.loads(_transfer(_remaining(deadline), "snapshot", source, tmp, deadline))
        return Path(_transfer(_remaining(deadline), "publish", Path(tmp) / "bundle.tar",
                              Path(destination).absolute(), *meta, keep_last))


def _unpack(archive: Path, work: Path) -> dict:
    with tarfile.open(archive, "r:") as tar:
        first = tar.next()
        if not first or first.name != _MANIFEST or not first.isfile() or not 1 <= first.size <= 1024**2:
            raise ValueError("Snapshot manifest missing")
        manifest = json.load(tar.extractfile(first))
        pending = dict(manifest["files"])
        if _AUTHORITY not in pending or not all(_allowed(name) for name in pending):
            raise ValueError("Invalid journal inventory")
        while member := tar.next():
            entry = pending.pop(member.name, None)
            if not entry or not member.isfile() or member.size != entry["size"]:
                raise ValueError("Unexpected archive member")
            path = work / member.name
            path.parent.mkdir(exist_ok=True)
            with tar.extractfile(member) as reader, path.open("xb") as stream:
                shutil.copyfileobj(reader, stream)
            if _digest(path) != entry["sha256"]:
                raise ValueError("Journal digest mismatch")
            _verify_sqlite(path)
        if pending:
            raise ValueError("Missing snapshot journals")
    return manifest


def restore_state_bundle(
    snapshot: Path, destination: Path, *, timeout_s: float = 60, volatile_demo: bool = False,
) -> SQLiteAuthorityStore:
    target = Path(destination).absolute()
    check_local_filesystem(target, volatile_demo=volatile_demo, local_demo_only=True)
    if target.exists() or target.is_symlink():
        raise ValueError("Restore requires a new state directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        work = Path(tmp)
        bundle = work / "bundle.tar"
        _transfer(timeout_s, "fetch", Path(snapshot).absolute(), bundle)
        restored = work / "state"
        restored.mkdir(mode=0o700)
        try:
            manifest = _unpack(bundle, restored)
            backup = work / _AUTHORITY
            (restored / _AUTHORITY).rename(backup)
            store = SQLiteAuthorityStore.restore(backup, restored / _AUTHORITY, volatile_demo=volatile_demo)
            # Reservations and placement queue belong to the superseded incarnation.
            # Keep their complete ledger for the operator's reconciliation, never replay old leases.
            allocator = restored / "allocator.sqlite"
            if allocator.exists():
                with closing(sqlite3.connect(allocator)) as ledger:
                    tables = {r[0] for r in ledger.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                    held = "occupancy" in tables and ledger.execute("SELECT 1 FROM occupancy LIMIT 1").fetchone()
                    queued = "queue" in tables and ledger.execute("SELECT 1 FROM queue LIMIT 1").fetchone()
                if held or queued:
                    prior = restored / "prior-incarnation"
                    prior.mkdir()
                    allocator.rename(prior / allocator.name)
            health = store.health()
            if not health.reconciliation_required or health.store_incarnation_id == manifest["store_incarnation_id"]:
                raise ValueError("Missing restore fence")
        except (tarfile.TarError, sqlite3.Error, KeyError, TypeError) as exc:
            raise ValueError("Invalid journal snapshot") from exc
        restored.rename(target)
    return SQLiteAuthorityStore(target / _AUTHORITY, volatile_demo=volatile_demo)


if __name__ == "__main__":
    os.umask(0o077)
    _, operation, src, dst, *params = sys.argv
    if operation == "snapshot":
        bundle, manifest = _snapshot(Path(src), Path(dst), float(params[0]))
        print(json.dumps([_digest(bundle), manifest["store_incarnation_id"], manifest["authority_cursor_seq"]]))
    elif operation == "publish":
        print(_publish(Path(src), Path(dst), params[0], params[1], int(params[2]), int(params[3])))
    elif operation == "fetch":
        print(_fetch(Path(src), Path(dst)))
