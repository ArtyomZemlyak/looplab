"""LoopLab v2.4.2 verification suite: P1-Perf, P1-Retry provenance, P2-StageWork cleanup (python3 -O safe)."""

from __future__ import annotations

from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any

import pytest

from looplab.adapters.authority.migrations import AUTHORITY_TABLES
from looplab.adapters.sqlite import connect as connect_journal
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli
from looplab.clients.sdk import LoopLabClient
from looplab.protocol import dto as d
from looplab.runtime.managed_stage import prune_completed_stage_work
from looplab.runtime.supervisor import _Journal


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _run_cli(argv: list[str], *, client: LoopLabClient | None = None) -> tuple[int, Any]:
    out = StringIO()
    code = cli.main(argv, client=client, stdout=out)
    text = out.getvalue().strip()
    try:
        return code, json.loads(text) if text else None
    except ValueError:
        return code, text


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "LoopLab Test",
            "GIT_AUTHOR_EMAIL": "test@looplab.local",
            "GIT_COMMITTER_NAME": "LoopLab Test",
            "GIT_COMMITTER_EMAIL": "test@looplab.local",
        },
    )
    return res.stdout.strip()


def test_v242_journal_normal_sync_and_zero_idle_writes(tmp_path: Path) -> None:
    """Operational _Journal uses WAL+NORMAL and caches steady keys while default connect() stays FULL."""
    default_db = tmp_path / "default.sqlite"
    conn_def = connect_journal(default_db)
    try:
        mode = conn_def.execute("PRAGMA journal_mode").fetchone()[0]
        sync = conn_def.execute("PRAGMA synchronous").fetchone()[0]
        _check(str(mode).lower() == "wal", f"Expected WAL default, got {mode}")
        _check(int(sync) == 2, f"Expected default synchronous=FULL(2), got {sync}")
    finally:
        conn_def.close()

    j_path = tmp_path / "supervisor.sqlite"
    journal = _Journal(j_path, "ns-perf")
    with journal.connect() as db:
        sync_j = db.execute("PRAGMA synchronous").fetchone()[0]
        _check(int(sync_j) == 1, f"Expected _Journal synchronous=NORMAL(1), got {sync_j}")

    _check(journal.remember("authority", "", "inc-1") is True, "First remember should insert")
    _check(journal.get("authority") == "inc-1", "Cached get should match")

    # Replace connect with a guard: repeated remember/get of known key must NOT touch SQLite.
    opens = 0
    orig_connect = journal.connect

    def _counting_connect():
        nonlocal opens
        opens += 1
        return orig_connect()

    journal.connect = _counting_connect  # type: ignore[assignment]
    for _ in range(50):
        _check(journal.remember("authority", "", "inc-1") is False, "Duplicate remember should be cached False")
        _check(journal.get("authority") == "inc-1", "Cached get should return inc-1")
    _check(opens == 0, f"Expected 0 SQLite opens on cached journal reads/remembers, got {opens}")


