"""Project-local .looplab/ configuration auto-discovery and pinned evaluator verification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any

import yaml

from looplab.core.policy import resolve_report_targets, validate_gate_spec
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.workspace import contained_path, relative_path, secure_regular

EVALUATORS_SCHEMA_ID = "looplab.evaluators/v1"
REPORTING_SCHEMA_ID = "looplab.reporting/v1"
PUBLISHER_SCHEMA_ID = "looplab.publisher/v1"
DOCTOR_SCHEMA_ID = "looplab.doctor/v1"
GATES_SCHEMA_ID = "looplab.gates/v1"
SNAPSHOT_SCHEMA_ID = "looplab.snapshot/v1"
_MAX_YAML_BYTES = 256 * 1024
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class LoadedEvaluator:
    contract: d.EvalContract
    argv: tuple[str, ...]
    closure_files: tuple[str, ...] = ()
    description: str = ""
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    workspace: Path
    config_dir: Path | None
    evaluators: tuple[LoadedEvaluator, ...] = ()
    templates: Mapping[str, Path] = field(default_factory=dict)
    reporting: Mapping[str, object] = field(default_factory=dict)
    doctor: Mapping[str, object] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    gates: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    snapshot: Mapping[str, object] = field(default_factory=dict)

    @property
    def contracts(self) -> tuple[d.EvalContract, ...]:
        return tuple(item.contract for item in self.evaluators)

    @property
    def open_evaluators(self) -> dict[str, tuple[str, ...]]:
        return {
            f"contract:{item.contract.eval_contract_id}": item.argv
            for item in self.evaluators
            if item.contract.protected_release_digest is None
        }

    @property
    def evaluator_specs(self) -> dict[str, LoadedEvaluator]:
        return {
            f"contract:{item.contract.eval_contract_id}": item
            for item in self.evaluators
            if item.contract.protected_release_digest is None
        }


def _read_yaml_object(path: Path) -> dict[str, Any]:
    with secure_regular(path) as stream:
        raw = stream.read(_MAX_YAML_BYTES + 1)
    if len(raw) > _MAX_YAML_BYTES:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Configuration file {path.name} exceeds size limit")
    try:
        parsed = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Malformed YAML in {path.name}") from exc
    if not isinstance(parsed, dict):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Expected a YAML mapping in {path.name}")
    return parsed


def compute_closure_digest(workspace: Path, argv: tuple[str, ...], closure_files: tuple[str, ...]) -> str:
    """Compute a reproducible SHA-256 over pinned evaluator command and workspace-relative files."""
    root = Path(workspace).resolve()
    file_hashes: list[tuple[str, str]] = []
    for rel in sorted(dict.fromkeys(closure_files)):
        target = contained_path(root, rel)
        if not target.is_file():
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED,
                f"Evaluator closure file {rel!r} is missing from workspace",
            )
        with secure_regular(target) as stream:
            file_hashes.append((rel, sha256(stream.read()).hexdigest()))
    return d.content_digest({"argv": argv, "files": file_hashes})


def locate_project_config_dir(workspace: Path) -> Path | None:
    """Find a .looplab directory in workspace (or return None when absent)."""
    root = Path(workspace).resolve()
    candidate = root / ".looplab"
    if candidate.is_dir() and not candidate.is_symlink():
        return candidate
    return None


def load_project_evaluators(
    workspace: Path, *, warnings: list[str] | None = None,
) -> tuple[LoadedEvaluator, ...]:
    """Load and cryptographically verify pinned evaluators from .looplab/evaluators.yaml."""
    root = Path(workspace).resolve()
    cfg_dir = locate_project_config_dir(root)
    if cfg_dir is None:
        return ()
    eval_file = cfg_dir / "evaluators.yaml"
    if not eval_file.exists():
        return ()
    doc = _read_yaml_object(eval_file)
    schema = doc.get("schema_version", EVALUATORS_SCHEMA_ID)
    if schema != EVALUATORS_SCHEMA_ID:
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Unsupported evaluators schema_version {schema!r}; expected {EVALUATORS_SCHEMA_ID!r}",
        )
    raw_items = doc.get("evaluators")
    if not isinstance(raw_items, list):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "evaluators.yaml requires an 'evaluators' list")
    allowed_fields = {
        "eval_contract_id", "release_id", "endpoint", "direction", "comparator",
        "statistical_family", "inferential_tier", "protected_release_digest",
        "argv", "closure_files", "closure_sha256", "description", "tags",
    }
    loaded: list[LoadedEvaluator] = []
    seen: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Each evaluator entry must be a mapping")
        if unknown := set(entry) - allowed_fields:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Unknown keys in evaluators.yaml entry: {sorted(unknown)}",
            )
        contract_id = str(entry.get("eval_contract_id") or "").strip()
        endpoint = str(entry.get("endpoint") or "").strip()
        release_id = str(entry.get("release_id") or "default").strip()
        direction = str(entry.get("direction") or "max").strip()
        if not contract_id or not endpoint or direction not in {"max", "min"}:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                "Evaluator requires eval_contract_id, endpoint, and direction in {'max','min'}",
            )
        if contract_id in seen:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Duplicate evaluator contract_id {contract_id!r}")
        seen.add(contract_id)
        raw_argv = entry.get("argv")
        if (
            not isinstance(raw_argv, list) or not raw_argv
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in raw_argv)
        ):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Evaluator {contract_id!r} requires a nonempty argv string list",
            )
        argv = tuple(raw_argv)
        raw_files = entry.get("closure_files", ())
        if not isinstance(raw_files, (list, tuple)) or any(not isinstance(p, str) or not p for p in raw_files):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Evaluator {contract_id!r} has invalid closure_files")
        closure_files = tuple(raw_files)
        raw_sha = entry.get("closure_sha256")
        computed = compute_closure_digest(root, argv, closure_files)
        if raw_sha is None or str(raw_sha).strip().lower() == "auto":
            closure_sha = computed
        else:
            pinned = str(raw_sha).strip().lower()
            if not _HEX64.fullmatch(pinned):
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED,
                    f"Evaluator {contract_id!r} closure_sha256 must be a 64-character lowercase hex digest",
                )
            if pinned != computed:
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED,
                    f"Evaluator {contract_id!r} closure_sha256 mismatch (expected {pinned}, got {computed})",
                )
            closure_sha = pinned
        raw_tier = str(entry.get("inferential_tier", "EXPLORATORY")).strip()
        try:
            tier = d.InferentialTier(raw_tier)
        except ValueError as exc:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Evaluator {contract_id!r} has invalid inferential_tier {raw_tier!r}. "
                "Hint: use EXPLORATORY, CONFIRMATORY_WAVE, or FINAL_LOCKBOX.",
            ) from exc
        raw_protected = entry.get("protected_release_digest")
        protected_digest: str | None = None
        if raw_protected is not None and str(raw_protected).strip():
            protected_digest = str(raw_protected).strip().lower()
            if not _HEX64.fullmatch(protected_digest):
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    f"Evaluator {contract_id!r} protected_release_digest must be a 64-character lowercase hex digest. "
                    "Hint: provide a 64-hex SHA-256 digest for blind-vault scoring or omit protected_release_digest.",
                )
            if tier == d.InferentialTier.EXPLORATORY:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    "Protected release digest requires inferential_tier CONFIRMATORY_WAVE or FINAL_LOCKBOX. "
                    "Hint: set inferential_tier to CONFIRMATORY_WAVE or FINAL_LOCKBOX when using protected_release_digest.",
                )
        elif tier != d.InferentialTier.EXPLORATORY:
            if warnings is not None:
                warnings.append(
                    f"Evaluator '{contract_id}' declared inferential_tier='{raw_tier}' without "
                    "protected_release_digest; normalized to EXPLORATORY (produces VALID_OBSERVED). "
                    "Hint: set inferential_tier: EXPLORATORY in .looplab/evaluators.yaml or add a "
                    "64-hex protected_release_digest for blind-vault scoring."
                )
            tier = d.InferentialTier.EXPLORATORY
        contract = d.EvalContract(
            eval_contract_id=contract_id,
            closure_sha256=closure_sha,
            release_id=release_id,
            endpoint=endpoint,
            direction=direction,
            comparator=str(entry.get("comparator", "paired")),
            statistical_family=str(entry.get("statistical_family", "default")),
            inferential_tier=tier,
            protected_release_digest=protected_digest,
        )
        raw_tags = entry.get("tags", ())
        if not isinstance(raw_tags, (list, tuple)) or any(not isinstance(t, str) or not t.strip() for t in raw_tags):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Evaluator {contract_id!r} tags must be non-empty strings")
        tags = tuple(dict.fromkeys(t.strip() for t in raw_tags))
        loaded.append(LoadedEvaluator(
            contract=contract,
            argv=argv,
            closure_files=closure_files,
            description=str(entry.get("description", "")),
            tags=tags,
        ))
    return tuple(loaded)


def load_project_templates(workspace: Path) -> dict[str, Path]:
    """Discover declarative recipe and DAG templates in .looplab/templates/."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    templates_dir = cfg_dir / "templates"
    if not templates_dir.is_dir() or templates_dir.is_symlink():
        return {}
    found: dict[str, Path] = {}
    for item in sorted(templates_dir.iterdir()):
        if item.is_symlink() or not item.is_file():
            continue
        if item.suffix.lower() in {".yaml", ".yml", ".json"}:
            found[item.stem] = item
    return found


