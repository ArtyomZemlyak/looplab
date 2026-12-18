"""Built-in boundary implementations and their owner-side launch paths.

L1 trusts the local UID. L2-Host trusts systemd and the Linux kernel. L2-Container
trusts the configured OCI daemon, immutable worker image, host kernel and driver.
L2-Blind-Vault trusts the independently administered judge endpoint and its store.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from hashlib import sha256
import json
from math import ceil
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

from looplab.protocol.dto import BoundaryPlan, BoundaryRef, IsolationContour, IsolationRequest, content_digest
from looplab.protocol.errors import ErrorCode, ProtocolError

from .blind_vault import BlindVaultClient, ScoreReceipt, VaultSocketTransport
from .profiles import (
    BoundaryEvidence, CapabilityVector, PublicKeySealer, SealingError, _MAX_ENVELOPE_BYTES, _envelope_parts,
)


_L2 = CapabilityVector(
    label_confidentiality=True, scorer_integrity=True, journal_integrity=True, process_containment=True,
    network_containment=True, credential_isolation=True,
)
_SAFE_ENV = {"PATH": os.defpath, "LC_ALL": "C"}
_OUTPUT_LIMIT = 1024 * 1024
_PROBE_TIMEOUT = 15
_SHA256 = re.compile(r"[a-f0-9]{64}")


def _local_cpu(request: IsolationRequest) -> bool:
    resources = request.resources
    return (resources.accelerator_count == 0 and resources.accelerator_vendor in (None, "cpu")
            and not resources.tpu_slice and not resources.slurm_partition)


def _checked_path(path: str | Path | None, executable: str) -> Path | None:
    candidate = os.fspath(path) if path is not None else shutil.which(executable, path=os.defpath)
    if candidate is None or not Path(candidate).is_absolute() or not os.access(candidate, os.X_OK):
        return None
    return Path(candidate)


def _unavailable(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, message)


class _PreparedBoundary:
    contour: IsolationContour

    def __init__(self) -> None:
        self._active: dict[BoundaryRef, BoundaryPlan] = {}

    def prepare(self, plan: BoundaryPlan, boundary: BoundaryRef) -> None:
        previous = self._active.setdefault(boundary, plan)
        if previous != plan:
            raise OSError("Boundary plan changed")

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        if self._active.get(boundary) != plan:
            return None
        return self.probe(plan.request)

    def destroy(self, plan: BoundaryPlan, boundary: BoundaryRef) -> str | None:
        if self._active.get(boundary, plan) != plan:
            return None
        self._active.pop(boundary, None)
        return "boundary-released"

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        raise NotImplementedError


class L0CooperativeBoundary(_PreparedBoundary):
    """Run on the local CPU with the caller's environment and working directory."""

    contour = IsolationContour.L0

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        # A separate compute adapter can schedule devices in an open, cooperative
        # run. This boundary advertises no protection or device placement.
        if request.contour == self.contour:
            return BoundaryEvidence(CapabilityVector(), "cooperative-l0")
        return None

    def run(
        self, plan: BoundaryPlan, boundary: BoundaryRef, argv: tuple[str, ...], *,
        input: bytes | None, timeout_s: float,
    ) -> subprocess.CompletedProcess[bytes]:
        if not _local_cpu(plan.request):
            raise _unavailable("The cooperative launcher supports local CPU execution")
        return subprocess.run(argv, input=input, capture_output=True, timeout=timeout_s, check=False)


_L1_SUPERVISOR = """
import os, signal, subprocess, sys

result_fd = int(sys.argv[1])
try:
    result = subprocess.run(sys.argv[2:], check=False).returncode
except OSError:
    print("Unable to start the worker executable", file=sys.stderr)
    result = 127
os.write(result_fd, str(result).encode("ascii"))
# Keep the session leader alive through the parent's group teardown.
while True:
    signal.pause()
"""