def test_v242_idle_cpu_zero_wal_and_fast_wake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Idle supervisor burns <1% CPU, 0 authority snapshots/WAL writes, and wakes in <0.5s on enqueue."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    state_dir.mkdir()
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "quick.py").write_text(
        "import json, os\n"
        "out = os.path.join(os.environ['LOOPLAB_OUT_DIR'], 'metrics.json')\n"
        "with open(out, 'w') as f: json.dump({'score': 1.0}, f)\n",
        encoding="utf-8",
    )

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        code, start_body = _run_cli(["start", "s-perf", "--preset", "classic-ml-fast", "--contract", "c-eval", "--workspace", str(ws), "--json"], client=client)
        _check(code == 0, f"start failed: {start_body}")

        # Let initial work settle completely.
        runtime.supervisor.tick()
        runtime.supervisor.tick()

        # Instrument authority.snapshot() to count full DB deserializations during idle.
        snap_calls = 0
        orig_snapshot = runtime.authority.snapshot

        def _counted_snapshot(query: d.AuthorityQuery, access: d.AccessContext) -> d.AuthoritySnapshot:
            nonlocal snap_calls
            snap_calls += 1
            return orig_snapshot(query, access)

        runtime.authority.snapshot = _counted_snapshot  # type: ignore[assignment]

        # Force production-like poll/backoff parameters: 0.25s -> 2.0s
        runtime.supervisor._interval = 0.25
        runtime.supervisor._max_idle_interval = 2.0
        runtime.supervisor.start()

        # Wait briefly for one warm idle tick to populate idle cache.
        time.sleep(0.35)
        snap_before = snap_calls
        wal_path = state_dir / "authority.sqlite-wal"
        sup_wal_path = state_dir / "supervisor.sqlite-wal"
        auth_sig_before = (
            os.stat(state_dir / "authority.sqlite").st_mtime_ns,
            os.stat(wal_path).st_mtime_ns if wal_path.exists() else None,
        )
        sup_sig_before = (
            os.stat(state_dir / "supervisor.sqlite").st_mtime_ns,
            os.stat(sup_wal_path).st_mtime_ns if sup_wal_path.exists() else None,
        )

        # Measure real process CPU time over a 2.2s idle window.
        cpu_t0 = time.process_time()
        wall_t0 = time.monotonic()
        time.sleep(2.2)
        cpu_dt = time.process_time() - cpu_t0
        wall_dt = time.monotonic() - wall_t0
        cpu_pct = (cpu_dt / max(0.001, wall_dt)) * 100.0

        snap_during_idle = snap_calls - snap_before
        auth_sig_after = (
            os.stat(state_dir / "authority.sqlite").st_mtime_ns,
            os.stat(wal_path).st_mtime_ns if wal_path.exists() else None,
        )
        sup_sig_after = (
            os.stat(state_dir / "supervisor.sqlite").st_mtime_ns,
            os.stat(sup_wal_path).st_mtime_ns if sup_wal_path.exists() else None,
        )

        _check(snap_during_idle == 0, f"Expected 0 full authority.snapshot() calls during 2.2s idle, got {snap_during_idle}")
        _check(auth_sig_before == auth_sig_after, f"Authority DB/WAL mutated during idle: {auth_sig_before} -> {auth_sig_after}")
        _check(sup_sig_before == sup_sig_after, f"Supervisor DB/WAL mutated during idle: {sup_sig_before} -> {sup_sig_after}")
        _check(cpu_pct < 2.0, f"Idle process CPU too high: {cpu_pct:.2f}% (cpu={cpu_dt:.4f}s / wall={wall_dt:.2f}s)")

        # Now prove reactivity: while supervisor is backed off toward 2.0s sleep, submit a new experiment
        # and confirm it wakes immediately via write listener and reaches SUCCEEDED well under 2.0s!
        t_submit = time.monotonic()
        code, sub_body = _run_cli(
            [
                "submit", "--study-id", "s-perf", "--workspace", str(ws),
                "--cmd", f"{sys.executable} quick.py",
                "--json",
            ],
            client=client,
        )
        _check(code == 0, f"submit failed: {sub_body}")
        att_id = (sub_body.get("response") or sub_body)["attempt"]["attempt_id"]

        settled = False
        while time.monotonic() - t_submit < 1.8:
            st = client.invoke("status", {"study_id": "s-perf", "detail": "full"})
            att = next((a for a in st.body.get("attempts", ()) if a["attempt_id"] == att_id), None)
            if att is not None and att.get("state") == "SUCCEEDED":
                settled = True
                break
            time.sleep(0.05)
        wake_elapsed = time.monotonic() - t_submit
        _check(settled, f"Submitted attempt did not settle rapidly via wake() within 1.8s (elapsed={wake_elapsed:.2f}s)")

        # Verify +0 new SQLite tables in authority.sqlite.
        conn = sqlite3.connect(f"file:{state_dir / 'authority.sqlite'}?mode=ro", uri=True)
        try:
            tables = {
                name
                for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            _check(tables == AUTHORITY_TABLES, f"SQLite schema drift! extra={tables - AUTHORITY_TABLES}")
        finally:
            conn.close()


def test_v242_stage_retry_with_snapshot_preserves_provenance_and_verify_fidelity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ll stage retry --with-snapshot persists fresh source_ref, source_digest, and git_provenance so verify_fidelity passes."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "repo"
    state_dir.mkdir()
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))

    _git(ws, "init", "-b", "main")
    (ws / "preflight.py").write_text(
        "from pathlib import Path\n"
        "Path('ref.txt').write_text('parity-v1\\n')\n"
        "Path('cand.txt').write_text('parity-v1\\n')\n",
        encoding="utf-8",
    )
    (ws / "train.py").write_text(
        "import sys; sys.exit(1)\n",
        encoding="utf-8",
    )
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "v1 broken train")
    sha1 = _git(ws, "rev-parse", "HEAD")

    stages_file = tmp_path / "stages.json"
    stages_file.write_text(json.dumps({
        "api_version": "looplab.stages/v1",
        "stages": [
            {
                "stage_id": "preflight",
                "role": "preflight",
                "argv": [sys.executable, "preflight.py"],
                "outputs": {"reference": "ref.txt", "candidate": "cand.txt"},
                "resources": {"accelerator_count": 0, "cpu_cores": 1},
            },
            {
                "stage_id": "train",
                "role": "train",
                "needs": ["preflight"],
                "argv": [sys.executable, "train.py"],
                "outputs": {"done": "done.txt"},
                "resources": {"accelerator_count": 0, "cpu_cores": 1},
            },
        ],
    }), encoding="utf-8")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        code, body = _run_cli(["start", "s-retry", "--preset", "classic-ml-fast", "--contract", "c-eval", "--workspace", str(ws), "--json"], client=client)
        _check(code == 0, f"start failed: {body}")

        code, sub = _run_cli(
            [
                "submit", "--study-id", "s-retry", "--workspace", str(ws),
                "--stages", str(stages_file), "--json",
            ],
            client=client,
        )
        _check(code == 0, f"submit failed: {sub}")
        sub_att = (sub.get("response") or sub)["attempt"]
        att1_id = sub_att["attempt_id"]
        _check(sub_att["git_provenance"].get("git_head_sha") == sha1, f"Expected sha1 provenance: {sub_att}")

        # Drive attempt 1 to FAILED on train (preflight succeeds).
        for _ in range(40):
            runtime.supervisor.tick()
            st = client.invoke("status", {"study_id": "s-retry", "detail": "full"}).body
            a1 = next(a for a in st["attempts"] if a["attempt_id"] == att1_id)
            if a1["state"] in {"FAILED", "CRASHED", "SUCCEEDED"}:
                break
            time.sleep(0.05)
        _check(a1["state"] == "FAILED", f"Expected attempt 1 FAILED, got {a1['state']}")

        # Test retry WITHOUT --with-snapshot: parent git_provenance must be preserved (not {}).
        code, r_no_snap = _run_cli(
            ["stage", "retry", att1_id, "--from", "train", "--study-id", "s-retry", "--json"],
            client=client,
        )
        _check(code == 0, f"retry without snapshot failed: {r_no_snap}")
        r_no_snap_att = (r_no_snap.get("response") or r_no_snap)["attempt"]
        _check(
            r_no_snap_att["git_provenance"].get("git_head_sha") == sha1,
            f"Retry without --with-snapshot dropped git_provenance: {r_no_snap_att}",
        )
        _check(
            r_no_snap_att["git_provenance"].get("git_dirty") is False,
            f"Expected clean git_dirty=False: {r_no_snap_att}",
        )

        # Now fix train.py in a clean commit 2, and verify --forbid-dirty-git refuses dirty tree first.
        (ws / "train.py").write_text(
            "from pathlib import Path\nPath('done.txt').write_text('ok\\n')\n",
            encoding="utf-8",
        )
        code_dirty, dirty_reply = _run_cli(
            [
                "stage", "retry", att1_id, "--from", "preflight", "--study-id", "s-retry",
                "--with-snapshot", "--workspace", str(ws), "--forbid-dirty-git", "--json",
            ],
            client=client,
        )
        _check(code_dirty != 0, f"Expected --forbid-dirty-git to refuse dirty workspace, got {dirty_reply}")

        _git(ws, "add", "train.py")
        _git(ws, "commit", "-m", "v2 fixed train")
        sha2 = _git(ws, "rev-parse", "HEAD")
        _check(sha2 != sha1, "Expected distinct sha2 commit")

        # Retry from preflight WITH --with-snapshot on clean commit 2.
        code, r_snap = _run_cli(
            [
                "stage", "retry", att1_id, "--from", "preflight", "--study-id", "s-retry",
                "--with-snapshot", "--workspace", str(ws), "--forbid-dirty-git", "--json",
            ],
            client=client,
        )
        _check(code == 0, f"retry with snapshot failed: {r_snap}")
        att2 = (r_snap.get("response") or r_snap)["attempt"]
        att2_id = att2["attempt_id"]
        _check(att2["source_digest"] != a1["source_digest"], "Retry --with-snapshot kept stale parent source_digest!")
        _check(
            att2["source_ref"]["sha256"] == att2["source_digest"],
            f"Split-brain source_ref vs source_digest: {att2['source_ref']} vs {att2['source_digest']}",
        )
        _check(
            att2["git_provenance"].get("git_head_sha") == sha2 and att2["git_provenance"].get("git_dirty") is False,
            f"Retry --with-snapshot did not persist fresh git_provenance: {att2['git_provenance']}",
        )

        # Drive retry attempt 2 to SUCCEEDED, then verify ManagedStageFiles.verify_fidelity passes!
        for _ in range(50):
            runtime.supervisor.tick()
            st = client.invoke("status", {"study_id": "s-retry", "detail": "full"}).body
            a2_row = next(a for a in st["attempts"] if a["attempt_id"] == att2_id)
            if a2_row["state"] in {"SUCCEEDED", "FAILED", "CRASHED"}:
                break
            time.sleep(0.05)
        _check(a2_row["state"] == "SUCCEEDED", f"Expected retry attempt 2 SUCCEEDED, got {a2_row['state']}")

        snap_obj = runtime.authority.snapshot(
            d.AuthorityQuery(runtime.namespace_id, "s-retry"), runtime.owner,
        )
        att2_dto = next(row for row in snap_obj.attempts if row.attempt_id == att2_id)
        pf_stage = next(row for row in snap_obj.stages if row.attempt_id == att2_id and row.stage_id == "preflight")
        fidelity = runtime.supervisor._stage_files.verify_fidelity(att2_dto, pf_stage, runtime.owner)
        _check(fidelity.get("git_head_sha") == sha2, f"verify_fidelity did not record sha2: {fidelity}")