def _validate_reporting_fields(doc: Mapping[str, object], filename: str) -> None:
    from math import isfinite

    for bkey in (
        "auto_obligations", "on_admit", "on_settle",
        "trigger_on_admitted", "trigger_on_settled", "require_validator_pass",
    ):
        if bkey in doc and doc[bkey] is not None and type(doc[bkey]) is not bool:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{filename}: {bkey!r} must be a boolean")
    for hkey in ("max_silence_hours", "stale_report_hours", "validator_timeout_s"):
        if hkey in doc and doc[hkey] is not None and doc[hkey] is not False:
            val = doc[hkey]
            if type(val) not in (int, float) or not isfinite(float(val)) or float(val) < 0.0:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, f"{filename}: {hkey!r} must be a nonnegative finite number or false",
                )
    for ikey in ("review_every_settled_attempts", "redteam_every_settled_attempts"):
        if ikey in doc and doc[ikey] is not None and doc[ikey] is not False:
            ival = doc[ikey]
            if type(ival) is not int or ival < 0:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, f"{filename}: {ikey!r} must be a nonnegative integer or false",
                )
    if "stale_severity" in doc and doc["stale_severity"] is not None:
        sev = str(doc["stale_severity"]).strip().lower()
        if sev not in {"warning", "error"}:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, f"{filename}: 'stale_severity' must be 'warning' or 'error'",
            )
    if "targets" in doc and doc["targets"] is not None:
        raw_targets = doc["targets"]
        if not isinstance(raw_targets, list):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{filename}: 'targets' must be a list")
        seen_target_ids: set[str] = set()
        for idx, entry in enumerate(raw_targets):
            t_label = f"{filename}.targets[{idx}]"
            if not isinstance(entry, Mapping):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label} must be a mapping")
            raw_tid = entry.get("id")
            if not isinstance(raw_tid, str) or not raw_tid.strip():
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: 'id' must be a nonempty string")
            tid_norm = raw_tid.strip()
            if tid_norm in seen_target_ids:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: duplicate target id {tid_norm!r}")
            seen_target_ids.add(tid_norm)
            raw_tref = entry.get("target_ref")
            if not isinstance(raw_tref, str) or not raw_tref.strip():
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: 'target_ref' must be a nonempty string")
            if "default" in entry and entry["default"] is not None and type(entry["default"]) is not bool:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: 'default' must be a boolean")
            if "connector_id" in entry and entry["connector_id"] is not None and (
                not isinstance(entry["connector_id"], str) or not entry["connector_id"].strip()
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: 'connector_id' must be a nonempty string")
            if "validator_cmd" in entry and entry["validator_cmd"] is not None:
                vcmd = entry["validator_cmd"]
                valid_list = (
                    isinstance(vcmd, list) and bool(vcmd)
                    and all(isinstance(tok, str) and bool(tok.strip()) for tok in vcmd)
                )
                valid_str = isinstance(vcmd, str) and bool(vcmd.strip())
                if not (valid_list or valid_str):
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST,
                        f"{t_label}: 'validator_cmd' must be a nonempty string or list of strings",
                    )
            for skey in ("validator_script", "renderer_script"):
                if skey in entry and entry[skey] is not None and not isinstance(entry[skey], str):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{t_label}: {skey!r} must be a string")
            for gkey in ("match_study_globs", "match_arm_globs", "match_tags"):
                if gkey in entry and entry[gkey] is not None:
                    raw_g = entry[gkey]
                    if not isinstance(raw_g, list) or any(
                        not isinstance(item, str) or not item.strip() for item in raw_g
                    ):
                        raise ProtocolError(
                            ErrorCode.INVALID_REQUEST,
                            f"{t_label}: {gkey!r} must be a list of nonempty strings",
                        )
            _validate_reporting_fields(entry, t_label)
    for nested_key in ("obligations", "freshness", "policy"):
        nested = doc.get(nested_key)
        if nested is not None:
            if not isinstance(nested, Mapping):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"{filename}: {nested_key!r} must be a mapping")
            _validate_reporting_fields(nested, f"{filename}.{nested_key}")