class L1SupervisedBoundary(_PreparedBoundary):
    """Supervise a POSIX process group in a private, scrubbed workspace.

    The caller stages only candidate inputs in the workspace. Same-UID code can
    deliberately leave its working directory or process group.
    """

    contour = IsolationContour.L1

    def __init__(self, *, root: str | Path | None = None) -> None:
        super().__init__()
        self._root = Path(root).absolute() if root is not None else None
        self._workspaces: dict[BoundaryRef, Path] = {}

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        if request.contour != self.contour or not _local_cpu(request) or os.name != "posix" or os.geteuid() == 0:
            return None
        try:
            if self._root is not None:
                self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self._root, prefix="looplab-probe-") as directory:
                workspace = Path(directory)
                if not self._private(workspace):
                    return None
                probe = (
                    sys.executable,
                    "-I",
                    "-c",
                    "import os, sys; "
                    "ok = os.getsid(0) == os.getpgrp() != os.getpid() and os.geteuid() > 0; "
                    "sys.exit(0 if ok else 1)",
                )
                result = self._execute(workspace, probe, input=None, timeout_s=_PROBE_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode:
            return None
        return BoundaryEvidence(CapabilityVector(process_containment=True), "private-posix-process-group")

    @staticmethod
    def _private(path: Path) -> bool:
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700

    def _populate(self, workspace: Path) -> None:
        pass

    def prepare(self, plan: BoundaryPlan, boundary: BoundaryRef) -> None:
        if boundary in self._workspaces:
            super().prepare(plan, boundary)
            return
        if self._root is not None:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        workspace = Path(tempfile.mkdtemp(dir=self._root, prefix="looplab-worker-"))
        try:
            self._populate(workspace)
            super().prepare(plan, boundary)
        except (OSError, SealingError) as error:
            shutil.rmtree(workspace)
            raise OSError("Could not stage the worker workspace") from error
        self._workspaces[boundary] = workspace

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        workspace = self._workspaces.get(boundary)
        if workspace is None or not self._private(workspace):
            return None
        return super().attest(plan, boundary, nonce)

    def workspace(self, boundary: BoundaryRef) -> Path:
        """Return the directory for trusted staging and collection."""
        return self._workspaces[boundary]

    def run(
        self, plan: BoundaryPlan, boundary: BoundaryRef, argv: tuple[str, ...], *,
        input: bytes | None, timeout_s: float,
    ) -> subprocess.CompletedProcess[bytes]:
        return self._execute(self.workspace(boundary), argv, input=input, timeout_s=timeout_s)

    @staticmethod
    def _execute(
        workspace: Path, argv: tuple[str, ...], *, input: bytes | None, timeout_s: float,
    ) -> subprocess.CompletedProcess[bytes]:
        scratch = str(workspace)
        with (tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout,
              tempfile.TemporaryFile() as stderr):
            if input is not None:
                stdin.write(input)
                stdin.seek(0)
            read_fd, write_fd = os.pipe()
            with (
                os.fdopen(read_fd, "rb", buffering=0) as result,
                os.fdopen(write_fd, "wb", buffering=0) as result_writer,
            ):
                process = subprocess.Popen(
                    (sys.executable, "-I", "-c", _L1_SUPERVISOR, str(write_fd), *argv),
                    cwd=workspace, env={**_SAFE_ENV, "HOME": scratch, "TMPDIR": scratch, "PWD": scratch},
                    stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True, umask=0o077,
                    pass_fds=(write_fd,),
                )
                try:
                    result_writer.close()
                    if not select.select([result], [], [], timeout_s)[0]:
                        raise subprocess.TimeoutExpired(argv, timeout_s)
                    status = result.read(16)
                    if not re.fullmatch(rb"-?\d{1,5}", status):
                        raise OSError("The worker supervisor did not report an exit status")
                finally:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            stdout.seek(0)
            stderr.seek(0)
            return subprocess.CompletedProcess(
                argv, int(status), stdout.read(_OUTPUT_LIMIT), stderr.read(_OUTPUT_LIMIT),
            )

    def destroy(self, plan: BoundaryPlan, boundary: BoundaryRef) -> str | None:
        if self._active.get(boundary, plan) != plan:
            return None
        if boundary in self._workspaces:
            workspace = self._workspaces[boundary]
            if workspace.is_symlink():
                return None
            if self._root is not None:
                resolved_root = self._root.resolve(strict=False)
                resolved_ws = workspace.resolve(strict=False)
                if resolved_ws == resolved_root or not resolved_ws.is_relative_to(resolved_root):
                    return None
            if workspace.exists():
                shutil.rmtree(workspace)
            del self._workspaces[boundary]
        return super().destroy(plan, boundary)


class L1SealedBoundary(L1SupervisedBoundary):
    """Stage an operator-sealed, digest-pinned ciphertext in an L1 workspace.

    Seal on the operator host and transfer only the recipient public key and
    ciphertext. The boundary never loads a private key or opens the envelope.
    """

    contour = IsolationContour.L1_SEALED
    labels_name = "holdout.sealed"

    def __init__(
        self, sealer: PublicKeySealer, sealed_labels: str | Path, *, envelope_sha256: str,
        root: str | Path | None = None,
    ) -> None:
        super().__init__(root=root)
        if not _SHA256.fullmatch(envelope_sha256):
            raise ValueError("A pinned envelope SHA-256 is required")
        self._sealer = sealer
        self._labels = Path(sealed_labels).absolute()
        self._digest = envelope_sha256

    def _ciphertext(self, path: Path) -> bytes:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_ENVELOPE_BYTES:
                raise SealingError("Expected a bounded regular envelope file")
            payload = stream.read(_MAX_ENVELOPE_BYTES + 1)
        if sha256(payload).hexdigest() != self._digest:
            raise SealingError("The sealed label digest does not match the operator's pin")
        _envelope_parts(payload)
        return payload

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        if super().probe(request) is None:
            return None
        try:
            self._sealer.check_recipient()
            self._ciphertext(self._labels)
        except (SealingError, OSError):
            return None
        return BoundaryEvidence(CapabilityVector(process_containment=True, label_confidentiality=True), self._digest)

    def _populate(self, workspace: Path) -> None:
        payload = self._ciphertext(self._labels)
        with (workspace / self.labels_name).open("xb") as file:
            file.write(payload)
            os.fchmod(file.fileno(), 0o400)

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        evidence = super().attest(plan, boundary, nonce)
        if evidence is not None:
            try:
                self._ciphertext(self.workspace(boundary) / self.labels_name)
            except SealingError:
                return None
        return evidence


def _system_command(
    argv: tuple[str, ...], *, input: bytes | None = None, timeout_s: float = _PROBE_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, input=input if input is not None else b"", capture_output=True, timeout=timeout_s,
                          check=False, env=_SAFE_ENV)


_HOST_PROBE = """
import os, pathlib, socket, sys
def _req(cond):
    if not cond:
        raise SystemExit(1)
uid, gid = map(int, sys.argv[1:3])
_req(os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3 and set(os.getgroups()) <= {gid})
status = dict(line.split(":", 1) for line in pathlib.Path("/proc/self/status").read_text().splitlines())
_req(int(status["CapEff"], 16) == int(status["CapBnd"], 16) == 0)
_req(status["NoNewPrivs"].strip() == "1" and status["Seccomp"].strip() == "2")
_req(os.readlink("/proc/self/ns/net") != sys.argv[3])
for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX, socket.AF_PACKET):
    try:
        sock = socket.socket(family)
    except OSError:
        continue
    sock.close()
    raise SystemExit(1)
for item in sys.argv[4:6]:
    _req(bool(os.statvfs(item).f_flag & os.ST_RDONLY) and not os.access(item, os.W_OK))
for item in sys.argv[6:]:
    _req(not os.access(item, os.R_OK) and not os.access(item, os.X_OK))
_req(os.environ == {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "LC_ALL": "C"})
_req(set(os.listdir("/dev")) <= {
    "null", "zero", "full", "random", "urandom", "tty", "ptmx", "pts", "shm",
    "stdin", "stdout", "stderr", "fd", "mqueue", "core", "hugepages", "log",
})
scope = pathlib.Path("/proc/self/cgroup").read_text().strip()
_req(scope.startswith("0::/") and scope.endswith(".service"))
_req((pathlib.Path("/sys/fs/cgroup") / scope[4:] / "pids.max").read_text().strip() == "128")
print("looplab-host-probe-ok")
"""


class L2HostBoundary(_PreparedBoundary):
    """Run CPU workloads in a systemd cgroup v2 service under a separate UID.

    Configure dedicated authority and judge roots, with separate inaccessible
    label and credential roots. Operator-owned state outside these declared
    paths must already be inaccessible to the worker principal.
    """

    contour = IsolationContour.L2_HOST

    def __init__(
        self, *, worker_uid: int, worker_gid: int, authority_uid: int, judge_uid: int,
        authority_root: str | Path, scorer_root: str | Path, labels_root: str | Path, credentials_root: str | Path,
        systemd_run: str | Path | None = None, systemctl: str | Path | None = None,
    ) -> None:
        super().__init__()
        if any(type(uid) is not int or uid <= 0 for uid in (worker_uid, worker_gid, authority_uid, judge_uid)) or (
            len({worker_uid, authority_uid, judge_uid}) != 3
        ):
            raise ValueError("Host isolation requires distinct unprivileged worker, judge, and authority UIDs")
        self._uid = worker_uid
        self._gid = worker_gid
        self._paths = tuple(Path(item) for item in (authority_root, scorer_root, labels_root, credentials_root))
        self._owners = authority_uid, judge_uid, judge_uid, authority_uid
        if any(not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(item)) or ".." in item.parts for item in self._paths) or any(
            path.is_relative_to(other) or other.is_relative_to(path)
            for index, path in enumerate(self._paths)
            for other in self._paths[index + 1:]
        ):
            raise ValueError("Host isolation needs four separate, absolute, protected directories")
        self._runner = _checked_path(systemd_run, "systemd-run")
        self._controller = _checked_path(systemctl, "systemctl")
        self._unconfirmed: dict[BoundaryRef, str] = {}

    def _argv(self, name: str, argv: tuple[str, ...], timeout_s: float) -> tuple[str, ...]:
        authority, scorer, labels, credentials = self._paths
        settings = (
            f"User={self._uid}", f"Group={self._gid}", "SupplementaryGroups=", "UMask=0077",
            "WorkingDirectory=/tmp", "PrivateTmp=yes", "ProtectSystem=strict", "ProtectHome=yes",
            f"ReadOnlyPaths={authority} {scorer}", f"InaccessiblePaths=/run {labels} {credentials}",
            "PrivateDevices=yes", "PrivateIPC=yes", "DevicePolicy=closed", "ProtectControlGroups=yes", "TasksMax=128",
            "NoNewPrivileges=yes", "CapabilityBoundingSet=", "AmbientCapabilities=", "KillMode=control-group",
            "PrivateNetwork=yes", "RestrictAddressFamilies=none", "PrivateMounts=yes", "RestrictNamespaces=yes",
            "ProtectKernelModules=yes", "ProtectKernelTunables=yes", "ProtectProc=invisible",
            "RestrictSUIDSGID=yes", "SystemCallArchitectures=native",
            "SystemCallFilter=~@mount @raw-io io_uring_setup io_uring_enter io_uring_register",
            f"RuntimeMaxSec={ceil(timeout_s)}s", "TimeoutStopSec=3s",
        )
        return (
            str(self._runner), "--system", "--no-ask-password", "--quiet", "--wait", "--pipe", "--collect",
            "--service-type=exec", "--expand-environment=no", f"--unit={name}",
            *(f"--property={item}" for item in settings), "--",
            "/usr/bin/env", "-i", "--", "PATH=/usr/bin:/bin", "HOME=/tmp", "TMPDIR=/tmp", "LC_ALL=C",
            "/usr/bin/python3", "-I", "-c", "import os, sys; os.execvp(sys.argv[1], sys.argv[1:])", *argv,
        )

    def _stop(self, name: str) -> bool:
        # A dropped command response is not evidence that the unit stopped.
        try:
            stopped = _system_command((str(self._controller), "--system", "--no-ask-password", "stop", name))
            state = _system_command((
                str(self._controller), "--system", "show", "--property=ActiveState", "--property=LoadState", name,
            ))
        except (OSError, subprocess.SubprocessError):
            return False
        return state.returncode == 0 and b"ActiveState=inactive" in state.stdout.splitlines() and (
            stopped.returncode == 0 or b"LoadState=not-found" in state.stdout.splitlines()
        )

    def _configured(self) -> bool:
        if not (sys.platform == "linux" and self._runner and self._controller
                and Path("/sys/fs/cgroup/cgroup.controllers").is_file()):
            return False
        if os.geteuid() in (self._uid, self._owners[1]):
            return False
        for path, owner in zip(self._paths, self._owners, strict=True):
            if path.resolve(strict=True) != path:
                return False
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
                return False
            for parent in path.parents:
                ancestor = parent.stat()
                if ancestor.st_uid == self._uid or ancestor.st_mode & 0o022:
                    return False
        return True

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        if request.contour != self.contour or not _local_cpu(request):
            return None
        name = f"ll-probe-{secrets.token_hex(12)}.service"
        try:
            if not self._configured():
                return None
            argv = ("/usr/bin/python3", "-I", "-c", _HOST_PROBE, str(self._uid), str(self._gid),
                    os.readlink("/proc/self/ns/net"), *map(str, self._paths))
            result = _system_command(self._argv(name, argv, _PROBE_TIMEOUT - 3))
        except subprocess.TimeoutExpired:
            self._stop(name)
            return None
        except OSError:
            return None
        if result.returncode or result.stdout.strip() != b"looplab-host-probe-ok":
            return None
        return BoundaryEvidence(_L2, "systemd-principal-mount-egress-cgroup-device-probe")

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        if boundary in self._unconfirmed:
            return None
        return super().attest(plan, boundary, nonce)

    def run(
        self, plan: BoundaryPlan, boundary: BoundaryRef, argv: tuple[str, ...], *,
        input: bytes | None, timeout_s: float,
    ) -> subprocess.CompletedProcess[bytes]:
        name = f"ll-work-{content_digest(boundary)[:24]}.service"
        self._unconfirmed[boundary] = name
        try:
            result = _system_command(self._argv(name, argv, timeout_s), input=input, timeout_s=timeout_s + 6)
        except (OSError, subprocess.SubprocessError):
            if self._stop(name):
                self._unconfirmed.pop(boundary, None)
            raise
        self._unconfirmed.pop(boundary, None)
        return subprocess.CompletedProcess(argv, result.returncode, result.stdout, result.stderr)

    def recover_crashed(self, plan: BoundaryPlan, boundary: BoundaryRef) -> bool:
        """Stop and verify an unconfirmed systemd unit left behind by a controller crash."""
        if self._active.get(boundary, plan) != plan:
            return False
        unit = self._unconfirmed.get(boundary)
        if unit is None:
            return False
        if not self._stop(unit):
            return False
        self._unconfirmed.pop(boundary, None)
        return True

    def destroy(self, plan: BoundaryPlan, boundary: BoundaryRef) -> str | None:
        if self._active.get(boundary, plan) != plan:
            return None
        if (unit := self._unconfirmed.get(boundary)) is not None:
            if not self._stop(unit):
                return None
            self._unconfirmed.pop(boundary, None)
        return super().destroy(plan, boundary)