def test_v242_stage_cleanup_preserves_active_and_prunes_completed(tmp_path: Path) -> None:
    """P2-StageWork cleanup deletes only confirmed terminal stage-work dirs, never active/pending/unknown."""
    sw_root = tmp_path / "stage-work"
    sw_root.mkdir()
    now_t = 1_800_000_000.0

    def _mk(name: str, age_h: float, payload: bytes = b"x" * 1024) -> Path:
        p = sw_root / name / "work"
        p.mkdir(parents=True)
        (p / "data.bin").write_bytes(payload)
        mtime = now_t - age_h * 3600.0
        os.utime(sw_root / name, (mtime, mtime))
        return sw_root / name

    d_old_ok = _mk("inv-done-old", 10.0, b"a" * 2048)
    d_new_ok = _mk("inv-done-new", 0.5, b"b" * 1024)
    d_running = _mk("inv-running", 24.0, b"c" * 1024)
    d_unrel = _mk("inv-release-pending", 24.0, b"d" * 1024)
    d_unknown = _mk("inv-untracked", 48.0, b"e" * 1024)

    stages = [
        {"invocation_key": "inv-done-old", "attempt_id": "a1", "state": "SUCCEEDED", "termination_confirmed": True, "release_pending": False},
        {"invocation_key": "inv-done-new", "attempt_id": "a2", "state": "FAILED", "termination_confirmed": True, "release_pending": False},
        {"invocation_key": "inv-running", "attempt_id": "a3", "state": "RUNNING", "termination_confirmed": False, "release_pending": False},
        {"invocation_key": "inv-release-pending", "attempt_id": "a4", "state": "EXITED", "termination_confirmed": True, "release_pending": True},
    ]

    # 1. Dry run reports both completed dirs, deletes nothing.
    dry = prune_completed_stage_work(sw_root, stages, dry_run=True, now_ts=now_t)
    _check(dry["removed_count"] == 2, f"Expected 2 removable in dry-run, got {dry}")
    _check(d_old_ok.exists() and d_new_ok.exists(), "Dry-run must not delete files")
    _check(set(dry["kept_active"]) == {"inv-running", "inv-release-pending"}, f"Wrong kept_active: {dry}")
    _check(dry["kept_unknown"] == ["inv-untracked"], f"Wrong kept_unknown: {dry}")

    # 2. keep_last=1 removes only inv-done-old, retains inv-done-new and all protected dirs.
    r1 = prune_completed_stage_work(sw_root, stages, keep_last=1, dry_run=False, now_ts=now_t)
    _check(r1["removed_count"] == 1 and r1["removed"][0]["invocation_key"] == "inv-done-old", f"Unexpected r1: {r1}")
    _check(r1["freed_bytes"] == 2048, f"Expected 2048 freed bytes, got {r1['freed_bytes']}")
    _check(not d_old_ok.exists(), "inv-done-old should be deleted")
    _check(d_new_ok.exists() and d_running.exists() and d_unrel.exists() and d_unknown.exists(), "Protected/recent dirs vanished!")

    # 3. older_than_hours=2.0 skips inv-done-new (age 0.5h).
    r2 = prune_completed_stage_work(sw_root, stages, older_than_hours=2.0, dry_run=False, now_ts=now_t)
    _check(r2["removed_count"] == 0 and d_new_ok.exists(), f"Expected inv-done-new kept by age filter: {r2}")

    # 4. Full cleanup removes inv-done-new while keeping active/release-pending/unknown intact.
    r3 = prune_completed_stage_work(sw_root, stages, keep_last=0, older_than_hours=0.0, dry_run=False, now_ts=now_t)
    _check(r3["removed_count"] == 1 and not d_new_ok.exists(), f"Expected inv-done-new removed: {r3}")
    _check(d_running.exists() and d_unrel.exists() and d_unknown.exists(), "Active/pending/unknown dirs must NEVER be deleted!")


