"""Private, content-addressed workspaces for the native stage consumer."""

from __future__ import annotations

from dataclasses import replace
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from datetime import datetime, timezone
import errno
import fcntl
import json
from math import isfinite
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from looplab.core.ports import ArtifactStore
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.project_config import LoadedEvaluator, compute_closure_digest, load_project_evaluators
from looplab.runtime.receipts import (
    MAX_OUTPUT_RECEIPT_BYTES, OUTPUT_RECEIPT_SCHEMA_ID, validate_output_receipt,
)
from looplab.protocol.scratch import scratch_tempdir
from looplab.runtime.stage_dag import (
    OutputTree, _capture, _capture_outputs, _project, _put_json, _read_manifest, _verify_tree,
)
from looplab.runtime.workspace import (
    _load_workspace_snapshot_includes, contained_path, relative_path, secure_regular, snapshot_workspace,
)

_LOG_STEP_RE = re.compile(
    r"(?:\bstep[=\s:]+(?P<step>\d+)\s*/\s*(?P<total_steps>\d+)"
    r"|(?:\[|\|\s*)(?P<b_step>\d+)\s*/\s*(?P<b_total>\d+)(?:\]|\s*\[))",
    re.IGNORECASE,
)
_LOG_LOSS_RE = re.compile(
    r"\b(?:train_)?loss[=\s:]+(?P<loss>[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_LOG_RATE_RE = re.compile(
    r"(?:^|[\s,;|(\[])(?:"
    r"(?:s/step|sec/step|sec_per_step|step_seconds|s/it)[=\s:]+(?P<sec_per_step>\d+(?:\.\d+)?)"
    r"|(?P<sec_per_step_inline>\d+(?:\.\d+)?)\s*(?:s/step|sec/step|s/it)\b(?!\s*[=:])"
    r"|(?:steps/s|steps_per_sec|it/s|it_per_s)[=\s:]+(?P<steps_per_sec>\d+(?:\.\d+)?)"
    r"|(?P<steps_per_sec_inline>\d+(?:\.\d+)?)\s*(?:steps/s|it/s)\b(?!\s*[=:])"
    r")",
    re.IGNORECASE,
)

_DURABLE_PUBLISH_SCRIPT = (
    "import hashlib, json, os, sys\n"
    "job = json.loads(sys.argv[1])\n"
    "is_dir = bool(job['is_directory'])\n"
    "entries = job['entries']\n"
    "dst_root = job['target']\n"
    "total_bytes = 0\n"
    "for item in entries:\n"
    "    src = item['src']\n"
    "    rel = item['rel']\n"
    "    exp_sha = item['sha256']\n"
    "    dst = dst_root if (not is_dir and rel == '.') else os.path.join(dst_root, rel)\n"
    "    parent = os.path.dirname(dst) or '.'\n"
    "    os.makedirs(parent, exist_ok=True)\n"
    "    tmp = os.path.join(parent, f'.{os.path.basename(dst)}.looplab.{os.getpid()}.tmp')\n"
    "    try:\n"
    "        with open(src, 'rb') as rfp, open(tmp, 'wb') as wfp:\n"
    "            while True:\n"
    "                chunk = rfp.read(1048576)\n"
    "                if not chunk:\n"
    "                    break\n"
    "                wfp.write(chunk)\n"
    "            wfp.flush()\n"
    "            os.fsync(wfp.fileno())\n"
    "        os.replace(tmp, dst)\n"
    "    finally:\n"
    "        if os.path.lexists(tmp):\n"
    "            try:\n"
    "                os.unlink(tmp)\n"
    "            except OSError:\n"
    "                pass\n"
    "    h = hashlib.sha256()\n"
    "    rb_bytes = 0\n"
    "    with open(dst, 'rb') as vfp:\n"
    "        while True:\n"
    "            chunk = vfp.read(1048576)\n"
    "            if not chunk:\n"
    "                break\n"
    "            rb_bytes += len(chunk)\n"
    "            h.update(chunk)\n"
    "    if h.hexdigest() != exp_sha:\n"
    "        print(json.dumps({'ok': False, 'reason': f'readback_sha256_mismatch:{rel}'}))\n"
    "        raise SystemExit(0)\n"
    "    total_bytes += rb_bytes\n"
    "print(json.dumps({'ok': True, 'target': dst_root, 'bytes': total_bytes, 'entry_count': len(entries)}))\n"
)

_OUTPUT_FLAG_HINT_RE = re.compile(r"--(?:[a-z0-9_-]*?(?:out|output|save|dest|report|pred)[a-z0-9_-]*)\Z", re.IGNORECASE)


def _sample_out_dir_entries(out_dir: Path, *, limit: int = 20) -> list[str]:
    if not out_dir.is_dir():
        return []
    found: list[str] = []
    try:
        for entry in sorted(out_dir.iterdir(), key=lambda p: p.name):
            rel = entry.name + ("/" if entry.is_dir() and not entry.is_symlink() else "")
            found.append(rel)
            if len(found) >= limit:
                return found
            if entry.is_dir() and not entry.is_symlink():
                for child in sorted(entry.iterdir(), key=lambda p: p.name):
                    found.append(f"{entry.name}/{child.name}")
                    if len(found) >= limit:
                        return found
    except OSError:
        return found
    return found


def _scan_argv_output_candidates(argv: Sequence[str], rel_out: str, out_dir: Path) -> list[str]:
    target_name = Path(rel_out).name
    out_dir_str = str(out_dir)
    candidates: list[str] = []
    for idx, raw_tok in enumerate(argv):
        tok = str(raw_tok)
        prev_flag = str(argv[idx - 1]) if idx > 0 else ""
        flag_part, sep, val_part = tok.partition("=")
        path_val = val_part if (sep and flag_part.startswith("--")) else (tok if not tok.startswith("--") else "")
        flag_name = flag_part if sep else (prev_flag if prev_flag.startswith("--") else "")
        if not path_val:
            continue
        is_output_flag = bool(flag_name and _OUTPUT_FLAG_HINT_RE.match(flag_name))
        matches_name = Path(path_val).name == target_name or path_val.endswith(rel_out)
        if not (is_output_flag or (path_val.startswith("/") and matches_name)):
            continue
        if path_val.startswith(out_dir_str.rstrip("/") + "/") or path_val == out_dir_str:
            continue
        exists_tag = ""
        if path_val.startswith("/"):
            try:
                exists_tag = " (EXISTS_OUTSIDE_OUT_DIR)" if Path(path_val).exists() else " (missing)"
            except OSError:
                exists_tag = ""
        label = f"{flag_name}={path_val}{exists_tag}" if flag_name else f"{path_val}{exists_tag}"
        if label not in candidates:
            candidates.append(label)
    return candidates[:8]


def capture_source(
    source: Path, store: ArtifactStore, access: d.AccessContext, *, excluded: set[Path],
    snapshot_include: Sequence[str] | None = None,
    scratch_dir: Path | None = None,
) -> d.ArtifactRef:
    return capture_source_with_git(
        source, store, access, excluded=excluded, snapshot_include=snapshot_include, scratch_dir=scratch_dir,
    )[0]


def capture_source_with_git(
    source: Path, store: ArtifactStore, access: d.AccessContext, *, excluded: set[Path],
    snapshot_include: Sequence[str] | None = None,
    scratch_dir: Path | None = None,
) -> tuple[d.ArtifactRef, dict]:
    """Freeze bytes and return the Git diagnostics collected during that same snapshot."""
    effective_includes = _load_workspace_snapshot_includes(Path(source), snapshot_include)
    with scratch_tempdir(prefix="looplab-source-", scratch_dir=scratch_dir) as directory:
        tree = Path(directory) / "source"
        snapshot = snapshot_workspace(
            source, tree, excluded=frozenset(excluded), snapshot_include=snapshot_include,
        )
        manifest_doc: dict[str, object] = {"source": _capture(tree, store, access)}
        if effective_includes:
            manifest_doc["snapshot_include"] = list(effective_includes)
        ref = _put_json(store, access, manifest_doc)
        return ref, {"git_head_sha": snapshot.git_head_sha, "git_branch": snapshot.git_branch,
                     "git_dirty": snapshot.git_dirty}