_CONTAINER_PROBE = """
set -eu
[ "$(id -u)" = 65534 ] && [ "$(id -g)" = 65534 ]
[ "$(id -G)" = 65534 ]
awk '$1 <= 65534 && $1 + $3 > 65534 && $1 != $2 { ok=1 } END { exit !ok }' /proc/self/uid_map
awk '$1 == "CapEff:" && $2 ~ /^0+$/ { cap=1 }
     $1 == "NoNewPrivs:" && $2 == 1 { nnp=1 }
     $1 == "Seccomp:" && $2 == 2 { sec=1 } END { exit !(cap && nnp && sec) }' /proc/self/status
awk '$2 == "/" && $4 ~ /(^|,)ro(,|$)/ { ro=1 } END { exit !ro }' /proc/mounts
[ "$(cat /sys/fs/cgroup/pids.max)" = 128 ]
[ ! -S /var/run/docker.sock ] && [ ! -S /run/docker.sock ]
for link in /sys/class/net/*; do [ "$link" = /sys/class/net/lo ] || exit 1; done
for path in /dev/nvidia* /dev/kfd /dev/dri /dev/vfio /dev/accel*; do [ ! -e "$path" ] || exit 1; done
printf 'looplab-container-probe-ok\n'
"""
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._:/-]*@sha256:[a-f0-9]{64}")


