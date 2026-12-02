"""Exercise the local launcher and wrapper against real process trees and read fences."""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from looplab.core._pathsafe import looks_secret, readable
from looplab.core.errors import ConfigRefusal
from looplab.harness.external_attempts import wrap_command
from looplab.runtime import landlock, sandbox
from looplab.runtime.read_fence import FENCE_DIR_ENV, install

WINDOWS = pytest.mark.skipif(os.name != "nt", reason="requires Win32 Job Objects")


@WINDOWS
@pytest.mark.parametrize("stop", ["timeout", "cancel", "root_exit"])
def test_job_ends_grandchild_after_intermediate_exit(tmp_path, stop):
    import _winapi

    cancel = threading.Event()
    grandchild_ready = tmp_path / "grandchild"
    intermediate = (
        "import pathlib, subprocess, sys; "
        "proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "pathlib.Path('grandchild').write_text(str(proc.pid))"
    )
    root = (
        "import pathlib, subprocess, sys, time; "
        f"subprocess.run([sys.executable, '-c', {intermediate!r}], check=True); "
        "pathlib.Path('intermediate-exited').touch(); "
        f"time.sleep({0.5 if stop == 'root_exit' else 60})"
    )
    handles = []

    def observe(_proc):
        deadline = time.monotonic() + 10
        while not (tmp_path / "intermediate-exited").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        pid = int(grandchild_ready.read_text())
        # Retain this identity through termination and verify the actual process object signaled.
        grandchild = _winapi.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
        handles.append(grandchild)
        assert _winapi.WaitForSingleObject(grandchild, 0) == _winapi.WAIT_TIMEOUT
        if stop == "cancel":
            cancel.set()

    receipt = {}
    try:
        rc, _, err, timed_out = sandbox.run_argv(
            [sys.executable, "-c", root], str(tmp_path), 1.0 if stop == "timeout" else 10,
            cancel=cancel, on_spawn=observe, launch_receipt=receipt,
        )
        assert receipt["process_tree_backend"] == "win32_job_object", err
        assert receipt["resource_usage"]["process_count"] >= 3
        assert len(handles) == 1
        # Windows can remove the process from job accounting just before signaling its handle.
        assert _winapi.WaitForSingleObject(handles[0], 2000) == _winapi.WAIT_OBJECT_0
        assert timed_out == (stop != "root_exit")
        assert (rc == 0) == (stop == "root_exit")
    finally:
        if handles:
            grandchild = handles[0]
            if _winapi.WaitForSingleObject(grandchild, 0) == _winapi.WAIT_TIMEOUT:
                _winapi.TerminateProcess(grandchild, 1)
            _winapi.CloseHandle(grandchild)


@WINDOWS
def test_job_can_be_nested_under_an_inherited_job(tmp_path):
    root = (
        "import sys; from looplab.runtime.sandbox import run_argv; "
        "receipt = {}; "
        "rc, _, err, _ = run_argv([sys.executable, '-c', 'pass'], '.', 10, "
        "launch_receipt=receipt); "
        "assert rc == 0, err; print(receipt['process_tree_backend'])"
    )
    receipt = {}
    rc, out, err, _ = sandbox.run_argv(
        [sys.executable, "-c", root], str(tmp_path), 15,
        {"PYTHONPATH": str(Path(sandbox.__file__).resolve().parents[2])},
        launch_receipt=receipt,
    )
    assert rc == 0, err
    assert receipt["process_tree_backend"] == out.strip() == "win32_job_object"


@WINDOWS
def test_wrap_accounts_for_exited_native_grandchild(tmp_path):
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    worker = (
        "$buffer = New-Object byte[] (64MB); "
        "for ($i = 0; $i -lt $buffer.Length; $i += 4096) { $buffer[$i] = 1 }; "
        "$proc = [Diagnostics.Process]::GetCurrentProcess(); "
        "$until = $proc.TotalProcessorTime.TotalSeconds + 0.3; "
        "while ($proc.TotalProcessorTime.TotalSeconds -lt $until) { [Math]::Sqrt(42) > $null }; "
        "Write-Output $buffer[0]"
    )
    command = [str(powershell), "-NoProfile", "-NonInteractive", "-Command", worker]
    child = f"import subprocess; subprocess.run({command!r}, check=True)"
    root = (
        "import subprocess, sys, time; "
        f"subprocess.run([sys.executable, '-c', {child!r}], check=True); "
        "print('grandchild exited', flush=True); time.sleep(0.4)"
    )
    row = wrap_command(name="native-worker", argv=[sys.executable, "-c", root],
                       cwd=tmp_path, run_root=tmp_path / "runs")
    assert row["status"] == "succeeded", row["stderr_tail"]
    assert "grandchild exited" in row["stdout_tail"]
    resource = row["resource_usage"]
    assert resource["source"] == "win32_job_object"
    assert resource["process_count"] >= 3
    assert resource["cpu_user_seconds"] > 0.2
    assert resource["cpu_system_seconds"] > 0
    assert resource["peak_job_memory_bytes"] >= resource["peak_process_memory_bytes"] >= 64 * 1024**2