def read_source_snapshot_includes(
    store: ArtifactStore,
    access: d.AccessContext,
    source_ref: d.ArtifactRef | Mapping[str, object] | str | None,
) -> tuple[str, ...]:
    """Recover persisted snapshot_include entries from a CAS source snapshot manifest."""
    if source_ref is None:
        return ()
    if isinstance(source_ref, d.ArtifactRef):
        ref = source_ref
    elif isinstance(source_ref, Mapping):
        sha = source_ref.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64:
            return ()
        ref = d.ArtifactRef(sha)
    elif isinstance(source_ref, str) and len(source_ref) == 64:
        ref = d.ArtifactRef(source_ref)
    else:
        return ()
    try:
        row = _read_manifest(store, access, ref)
    except (OSError, ValueError, ProtocolError):
        return ()
    raw_inc = row.get("snapshot_include")
    if not isinstance(raw_inc, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(str(item).strip() for item in raw_inc if isinstance(item, str) and item.strip()))


class ManagedStageFiles:
    def __init__(
        self, root: Path, store: ArtifactStore, *, max_output_bytes: int = 512 * 1024**2,
        open_evaluators: Mapping[str, tuple[str, ...]] | None = None,
        open_evaluator_specs: Mapping[str, LoadedEvaluator] | None = None,
        protected_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
        workspace: Path | None = None,
    ) -> None:
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("Invalid stage output limit")
        self.validate_outputs: Callable | None = None
        self.max_output_bytes = max_output_bytes
        self.root = root
        self.store = store
        self._protected_execution = protected_execution
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._static_open_evaluators = dict(open_evaluators or {})
        self._eval_yaml_stamp: tuple[int, int, int] | None = None
        self._prepared_evaluators: dict[str, tuple[str, ...]] = {}
        self._prepared_score_endpoints: dict[str, str] = {}
        self._settlement_errors: dict[str, str] = {}
        self._durable_publish_failures: dict[str, int] = {}
        self._stage_study_ids: dict[str, str] = {}
        self._evaluator_history: dict[tuple[str, str], LoadedEvaluator] = {}
        self.open_evaluator_specs = dict(open_evaluator_specs or {})
        self.open_evaluators = dict(self._static_open_evaluators)
        for ref, eval_spec in self.open_evaluator_specs.items():
            self.open_evaluators[ref] = eval_spec.argv
            self._evaluator_history[(ref, eval_spec.contract.closure_sha256)] = eval_spec
        if self._workspace is not None:
            eval_file = self._workspace / ".looplab" / "evaluators.yaml"
            try:
                st = eval_file.stat()
                self._eval_yaml_stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                self._eval_yaml_stamp = None
            if not self.open_evaluator_specs:
                self._refresh_workspace_evaluators()

    def _refresh_workspace_evaluators(self) -> None:
        """Hot-reload <workspace>/.looplab/evaluators.yaml when mtime/size changes."""
        if self._workspace is None:
            return
        eval_file = self._workspace / ".looplab" / "evaluators.yaml"
        try:
            st = eval_file.stat()
        except OSError:
            if self._eval_yaml_stamp is not None:
                self.open_evaluator_specs = {}
                self.open_evaluators = dict(self._static_open_evaluators)
                self._eval_yaml_stamp = None
            return
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self._eval_yaml_stamp:
            return
        try:
            loaded = load_project_evaluators(self._workspace)
        except (OSError, ValueError, ProtocolError):
            # Keep the last valid in-memory cache while evaluators.yaml is being edited;
            # frozen snapshot resolution in resolve_score_evaluator still validates against contract.
            return
        new_specs = {
            f"contract:{item.contract.eval_contract_id}": item
            for item in loaded
            if item.contract.protected_release_digest is None
        }
        new_open = dict(self._static_open_evaluators)
        for ref, spec in new_specs.items():
            new_open[ref] = spec.argv
            self._evaluator_history[(ref, spec.contract.closure_sha256)] = spec
        self.open_evaluator_specs = new_specs
        self.open_evaluators = new_open
        self._eval_yaml_stamp = stamp

    def evaluator_argv_for(self, stage: d.StageRun) -> tuple[str, ...] | None:
        """Return the resolved evaluator argv for a prepared score stage."""
        if stage.invocation_key in self._prepared_evaluators:
            return self._prepared_evaluators[stage.invocation_key]
        if stage.spec is not None and stage.spec.evaluator_ref:
            return self.open_evaluators.get(stage.spec.evaluator_ref)
        return None

    def pop_settlement_error(self, invocation_key: str) -> str | None:
        return self._settlement_errors.pop(invocation_key, None)

    def resolve_score_evaluator(
        self, snapshot: d.AuthoritySnapshot, attempt: d.Attempt, stage: d.StageRun, work: Path,
    ) -> tuple[d.EvalContract, tuple[str, ...]]:
        """Resolve an open score evaluator against the signed ProtocolRevision contract."""
        spec = stage.spec
        if spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Open scoring requires a frozen StageSpec")
        experiment = next(row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id)
        revision = next(
            row for row in snapshot.revisions
            if (row.study_id, row.protocol_rev) == (attempt.study_id, attempt.protocol_rev)
        )
        contracts_by_ref = {f"contract:{c.eval_contract_id}": c for c in revision.eval_contracts}
        contracts_by_ref.setdefault(f"contract:{experiment.eval_contract.eval_contract_id}", experiment.eval_contract)
        ref = spec.evaluator_ref or ""
        target_contract = contracts_by_ref.get(ref)
        if target_contract is None:
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED,
                f"Evaluator reference {ref!r} is not registered in ProtocolRevision.eval_contracts",
            )
        if (
            target_contract.inferential_tier != d.InferentialTier.EXPLORATORY
            or revision.scientific_policy != d.ScientificPolicy.EXPLORATORY
        ):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Open scoring requires an exploratory evaluation contract")
        actual_digest: str | None = None
        live_spec = self.open_evaluator_specs.get(ref)
        if live_spec is not None:
            try:
                actual_digest = compute_closure_digest(work, live_spec.argv, live_spec.closure_files)
            except (OSError, ValueError, ProtocolError):
                actual_digest = None
            if actual_digest == target_contract.closure_sha256:
                return target_contract, live_spec.argv
        elif ref in self._static_open_evaluators:
            return target_contract, self._static_open_evaluators[ref]
        # Check append-only in-memory evaluator history verified cryptographically against frozen work.
        hist_spec = self._evaluator_history.get((ref, target_contract.closure_sha256))
        if hist_spec is not None:
            try:
                hist_digest = compute_closure_digest(work, hist_spec.argv, hist_spec.closure_files)
            except (OSError, ValueError, ProtocolError):
                hist_digest = None
            if hist_digest == target_contract.closure_sha256:
                return target_contract, hist_spec.argv
            if hist_digest is not None:
                actual_digest = hist_digest
        # Fallback to frozen snapshot .looplab/evaluators.yaml verified cryptographically against signed contract.
        if (work / ".looplab" / "evaluators.yaml").is_file():
            try:
                snap_loaded = load_project_evaluators(work)
            except (OSError, ValueError, ProtocolError):
                snap_loaded = ()
            snap_spec = next(
                (
                    item for item in snap_loaded
                    if f"contract:{item.contract.eval_contract_id}" == ref
                    and item.contract.protected_release_digest is None
                ),
                None,
            )
            if snap_spec is not None:
                try:
                    snap_digest = compute_closure_digest(work, snap_spec.argv, snap_spec.closure_files)
                except (OSError, ValueError, ProtocolError):
                    snap_digest = None
                if snap_digest == target_contract.closure_sha256:
                    return target_contract, snap_spec.argv
                actual_digest = snap_digest
        raise ProtocolError(
            ErrorCode.ADMISSION_REFUSED,
            f"Evaluator {target_contract.eval_contract_id!r} closure_sha256 mismatch: "
            f"expected {target_contract.closure_sha256}, got {actual_digest}",
        )

    def _materialize_eval_closure(
        self, snapshot: d.AuthoritySnapshot, attempt: d.Attempt, stage: d.StageRun, work: Path,
    ) -> bool:
        """Overlay signed closure files from live workspace for eval attempts whose parent predates the contract."""
        spec = stage.spec
        if (
            self._workspace is None
            or spec is None
            or attempt.attempt_kind != "eval"
            or spec.source_ref is not None
            or attempt.source_ref is not None
        ):
            return False
        self._refresh_workspace_evaluators()
        ref = spec.evaluator_ref or ""
        live_spec = self.open_evaluator_specs.get(ref)
        if live_spec is None:
            return False
        experiment = next(row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id)
        revision = next(
            row for row in snapshot.revisions
            if (row.study_id, row.protocol_rev) == (attempt.study_id, attempt.protocol_rev)
        )
        contracts_by_ref = {f"contract:{c.eval_contract_id}": c for c in revision.eval_contracts}
        contracts_by_ref.setdefault(f"contract:{experiment.eval_contract.eval_contract_id}", experiment.eval_contract)
        target_contract = contracts_by_ref.get(ref)
        if target_contract is None:
            return False
        try:
            live_digest = compute_closure_digest(self._workspace, live_spec.argv, live_spec.closure_files)
        except (OSError, ValueError, ProtocolError):
            return False
        if live_digest != target_contract.closure_sha256:
            return False
        for rel_file in live_spec.closure_files:
            src = contained_path(self._workspace, rel_file)
            dst = contained_path(work, rel_file)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            with secure_regular(src) as reader, dst.open("xb") as writer:
                executable = bool(os.fstat(reader.fileno()).st_mode & 0o111)
                while chunk := reader.read(65536):
                    writer.write(chunk)
            dst.chmod(0o555 if executable else 0o444)
        return True

    def _tree(self, ref: d.ArtifactRef, access: d.AccessContext) -> OutputTree:
        row = _read_manifest(self.store, access, ref)
        if "source" not in row:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Missing source tree in the snapshot")
        tree = OutputTree.from_wire(row["source"])
        if not tree.is_directory or any(".git" in relative_path(entry.path).parts for entry in tree.entries):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid source-tree boundary")
        return tree

    def verify_fidelity(self, attempt: d.Attempt, stage: d.StageRun, access: d.AccessContext) -> d.JSONMap:
        """Check exact parity of two declared files in a settled, managed preflight."""
        sha = attempt.git_provenance.get("git_head_sha")
        if (attempt.attempt_kind != "experiment" or attempt.state != d.AttemptState.SUCCEEDED
                or not attempt.source_ref or attempt.source_ref.sha256 != attempt.source_digest
                or attempt.git_provenance.get("git_dirty") is not False
                or not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha)
                or stage.role != "preflight" or stage.state != d.StageState.SUCCEEDED
                or not stage.execution_fence or not stage.output_manifest_ref or not stage.spec
                or not {"reference", "candidate"} <= stage.spec.outputs.keys()
                or Path(stage.spec.outputs["reference"]) == Path(stage.spec.outputs["candidate"])):
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Expected a settled preflight on a clean Git snapshot")
        ref = d.ArtifactRef(stage.output_manifest_ref)
        try:
            if ref not in attempt.artifact_refs or not self.store.verify(ref, access).verified:
                raise ValueError("Unverified output manifest")
            _verify_tree(self._tree(attempt.source_ref, access), self.store, access)
            manifest = _read_manifest(self.store, access, ref)
            if (manifest["attempt_id"], manifest["stage_id"], manifest["invocation"]) != (
                attempt.attempt_id, stage.stage_id, stage.invocation_key,
            ):
                raise ValueError("Unrelated output manifest")
            reference, candidate = (
                OutputTree.from_wire(manifest["outputs"][name]) for name in ("reference", "candidate")
            )
            if reference.is_directory or len(reference.entries) != 1 or reference != candidate:
                raise ValueError("Preflight files differ")
            _verify_tree(reference, self.store, access)
            digest = reference.entries[0].sha256
            if not digest:
                raise ValueError("Missing file digest")
            with self.store.open(d.ArtifactRef(digest), None, access) as stream:
                if not stream.read(1):
                    raise ValueError("Empty comparison")
        except (OSError, KeyError, TypeError, ValueError, ProtocolError) as error:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Missing or unequal fidelity outputs") from error
        return {"attempt_id": attempt.attempt_id, "git_head_sha": sha, "source_digest": attempt.source_digest,
                "manifest": ref.sha256, "output_digest": digest, "status": "EXACT_MATCH"}

    def validate(self, attempt: d.Attempt, stages: tuple[d.StageSpec, ...], access: d.AccessContext) -> None:
        # Refresh workspace evaluators on the fly before validating score stages.
        self._refresh_workspace_evaluators()
        # The default local process backend has no separate scorer principal.
        scores = tuple(stage for stage in stages if stage.role == "score")
        if scores and not all(stage.evaluator_ref in self.open_evaluators for stage in scores):
            if self._protected_execution is None:
                raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "No protected scorer is configured")
            self._protected_execution(attempt, stages, access)
        if attempt.source_ref is None:
            return  # Compatibility with existing API clients supplying native commands.
        if (attempt.source_digest != attempt.source_ref.sha256
                or attempt.applied_config_digest != d.content_digest(stages)):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The snapshot or stage configuration digest differs")
        try:
            _verify_tree(self._tree(attempt.source_ref, access), self.store, access)
            verified_refs = {attempt.source_ref}
            for stage in stages:
                if stage.source_ref is not None and stage.source_ref not in verified_refs:
                    _verify_tree(self._tree(stage.source_ref, access), self.store, access)
                    verified_refs.add(stage.source_ref)
        except (OSError, ValueError) as error:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Source snapshot is unavailable or corrupt") from error
        for stage in stages:
            relative_path(stage.cwd)
            for path in stage.outputs.values():
                relative_path(path)

    @staticmethod
    def _input_env_vars(inputs: Mapping[str, str]) -> dict[str, str]:
        env_vars: dict[str, str] = {}
        for label, path_str in inputs.items():
            clean = re.sub(r"[^A-Za-z0-9]+", "_", label).upper().strip("_")
            if clean:
                env_vars[f"LOOPLAB_INPUT_{clean}"] = path_str
        return env_vars

    def _resolve_stage_binding(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun, binding: str, access: d.AccessContext,
    ) -> OutputTree | None:
        """Resolve a stage:<producer>/<output> input, supporting REUSED and optional producers."""
        producer_id, _, output = binding.removeprefix("stage:").partition("/")
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a declared dependency")
        attempt_specs = {
            row.stage_id: row.spec
            for row in snapshot.stages
            if row.attempt_id == stage.attempt_id and row.spec is not None
        }
        ancestors: set[str] = set()
        stack = list(stage.spec.needs)
        while stack:
            cur = stack.pop()
            if cur not in ancestors:
                ancestors.add(cur)
                if cur in attempt_specs:
                    stack.extend(attempt_specs[cur].needs)
        if producer_id not in ancestors:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a declared dependency")
        candidates = [
            row for row in snapshot.stages
            if row.attempt_id == stage.attempt_id and row.stage_id == producer_id
        ]
        if not candidates:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
        producer = max(candidates, key=lambda row: row.run_no)
        if producer.state not in {d.StageState.SUCCEEDED, d.StageState.REUSED}:
            if producer.spec is not None and producer.spec.optional:
                return None
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
        if not producer.output_manifest_ref:
            if producer.spec is not None and producer.spec.optional:
                return None
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage input requires a verified dependency")
        manifest = _read_manifest(self.store, access, d.ArtifactRef(producer.output_manifest_ref))
        invocation_ok = manifest.get("invocation") == producer.invocation_key
        if not invocation_ok and producer.state == d.StageState.REUSED and producer.reused_from_attempt:
            invocation_ok = (
                manifest.get("attempt_id") == producer.reused_from_attempt
                and manifest.get("stage_id") == producer.stage_id
            )
        if not invocation_ok or output not in manifest.get("outputs", {}):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage output is missing from its producer")
        return OutputTree.from_wire(manifest["outputs"][output])

    def prepare(
        self, snapshot: d.AuthoritySnapshot, stage: d.StageRun, access: d.AccessContext,
    ) -> tuple[Path, dict[str, str]] | None:
        self._refresh_workspace_evaluators()
        attempt = next(row for row in snapshot.attempts if row.attempt_id == stage.attempt_id)
        self._stage_study_ids[stage.invocation_key] = attempt.study_id
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Managed stage preparation requires a frozen StageSpec")
        if stage.role == "score" and (
            stage.spec.evaluator_ref in self.open_evaluators or self._protected_execution is None
        ):
            return self._prepare_open_score(snapshot, attempt, stage, access)
        source_ref = stage.spec.source_ref or attempt.source_ref
        if source_ref is None:
            return None
        root = self.root / stage.invocation_key
        work = root / "work"
        _project(self._tree(source_ref, access), work, self.store, access, ephemeral=True)
        cwd = contained_path(work, stage.spec.cwd)
        if not cwd.is_dir() or any(contained_path(cwd, path).exists() for path in stage.spec.outputs.values()):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage cwd or declared output conflicts with the source")
        inputs: dict[str, str] = {}
        for label, binding in stage.spec.inputs.items():
            name = relative_path(label)
            if len(name.parts) != 1 or not isinstance(binding, str):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid stage input binding")
            target = root / "inputs" / label
            if binding.startswith("tree:"):
                tree: OutputTree | None = _capture(
                    contained_path(work, binding.removeprefix("tree:")), self.store, access,
                )
            elif binding.startswith("stage:"):
                tree = self._resolve_stage_binding(snapshot, stage, binding, access)
            elif binding.startswith("artifact:"):
                digest = binding.removeprefix("artifact:")
                ref = d.ArtifactRef(digest)
                if not self.store.verify(ref, access).verified:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage artifact input could not be verified")
                tree = OutputTree.from_wire({"is_directory": False, "entries": [{"path": ".", "sha256": digest}]})
            else:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported managed stage input binding")
            if tree is None:
                continue
            _project(tree, target, self.store, access, ephemeral=True)
            inputs[label] = str(target)
        return cwd, {
            "LOOPLAB_ATTEMPT_ID": stage.attempt_id, "LOOPLAB_CONFIG_DIGEST": attempt.applied_config_digest,
            "LOOPLAB_RUN_DIR": str(root), "LOOPLAB_STAGE_DIR": str(root),
            "LOOPLAB_STAGE_ID": stage.stage_id, "LOOPLAB_OUT_DIR": str(cwd),
            "LOOPLAB_METRICS_PATH": str(cwd / "metrics.json"),
            "LOOPLAB_PROGRESS_PATH": str(cwd / "PROGRESS.json"),
            "LOOPLAB_STAGE_INPUTS": d.canonical_json(inputs).decode(),
            **self._input_env_vars(inputs),
        }

    def _prepare_open_score(
        self, snapshot: d.AuthoritySnapshot, attempt: d.Attempt, stage: d.StageRun, access: d.AccessContext,
    ) -> tuple[Path, dict[str, str]]:
        spec = stage.spec
        if spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Open scoring requires a frozen StageSpec")
        root = self.root / stage.invocation_key
        work = root / "work"
        source_ref = spec.source_ref or attempt.source_ref
        if source_ref is None and attempt.parent_attempt_id:
            parent_for_src = next(
                (row for row in snapshot.attempts if row.attempt_id == attempt.parent_attempt_id), None,
            )
            if parent_for_src is not None:
                source_ref = parent_for_src.source_ref
        if source_ref is not None:
            _project(self._tree(source_ref, access), work, self.store, access, ephemeral=True)
        else:
            work.mkdir(parents=True, exist_ok=True)
        try:
            target_contract, resolved_argv = self.resolve_score_evaluator(snapshot, attempt, stage, work)
        except ProtocolError as err:
            if err.code != ErrorCode.ADMISSION_REFUSED or not self._materialize_eval_closure(
                snapshot, attempt, stage, work,
            ):
                raise
            target_contract, resolved_argv = self.resolve_score_evaluator(snapshot, attempt, stage, work)
        self._prepared_evaluators[stage.invocation_key] = resolved_argv
        self._prepared_score_endpoints[stage.invocation_key] = target_contract.endpoint
        inputs: dict[str, str] = {}
        is_in_attempt = attempt.attempt_kind != "eval" or any(
            isinstance(val, str) and val.startswith("stage:") for val in spec.inputs.values()
        )
        if is_in_attempt:
            optional_skipped = 0
            for label, binding in spec.inputs.items():
                if not isinstance(binding, str):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid score stage input binding")
                target = root / "inputs" / label
                if binding.startswith("stage:"):
                    tree = self._resolve_stage_binding(snapshot, stage, binding, access)
                    if tree is None:
                        optional_skipped += 1
                elif binding.startswith("artifact:"):
                    digest = binding.removeprefix("artifact:")
                    ref = d.ArtifactRef(digest)
                    if not self.store.verify(ref, access).verified:
                        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Score artifact input could not be verified")
                    tree = OutputTree.from_wire({"is_directory": False, "entries": [{"path": ".", "sha256": digest}]})
                else:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported score stage input binding")
                if tree is None:
                    continue
                _project(tree, target, self.store, access, ephemeral=True)
                inputs[label] = str(target)
            if stage.spec.inputs and not inputs and not optional_skipped:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    "Open scoring requires verified stage or artifact inputs",
                )
        else:
            parent = next((row for row in snapshot.attempts if row.attempt_id == attempt.parent_attempt_id), None)
            if (
                parent is None
                or parent.state not in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
                or not spec.inputs
            ):
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, "Open scoring requires a settled public prediction manifest",
                )
            for label, raw_binding in spec.inputs.items():
                if not isinstance(raw_binding, str) or not raw_binding.startswith("artifact:"):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Unsupported eval stage input binding")
                digest = raw_binding.removeprefix("artifact:")
                if not digest or d.ArtifactRef(digest) not in parent.artifact_refs:
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST, "Open scoring requires a settled public prediction manifest",
                    )
                producers = tuple(
                    item for item in snapshot.stages
                    if item.attempt_id == parent.attempt_id
                    and item.output_manifest_ref == digest
                    and item.state in {d.StageState.SUCCEEDED, d.StageState.REUSED}
                    and item.role in {"predict", "postprocess", "fit"}
                )
                manifest = _read_manifest(self.store, access, d.ArtifactRef(digest))
                outputs = manifest.get("outputs", {})
                if len(producers) != 1 or not isinstance(outputs, Mapping):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Predictions are not bound to the settled parent")
                producer = producers[0]
                invocation_ok = manifest.get("invocation") == producer.invocation_key
                if not invocation_ok and producer.state == d.StageState.REUSED and producer.reused_from_attempt:
                    invocation_ok = (
                        manifest.get("attempt_id") == producer.reused_from_attempt
                        and manifest.get("stage_id") == producer.stage_id
                    )
                out_tree = outputs.get(label) if label in outputs else (
                    outputs.get("predictions") if len(spec.inputs) == 1 else None
                )
                if not invocation_ok or out_tree is None:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Predictions are not bound to the settled parent")
                target_path = root / "inputs" / label
                _project(OutputTree.from_wire(out_tree), target_path, self.store, access, ephemeral=True)
                inputs[label] = str(target_path)
        input_env = self._input_env_vars(inputs)
        if len(inputs) == 1 and "predictions" not in inputs:
            input_env.setdefault("LOOPLAB_INPUT_PREDICTIONS", next(iter(inputs.values())))
        return work, {
            "LOOPLAB_ATTEMPT_ID": stage.attempt_id,
            "LOOPLAB_RUN_DIR": str(root),
            "LOOPLAB_STAGE_DIR": str(root),
            "LOOPLAB_OUT_DIR": str(work),
            "LOOPLAB_STAGE_ID": stage.stage_id,
            "LOOPLAB_METRICS_PATH": str(work / "metrics.json"),
            "LOOPLAB_PROGRESS_PATH": str(work / "PROGRESS.json"),
            "LOOPLAB_STAGE_INPUTS": d.canonical_json(inputs).decode(),
            **input_env,
        }

    def _extract_output_receipts(
        self, outputs: Mapping[str, OutputTree], access: d.AccessContext,
    ) -> dict[str, object]:
        """Validate any looplab.output-receipt/v1 outputs (< 5 KiB) and return checkpoint metadata."""
        latest_receipt: dict[str, object] = {}
        receipts_by_output: dict[str, dict[str, object]] = {}
        for out_name, tree in sorted(outputs.items()):
            if tree.is_directory or len(tree.entries) != 1 or not tree.entries[0].sha256:
                continue
            blob_ref = d.ArtifactRef(tree.entries[0].sha256)
            try:
                with self.store.open(blob_ref, None, access) as stream:
                    raw = stream.read(MAX_OUTPUT_RECEIPT_BYTES + 1)
                if len(raw) > MAX_OUTPUT_RECEIPT_BYTES:
                    if b'"looplab.output-receipt/v1"' in raw[:512]:
                        raise ProtocolError(
                            ErrorCode.INVALID_REQUEST,
                            f"Output receipt {out_name!r} exceeds {MAX_OUTPUT_RECEIPT_BYTES} byte limit",
                        )
                    continue
                if not raw.lstrip().startswith(b"{"):
                    continue
                parsed = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(parsed, Mapping) and parsed.get("schema") == OUTPUT_RECEIPT_SCHEMA_ID:
                validated = validate_output_receipt(parsed)
                entry: dict[str, object] = {
                    "latest": True,
                    "ref": blob_ref.sha256,
                    "external_pin": validated["sha256"],
                    "schema": OUTPUT_RECEIPT_SCHEMA_ID,
                    "output_name": validated["output_name"],
                    "bytes": validated["bytes"],
                    "sha256": validated["sha256"],
                    "local_uri": validated.get("local_uri"),
                    "durable_uri": validated.get("durable_uri"),
                    "step": validated.get("step"),
                    "expected_steps": validated.get("expected_steps"),
                    "verification_scope": validated.get("verification_scope"),
                }
                if isinstance(validated.get("metadata"), Mapping):
                    entry["metadata"] = dict(validated["metadata"])
                receipts_by_output[str(out_name)] = dict(entry)
                latest_receipt = dict(entry)
        if receipts_by_output:
            latest_receipt["receipts_by_output"] = receipts_by_output
        return latest_receipt

    @staticmethod
    def _finite_number(val: object) -> int | float | None:
        if type(val) is int:
            return val
        if type(val) is float and isfinite(val):
            return val
        return None

    @classmethod
    def _complete_eta(cls, progress: dict[str, object]) -> None:
        if (
            "eta_s" not in progress
            and isinstance(progress.get("step"), (int, float))
            and isinstance(progress.get("total_steps"), (int, float))
            and float(progress["total_steps"]) >= float(progress["step"])
        ):
            remaining = float(progress["total_steps"]) - float(progress["step"])
            if isinstance(progress.get("sec_per_step"), (int, float)) and float(progress["sec_per_step"]) > 0:
                progress["eta_s"] = round(remaining * float(progress["sec_per_step"]), 2)
            elif isinstance(progress.get("steps_per_sec"), (int, float)) and float(progress["steps_per_sec"]) > 0:
                progress["eta_s"] = round(remaining / float(progress["steps_per_sec"]), 2)

    @classmethod
    def _normalize_progress_row(cls, stage_id: str, row: Mapping[str, object]) -> dict[str, object] | None:
        progress: dict[str, object] = {"stage_id": stage_id}
        for key in ("step", "total_steps", "eta_s"):
            num = cls._finite_number(row.get(key))
            if num is not None:
                progress[key] = num
        for alias in ("sec_per_step", "step_seconds", "s_per_step"):
            num = cls._finite_number(row.get(alias))
            if num is not None:
                progress["sec_per_step"] = num
                break
        for alias in ("steps_per_sec", "it_per_s"):
            num = cls._finite_number(row.get(alias))
            if num is not None:
                progress["steps_per_sec"] = num
                break
        loss_val = None
        for alias in ("loss", "train_loss"):
            loss_val = cls._finite_number(row.get(alias))
            if loss_val is not None:
                break
        if loss_val is None:
            for key in sorted(k for k in row if isinstance(k, str) and k.startswith("loss_")):
                loss_val = cls._finite_number(row.get(key))
                if loss_val is not None:
                    break
        if loss_val is not None:
            progress["loss"] = loss_val
        for alias in ("device_hours", "gpu_hours_cum"):
            num = cls._finite_number(row.get(alias))
            if num is not None:
                progress["device_hours"] = num
                break
        raw_log_age = cls._finite_number(row.get("last_log_age_s"))
        if raw_log_age is not None and float(raw_log_age) >= 0.0:
            progress["last_log_age_s"] = round(float(raw_log_age), 1)
        cls._complete_eta(progress)
        return progress if len(progress) > 1 else None

    @classmethod
    def _parse_progress_from_log_tail(cls, stage_id: str, log_path: Path) -> dict[str, object] | None:
        try:
            if not log_path.is_file() or log_path.is_symlink():
                return None
            st = log_path.stat()
            size = st.st_size
            log_age_s = round(max(0.0, time.time() - float(st.st_mtime)), 1)
            with log_path.open("rb") as stream:
                stream.seek(max(0, size - 16384))
                tail = stream.read(16384).decode("utf-8", errors="replace")
        except OSError:
            return None
        lines = tail.replace("\r", "\n").splitlines()
        for line in reversed(lines):
            step_match = _LOG_STEP_RE.search(line)
            if step_match is None:
                continue
            raw_step = step_match.group("step") or step_match.group("b_step")
            raw_total = step_match.group("total_steps") or step_match.group("b_total")
            if raw_step is None or raw_total is None:
                continue
            step = int(raw_step)
            total_steps = int(raw_total)
            if total_steps <= 0 or step > total_steps:
                continue
            progress: dict[str, object] = {
                "stage_id": stage_id,
                "step": step,
                "total_steps": total_steps,
                "last_log_age_s": log_age_s,
            }
            loss_match = _LOG_LOSS_RE.search(line)
            if loss_match is not None:
                loss_val = float(loss_match.group("loss"))
                if isfinite(loss_val):
                    progress["loss"] = loss_val
            rate_match = _LOG_RATE_RE.search(line)
            if rate_match is not None:
                raw_sps = rate_match.group("sec_per_step") or rate_match.group("sec_per_step_inline")
                raw_ips = rate_match.group("steps_per_sec") or rate_match.group("steps_per_sec_inline")
                if raw_sps is not None:
                    rate_val = float(raw_sps)
                    if isfinite(rate_val) and rate_val > 0:
                        progress["sec_per_step"] = rate_val
                elif raw_ips is not None:
                    ips_val = float(raw_ips)
                    if isfinite(ips_val) and ips_val > 0:
                        progress["steps_per_sec"] = ips_val
                        progress["sec_per_step"] = round(1.0 / ips_val, 4)
            cls._complete_eta(progress)
            return progress
        return None

    @staticmethod
    def _log_age_seconds(log_path: Path | None) -> float | None:
        if log_path is None:
            return None
        try:
            if log_path.is_symlink() or not log_path.is_file():
                return None
            return round(max(0.0, time.time() - float(log_path.stat().st_mtime)), 1)
        except OSError:
            return None

    def read_live_progress(
        self, stage: d.StageRun, *, log_path: Path | None = None,
    ) -> dict[str, object] | None:
        """Non-blockingly read live progress from PROGRESS.json or fallback to the stage log tail."""
        if stage.spec is None:
            return None
        root = self.root / stage.invocation_key
        work = root / "work"
        cwd: Path | None = None
        if work.is_dir():
            try:
                cwd = contained_path(work, stage.spec.cwd)
            except ProtocolError:
                cwd = work
        candidates: list[Path] = []
        custom_pf = stage.spec.checkpoint.get("progress_file") if isinstance(stage.spec.checkpoint, Mapping) else None
        if isinstance(custom_pf, str) and custom_pf.strip():
            pf_path = Path(custom_pf.strip())
            if pf_path.is_absolute():
                candidates.append(pf_path)
            elif cwd is not None:
                try:
                    candidates.append(contained_path(cwd, custom_pf.strip()))
                except ProtocolError:
                    pass
        if cwd is not None:
            candidates.append(cwd / "PROGRESS.json")
        if work.is_dir():
            candidates.append(work / "PROGRESS.json")
        if root.is_dir():
            candidates.append(root / "PROGRESS.json")
        seen_paths: set[Path] = set()
        for candidate in candidates:
            if candidate in seen_paths:
                continue
            seen_paths.add(candidate)
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                with secure_regular(candidate) as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    continue
                row = json.loads(raw.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError, ProtocolError):
                continue
            if not isinstance(row, Mapping):
                continue
            normalized = self._normalize_progress_row(stage.stage_id, row)
            if normalized is not None:
                reported_age = normalized.get("last_log_age_s")
                log_age = self._log_age_seconds(log_path)
                if log_age is not None:
                    normalized["last_log_age_s"] = log_age
                elif (
                    type(reported_age) in (int, float)
                    and isfinite(float(reported_age))
                    and float(reported_age) >= 0.0
                ):
                    extra_age = 0.0
                    with suppress(OSError):
                        extra_age = max(0.0, time.time() - float(candidate.stat().st_mtime))
                    normalized["last_log_age_s"] = round(float(reported_age) + extra_age, 1)
                else:
                    try:
                        normalized["last_log_age_s"] = round(max(0.0, time.time() - float(candidate.stat().st_mtime)), 1)
                    except OSError:
                        pass
                return normalized
        if log_path is not None:
            return self._parse_progress_from_log_tail(stage.stage_id, log_path)
        return None

    @staticmethod
    def _append_stage_log(log_path: Path | None, message: str) -> None:
        if log_path is None:
            return
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write(f"[{ts}] [looplab] {message}\n")
        except OSError:
            pass

    @staticmethod
    def _read_remote_sync_errors(stage_root: Path) -> list[str]:
        sync_file = stage_root / "remote_sync_errors.json"
        if not sync_file.is_file() or sync_file.is_symlink():
            return []
        try:
            parsed = json.loads(sync_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed[:5]]
        if isinstance(parsed, Mapping):
            errs = parsed.get("errors")
            if isinstance(errs, list):
                return [str(item) for item in errs[:5]]
            return [f"{k}: {v}" for k, v in list(parsed.items())[:5]]
        return []

    def _record_durable_publish_transient_failure(
        self,
        stage: d.StageRun,
        out_key: str,
        target_uri: str,
        detail: str,
        *,
        max_retries: int,
        log_path: Path | None = None,
    ) -> None:
        fail_count = self._durable_publish_failures.get(stage.invocation_key, 0) + 1
        if fail_count < max_retries:
            self._durable_publish_failures[stage.invocation_key] = fail_count
            retry_msg = (
                f"DURABLE_PUBLISH_RETRY ({fail_count}/{max_retries}) stage={stage.stage_id!r} "
                f"output={out_key!r} target={target_uri!r}: {detail}"
            )
            self._append_stage_log(log_path, retry_msg)
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, retry_msg, retryable=True)
        self._durable_publish_failures.pop(stage.invocation_key, None)
        raise ValueError(
            f"DURABLE_PUBLISH_FAILED stage={stage.stage_id!r} output={out_key!r} "
            f"target={target_uri!r} (after {fail_count} attempts): {detail}"
        )

    def _publish_durable_outputs(
        self,
        stage: d.StageRun,
        out_dir: Path,
        outputs: Mapping[str, OutputTree],
        *,
        study_id: str | None = None,
        log_path: Path | None = None,
    ) -> dict[str, dict[str, object]]:
        if stage.spec is None or not stage.spec.durable_publish:
            return {}
        raw_timeout = (
            stage.spec.checkpoint.get("durable_publish_timeout_s")
            if isinstance(stage.spec.checkpoint, Mapping)
            else None
        )
        if raw_timeout is None:
            raw_timeout = os.environ.get("LOOPLAB_DURABLE_PUBLISH_TIMEOUT_S", "30.0")
        try:
            timeout_s = float(raw_timeout)
        except (TypeError, ValueError):
            timeout_s = 30.0
        if not isfinite(timeout_s) or timeout_s <= 0:
            timeout_s = 30.0

        raw_retries = (
            stage.spec.checkpoint.get("durable_publish_retries")
            if isinstance(stage.spec.checkpoint, Mapping)
            else None
        )
        if raw_retries is None:
            raw_retries = os.environ.get("LOOPLAB_DURABLE_PUBLISH_RETRIES", "3")
        try:
            max_retries = max(1, int(raw_retries))
        except (TypeError, ValueError):
            max_retries = 3

        eff_study_id = study_id if study_id is not None else self._stage_study_ids.get(stage.invocation_key, "")
        published: dict[str, dict[str, object]] = {}
        for out_key, target_spec in sorted(stage.spec.durable_publish.items()):
            rel_out = stage.spec.outputs.get(out_key)
            tree = outputs.get(out_key)
            if not isinstance(rel_out, str) or tree is None:
                raise ValueError(f"durable_publish key {out_key!r} is missing from captured outputs")
            src_base = contained_path(out_dir, rel_out)
            entries_spec: list[dict[str, str]] = []
            for entry in tree.entries:
                if not entry.sha256:
                    continue
                entry_src = src_base if (not tree.is_directory and entry.path == ".") else contained_path(
                    src_base, entry.path,
                )
                entries_spec.append({
                    "src": str(entry_src),
                    "rel": entry.path,
                    "sha256": entry.sha256,
                })
            if not entries_spec:
                raise ValueError(f"durable_publish output {out_key!r} has no regular file entries")

            raw_targets = (target_spec,) if isinstance(target_spec, str) else tuple(target_spec)
            expanded_targets: list[str] = []
            for raw_t in raw_targets:
                exp_t = str(raw_t).replace("{attempt_id}", stage.attempt_id).replace("{stage_id}", stage.stage_id)
                if eff_study_id:
                    exp_t = exp_t.replace("{study_id}", eff_study_id)
                expanded_targets.append(exp_t)

            last_bytes = 0
            last_entry_count = len(entries_spec)
            for target_uri in expanded_targets:
                job = {
                    "is_directory": bool(tree.is_directory),
                    "target": str(target_uri),
                    "entries": entries_spec,
                }
                try:
                    proc = subprocess.run(
                        [sys.executable, "-S", "-c", _DURABLE_PUBLISH_SCRIPT, json.dumps(job)],
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    self._record_durable_publish_transient_failure(
                        stage, out_key, target_uri, f"timed out after {timeout_s:.1f}s",
                        max_retries=max_retries, log_path=log_path,
                    )
                    continue
                except OSError as exc:
                    self._record_durable_publish_transient_failure(
                        stage, out_key, target_uri, str(exc),
                        max_retries=max_retries, log_path=log_path,
                    )
                    continue
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:240]
                    low_detail = detail.lower()
                    if any(
                        tok in low_detail for tok in (
                            "timed out", "timeout", "input/output error", "transport endpoint",
                            "resource temporarily unavailable", "stale file handle", "remote i/o",
                            "etimedout", "eio", "eagain", "ebusy",
                        )
                    ):
                        self._record_durable_publish_transient_failure(
                            stage, out_key, target_uri, detail,
                            max_retries=max_retries, log_path=log_path,
                        )
                    self._durable_publish_failures.pop(stage.invocation_key, None)
                    raise ValueError(
                        f"DURABLE_PUBLISH_FAILED stage={stage.stage_id!r} output={out_key!r} "
                        f"target={target_uri!r}: {detail}"
                    )
                try:
                    res = json.loads(proc.stdout.strip() or "{}")
                except ValueError as exc:
                    self._durable_publish_failures.pop(stage.invocation_key, None)
                    raise ValueError(
                        f"DURABLE_PUBLISH_FAILED stage={stage.stage_id!r} output={out_key!r} "
                        f"target={target_uri!r}: invalid publisher output"
                    ) from exc
                if not isinstance(res, Mapping) or not res.get("ok"):
                    reason = str(res.get("reason") if isinstance(res, Mapping) else "unknown")
                    low_reason = reason.lower()
                    if any(
                        tok in low_reason for tok in (
                            "timed out", "timeout", "input/output error", "transport endpoint",
                            "resource temporarily unavailable", "stale file handle", "remote i/o",
                        )
                    ):
                        self._record_durable_publish_transient_failure(
                            stage, out_key, target_uri, reason,
                            max_retries=max_retries, log_path=log_path,
                        )
                    self._durable_publish_failures.pop(stage.invocation_key, None)
                    raise ValueError(
                        f"DURABLE_PUBLISH_FAILED stage={stage.stage_id!r} output={out_key!r} "
                        f"target={target_uri!r}: {reason}"
                    )
                last_bytes = int(res.get("bytes", 0))
                last_entry_count = int(res.get("entry_count", len(entries_spec)))

            primary_sha = entries_spec[0]["sha256"] if len(entries_spec) == 1 else d.content_digest(tree)
            published[str(out_key)] = {
                "durable_uri": expanded_targets[0],
                "durable_uris": expanded_targets,
                "is_directory": bool(tree.is_directory),
                "bytes": last_bytes,
                "entry_count": last_entry_count,
                "sha256": primary_sha,
            }
        self._durable_publish_failures.pop(stage.invocation_key, None)
        return published

    def settle(
        self, stage: d.StageRun, observed: d.ExecutionObservation, access: d.AccessContext, *,
        expected_endpoint: str | None = None, log_path: Path | None = None,
    ) -> tuple[d.ExecutionObservation, tuple[d.ArtifactRef, ...]]:
        stage_root = self.root / stage.invocation_key
        work = stage_root / "work"
        if observed.state != d.StageState.SUCCEEDED:
            return observed, ()
        if stage.spec is None:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Managed stage settlement requires a frozen StageSpec")
        if not work.is_dir():
            if stage.role == "score" and (
                self._protected_execution is None
                or (stage.spec.evaluator_ref or "") in self.open_evaluators
                or stage.invocation_key in self._prepared_evaluators
            ):
                reason = f"Open score stage {stage.stage_id!r} workspace missing; cannot verify score.json"
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
                return replace(observed, state=d.StageState.FAILED), ()
            if stage.spec.outputs:
                sync_errs = self._read_remote_sync_errors(stage_root)
                sync_note = f"; remote_sync_errors={sync_errs}" if sync_errs else ""
                reason = (
                    f"SETTLEMENT_ERROR: OUTPUT_NOT_FOUND stage={stage.stage_id!r} "
                    f"workspace {str(work)!r} is missing{sync_note}"
                )
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
                return replace(observed, state=d.StageState.FAILED), ()
            return observed, ()
        is_open_score = stage.role == "score" and (
            self._protected_execution is None
            or (stage.spec.evaluator_ref or "") in self.open_evaluators
            or stage.invocation_key in self._prepared_evaluators
        )
        if is_open_score:
            score_evidence = self._collect_open_score_evidence(stage, access)
            req_endpoint = expected_endpoint or self._prepared_score_endpoints.get(stage.invocation_key)
            if not score_evidence.metrics:
                reason = (
                    f"Open score stage {stage.stage_id!r} exited 0 without finite metrics in "
                    "score.json or metrics.json (fail-closed)"
                )
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
                return replace(observed, state=d.StageState.FAILED), ()
            if req_endpoint and req_endpoint not in score_evidence.metrics:
                reason = (
                    f"Open score stage {stage.stage_id!r} missing required finite endpoint "
                    f"{req_endpoint!r} in score.json/metrics.json "
                    f"(found: {sorted(score_evidence.metrics)})"
                )
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
                return replace(observed, state=d.StageState.FAILED), ()
        try:
            out_dir = contained_path(work, stage.spec.cwd)
            for out_key, rel_out_raw in stage.spec.outputs.items():
                rel_out = str(rel_out_raw)
                expected_path = contained_path(out_dir, rel_out)
                if expected_path.is_symlink():
                    reason = (
                        f"SETTLEMENT_ERROR: OUTPUT_SYMLINK_FORBIDDEN stage={stage.stage_id!r} "
                        f"output={out_key!r} expected_path={str(expected_path)!r} is a symbolic link"
                    )
                    self._settlement_errors[stage.invocation_key] = reason
                    self._append_stage_log(log_path, reason)
                    return replace(observed, state=d.StageState.FAILED), ()
                if not expected_path.exists():
                    found_listing = _sample_out_dir_entries(out_dir, limit=20)
                    argv_cands = _scan_argv_output_candidates(stage.spec.argv, rel_out, out_dir)
                    sync_errs = self._read_remote_sync_errors(stage_root)
                    extra_parts = [f"found_in_out_dir={found_listing}"]
                    if argv_cands:
                        extra_parts.append(f"argv_candidates={argv_cands}")
                    if sync_errs:
                        extra_parts.append(f"remote_sync_errors={sync_errs}")
                    extra_parts.append(
                        'hint="Write declared outputs inside $LOOPLAB_OUT_DIR (or {looplab_out_dir}) '
                        'matching StageSpec.outputs relative paths."'
                    )
                    reason = (
                        f"SETTLEMENT_ERROR: OUTPUT_NOT_FOUND stage={stage.stage_id!r} "
                        f"output={out_key!r} expected={rel_out!r} in LOOPLAB_OUT_DIR={str(out_dir)!r}; "
                        + "; ".join(extra_parts)
                    )
                    self._settlement_errors[stage.invocation_key] = reason
                    self._append_stage_log(log_path, reason)
                    return replace(observed, state=d.StageState.FAILED), ()

            outputs = _capture_outputs(stage.spec.outputs, out_dir, self.store,
                                       access, max_bytes=self.max_output_bytes)
            for tree in outputs.values():
                _verify_tree(tree, self.store, access)
            # Fail-closed validation on any looplab.output-receipt/v1 output.
            self._extract_output_receipts(outputs, access)
            if self.validate_outputs:
                self.validate_outputs(stage, outputs, self.store, access)
            durable_published = self._publish_durable_outputs(stage, out_dir, outputs, log_path=log_path)
            manifest_doc: dict[str, object] = {
                "invocation": stage.invocation_key, "outputs": outputs,
                "stage_id": stage.stage_id, "attempt_id": stage.attempt_id,
            }
            if durable_published:
                manifest_doc["durable_published"] = durable_published
            ref = _put_json(self.store, access, manifest_doc)
        except OSError as error:
            retry = error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EAGAIN, errno.ETIMEDOUT}
            if not retry:
                reason = f"SETTLEMENT_ERROR: {error}"
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
            return replace(observed, state=d.StageState.EXITED if retry else d.StageState.FAILED), ()
        except (ValueError, ProtocolError) as error:
            retry = isinstance(error, ProtocolError) and error.detail.retryable
            if not retry:
                msg = str(error)
                reason = msg if msg.startswith("SETTLEMENT_ERROR:") else f"SETTLEMENT_ERROR: {msg}"
                self._settlement_errors[stage.invocation_key] = reason
                self._append_stage_log(log_path, reason)
            return replace(observed, state=d.StageState.EXITED if retry else d.StageState.FAILED), ()
        return replace(observed, output_manifest_ref=ref.sha256), (ref,)

    def collect_stage_evidence(
        self, stage: d.StageRun, observed: d.ExecutionObservation,
        artifacts: tuple[d.ArtifactRef, ...], access: d.AccessContext,
    ) -> d.StageEvidence:
        """Read self-reported JSON metrics and output receipts from a managed stage."""
        from looplab.runtime.bash_reconcile import _JSON_LIMIT, _finite_metric, _parse_json, ingest_file

        if observed.state != d.StageState.SUCCEEDED or stage.spec is None:
            return d.StageEvidence()
        external_ckpt: dict[str, object] = {}
        manifest_sha = observed.output_manifest_ref or stage.output_manifest_ref
        if manifest_sha:
            try:
                manifest = _read_manifest(self.store, access, d.ArtifactRef(manifest_sha))
                raw_outs = manifest.get("outputs", {})
                if isinstance(raw_outs, Mapping):
                    parsed_outs = {k: OutputTree.from_wire(v) for k, v in raw_outs.items()}
                    external_ckpt = self._extract_output_receipts(parsed_outs, access)
                raw_pub = manifest.get("durable_published")
                if isinstance(raw_pub, Mapping) and raw_pub:
                    external_ckpt["durable_published"] = dict(raw_pub)
            except (OSError, ValueError, ProtocolError):
                external_ckpt = {}
        if stage.role == "score":
            evidence = self._collect_open_score_evidence(stage, access)
            return replace(evidence, external_checkpoint=external_ckpt) if external_ckpt else evidence
        root = self.root / stage.invocation_key
        work = root / "work"
        if work.is_dir():
            try:
                cwd = contained_path(work, stage.spec.cwd)
                search_roots = (cwd, root) if cwd != root else (cwd,)
                for folder in search_roots:
                    for candidate in ("metrics.json", "FIT_COMPLETE.json", "stage_complete.json"):
                        target = contained_path(folder, candidate)
                        if not target.is_file():
                            continue
                        raw_ref = ingest_file(target, self.store, access, max_bytes=_JSON_LIMIT)
                        with self.store.open(raw_ref, None, access) as source:
                            row = _parse_json(source.read(_JSON_LIMIT + 1), candidate)
                        if isinstance(row, Mapping):
                            metrics = {key: value for key, value in row.items() if _finite_metric(value)}
                            if metrics:
                                return d.StageEvidence(
                                    metrics=metrics,
                                    measurement_validity=d.MeasurementValidity.UNVERIFIED_SELF_REPORTED,
                                    evidence_ref=raw_ref.sha256,
                                    artifact_refs=(raw_ref,),
                                    external_checkpoint=external_ckpt,
                                )
            except (OSError, ValueError, RecursionError, ProtocolError):
                pass
        if artifacts or external_ckpt:
            return d.StageEvidence(
                evidence_ref=artifacts[0].sha256 if artifacts else None,
                external_checkpoint=external_ckpt,
            )
        return d.StageEvidence()

    def _collect_open_score_evidence(self, stage: d.StageRun, access: d.AccessContext) -> d.StageEvidence:
        """Read open-evaluator score.json into VALID_OBSERVED metrics when present."""
        from looplab.runtime.bash_reconcile import _JSON_LIMIT, _finite_metric, _parse_json, ingest_file

        work = self.root / stage.invocation_key / "work"
        if not work.is_dir():
            return d.StageEvidence()
        for candidate in ("score.json", "metrics.json"):
            try:
                target = contained_path(work, candidate)
                if not target.is_file():
                    continue
                raw_ref = ingest_file(target, self.store, access, max_bytes=_JSON_LIMIT)
                with self.store.open(raw_ref, None, access) as source:
                    row = _parse_json(source.read(_JSON_LIMIT + 1), candidate)
                if isinstance(row, Mapping):
                    metrics = {key: value for key, value in row.items() if _finite_metric(value)}
                    if metrics:
                        return d.StageEvidence(
                            metrics=metrics,
                            measurement_validity=d.MeasurementValidity.VALID_OBSERVED,
                            evidence_ref=raw_ref.sha256,
                            artifact_refs=(raw_ref,),
                        )
            except (OSError, ValueError, RecursionError, ProtocolError):
                continue
        return d.StageEvidence()


