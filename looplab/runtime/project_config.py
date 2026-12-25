"""Project-local .looplab/ configuration auto-discovery and pinned evaluator verification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re
from typing import Any

import yaml

from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.workspace import contained_path, secure_regular

EVALUATORS_SCHEMA_ID = "looplab.evaluators/v1"
REPORTING_SCHEMA_ID = "looplab.reporting/v1"
DOCTOR_SCHEMA_ID = "looplab.doctor/v1"
_MAX_YAML_BYTES = 256 * 1024
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True, slots=True)
class LoadedEvaluator:
    contract: d.EvalContract
    argv: tuple[str, ...]
    closure_files: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    workspace: Path
    config_dir: Path | None
    evaluators: tuple[LoadedEvaluator, ...] = ()
    templates: Mapping[str, Path] = field(default_factory=dict)
    reporting: Mapping[str, object] = field(default_factory=dict)
    doctor: Mapping[str, object] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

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
        "argv", "closure_files", "closure_sha256", "description",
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
        loaded.append(LoadedEvaluator(
            contract=contract,
            argv=argv,
            closure_files=closure_files,
            description=str(entry.get("description", "")),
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


def load_project_reporting(workspace: Path) -> dict[str, object]:
    """Load optional .looplab/reporting.yaml publisher route and validator settings."""
    cfg_dir = locate_project_config_dir(workspace)
    if cfg_dir is None:
        return {}
    reporting_file = cfg_dir / "reporting.yaml"
    if not reporting_file.exists():
        return {}
    doc = _read_yaml_object(reporting_file)
    schema = doc.get("schema_version", REPORTING_SCHEMA_ID)
    if schema != REPORTING_SCHEMA_ID:
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            f"Unsupported reporting schema_version {schema!r}; expected {REPORTING_SCHEMA_ID!r}",
        )
    return dict(doc)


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


def discover_project_config(workspace: Path) -> ProjectConfig:
    """Auto-discover evaluators, templates, reporting, and doctor config from <workspace>/.looplab/."""
    root = Path(workspace).resolve()
    cfg_dir = locate_project_config_dir(root)
    if cfg_dir is None:
        return ProjectConfig(root, None, (), {}, {}, {}, ())
    warnings: list[str] = []
    return ProjectConfig(
        workspace=root,
        config_dir=cfg_dir,
        evaluators=load_project_evaluators(root, warnings=warnings),
        templates=load_project_templates(root),
        reporting=load_project_reporting(root),
        doctor=load_project_doctor(root),
        warnings=tuple(warnings),
    )


__all__ = [
    "DOCTOR_SCHEMA_ID",
    "EVALUATORS_SCHEMA_ID",
    "LoadedEvaluator",
    "ProjectConfig",
    "REPORTING_SCHEMA_ID",
    "compute_closure_digest",
    "discover_project_config",
    "load_project_doctor",
    "load_project_evaluators",
    "load_project_reporting",
    "load_project_templates",
    "locate_project_config_dir",
]