def load_project_reporting(workspace: Path) -> dict[str, object]:
    """Load optional .looplab/reporting.yaml (and/or .looplab/publisher.yaml) reporting & freshness policy."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    merged: dict[str, object] = {}
    publisher_file = cfg_dir / "publisher.yaml"
    if publisher_file.exists():
        pub_doc = _read_yaml_object(publisher_file)
        pub_schema = pub_doc.get("schema_version", PUBLISHER_SCHEMA_ID)
        if pub_schema not in {PUBLISHER_SCHEMA_ID, REPORTING_SCHEMA_ID}:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Unsupported publisher schema_version {pub_schema!r}; expected {PUBLISHER_SCHEMA_ID!r}",
            )
        _validate_reporting_fields(pub_doc, "publisher.yaml")
        merged.update(pub_doc)
    reporting_file = cfg_dir / "reporting.yaml"
    if reporting_file.exists():
        doc = _read_yaml_object(reporting_file)
        schema = doc.get("schema_version", REPORTING_SCHEMA_ID)
        if schema != REPORTING_SCHEMA_ID:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Unsupported reporting schema_version {schema!r}; expected {REPORTING_SCHEMA_ID!r}",
            )
        _validate_reporting_fields(doc, "reporting.yaml")
        merged.update(doc)
    return merged


def load_project_doctor(workspace: Path) -> dict[str, object]:
    """Load optional .looplab/doctor.yaml disk thresholds and subprocess path probes."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    doctor_file = cfg_dir / "doctor.yaml"
    if not doctor_file.exists():
        return {}
    doc = _read_yaml_object(doctor_file)
    schema = doc.get("schema_version", DOCTOR_SCHEMA_ID)
    if schema != DOCTOR_SCHEMA_ID:
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Unsupported doctor schema_version {schema!r}; expected {DOCTOR_SCHEMA_ID!r}",
        )
    return dict(doc)