_TERMINAL_STAGE_VALUES = frozenset({
    "SUCCEEDED", "FAILED", "CRASHED", "CANCELLED", "TIMED_OUT", "SKIPPED", "REUSED",
})


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for root_dir, _dirs, files in os.walk(directory, followlinks=False):
        for fname in files:
            try:
                total += os.lstat(os.path.join(root_dir, fname)).st_size
            except OSError:
                continue
    return total


_CLEAN_SUCCESS_STAGE_VALUES = frozenset({"SUCCEEDED", "REUSED", "SKIPPED"})
_TERMINAL_ATTEMPT_VALUES = frozenset({"SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "SUPERSEDED"})


def prune_completed_stage_work(
    stage_work_root: Path,
    stages: list[Mapping[str, object]] | tuple[Mapping[str, object], ...],
    *,
    attempts_by_id: Mapping[str, Mapping[str, object]] | None = None,
    active_attempt_ids: Sequence[str] | set[str] | None = None,
    locks_dir: Path | None = None,
    study_id: str | None = None,
    keep_last: int = 0,
    keep_failed: bool = False,
    older_than_hours: float = 0.0,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict[str, object]:
    """
    Safely prune completed stage-work/<invocation_key> directories without ever touching
    active, queued, launching, non-terminal, unconfirmed, release-pending, or unrecognized directories.
    """
    if type(keep_last) is not int or keep_last < 0:
        raise ValueError("keep_last must be a non-negative integer")
    if not isfinite(older_than_hours) or older_than_hours < 0.0:
        raise ValueError("older_than_hours must be finite and non-negative")

    root = Path(stage_work_root).resolve()
    now_val = time.time() if now_ts is None else float(now_ts)
    min_age_s = float(older_than_hours) * 3600.0

    protected_attempts: set[str] = {
        str(aid).strip() for aid in (active_attempt_ids or ()) if str(aid).strip()
    }
    if attempts_by_id is not None:
        for aid_key, att_row in attempts_by_id.items():
            if not isinstance(att_row, Mapping):
                continue
            att_state = str(att_row.get("state") or "")
            if att_state and att_state not in _TERMINAL_ATTEMPT_VALUES:
                protected_attempts.add(str(att_row.get("attempt_id") or aid_key))

    for row in stages:
        aid_val = str(row.get("attempt_id") or "").strip()
        if not aid_val:
            continue
        state_val = str(row.get("state") or "")
        term_ok = bool(row.get("termination_confirmed", False)) or state_val == "REUSED"
        rel_pending = bool(row.get("release_pending", False))
        if state_val not in _TERMINAL_STAGE_VALUES or not term_ok or rel_pending:
            protected_attempts.add(aid_val)

    protected: set[str] = set()
    kept_failed_set: set[str] = set()
    eligible_meta: dict[str, Mapping[str, object]] = {}
    for row in stages:
        inv = str(row.get("invocation_key") or "").strip()
        if not inv:
            continue
        aid_val = str(row.get("attempt_id") or "").strip()
        state_val = str(row.get("state") or "")
        term_ok = bool(row.get("termination_confirmed", False)) or state_val == "REUSED"
        rel_pending = bool(row.get("release_pending", False))
        if state_val not in _TERMINAL_STAGE_VALUES or not term_ok or rel_pending or aid_val in protected_attempts:
            protected.add(inv)
            continue
        if keep_failed and state_val not in _CLEAN_SUCCESS_STAGE_VALUES:
            protected.add(inv)
            kept_failed_set.add(inv)
            continue
        if study_id is not None and attempts_by_id is not None:
            att = attempts_by_id.get(aid_val)
            if att is None or str(att.get("study_id") or "") != study_id:
                protected.add(inv)
                continue
        eligible_meta[inv] = row

    # Never prune an invocation if ANY record marks it protected.
    for inv in protected:
        eligible_meta.pop(inv, None)

    result: dict[str, object] = {
        "stage_work_root": str(root),
        "dry_run": bool(dry_run),
        "keep_last": keep_last,
        "keep_failed": bool(keep_failed),
        "older_than_hours": older_than_hours,
        "removed": [],
        "kept_active": [],
        "kept_failed": [],
        "kept_recent": [],
        "kept_unknown": [],
        "errors": [],
        "freed_bytes": 0,
    }
    if not root.is_dir():
        return result

    candidates: list[tuple[float, str, Path]] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        name = entry.name
        if entry.is_symlink() or not entry.is_dir():
            continue
        # Ensure strict containment inside root.
        try:
            resolved_entry = entry.resolve()
            resolved_entry.relative_to(root)
        except (OSError, ValueError):
            result["kept_unknown"].append(name)
            continue
        if (entry / ".preparing.json").exists():
            result["kept_active"].append(name)
            continue
        if name in kept_failed_set:
            result["kept_failed"].append(name)
            continue
        if name in protected:
            result["kept_active"].append(name)
            continue
        if name not in eligible_meta:
            result["kept_unknown"].append(name)
            continue
        try:
            mtime = float(entry.stat().st_mtime)
        except OSError as exc:
            result["errors"].append(f"{name}: {exc}")
            continue
        candidates.append((mtime, name, entry))

    # Sort newest first so --keep-last retains the most recent completed invocations.
    candidates.sort(key=lambda item: (-item[0], item[1]))
    kept_by_count = candidates[:keep_last] if keep_last > 0 else []
    for _mtime, name, _entry in kept_by_count:
        result["kept_recent"].append(name)

    eff_locks_dir = Path(locks_dir).resolve() if locks_dir is not None else (root.parent / "locks")
    use_shard_locks = eff_locks_dir.is_dir()

    freed_total = 0
    for mtime, name, entry in candidates[keep_last:]:
        age_s = max(0.0, now_val - mtime)
        if min_age_s > 0.0 and age_s < min_age_s:
            result["kept_recent"].append(name)
            continue
        sz = _dir_size_bytes(entry)
        if not dry_run:
            if use_shard_locks:
                shard = int(d.content_digest(name)[:2], 16) % 16
                lock_path = eff_locks_dir / f"launch-shard-{shard:02x}.lock"
                try:
                    with lock_path.open("a") as lock_fh:
                        try:
                            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError:
                            result["kept_active"].append(name)
                            continue
                        try:
                            if (entry / ".preparing.json").exists():
                                result["kept_active"].append(name)
                                continue
                            shutil.rmtree(entry)
                        finally:
                            with suppress(OSError):
                                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                except OSError as exc:
                    result["errors"].append(f"{name}: {exc}")
                    continue
            else:
                try:
                    shutil.rmtree(entry)
                except OSError as exc:
                    result["errors"].append(f"{name}: {exc}")
                    continue
        freed_total += sz
        result["removed"].append({"invocation_key": name, "bytes": sz})

    result["freed_bytes"] = freed_total
    result["removed_count"] = len(result["removed"])
    return result