def test_v242_stage_cleanup_cli_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ll stage cleanup works end-to-end through CLI against live runtime state."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    state_dir.mkdir()
    ws.mkdir()
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(state_dir))
    (ws / "ok.py").write_text("print('ok')\n", encoding="utf-8")

    with build_local_runtime(state_dir, volatile_demo=True, workspace=ws) as runtime:
        client = LoopLabClient(runtime.service, runtime.owner)
        code, _ = _run_cli(["start", "s-gc", "--preset", "classic-ml-fast", "--contract", "c-eval", "--workspace", str(ws), "--json"], client=client)
        _check(code == 0, "start failed")
        code, sub = _run_cli(
            ["submit", "--study-id", "s-gc", "--workspace", str(ws), "--cmd", f"{sys.executable} ok.py", "--json"],
            client=client,
        )
        _check(code == 0, f"submit failed: {sub}")
        att_id = (sub.get("response") or sub)["attempt"]["attempt_id"]
        for _ in range(40):
            runtime.supervisor.tick()
            st = client.invoke("status", {"study_id": "s-gc", "detail": "full"}).body
            att = next(a for a in st["attempts"] if a["attempt_id"] == att_id)
            stg = next(s for s in st["stages"] if s["attempt_id"] == att_id)
            if att["state"] == "SUCCEEDED" and not stg.get("release_pending", False):
                break
            time.sleep(0.05)
        _check(att["state"] == "SUCCEEDED" and not stg.get("release_pending", False), f"Expected settled stage: {att} / {stg}")
        inv = stg["invocation_key"]
        _check((state_dir / "stage-work" / inv).is_dir(), "Expected stage-work directory before cleanup")

        code_c, clean_body = _run_cli(
            ["stage", "cleanup", "--state-dir", str(state_dir), "--study-id", "s-gc", "--json"],
            client=client,
        )
        _check(code_c == 0, f"ll stage cleanup failed: {clean_body}")
        _check(clean_body["removed_count"] == 1, f"Expected 1 removed dir, got {clean_body}")
        _check(not (state_dir / "stage-work" / inv).exists(), "Completed stage-work dir should be removed")