def load_project_gates(workspace: Path) -> dict[str, dict[str, object]]:
    """Load and validate universal gate specs from .looplab/gates.yaml and .looplab/gates/*.{yaml,yml,json}."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    found: dict[str, dict[str, object]] = {}
    gates_file = cfg_dir / "gates.yaml"
    if gates_file.exists():
        doc = _read_yaml_object(gates_file)
        schema = doc.get("schema_version", GATES_SCHEMA_ID)
        if schema != GATES_SCHEMA_ID:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Unsupported gates schema_version {schema!r}; expected {GATES_SCHEMA_ID!r}",
            )
        raw_gates = doc.get("gates", {})
        if isinstance(raw_gates, Mapping):
            for gate_id, spec in raw_gates.items():
                if not isinstance(spec, Mapping):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate {gate_id!r} must be a mapping")
                normalized = dict(spec)
                normalized.setdefault("gate_id", str(gate_id))
                validate_gate_spec(normalized)
                found[str(gate_id)] = normalized
        elif isinstance(raw_gates, list):
            for item in raw_gates:
                if not isinstance(item, Mapping) or not str(item.get("gate_id") or "").strip():
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Each gate entry requires a gate_id")
                gid = str(item["gate_id"]).strip()
                normalized = dict(item)
                validate_gate_spec(normalized)
                found[gid] = normalized
        else:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "gates.yaml requires a 'gates' mapping or list")
    gates_dir = cfg_dir / "gates"
    if gates_dir.is_dir() and not gates_dir.is_symlink():
        for item in sorted(gates_dir.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            if item.suffix.lower() not in {".yaml", ".yml", ".json"}:
                continue
            if item.suffix.lower() == ".json":
                with secure_regular(item) as stream:
                    raw = stream.read(_MAX_YAML_BYTES + 1)
                if len(raw) > _MAX_YAML_BYTES:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate file {item.name} exceeds size limit")
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Gate file {item.name} must contain an object")
                doc = parsed
            else:
                doc = _read_yaml_object(item)
            gid = str(doc.get("gate_id") or item.stem).strip()
            normalized = {k: v for k, v in doc.items() if k != "schema_version"}
            normalized.setdefault("gate_id", gid)
            validate_gate_spec(normalized)
            found[gid] = normalized
    return found


def load_project_default_gate_id(workspace: Path) -> str | None:
    """Return configured `default_gate` from `.looplab/gates.yaml` (or sole discovered gate ID)."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return None
    gates_file = cfg_dir / "gates.yaml"
    discovered = load_project_gates(workspace)
    if not discovered:
        return None
    if gates_file.exists():
        doc = _read_yaml_object(gates_file)
        raw_def = doc.get("default_gate")
        if isinstance(raw_def, str) and raw_def.strip():
            def_id = raw_def.strip()
            if def_id not in discovered:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    f"gates.yaml default_gate {def_id!r} not found in discovered gates {sorted(discovered)}",
                )
            return def_id
    if len(discovered) == 1:
        return next(iter(discovered))
    return None