class L2ContainerBoundary(_PreparedBoundary):
    """Execute in a pinned OCI image using a trusted local Docker daemon.

    The image has no declared volumes and is preloaded by the operator. Every
    workload runs with a mapped non-root UID and receives zero host mounts.
    """

    contour = IsolationContour.L2_CONTAINER

    def __init__(self, *, image: str, daemon_socket: str | Path, docker: str | Path | None = None) -> None:
        super().__init__()
        if not _IMAGE.fullmatch(image):
            raise ValueError("Container isolation requires an immutable image digest")
        socket_path = Path(daemon_socket)
        if not socket_path.is_absolute() or any(char.isspace() for char in str(socket_path)):
            raise ValueError("Configure an absolute local Docker socket")
        self._image = image
        self._socket = socket_path
        self._docker = _checked_path(docker, "docker")
        self._unconfirmed: dict[BoundaryRef, tuple[str, bool]] = {}

    def _invoke(
        self, *args: str, input: bytes | None = None, timeout_s: float = _PROBE_TIMEOUT,
    ) -> subprocess.CompletedProcess[bytes]:
        with tempfile.TemporaryDirectory(prefix="looplab-docker-") as config:
            return _system_command((str(self._docker), f"--config={config}", f"--host=unix://{self._socket}", *args),
                                   input=input, timeout_s=timeout_s)

    def _configured(self) -> bool:
        if self._docker is None or not stat.S_ISSOCK(self._socket.stat().st_mode):
            return False
        info = self._invoke("info", "--format", "{{json .}}")
        if info.returncode:
            return False
        body = json.loads(info.stdout)
        if body.get("OSType") != "linux" or not {"name=rootless", "name=userns"}.intersection(
            body.get("SecurityOptions") or ()
        ):
            return False
        image = self._invoke("image", "inspect", "--format", "{{json .}}", self._image)
        if image.returncode:
            return False
        metadata = json.loads(image.stdout)
        return self._image in metadata["RepoDigests"] and not metadata["Config"].get("Volumes")

    def _create_argv(self, name: str, argv: tuple[str, ...]) -> tuple[str, ...]:
        return (
            "container", "create", "--interactive", "--pull=never", f"--name={name}",
            "--user=65534:65534", "--workdir=/tmp", "--env=HOME=/tmp", "--env=TMPDIR=/tmp",
            "--read-only", "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--ipc=private", "--cgroupns=private", "--pids-limit=128", "--no-healthcheck",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=256m,mode=1777", "--runtime=runc", "--init",
            f"--entrypoint={argv[0]}", "--", self._image, *argv[1:],
        )

    def _remove(self, name: str, *, possible_late_create: bool = False) -> bool:
        try:
            result = self._invoke("container", "rm", "--force", name)
            if result.returncode == 0:
                return True
            if possible_late_create:
                # The daemon may still be processing create. Absence alone is
                # insufficient until the pending request has been reconciled.
                return False
            result = self._invoke("container", "ls", "--all", "--filter", f"name=^/{name}$", "--format", "{{.ID}}")
            return result.returncode == 0 and not result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return False

    def _execute(
        self, name: str, argv: tuple[str, ...], *, input: bytes | None, timeout_s: float,
        mark_uncertain: Callable[[bool], None],
    ) -> subprocess.CompletedProcess[bytes]:
        creating = True
        try:
            result = self._invoke(*self._create_argv(name, argv))
            creating = False
            identity = result.stdout.strip()
            if result.returncode or not re.fullmatch(rb"[0-9a-f]{64}", identity):
                raise _unavailable("Unable to create the requested isolated container")
            return self._invoke("container", "start", "--attach", "--interactive", identity.decode("ascii"),
                                input=input, timeout_s=timeout_s)
        finally:
            if not self._remove(name, possible_late_create=creating):
                mark_uncertain(creating)
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Container cleanup could not be verified")

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        if request.contour != self.contour or not _local_cpu(request):
            return None
        try:
            if not self._configured():
                return None
            result = self._execute(f"ll-probe-{secrets.token_hex(12)}", ("/bin/sh", "-c", _CONTAINER_PROBE),
                                   input=None, timeout_s=_PROBE_TIMEOUT, mark_uncertain=lambda _: None)
        except (OSError, subprocess.SubprocessError, ProtocolError, KeyError, TypeError, ValueError, AttributeError):
            return None
        if result.returncode or result.stdout.strip() != b"looplab-container-probe-ok":
            return None
        return BoundaryEvidence(_L2, f"oci-worker-probe:{self._image}")

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        if boundary in self._unconfirmed:
            return None
        return super().attest(plan, boundary, nonce)

    def run(
        self, plan: BoundaryPlan, boundary: BoundaryRef, argv: tuple[str, ...], *,
        input: bytes | None, timeout_s: float,
    ) -> subprocess.CompletedProcess[bytes]:
        name = f"ll-work-{content_digest(boundary)[:24]}"

        def mark_uncertain(possible_late_create: bool) -> None:
            self._unconfirmed[boundary] = name, possible_late_create

        result = self._execute(name, argv, input=input, timeout_s=timeout_s, mark_uncertain=mark_uncertain)
        return subprocess.CompletedProcess(argv, result.returncode, result.stdout, result.stderr)

    def recover_crashed(self, plan: BoundaryPlan, boundary: BoundaryRef) -> bool:
        """Remove and verify an unconfirmed container left behind by a controller crash."""
        if self._active.get(boundary, plan) != plan:
            return False
        pending = self._unconfirmed.get(boundary)
        if pending is None:
            return False
        name, possible_late_create = pending
        if not self._remove(name, possible_late_create=possible_late_create):
            return False
        self._unconfirmed.pop(boundary, None)
        return True

    def destroy(self, plan: BoundaryPlan, boundary: BoundaryRef) -> str | None:
        if self._active.get(boundary, plan) != plan:
            return None
        if (pending := self._unconfirmed.get(boundary)) is not None:
            name, possible_late_create = pending
            if not self._remove(name, possible_late_create=possible_late_create):
                return None
            self._unconfirmed.pop(boundary, None)
        return super().destroy(plan, boundary)