@WINDOWS
def test_job_assignment_denial_uses_legacy_cleanup(tmp_path, monkeypatch):
    def deny(self, proc):
        raise ctypes.WinError(5)

    monkeypatch.setattr(sandbox._WindowsJobObject, "assign", deny)
    receipt = {"process_tree_backend": "win32_job_object", "resource_usage": {"process_count": 3}}
    rc, _, err, timed_out = sandbox.run_argv(
        [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(60)"],
        str(tmp_path), 1.0, launch_receipt=receipt,
    )
    assert timed_out and rc != 0, err
    assert receipt["process_tree_backend"] == "windows_pid_fallback"
    assert "resource_usage" not in receipt


@WINDOWS
def test_failed_resume_cleans_up_suspended_process(tmp_path, monkeypatch):
    spawned = []

    def cannot_resume(api, proc):
        spawned.append(proc)
        raise ctypes.WinError(6)

    monkeypatch.setattr(sandbox, "_resume_windows_child", cannot_resume)
    rc, _, err, timed_out = sandbox.run_argv(
        [sys.executable, "-c", "from pathlib import Path; Path('ran').touch()"],
        str(tmp_path), 5,
    )
    assert rc == -1 and not timed_out and "failed to launch" in err
    assert len(spawned) == 1 and spawned[0].poll() is not None
    assert not (tmp_path / "ran").exists()


def test_native_command_with_python_fence_refuses_hermetic_claim(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    fence = install(tmp_path / "fence-run", roots=[str(source)], allow=[], policy="deny")
    monkeypatch.setenv(FENCE_DIR_ENV, fence)
    if os.name == "nt":
        exe = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
        argv = [str(exe), "/d", "/c", "echo native"]
    else:
        argv = [shutil.which("sh"), "-c", "echo native"]
    row = wrap_command(name="native", argv=argv, cwd=tmp_path, run_root=tmp_path / "runs")
    assert row["status"] == "succeeded", row["stderr_tail"]
    assert row["isolation_tier"] == "unconfined_native_binary"
    with pytest.raises(ConfigRefusal, match="hermetic_fenced"):
        sandbox.require_hermetic_fence(row["isolation_tier"])


@pytest.mark.parametrize("options, denied", [
    ([], True), (["-S"], False), (["-uE"], False), (["-Wmodule", "-S"], False),
])
def test_cpython_read_fence_tier_follows_site_startup(tmp_path, options, denied):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "protected.txt"
    target.write_text("protected")
    fence = install(tmp_path / "fence-run", roots=[str(source)], allow=[], policy="deny")
    code = (
        f"import sys\ntry:\n    open({str(target)!r}).close()\n"
        "except sys.modules['sitecustomize'].LoopLabSourceReadRefused:\n    print('denied')\n"
    )
    receipt = {}
    rc, out, err, _ = sandbox.run_argv(
        [sys.executable, *options, "-c", code], str(tmp_path / "work"), 10,
        {FENCE_DIR_ENV: fence}, launch_receipt=receipt,
    )
    assert rc == 0, err
    assert ("denied" in out) == denied
    assert receipt["isolation_tier"] == (
        "cpython_audit_hook" if denied else "unconfined_native_binary")
    with pytest.raises(ConfigRefusal, match="hermetic_fenced"):
        sandbox.require_hermetic_fence(receipt["isolation_tier"])


def test_subprocess_sandbox_returns_its_read_isolation_tier(tmp_path):
    work = tmp_path / "work"
    fence = install(tmp_path / "fence-run", roots=[], allow=[], policy="deny")
    result = sandbox.SubprocessSandbox().run(
        'print(\'{"metric": 1}\')', str(work), env={FENCE_DIR_ENV: fence},
    )
    assert result.metric == 1, result.stderr
    assert result.isolation_tier == "cpython_audit_hook"


@pytest.mark.skipif(sys.platform != "linux", reason="requires Linux Landlock")
def test_landlock_tier_requires_successful_kernel_launch(tmp_path):
    unavailable = landlock.unavailable_reason()
    if unavailable:
        pytest.skip(unavailable)
    target = tmp_path / "secret.txt"
    target.write_text("protected")
    work = tmp_path / "work"
    work.mkdir()
    (work / "allowed.txt").write_text("allowed")
    sh = shutil.which("sh")
    cat = shutil.which("cat")
    command = [
        sh, "-c", '"$1" allowed.txt && ! "$1" "$2" >/dev/null 2>&1',
        "--", cat, str(target),
    ]
    runtime_paths = ("/usr", "/etc", "/dev", "/bin", "/lib", "/lib64")
    allowed = landlock.format_env([(p, "read") for p in runtime_paths if Path(p).exists()])
    receipt = {}
    rc, out, err, _ = sandbox.run_argv(command, str(work), 10,
                                      {landlock.LANDLOCK_ENV: allowed}, launch_receipt=receipt)
    assert rc == 0 and out == "allowed", err
    assert receipt["isolation_tier"] == "landlock_kernel"
    sandbox.require_hermetic_fence(receipt["isolation_tier"])

    rc, _, err, _ = sandbox.run_argv(
        command, str(work), 10,
        {landlock.LANDLOCK_ENV: landlock.format_env([(str(target / "missing"), "read")])},
        launch_receipt=receipt,
    )
    assert rc == 126 and "landlock" in err
    assert receipt["isolation_tier"] == "unconfined_native_binary"


@pytest.mark.parametrize("name", [".env.example", ".env.prod.sample", "train.ENV.TEMPLATE"])
def test_explicit_dotenv_templates_are_readable(name):
    assert readable(Path(name))
    assert not looks_secret(Path(name))


@pytest.mark.parametrize("name", [
    ".env", ".env.local", ".env.prod.txt", "train.env", "train.ENV.LOCAL.TXT",
    ".env.private_key.example", ".aws/.env.example",
])
def test_dotenv_template_support_preserves_secret_denials(name):
    assert looks_secret(Path(name))
    assert not readable(Path(name))