def load_project_snapshot_config(workspace: Path) -> dict[str, object]:
    """Load optional .looplab/snapshot.yaml (explicit snapshot_include allowlist for untracked artifacts)."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    snap_file = cfg_dir / "snapshot.yaml"
    if not snap_file.exists():
        return {}
    doc = _read_yaml_object(snap_file)
    schema = doc.get("schema_version", SNAPSHOT_SCHEMA_ID)
    if schema != SNAPSHOT_SCHEMA_ID:
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Unsupported snapshot schema_version {schema!r}; expected {SNAPSHOT_SCHEMA_ID!r}",
        )
    raw_inc = doc.get("snapshot_include", ())
    if not isinstance(raw_inc, (list, tuple)) or any(not isinstance(p, str) or not p.strip() for p in raw_inc):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "snapshot.yaml snapshot_include must be a list of paths")
    normalized_inc: list[str] = []
    for raw_p in raw_inc:
        rel = relative_path(raw_p.strip())
        if any(part.lower() in {".git", ".looplab"} for part in rel.parts):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"snapshot_include cannot reference .git or .looplab metadata: {raw_p!r}",
            )
        normalized_inc.append(rel.as_posix())
    return {
        "schema_version": SNAPSHOT_SCHEMA_ID,
        "snapshot_include": tuple(dict.fromkeys(normalized_inc)),
    }


def discover_project_config(workspace: Path) -> ProjectConfig:
    """Auto-discover evaluators, templates, reporting, doctor, gates, and snapshot config from <workspace>/.looplab/."""
    root = Path(workspace).resolve()
    cfg_dir = locate_project_config_dir(root)
    if cfg_dir is None:
        return ProjectConfig(root, None, (), {}, {}, {}, (), {}, {})
    warnings: list[str] = []
    return ProjectConfig(
        workspace=root,
        config_dir=cfg_dir,
        evaluators=load_project_evaluators(root, warnings=warnings),
        templates=load_project_templates(root),
        reporting=load_project_reporting(root),
        doctor=load_project_doctor(root),
        warnings=tuple(warnings),
        gates=load_project_gates(root),
        snapshot=load_project_snapshot_config(root),
    )


__all__ = [
    "DOCTOR_SCHEMA_ID",
    "EVALUATORS_SCHEMA_ID",
    "GATES_SCHEMA_ID",
    "LoadedEvaluator",
    "PUBLISHER_SCHEMA_ID",
    "ProjectConfig",
    "REPORTING_SCHEMA_ID",
    "SNAPSHOT_SCHEMA_ID",
    "compute_closure_digest",
    "discover_project_config",
    "load_project_default_gate_id",
    "load_project_doctor",
    "load_project_evaluators",
    "load_project_gates",
    "load_project_reporting",
    "load_project_snapshot_config",
    "load_project_templates",
    "locate_project_config_dir",
    "resolve_report_targets",
]