class L2BlindVaultBoundary(_PreparedBoundary):
    """Bind the prediction-only path to a verified vault transport.

    The trusted deployer keeps labels and the vault ledger outside the training
    trust boundary. A local Unix judge must have a different UID from the worker.
    This contour does not launch commands or attest training hardware isolation.
    """

    contour = IsolationContour.L2_BLIND_VAULT

    def __init__(self, transport: VaultSocketTransport, *, worker_uid: int | None = None) -> None:
        super().__init__()
        self._transport = transport
        self._worker_uid = os.geteuid() if worker_uid is None else worker_uid
        self._client = BlindVaultClient(transport)

    def probe(self, request: IsolationRequest) -> BoundaryEvidence | None:
        if request.contour != self.contour or not self._transport.separates_worker(self._worker_uid):
            return None
        return self._probe(secrets.token_hex(24))

    def _probe(self, nonce: str) -> BoundaryEvidence | None:
        try:
            evidence = self._transport.probe(nonce)
        except (OSError, ProtocolError):
            return None
        return BoundaryEvidence(CapabilityVector(
            label_confidentiality=True, scorer_integrity=True, journal_integrity=True,
            credential_isolation=True, durability=True,
        ), evidence)

    def attest(self, plan: BoundaryPlan, boundary: BoundaryRef, nonce: str) -> BoundaryEvidence | None:
        if self._active.get(boundary) != plan or not self._transport.separates_worker(self._worker_uid):
            return None
        # The provider nonce is URL-safe. Derive the fixed-width hex wire challenge.
        return self._probe(content_digest((boundary, plan.fence, nonce))[:48])

    def score_predictions(self, plan: BoundaryPlan, boundary: BoundaryRef, token: str,
                          ticket_id: str, predictions: bytes) -> ScoreReceipt:
        if self._active.get(boundary) != plan:
            raise _unavailable("The vault boundary is not prepared")
        return self._client.score(token, ticket_id, predictions)
