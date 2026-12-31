"""The ll command line, generated from the canonical command schema."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from importlib import import_module
import os
from math import isfinite
from time import monotonic
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any, Protocol, TextIO
from urllib.parse import quote, urlencode
from uuid import uuid4

from looplab import __version__ as _LOOPLAB_VERSION
from looplab.clients import guide
from looplab.clients.sdk import LoopLabClient, Reply, json_object
from looplab.protocol.commands import COMMANDS, verb_spec
from looplab.protocol.dto import (
    AccessContext, ArtifactRef, ActionKey, AgentGuidanceDial, BlobPut, BoundaryPlan, BoundaryReceipt, ExecutionFence,
    IsolationContour, IsolationRequest, ResourceSpec, StageSpec, StageState, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.schema_gen import command_schema
from looplab.protocol.scratch import resolve_scratch_dir, scratch_tempdir

if TYPE_CHECKING:
    from looplab.core.ports import ArtifactStore, IsolationProvider
    from looplab.runtime.bash_reconcile import BashObservation
    from looplab.runtime.stage_dag import StageDAG


def _state_dir() -> Path:
    return Path(os.getenv("LOOPLAB_STATE_DIR", ".looplab"))


def _stage_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cmd",
        help="Run this Bash command as the train stage (write JSON metrics to $LOOPLAB_METRICS_PATH)",
    )
    parser.add_argument("--stage", action="append", metavar="ID=COMMAND",
                        help="Chain a Bash stage (prep, train, eval, post, or a custom ID)")
    parser.add_argument("--stages-file", "--stages", dest="stages", type=Path,
                        help="Read a looplab.stages/v1 YAML manifest")
    parser.add_argument(
        "--gpus",
        type=int,
        default=None,
        metavar="N",
        help="Request N accelerators per stage through the gang allocator",
    )
    parser.add_argument(
        "--topology",
        default=None,
        metavar="SPEC",
        help="Accelerator/cluster topology (e.g. 1+3, 3+1, 2+2, 10+10, 4gpu, cpu)",
    )
    parser.add_argument(
        "--vendor",
        choices=["nvidia", "amd", "rocm", "tpu", "cpu"],
        default=None,
        help="Accelerator vendor (defaults to nvidia when accelerators are requested)",
    )
    parser.add_argument(
        "--cpus",
        type=int,
        default=None,
        metavar="CORES",
        help="Requested CPU cores per stage",
    )
    parser.add_argument(
        "--ram-mib",
        type=int,
        default=None,
        metavar="MIB",
        help="Requested RAM in MiB per stage",
    )
    parser.add_argument(
        "--gpu-indices",
        default=None,
        metavar="I,J",
        help="Pin exact physical GPU indices (e.g. 0,1 or 2,3; defaults to any free gang)",
    )
    parser.add_argument(
        "--timeout-s",
        dest="stage_timeout_s",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Per-stage wall-clock deadline in seconds (defaults to 21600 when accelerators > 0)",
    )
    parser.add_argument(
        "--quiet-host",
        action="store_true",
        default=False,
        help="Require node-exclusive placement while stages execute",
    )
    parser.add_argument(
        "--override-all",
        action="store_true",
        default=False,
        help="Apply CLI resource/timeout flags even to stages with explicit resources in --stages-file",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Project source directory to snapshot (defaults to current working directory)",
    )


def client_from_environment() -> LoopLabClient:
    url = os.getenv("LOOPLAB_URL")
    unix_socket = os.getenv("LOOPLAB_SOCKET") or (None if url else str(_state_dir() / "control.sock"))
    return LoopLabClient(url=url or "http://127.0.0.1:8765",
                         unix_socket=unix_socket, owner_token=os.getenv("LOOPLAB_OWNER_TOKEN") or None,
                         worker_token=os.getenv("LOOPLAB_WORKER_TOKEN") or None)


def _properties(schema: dict) -> dict:
    properties = dict(schema.get("properties", {}))
    if not properties:
        for branch in schema.get("oneOf", []):
            properties.update(_properties(branch))
    return properties


def _parse_array_items(raw: str, *, field_name: str, item_type: str | None) -> list[Any]:
    import json

    stripped = raw.strip()
    opt_flag = "--" + field_name.replace("_", "-")
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Invalid JSON array for {opt_flag}") from exc
        if not isinstance(parsed, list):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Expected a JSON array for {opt_flag}")
        if item_type == "string":
            if not all(isinstance(x, str) for x in parsed):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Expected string items for {opt_flag}")
            return parsed
        result = []
        for entry in parsed:
            if isinstance(entry, dict):
                canonical_json(entry)
                result.append(entry)
            elif field_name == "findings" and isinstance(entry, str):
                result.append({"text": entry})
            else:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected a JSON object")
        return result
    if item_type == "string":
        return [raw]
    if field_name == "findings" and not stripped.startswith("{"):
        return [{"text": raw}]
    return [json_object(raw)]


class _ArrayAppendAction(argparse.Action):
    def __init__(self, *args: Any, field_name: str, item_type: str | None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._field_name = field_name
        self._item_type = item_type

    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace,
        values: Any, option_string: str | None = None,
    ) -> None:
        current = list(getattr(namespace, self.dest, None) or [])
        current.extend(_parse_array_items(str(values), field_name=self._field_name, item_type=self._item_type))
        setattr(namespace, self.dest, current)


def _flag(parser: argparse.ArgumentParser, name: str, schema: dict) -> None:
    if "anyOf" in schema:
        schema = next(option for option in schema["anyOf"] if option.get("type") != "null")
    option = "--" + name.replace("_", "-")
    opt_names = (option, "--study") if name == "study_id" else (option,)
    options = {"default": argparse.SUPPRESS, "dest": name}
    if schema.get("type") == "boolean":
        parser.add_argument(*opt_names, action=argparse.BooleanOptionalAction, **options)
    elif schema.get("type") == "array":
        item = schema["items"]
        parser.add_argument(
            *opt_names, action=_ArrayAppendAction, field_name=name, item_type=item.get("type"), **options,
        )
    else:
        convert = {"number": float, "integer": int, "object": json_object}.get(schema.get("type"), str)
        parser.add_argument(*opt_names, type=convert, choices=schema.get("enum"), **options)


def _add_subparser_globals(
    sub: argparse.ArgumentParser,
    *,
    has_state_dir: bool = False,
    has_socket: bool = False,
    has_url: bool = False,
) -> None:
    sub.add_argument("--table", "--human", action="store_true", dest="as_table", default=argparse.SUPPRESS,
                     help="Render human-readable ASCII table instead of compact JSON")
    if not has_url:
        sub.add_argument("--url", dest="global_url", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    if not has_socket:
        sub.add_argument("--socket", dest="global_socket", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    if not has_state_dir:
        sub.add_argument(
            "--state-dir", dest="global_state_dir", type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS,
        )


def _branch_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from",
        dest="branch_parents",
        action="append",
        metavar="ATTEMPT_ID",
        help="Parent attempt ID (or >=8-char prefix; repeatable for multi-parent stacks)",
    )
    parser.add_argument(
        "--vs",
        dest="branch_control",
        metavar="ATTEMPT_ID",
        help="Control attempt ID (or >=8-char prefix) for paired metric delta computation",
    )
    parser.add_argument(
        "--hyp",
        dest="branch_hypothesis",
        metavar="HYPOTHESIS_ID",
        help="Prepared card hypothesis ID in this study",
    )


def _branch_options(options) -> dict:
    parents = getattr(options, "branch_parents", None) or []
    control = getattr(options, "branch_control", None)
    hypothesis = getattr(options, "branch_hypothesis", None)
    if len(set(parents)) != len(parents) or any(not item.strip() for item in parents):
        raise ValueError("Parent attempt IDs must be distinct and nonempty")
    result = {}
    if parents:
        result["parent_attempt_ids"] = parents
    if control:
        result["compared_to"] = [control]
    if hypothesis:
        result["hypothesis_id"] = hypothesis
    return result


def _logs_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("attempt_id", nargs="?", default=None, help="Attempt ID, arm name, or unique >=6-char prefix")
    parser.add_argument("--attempt", "--attempt-id", dest="attempt_flag", default=None, metavar="ATTEMPT_ID",
                        help="Attempt ID, arm name, or unique >=6-char prefix")
    parser.add_argument("--stage", "--stage-id", dest="stage_id", default=None,
                        help="Stage ID (defaults to failed/timed-out stage, active stage, or latest stage)")
    parser.add_argument("--study", "--study-id", dest="study_id", default=None,
                        help="Study ID (optional disambiguation when arm name repeats across studies)")
    parser.add_argument("--tail", "-n", dest="tail_lines", type=int, default=100,
                        help="Trailing lines to show when --offset is 0 (0 disables line slicing)")
    parser.add_argument("--tail-bytes", dest="tail_bytes", type=int, default=65536,
                        help="Maximum bytes per read (default: 65536, max: 262144)")
    parser.add_argument("--offset", type=int, default=0,
                        help="Byte offset for incremental log reads")
    parser.add_argument("--follow", "-f", action="store_true", default=False,
                        help="Stream newly appended log output until the stage settles")
    parser.add_argument("--poll-s", type=float, default=0.5, help=argparse.SUPPRESS)
    parser.add_argument("--state-dir", type=Path, default=None,
                        help="Optional local state directory fallback when daemon log route is unavailable")
    parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(parser, has_state_dir=True)


def _retry_stage_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("attempt_id", nargs="?", default=None,
                        help="Source attempt ID, arm name, or unique >=6-char prefix")
    parser.add_argument("--from-attempt", "--attempt", dest="from_attempt", default=None, metavar="ATTEMPT_ID",
                        help="Source attempt ID, arm name, or unique >=6-char prefix")
    parser.add_argument("--from", dest="from_stage", default=None, metavar="STAGE_ID",
                        help="Stage ID to restart from (upstream stages become REUSED)")
    parser.add_argument("--stage", dest="retry_stages", action="append", default=None, metavar="STAGE_ID",
                        help="Stage ID(s) to retry (repeatable or comma-separated)")
    parser.add_argument("--only-stage", dest="only_stage", action="store_true", default=False,
                        help="Retry strictly the named --stage/--from stage(s) without re-running downstream stages")
    parser.add_argument("--skip-stage", dest="skip_stages", action="append", default=None, metavar="STAGE_ID",
                        help="Explicitly skip named stage(s) and strip them from downstream needs/inputs")
    parser.add_argument("--from-recipe", dest="from_recipe", type=Path, default=None, metavar="FILE",
                        help="Recompile retried stage specs (argv, outputs, durable_publish, env) from recipe YAML")
    parser.add_argument("--study", "--study-id", dest="study_id", default=None,
                        help="Source study ID (inferred when omitted)")
    parser.add_argument("--into-study", dest="into_study", default=None, metavar="STUDY_ID",
                        help="Submit the retry attempt into a different OPEN target study in the same namespace")
    parser.add_argument("--allow-completed-study", dest="allow_completed_study", action="store_true", default=False,
                        help="Allow post-fit tail stage retry on a COMPLETED or DRAINING study")
    parser.add_argument("--with-spec", dest="with_spec", metavar="JSON|YAML|@FILE",
                        help="Optional stage spec patch for retried stages")
    parser.add_argument("--receipt", action="append", default=[], metavar="STAGE=PATH",
                        help="Attach a verified looplab.output-receipt/v1 file for a reused upstream stage")
    parser.add_argument("--workspace", type=Path, default=None,
                        help="Project directory to snapshot for the retried stages' per-stage StageSpec.source_ref")
    parser.add_argument("--source-ref", dest="explicit_source_ref", default=None, metavar="SHA256",
                        help="Explicit 64-hex CAS source snapshot digest for retried stages")
    parser.add_argument("--with-snapshot", action="store_true", default=False,
                        help="Snapshot the workspace for retried stages (automatic when --workspace is passed)")
    parser.add_argument("--reuse-snapshot", action="store_true", default=False,
                        help="Keep parent source snapshot even when --workspace/--from-recipe is supplied")
    parser.add_argument("--forbid-dirty-git", action="store_true", default=False,
                        help="Refuse fresh workspace snapshot if Git has uncommitted changes")
    parser.add_argument("--priority", default=None,
                        help="Priority for the retry attempt (urgent|high|normal|low|<int>)")
    parser.add_argument("--timeout-s", dest="stage_timeouts", action="append", default=None,
                        metavar="STAGE=SEC|SEC",
                        help="Override timeout_s on retried stage (SEC or STAGE=SEC)")
    parser.add_argument("--snapshot-include", dest="snapshot_includes", action="append", default=None,
                        metavar="REL_PATH",
                        help="Additional workspace-relative path(s) to force-include in fresh snapshot")
    parser.add_argument("--preview", action="store_true", default=False,
                        help="Preview reused/retried stages, source_digest, and budget delta without submitting")
    parser.add_argument("--idempotency-key", default=None)
    parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(parser)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ll", description="LoopLab study and experiment controls")
    parser.add_argument("--version", action="version", version=f"looplab {_LOOPLAB_VERSION}")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--table", "--human", action="store_true", dest="as_table",
                        help="Render human-readable ASCII table instead of compact JSON")
    parser.add_argument("--socket", dest="global_socket", default=None,
                        help="Unix domain socket path for the local LoopLab control plane")
    parser.add_argument("--url", dest="global_url", default=None,
                        help="HTTP(S) URL for the LoopLab control plane")
    parser.add_argument("--state-dir", dest="global_state_dir", type=Path, default=None,
                        help="LoopLab state directory")
    verbs = parser.add_subparsers(dest="verb", required=True)
    for name in (*COMMANDS, "wait"):
        command = verbs.add_parser(name, help=verb_spec(name).description)
        command.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
        _add_subparser_globals(command)
        command.add_argument("--request", metavar="JSON|@FILE|-", help="Canonical request or JSON input file")
        for field, schema in _properties(command_schema(name)).items():
            _flag(command, field, schema)
        if name in {"start", "status", "submit", "finish", "next"}:
            command.add_argument("subject", nargs="?", help="Study ID")
        if name == "start":
            command.add_argument("--contract", dest="contract_ids", action="append", default=None,
                                 help="Evaluation contract ID (auto-resolved from .looplab/evaluators.yaml if present)")
            command.add_argument("--all-contracts", action="store_true", default=False,
                                 help="Register all contracts discovered in .looplab/evaluators.yaml")
            command.add_argument("--task-key", default=None, help="Task key for shorthand study creation")
            command.add_argument("--endpoint", default=None, help="Primary metric name for shorthand contract")
            command.add_argument("--direction", choices=["max", "min"], default=None,
                                 help="Optimization direction for shorthand contract")
            command.add_argument("--release-id", default=None, help="Dataset/release ID for shorthand contract")
            command.add_argument("--device-hours-cap", "--budget-gpu-h", "--gpu-hours-cap",
                                 dest="device_hours_cap", type=float, default=None,
                                 help="Optional study device-hours budget cap")
            command.add_argument("--usd-cap", "--budget-usd", dest="usd_cap", type=float, default=None,
                                 help="Optional study USD budget cap")
            command.add_argument("--prefetch-depth", dest="prefetch_depth", type=int, default=None,
                                 help="Background stage prefetch depth (>= 0)")
            command.add_argument("--no-contract", action="store_true", default=False,
                                 help="Explicitly create a study with no eval_contracts")
            command.add_argument("--workspace", type=Path, default=None,
                                 help="Project workspace directory for .looplab/ auto-discovery")
        if name == "wait":
            command.add_argument("subject", nargs="*", help="Targets to wait for")
            command.add_argument("--any", dest="wait_any", action="store_true", default=False,
                                 help="Return as soon as any matching attempt or stage settles")
        if name == "status":
            command.add_argument("--telemetry", action="store_true")
        if name == "finish":
            command.add_argument("--abort", action="store_true", default=False,
                                 help="Shortcut for --intent abort (default intent is complete)")
            command.add_argument(
                "--require-report",
                dest="require_report",
                action=argparse.BooleanOptionalAction,
                default=None,
                help="Hold DRAINING until MUST report_publication is satisfied (--no-require-report closes fast)",
            )
        if name == "submit":
            _stage_flags(command)
            _branch_flags(command)
            command.add_argument("--forbid-dirty-git", action="store_true")
            command.add_argument("--eval-contract-id", help="Select a contract when the study has several")
            command.add_argument("--recipe", type=Path, default=None,
                                 help="Submit or preview a multi-arm looplab.recipe/v2.3 YAML/JSON file")
            command.add_argument("--preview", action="store_true", default=False,
                                 help="Validate --recipe without writing to authority or grabbing devices")
            command.add_argument("--priority", default=None,
                                 help="Queue priority (urgent|high|normal|low or integer in [-10000, 10000])")
            command.add_argument("--allow-gpu-indices", action="store_true", default=False,
                                 help="Allow pinned gpu_indices inside a recipe without warning")
            command.add_argument("--submission-id", default=None,
                                 help="Stable idempotency batch ID for multi-arm recipe submission")
            command.add_argument("--only-arm", dest="only_arms", action="append", default=None, metavar="ARM_ID",
                                 help="Filter --recipe preview/submission to specific arm_id(s) (repeatable or comma-separated)")
    onboarding = verbs.add_parser("guide", help="Read the FreeHand guide or generate onboarding files")
    _add_subparser_globals(onboarding)
    onboarding.add_argument("--workspace", type=Path)
    onboarding.add_argument("--role")
    onboarding.add_argument("--skill")
    onboarding.add_argument("--skills", action="store_true", help="List available builtin, pack, and project skills")
    onboarding.add_argument("--compact", action="store_true",
                            help="Print a <= 1.5 KiB one-screen LoopLab v2.5 quick card")
    onboarding.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    onboarding.add_argument("--generate", type=Path, metavar="DIRECTORY")
    onboarding.add_argument("--hook", choices=["PreToolUse", "Stop"])
    onboarding.add_argument("--format", choices=["text", "skill", "agents-md", "hooks"])
    onboarding.add_argument("--out", type=Path, metavar="FILE")
    onboarding.add_argument("--guidance", choices=[dial.value for dial in AgentGuidanceDial])
    pipeline = verbs.add_parser("pipeline", help="View or configure the Director shelves")
    pipeline.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(pipeline)
    pipeline.add_argument("--study", "--study-id", dest="study_id")
    pipeline.add_argument("operation", choices=["show", "set", "run"], default="show", nargs="?")
    pipeline.add_argument("blade_id", nargs="?")
    pipeline.add_argument("enforcement", choices=["off", "async", "advisory", "blocking"], nargs="?")
    pipeline.add_argument("--action-id", help="Stable action key for a manual blade run")
    pipeline.add_argument("--request", metavar="JSON|@FILE|-", help="Inputs for a manual blade run")
    run = verbs.add_parser(
        "run",
        help="Submit and wait for an authority-managed Stage DAG",
        epilog="Example: ll run --study-id s1 --gpus 2 --from parent --vs ctrl --cmd 'python train.py'",
    )
    _add_subparser_globals(run)
    _stage_flags(run)
    _branch_flags(run)
    run.add_argument("--forbid-dirty-git", action="store_true")
    run.add_argument("--study", "--study-id", dest="study_id", required=True)
    run.add_argument("--detached", action="store_true", help="Run a local DAG outside the study ledger")
    run.add_argument("--idempotency-key")
    run.add_argument("--no-wait", action="store_true")
    run.add_argument("--wait-timeout-s", type=float, default=0, help="Overall deadline in seconds (0 waits forever)")
    run.add_argument("--detail", choices=["summary", "full"], default="summary",
                     help="Stage output detail for managed runs (default: summary)")
    run.add_argument("--eval-contract-id")
    run.add_argument("--isolated", action="store_true", help="Require a physically enforced boundary")
    run.add_argument(
        "--profile",
        choices=[profile.value for profile in IsolationContour],
        help="Isolation contour (L0..L2-Blind-Vault; not a domain GPU profile)",
    )
    run.add_argument("--run-dir", type=Path)
    run.add_argument("--cache-dir", type=Path)
    run.add_argument("--resume-of", metavar="ATTEMPT_ID")
    run.add_argument("--resume-from", metavar="STAGE")
    run.add_argument("--resume-from-checkpoint", type=Path, metavar="FILE")
    wrap = verbs.add_parser("wrap", help="Run and observe a local shell command")
    _add_subparser_globals(wrap)
    _branch_flags(wrap)
    wrap.add_argument("--study", "--study-id", dest="study_id")
    wrap.add_argument("--eval-contract-id")
    wrap.add_argument("--run-dir", type=Path)
    wrap.add_argument("--cwd", type=Path)
    wrap.add_argument("argv", nargs=argparse.REMAINDER)
    adopt = verbs.add_parser(
        "adopt",
        help="Observe an unmanaged directory or live PID read-only",
        epilog="Example: ll adopt /path/run_dir --study-id s1  (or: ll adopt 12345 --run-dir /path/dir --study-id s1)",
    )
    _add_subparser_globals(adopt)
    _branch_flags(adopt)
    adopt.add_argument("target", help="Run directory path or live/stopped numeric PID")
    adopt.add_argument("--study", "--study-id", dest="study_id")
    adopt.add_argument("--eval-contract-id")
    adopt.add_argument("--store", type=Path)
    adopt.add_argument("--run-dir", type=Path)
    adopt.add_argument("--exit-code", type=int, help="Recorded outcome of an already observed, stopped PID")
    for parser_ in (adopt, wrap):
        parser_.add_argument("--max-artifact-bytes", type=int, default=32 * 1024**2)
        parser_.add_argument("--metrics-file")
    stage_parser = verbs.add_parser("stage", help="Register stage checkpoints/outputs or retry from a stage")
    stage_sub = stage_parser.add_subparsers(dest="stage_action", required=True)
    stage_retry = stage_sub.add_parser(
        "retry",
        help="Retry an attempt starting from a stage while marking upstream stages REUSED",
    )
    _retry_stage_flags(stage_retry)

    retry_top = verbs.add_parser(
        "retry-stage",
        help="Retry specific stage(s) on a new workspace snapshot/recipe while keeping upstream stages REUSED",
    )
    _retry_stage_flags(retry_top)

    stage_logs = stage_sub.add_parser(
        "logs",
        help="Read or tail stdout/stderr logs for a stage of an attempt",
    )
    _logs_flags(stage_logs)

    stage_extend = stage_sub.add_parser(
        "extend-timeout",
        help="Monotonically extend timeout_s of a live or queued stage without killing running processes",
    )
    stage_extend.add_argument("attempt_id", help="Attempt ID, arm name, or unique >=6-char prefix")
    stage_extend.add_argument("--stage", "--stage-id", dest="stage_id", required=True,
                              help="Stage ID to extend")
    stage_extend.add_argument("--timeout-s", dest="timeout_s", type=float, required=True,
                              help="New finite wall-clock deadline in seconds (> current timeout_s, <= 604800)")
    stage_extend.add_argument("--study", "--study-id", dest="study_id", default=None)
    stage_extend.add_argument("--raise-cap-to", "--device-hours-cap", "--budget-gpu-h", "--gpu-hours-cap",
                              dest="raise_cap_to", type=float, default=None,
                              help="Atomically raise study device_hours_cap in the same transaction")
    stage_extend.add_argument("--expected-rev", type=int, default=None)
    stage_extend.add_argument("--reason", default=None, help="Audit reason recorded in the protocol log")
    stage_extend.add_argument("--preview", action="store_true", default=False)
    stage_extend.add_argument("--idempotency-key", default=None)
    stage_extend.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(stage_extend)

    stage_cleanup = stage_sub.add_parser(
        "cleanup",
        help="Safely remove completed stage-work/ directories while preserving all active invocations",
    )
    stage_cleanup.add_argument("--state-dir", type=Path, default=None)
    stage_cleanup.add_argument("--study", "--study-id", dest="study_id", default=None,
                               help="Limit cleanup to completed stages of one study")
    stage_cleanup.add_argument("--keep-last", type=int, default=0,
                               help="Keep the N most recent completed stage-work directories")
    stage_cleanup.add_argument("--keep-failed", action="store_true", default=False,
                               help="Preserve FAILED/CRASHED/TIMED_OUT stage-work directories for post-mortem debug")
    stage_cleanup.add_argument("--older-than-hours", type=float, default=0.0,
                               help="Only remove completed stage-work directories older than this many hours")
    stage_cleanup.add_argument("--dry-run", action="store_true", default=False,
                               help="Report what would be removed without deleting files")
    stage_cleanup.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(stage_cleanup, has_state_dir=True)

    study_parser = verbs.add_parser("study", help="Hot-amend study pipelines or compact completed study journals")
    study_sub = study_parser.add_subparsers(dest="study_action", required=True)
    amend_pipe = study_sub.add_parser(
        "amend-pipeline",
        help="Patch unstarted WAITING stages in-flight without killing running stages",
    )
    amend_pipe.add_argument("study_id", nargs="?", default=None, help="Study ID to amend")
    amend_pipe.add_argument("--study", "--study-id", dest="study_flag", default=None, help="Study ID to amend")
    amend_pipe.add_argument("--stage", dest="stage_id", help="Single stage ID to patch")
    amend_pipe.add_argument("--argv", help="Replacement argv as a JSON array (used with --stage)")
    amend_pipe.add_argument("--spec", metavar="JSON|YAML|@FILE",
                            help="Stage patch mapping ({stage_id: patch}) or full stage patch object")
    amend_pipe.add_argument("--add-stage", dest="add_stages", action="append", default=[], metavar="JSON|YAML|@FILE",
                            help="Append a new StageSpec to the tail of non-terminal attempts")
    amend_pipe.add_argument("--attempt", dest="attempt_ids", action="append", default=[],
                            help="Limit in-flight patch to specific attempt ID(s) or prefixes")
    amend_pipe.add_argument("--with-snapshot", action="store_true", default=False,
                            help="Capture a fresh workspace snapshot for patched WAITING stages")
    amend_pipe.add_argument("--snapshot-include", dest="snapshot_includes", action="append", default=None,
                            metavar="REL_PATH",
                            help="Additional workspace-relative path(s) to force-include with --with-snapshot")
    amend_pipe.add_argument("--workspace", type=Path, default=None,
                            help="Project workspace directory for --with-snapshot")
    amend_pipe.add_argument("--expected-rev", type=int, default=None)
    amend_pipe.add_argument("--reason", default="Hot pipeline amendment")
    amend_pipe.add_argument("--preview", action="store_true", default=False)
    amend_pipe.add_argument("--idempotency-key", default=None)
    amend_pipe.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(amend_pipe)

    study_compact = study_sub.add_parser(
        "compact",
        help="Archive completed studies' events to .jsonl.gz and compact intermediate RUNNING journal pulses",
    )
    study_compact.add_argument("study_pos", nargs="?", default=None, help="Optional single terminal study ID")
    study_compact.add_argument("--study", "--study-id", dest="study_id", default=None,
                               help="Optional single terminal study ID")
    study_compact.add_argument("--state-dir", type=Path, default=None)
    study_compact.add_argument("--archive-dir", type=Path, default=None,
                               help="Destination directory for <study>.events.jsonl.gz archives")
    study_compact.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
    study_compact.add_argument("--dry-run", action="store_true", default=False)
    study_compact.add_argument("--vacuum", action="store_true", default=False,
                               help="Run SQLite VACUUM when control plane listener is stopped")
    study_compact.add_argument("--volatile-demo", action="store_true", default=False)
    study_compact.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(study_compact, has_state_dir=True)

    queue_parser = verbs.add_parser("queue", help="Inspect queue order or inject urgent runs")
    queue_sub = queue_parser.add_subparsers(dest="queue_action", required=True)
    q_list = queue_sub.add_parser("list", help="List queued, parked, and running attempts by priority")
    q_list.add_argument("--study", "--study-id", dest="study_id")
    q_list.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(q_list)
    q_inject = queue_sub.add_parser("inject", help="Promote a queued/parked attempt or submit an urgent run")
    q_inject.add_argument("--study", "--study-id", dest="study_id", required=True)
    q_inject.add_argument("--priority", default="urgent",
                          help="Target priority (urgent|high|normal|low or integer in [-10000, 10000])")
    q_target = q_inject.add_mutually_exclusive_group(required=True)
    q_target.add_argument("--attempt", help="Existing READY or PARKED attempt ID (or prefix) to boost/resume")
    q_target.add_argument("--recipe", type=Path, help="Multi-arm recipe file to submit with boosted priority")
    q_target.add_argument("--cmd", help="Inline Bash command to submit immediately with boosted priority")
    q_inject.add_argument("--workspace", type=Path, default=None)
    q_inject.add_argument("--eval-contract-id", default=None)
    q_inject.add_argument("--gpus", type=int, default=None)
    q_inject.add_argument("--cpus", type=int, default=None)
    q_inject.add_argument("--ram-mib", type=int, default=None)
    q_inject.add_argument("--allow-gpu-indices", action="store_true", default=False)
    q_inject.add_argument("--only-arm", dest="only_arms", action="append", default=None, metavar="ARM_ID",
                          help="Filter --recipe urgent injection to specific arm_id(s)")
    q_inject.add_argument("--reason", default="Urgent queue injection")
    q_inject.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(q_inject)

    logs_parser = verbs.add_parser(
        "logs",
        help="Read or tail stdout/stderr logs for a stage of an attempt",
    )
    _logs_flags(logs_parser)

    for runs_verb in ("runs", "ps"):
        runs_parser = verbs.add_parser(
            runs_verb,
            help="Compact one-screen table of active/recent attempts, DAG stage progress, GPUs, and SM%%/VRAM",
        )
        runs_parser.add_argument("study_pos", nargs="?", default=None, help="Optional study ID filter")
        runs_parser.add_argument(
            "--study", "--study-id", dest="study_id", default=None, help="Optional study ID filter",
        )
        runs_parser.add_argument("--active", action="store_true", default=False,
                                 help="Show strictly active, starting, or queued runs")
        runs_parser.add_argument("--failed", action="store_true", default=False,
                                 help="Show strictly FAILED, CRASHED, or TIMED_OUT runs")
        runs_parser.add_argument("--all", dest="show_all", action="store_true", default=False,
                                 help="Include all historical attempts up to --limit")
        runs_parser.add_argument("--stages", action="store_true", default=False,
                                 help="Include per-stage DAG breakdown (stage_id, role, state, host, duration, error)")
        runs_parser.add_argument("--limit", type=int, default=25, help="Maximum attempts to display (default: 25)")
        runs_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
        _add_subparser_globals(runs_parser)

    doctor_parser = verbs.add_parser("doctor", help="Run fast read-only local health and config diagnostics")
    doctor_parser.add_argument("--state-dir", type=Path, default=None)
    doctor_parser.add_argument("--workspace", type=Path, default=None)
    doctor_parser.add_argument("--min-free-gib", type=float, default=1.0)
    doctor_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(doctor_parser, has_state_dir=True)

    verbs.add_parser("port-test", help="Verify an adapter contract")
    for command in (run, wrap, adopt):
        command.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    for verb in ("serve", "ui"):
        serve = verbs.add_parser(verb, help=f"Start the local {'web UI' if verb == 'ui' else 'control plane'}")
        serve.add_argument("--factory", default=os.getenv("LOOPLAB_SERVICE_FACTORY"), metavar="MODULE:CALLABLE")
        serve.add_argument("--state-dir", type=Path, default=None)
        serve.add_argument("--workspace", type=Path, default=None,
                           help="Project workspace directory for .looplab/evaluators.yaml auto-discovery")
        serve.add_argument("--agent-registry", type=Path, action="append", default=[],
                           help="Owner-managed YAML descriptions of trusted agent launchers")
        serve.add_argument("--volatile-demo", action="store_true", help="Use ephemeral local state for a CPU demo")
        serve.add_argument("--socket", default=None)
        serve.add_argument("--host")
        serve.add_argument("--port", type=int)
        serve.add_argument("--no-unix-socket", action="store_true")
        serve.add_argument("--allow-loopback-http", action="store_true")
        serve.add_argument("--ui-readonly-loopback", action="store_true", default=False,
                           help="Allow unauthenticated read-only GET/HEAD UI routes strictly from loopback")
        serve.add_argument("--cert")
        serve.add_argument("--key")
        serve.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
        serve.add_argument(
            "--worker", dest="workers", action="append", default=[], metavar="[HOST_ID=]URL",
            help="Attach a remote HTTP compute worker (repeatable; URL or host_id=URL)",
        )
        serve.add_argument(
            "--worker-token-file", type=Path, default=None,
            help="Path to Bearer token file used to authenticate against remote HTTP workers",
        )
        serve.add_argument(
            "--no-local-compute", action="store_true", default=False,
            help="Disable local execution/GPU pool and dispatch strictly to remote workers",
        )
        serve.add_argument(
            "--min-free-disk-gib", type=float, default=None,
            help="Minimum free GiB on state_dir/remote workers before pausing new stage admissions",
        )
        serve.add_argument(
            "--min-root-free-gib", type=float, default=None,
            help="Minimum free GiB on local / before pausing new local stage admissions",
        )
        serve.add_argument(
            "--min-shm-free-gib", type=float, default=None,
            help="Minimum free GiB on local /dev/shm before pausing new local stage admissions",
        )
        serve.add_argument(
            "--min-state-free-gib", type=float, default=None,
            help="Minimum free GiB on local state_dir before pausing new local stage admissions",
        )
        serve.add_argument(
            "--scratch-dir", type=Path, default=None,
            help="Scratch directory for temporary snapshots/archives (defaults to /dev/shm when state_dir is not on tmpfs)",
        )
        serve.add_argument(
            "--auto-report-obligations",
            action=argparse.BooleanOptionalAction,
            default=None,
            help="Automatically create/update study-level report_publication obligations on attempt admit/settle",
        )
        serve.add_argument(
            "--report-max-silence-hours", type=float, default=None,
            help="Emit REPORT_STALE warning when running attempts have no confirmed report within this window (hours)",
        )
        serve.add_argument(
            "--report-target-ref", default=None,
            help="Default external report target reference (e.g. confluence:<id> or markdown:<path>)",
        )
        _add_subparser_globals(serve, has_state_dir=True, has_socket=True)
    worker_parser = verbs.add_parser(
        "worker",
        help="Run a remote HTTP compute worker daemon, or attach/list/detach workers on a running control plane",
    )
    worker_parser.add_argument(
        "worker_action",
        nargs="?",
        default="serve",
        choices=("serve", "attach", "list", "detach"),
        help="Action: serve (default daemon), attach, list, or detach",
    )
    worker_parser.add_argument("--host", default="0.0.0.0", help="Worker bind host (default: 0.0.0.0)")
    worker_parser.add_argument("--port", type=int, default=8795, help="Worker bind port (default: 8795)")
    worker_parser.add_argument("--host-id", default=None, help="Logical worker host identifier")
    worker_parser.add_argument("--state-dir", type=Path, default=None, help="Worker local state and snapshot CAS dir")
    worker_parser.add_argument("--token-file", type=Path, default=None, help="Path to Bearer token file")
    worker_parser.add_argument("--token", default=None, help="Explicit Bearer token (prefer --token-file)")
    worker_parser.add_argument("--url", default=None, help="Remote worker HTTP URL (for attach)")
    worker_parser.add_argument(
        "--no-verify", action="store_true", default=False,
        help="Skip immediate /worker/health verification when attaching",
    )
    worker_parser.add_argument(
        "--disk-watch", dest="disk_watch_paths", action="append", default=[], metavar="PATH",
        help="Additional filesystem path(s) to monitor for Disk Pressure Guard (repeatable)",
    )
    worker_parser.add_argument(
        "--min-free-disk-gib", type=float, default=None,
        help="Minimum free GiB across watched paths before pausing new stage admissions",
    )
    worker_parser.add_argument(
        "--min-root-free-gib", type=float, default=15.0,
        help="Minimum free GiB on / before pausing new stage admissions (default: 15.0)",
    )
    worker_parser.add_argument(
        "--min-shm-free-gib", type=float, default=5.0,
        help="Minimum free GiB on /dev/shm before pausing new stage admissions (default: 5.0)",
    )
    worker_parser.add_argument(
        "--min-state-free-gib", type=float, default=2.0,
        help="Minimum free GiB on worker state_dir before pausing new stage admissions (default: 2.0)",
    )
    worker_parser.add_argument(
        "--scratch-dir", type=Path, default=None,
        help="Scratch directory for temporary worker snapshots/archives (defaults to /dev/shm when state_dir is not on tmpfs)",
    )
    worker_parser.add_argument(
        "--term-grace-s", type=float, default=3.0,
        help="SIGTERM grace period in seconds before SIGKILL escalation (default: 3.0)",
    )
    worker_parser.add_argument("--socket", default=None, help="Control-plane Unix socket (for attach/list/detach)")
    worker_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(worker_parser, has_state_dir=True, has_socket=True, has_url=True)
    recover = verbs.add_parser("recover-local", help="Reconcile an exact local invocation with the listener stopped")
    recover.add_argument("invocation", nargs="?")
    recover.add_argument("--all", action="store_true")
    recover.add_argument("--list", action="store_true")
    recover.add_argument("--factory", default=os.getenv("LOOPLAB_SERVICE_FACTORY"), metavar="MODULE:CALLABLE")
    recover.add_argument("--cancel", action="store_true", help="Request cancellation before reconciliation")
    recover.add_argument("--state-dir", type=Path, default=None)
    recover.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
    recover.add_argument("--socket", default=None)
    recover.add_argument("--volatile-demo", action="store_true")
    _add_subparser_globals(recover, has_state_dir=True, has_socket=True)
    backup = verbs.add_parser("backup", help="Export closed SQLite snapshots to a durable directory")
    backup.add_argument("--state-dir", type=Path, default=None)
    destination = os.getenv("LOOPLAB_BACKUP_DIR")
    backup.add_argument("--to", type=Path, default=destination, required=not destination)
    backup.add_argument("--keep-last", type=int, default=5)
    _add_subparser_globals(backup, has_state_dir=True)
    restore = verbs.add_parser("restore", help="Restore a journal snapshot into a new local directory")
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("--to", required=True, type=Path)
    _add_subparser_globals(restore)
    for operation in (backup, restore):
        operation.add_argument("--timeout-s", type=float, default=60)
        operation.add_argument("--volatile-demo", action="store_true")
    verify = verbs.add_parser("verify-state", help="Read-only SQLite integrity checks")
    verify.add_argument("--state-dir", type=Path, default=None)
    _add_subparser_globals(verify, has_state_dir=True)
    amend = verbs.add_parser(
        "amend",
        help="Preview or submit a protocol or queue amendment",
        epilog='Example: ll amend --study s1 --device-hours-cap 64 --reason "Raise cap"',
    )
    amend.add_argument("study_pos", nargs="?", help="Optional positional study ID")
    amend.add_argument("--study", "--study-id", dest="study_id", default=None)
    amend.add_argument("--protocol-file", type=Path, default=None)
    amend.add_argument("--plan", type=json_object, default=None, metavar="JSON",
                       help="Patch strategy, cards, attempts, stages, obligations, or runtime_gate")
    amend.add_argument("--add-contract", dest="add_contracts", action="append", default=None,
                       help="Add or refresh an EvalContract from .looplab/evaluators.yaml")
    amend.add_argument("--device-hours-cap", "--budget-gpu-h", "--gpu-hours-cap",
                       dest="device_hours_cap", type=float, default=None,
                       help="Update study device-hours budget cap (>= spent + reserved)")
    amend.add_argument("--usd-cap", "--budget-usd", dest="usd_cap", type=float, default=None,
                       help="Update study USD budget cap (>= spent + reserved)")
    amend.add_argument("--prefetch-depth", dest="prefetch_depth", type=int, default=None,
                       help="Update background stage prefetch depth (>= 0)")
    amend.add_argument("--workspace", type=Path, default=None)
    amend.add_argument("--expected-rev", type=int)
    amend.add_argument("--preview", action="store_true")
    amend.add_argument("--reason", help="Audit reason (optional when --preview is set)")
    amend.add_argument("--detail", choices=["summary", "full"], default="summary",
                       help="Amendment receipt detail (default: summary omits blade_manifests)")
    amend.add_argument("--idempotency-key")
    cancel = verbs.add_parser(
        "cancel",
        help="Cancel a queued, parked, or running attempt or stage and release its resources",
        epilog="Example: ll cancel <attempt_id> --study s1 --reason 'Stop bad run'",
    )
    cancel.add_argument("target", nargs="?", default=None,
                        help="Attempt ID (or >=8-char prefix) or stage invocation_key")
    cancel.add_argument("--attempt", "--attempt-id", dest="attempt_flag", default=None, metavar="ATTEMPT_ID",
                        help="Attempt ID (or >=8-char prefix) to cancel")
    cancel.add_argument("--stage", dest="stage_flag", default=None, metavar="INVOCATION_OR_STAGE",
                        help="Stage invocation_key (or stage_id when paired with --attempt) to cancel")
    cancel.add_argument("--study", "--study-id", dest="study_id", help="Study ID (inferred when omitted)")
    cancel.add_argument("--reason", default="Operator requested cancellation",
                        help="Audit reason recorded in the protocol log")
    cancel.add_argument("--no-wait", action="store_true", help="Return immediately after recording cancellation")
    cancel.add_argument("--wait-timeout-s", type=float, default=30.0,
                        help="Seconds to wait for process termination and resource release")
    lineage = verbs.add_parser("lineage", help="Read attempt dependencies, metric deltas, and defect impact")
    lineage.add_argument("--study", "--study-id", dest="study_id")
    lineage.add_argument("--affected-by")
    lineage.add_argument("--defect-stage", choices=[
        "train_data", "infer_input", "metric_code", "gate_rule", "report",
    ])
    verdict = verbs.add_parser(
        "verdict",
        help="Record a scoped scientific decision or evaluate a multi-metric gate on a settled attempt",
        epilog="Example: ll verdict <attempt_id> --study s1 --decision GO --impl CLEAN --summary 'Beats control'",
    )
    verdict.add_argument(
        "attempt_id", nargs="?", default=None,
        help="Attempt ID (or 'evaluate' to run automated multi-metric gate check)",
    )
    verdict.add_argument("eval_target", nargs="?", default=None, help="Target attempt ID when first arg is 'evaluate'")
    verdict.add_argument("--study", "--study-id", dest="study_id")
    verdict.add_argument("--decision", choices=["GO", "PIVOT", "KILL", "INCONCLUSIVE"], default=None)
    verdict.add_argument("--evidence", action="append", default=[])
    verdict.add_argument("--impl", choices=[
        "CLEAN", "DEFECTIVE_IMPL", "INERT_PATH", "LEAKAGE_DETECTED",
    ], default=None)
    verdict.add_argument("--scope", choices=["implementation", "hypothesis"])
    verdict.add_argument("--summary", default=None)
    verdict.add_argument("--gate", default=None, help="Gate ID in .looplab/gates.yaml, @path, or inline JSON/YAML")
    verdict.add_argument("--vs", dest="vs_anchor", default=None,
                         help="Baseline anchor (<study:attempt> or <attempt/arm>) for delta gate clauses")
    verdict.add_argument(
        "--all-pending", dest="all_pending", action="store_true", default=False,
        help="Batch-evaluate all settled VALID_OBSERVED/VALID_PROTECTED attempts with PENDING scientific verdict",
    )
    verdict.add_argument("--record", action="store_true", default=False,
                         help="Persist verified gate receipt in CAS and submit formal verdict on PASS/FAIL")
    verdict.add_argument("--on-fail", choices=["INCONCLUSIVE", "PIVOT", "KILL"], default="INCONCLUSIVE",
                         help="Scientific decision recorded when --record is used and gate status is FAIL")
    verdict.add_argument("--workspace", type=Path, default=None)
    for command in (amend, cancel, lineage, verdict):
        _add_subparser_globals(command)
    for command in (verify, amend, cancel, lineage, verdict):
        command.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)

    compare_parser = verbs.add_parser("compare", help="Cross-study attempt comparison table and optional gate check")
    compare_parser.add_argument("targets", nargs="*", help="Attempt IDs, arm names, or <study:attempt> references")
    compare_parser.add_argument("--study", "--study-id", dest="study_id", default=None)
    compare_parser.add_argument("--vs", dest="vs_anchor", default=None,
                                help="Control anchor (<study:attempt> or <attempt/arm>)")
    compare_parser.add_argument("--metrics", default=None, help="Comma-separated subset of metric names")
    compare_parser.add_argument("--all-metrics", action="store_true", default=False,
                                help="Display every metric column without width capping")
    compare_parser.add_argument("--max-cols", type=int, default=12,
                                help="Maximum metric columns in table/markdown view unless --all-metrics/--metrics")
    compare_parser.add_argument("--valid-only", action="store_true", default=False,
                                help="Include only VALID_OBSERVED / VALID_PROTECTED candidate attempts")
    compare_parser.add_argument("--gate", default=None, help="Optional gate ID in .looplab/gates.yaml or @file")
    compare_parser.add_argument("--format", dest="out_format",
                                choices=["json", "table", "markdown", "gate-matrix"], default=None)
    compare_parser.add_argument("--out", type=Path, default=None,
                                help="Write rendered comparison output to FILE")
    compare_parser.add_argument("--workspace", type=Path, default=None)
    compare_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(compare_parser)

    lb_parser = verbs.add_parser(
        "leaderboard",
        help="Rank VALID_OBSERVED / VALID_PROTECTED attempts with anchor deltas, gates, and partial-valid support",
    )
    lb_parser.add_argument("study_pos", nargs="?", default=None, help="Optional study ID filter")
    lb_parser.add_argument("--study", "--study-id", dest="study_id", default=None)
    lb_parser.add_argument("--anchor", "--vs", dest="anchor_ref", default=None,
                           help="Control anchor (<study:attempt> or <attempt/arm>)")
    lb_parser.add_argument("--sort-by", dest="sort_by", default=None,
                           help="Metric name to rank by (defaults to primary contract endpoint)")
    lb_parser.add_argument("--direction", choices=["max", "min"], default=None,
                           help="Override sort direction (max or min)")
    lb_parser.add_argument("--gate", "--gates", dest="gate", default=None,
                           help="Optional gate ID in .looplab/gates.yaml or @file")
    lb_parser.add_argument("--include-partial-valid", action="store_true", default=False,
                           help="Include FAILED/CANCELLED attempts that already hold VALID_OBSERVED metrics")
    lb_parser.add_argument("--limit", type=int, default=30, help="Maximum ranked entries (default: 30)")
    lb_parser.add_argument("--markdown", action="store_true", default=False,
                           help="Render GitHub-flavored Markdown leaderboard table")
    lb_parser.add_argument("--out", type=Path, default=None, help="Write rendered leaderboard output to FILE")
    lb_parser.add_argument("--workspace", type=Path, default=None)
    lb_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(lb_parser)

    kg_parser = verbs.add_parser("knowledge", help="Record or full-text search Problems, Lessons, and Attempts")
    kg_sub = kg_parser.add_subparsers(dest="knowledge_action", required=True)
    kg_prob = kg_sub.add_parser("problem", help="Record or transition a scientific Problem in a study")
    kg_prob.add_argument("problem_id", help="Problem identifier")
    kg_prob.add_argument("--study", "--study-id", dest="study_id", required=True)
    kg_prob.add_argument("--state", default="SUSPECTED",
                         choices=["SUSPECTED", "PROVEN", "PARTIALLY_MITIGATED", "RESOLVED", "RETRACTED"])
    kg_prob.add_argument("--severity", choices=["low", "medium", "high", "critical"], default=None)
    kg_prob.add_argument("--criteria", dest="resolution_criteria", default=None,
                         help="Predeclared resolution criteria (required when creating a SUSPECTED problem)")
    kg_prob.add_argument("--evidence", dest="evidence_ref", default=None)
    kg_prob.add_argument("--criteria-met", action="store_true", default=False)
    kg_prob.add_argument("--question", dest="question_ids", action="append", default=[])
    kg_prob.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(kg_prob)

    kg_les = kg_sub.add_parser("lesson", help="Record a reusable Lesson in a study (including COMPLETED studies)")
    kg_les.add_argument("lesson_id", help="Lesson identifier")
    kg_les.add_argument("--study", "--study-id", dest="study_id", required=True)
    kg_les.add_argument("--direction", default="SUPPORTED",
                        choices=["SUPPORTED", "REFUTED", "INCONCLUSIVE", "UNTESTED_DUE_TO_IMPL"])
    kg_les.add_argument("--impl-status", default="VALID_IMPL",
                        choices=["VALID_IMPL", "INERT_PATH", "REFUTED_DESIGN_INSTANCE", "LEAKY_IMPL"])
    kg_les.add_argument("--summary", required=True, help="Concise human-readable lesson summary")
    kg_les.add_argument("--scope-key", default="default")
    kg_les.add_argument("--attempt", dest="attempt_id", default=None)
    kg_les.add_argument("--evidence", dest="evidence_refs", action="append", default=[])
    kg_les.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(kg_les)

    kg_query = kg_sub.add_parser("query", help="Full-text search or filter Knowledge Base entities")
    kg_query.add_argument("query_text", nargs="?", default=None, help="Optional FTS5 search phrase")
    kg_query.add_argument("--kind", default="Lesson",
                          choices=["Lesson", "Problem", "Attempt", "Study", "Experiment", "Card", "Kill-List", "All"])
    kg_query.add_argument("--domain", default=None)
    kg_query.add_argument("--study", "--study-id", dest="study_id", default=None)
    kg_query.add_argument("--proven", action="store_true", default=False)
    kg_query.add_argument("--state-dir", type=Path, default=None)
    kg_query.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(kg_query, has_state_dir=True)

    report_parser = verbs.add_parser("report", help="Build deterministic report bundles, export Markdown, or ack cards")
    report_sub = report_parser.add_subparsers(dest="report_action", required=True)
    rep_bundle = report_sub.add_parser("bundle", help="Build and persist a looplab.report-bundle/v1 JSON in CAS")
    rep_bundle.add_argument("attempt_id", help="Attempt ID (or unique >=8-char prefix)")
    rep_bundle.add_argument("--study", "--study-id", dest="study_id", default=None)
    rep_bundle.add_argument("--vs", dest="vs_anchor", default=None,
                            help="Optional cross-study control anchor (<study:attempt> or <attempt/arm>)")
    rep_bundle.add_argument("--out", type=Path, default=None, help="Optional output file path for the JSON bundle")
    rep_bundle.add_argument("--state-dir", type=Path, default=None)
    rep_bundle.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rep_bundle, has_state_dir=True)
    rep_open = report_sub.add_parser("open", help="Open an author_report_card obligation with attached bundle_ref")
    rep_open.add_argument("attempt_id", help="Attempt ID (or unique >=8-char prefix)")
    rep_open.add_argument("--study", "--study-id", dest="study_id", default=None)
    rep_open.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rep_open)
    rep_export = report_sub.add_parser("export", help="Export a report bundle as Markdown or JSON (with optional gate)")
    rep_export.add_argument("attempt_id", help="Attempt ID (or unique >=8-char prefix)")
    rep_export.add_argument("--study", "--study-id", dest="study_id", default=None)
    rep_export.add_argument("--vs", dest="vs_anchor", default=None, help="Optional cross-study control anchor")
    rep_export.add_argument("--gate", default=None, help="Optional gate ID in .looplab/gates.yaml or @file")
    rep_export.add_argument("--format", dest="export_format", choices=["markdown", "json"], default="markdown")
    rep_export.add_argument("--out", type=Path, default=None)
    rep_export.add_argument("--workspace", type=Path, default=None)
    rep_export.add_argument("--state-dir", type=Path, default=None)
    rep_export.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rep_export, has_state_dir=True)
    rep_ack = report_sub.add_parser("ack", help="Claim and acknowledge a report obligation")
    rep_ack.add_argument("obligation_id", help="Obligation ID (or unique prefix)")
    rep_ack.add_argument("--file", dest="card_file", type=Path, required=True,
                         help="Path to report card or report publication JSON")
    rep_ack.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rep_ack)
    for rec_verb, rec_help in (
        ("record", "Record a validated external report publication and close open report_publication obligations"),
        ("publish", "Alias for 'report record': record a validated report publication and close obligations"),
    ):
        rep_rec = report_sub.add_parser(rec_verb, help=rec_help)
        rep_rec.add_argument("--study", "--study-id", dest="study_id", default=None)
        rep_rec.add_argument("--obligation", "--obligation-id", dest="obligation_id", default=None,
                             help="Optional specific report_publication obligation ID or prefix")
        rep_rec.add_argument("--target-ref", dest="target_ref", default=None,
                             help="External report target reference (defaults to config/obligation target_ref)")
        rep_rec.add_argument("--connector-id", dest="connector_id", default=None)
        rep_rec.add_argument("--version", dest="version", default=None,
                             help="Published report version/revision identifier")
        rep_rec.add_argument("--attempts", "--attempt-ids", dest="attempt_ids", default=None,
                             help="Optional comma-separated covered attempt IDs")
        rep_rec.add_argument("--validation-report", dest="validation_report", type=Path, default=None,
                             help="Path to validator JSON output (fail-closed if errors > 0 or overall_ok=false)")
        rep_rec.add_argument("--validation-passed", dest="validation_passed",
                             action=argparse.BooleanOptionalAction, default=None,
                             help="Explicit validator pass/fail flag (fail-closed on --no-validation-passed)")
        rep_rec.add_argument("--run-validator", dest="run_validator", action="store_true", default=False,
                             help="Execute configured validator_cmd/validator_script before recording")
        rep_rec.add_argument("--evidence-ref", dest="evidence_ref", default=None,
                             help="Optional evidence SHA-256 or reference")
        rep_rec.add_argument("--published-at", dest="published_at_utc", default=None,
                             help="Optional ISO-8601 UTC publication timestamp")
        rep_rec.add_argument("--notes", dest="notes", default=None)
        rep_rec.add_argument("--workspace", type=Path, default=None)
        rep_rec.add_argument("--state-dir", type=Path, default=None)
        rep_rec.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
        _add_subparser_globals(rep_rec, has_state_dir=True)
    rep_status = report_sub.add_parser("status", help="Inspect reporting freshness, debt, and REPORT_STALE alerts")
    rep_status.add_argument("--study", "--study-id", dest="study_id", default=None)
    rep_status.add_argument("--workspace", type=Path, default=None)
    rep_status.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rep_status)

    eval_parser = verbs.add_parser("eval", help="Batch 0-GPU CPU re-evaluation of settled attempts under a contract")
    eval_parser.add_argument("--study", "--study-id", dest="study_id", required=True)
    eval_parser.add_argument("--contract", dest="eval_contract_id", required=True)
    eval_parser.add_argument("--attempts", required=True, help="Comma-separated attempt IDs or prefixes")
    eval_parser.add_argument("--output-key", default="predictions", help="Prediction output key (default: predictions)")
    eval_parser.add_argument("--from-manifest", default=None,
                             help="Explicit comma-separated attempt=sha256 manifest overrides")
    eval_parser.add_argument("--cpus", type=int, default=2, help="CPU cores per 0-GPU eval stage (default: 2)")
    eval_parser.add_argument("--workspace", type=Path, default=None)
    eval_parser.add_argument("--preview", action="store_true", default=False)
    eval_parser.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(eval_parser)

    review_parser = verbs.add_parser("review", help="Open, inspect, and acknowledge external Red-Team review cycles")
    review_sub = review_parser.add_subparsers(dest="review_action", required=True)
    rev_open = review_sub.add_parser("open", help="Create a review_cycle obligation bound to frozen attempt evidence")
    rev_open.add_argument("--study", "--study-id", dest="study_id", required=True)
    rev_open.add_argument("--attempts", default=None, help="Optional comma-separated attempt IDs or prefixes")
    rev_open.add_argument("--role", default="arbiter", help="Review role (default: arbiter)")
    rev_open.add_argument("--cycle-id", default=None, help="Optional deterministic cycle identifier")
    rev_open.add_argument("--round", dest="review_round", type=int, default=1)
    rev_open.add_argument("--state-dir", type=Path, default=None)
    rev_open.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rev_open, has_state_dir=True)
    rev_status = review_sub.add_parser("status", help="List open and settled review_cycle obligations for a study")
    rev_status.add_argument("--study", "--study-id", dest="study_id", required=True)
    rev_status.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rev_status)
    rev_ack = review_sub.add_parser("ack", help="Acknowledge a review_cycle obligation with looplab-review/v1 JSON")
    rev_ack.add_argument("obligation_id", help="Obligation ID (or unique prefix)")
    rev_ack.add_argument("--file", dest="review_file", type=Path, required=True, help="Path to looplab-review/v1 JSON")
    rev_ack.add_argument("--record-knowledge", dest="record_knowledge", action=argparse.BooleanOptionalAction,
                         default=True, help="Project registry_deltas into SubmitProblem/SubmitLesson (default: true)")
    rev_ack.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    _add_subparser_globals(rev_ack)

    mcp_parser = verbs.add_parser("mcp", help="Start a stdlib MCP server on stdin and stdout")
    mcp_parser.add_argument("--with-helpers", action="store_true", default=False,
                            help="Also expose high-level LoopLab v2.5 helper tools")
    _add_subparser_globals(mcp_parser)
    return parser


def _read_request(raw: str | None, stdin: TextIO) -> dict:
    if raw is None:
        return {}
    if raw == "-":
        return json_object(stdin.read())
    if raw.startswith("@"):
        return json_object(Path(raw[1:]).read_bytes())
    return json_object(raw)


def _stage_resources_from_options(
    options: argparse.Namespace,
) -> tuple[ResourceSpec | None, dict[str, Any], float | None, bool]:
    gpus = getattr(options, "gpus", None)
    topology = getattr(options, "topology", None)
    vendor = getattr(options, "vendor", None)
    cpus = getattr(options, "cpus", None)
    ram_mib = getattr(options, "ram_mib", None)
    raw_indices = getattr(options, "gpu_indices", None)
    timeout_s = getattr(options, "stage_timeout_s", None)
    explicit_timeout = timeout_s is not None
    quiet_host = bool(getattr(options, "quiet_host", False))
    if cpus is not None and cpus < 0:
        raise ValueError("--cpus must be nonnegative")
    if ram_mib is not None and ram_mib < 0:
        raise ValueError("--ram-mib must be nonnegative")
    topo_groups: tuple[int, ...] = ()
    if topology is not None:
        topology = str(topology).strip()
        if not topology:
            raise ValueError("--topology must be nonempty")
        topo_groups = ResourceSpec(topology=topology).gpu_groups
        if topology.lower() == "cpu":
            if gpus not in (None, 0):
                raise ValueError("--topology cpu conflicts with nonzero --gpus")
            gpus = 0
        elif topo_groups:
            topo_total = sum(topo_groups)
            if gpus is None:
                gpus = topo_total
            elif gpus != topo_total:
                raise ValueError("--gpus must match the total devices in --topology")
    if vendor == "cpu":
        if gpus not in (None, 0):
            raise ValueError("--vendor cpu conflicts with nonzero --gpus")
        gpus = 0 if gpus is None else gpus
    indices: tuple[int, ...] = ()
    if raw_indices is not None:
        parts = [part.strip() for part in str(raw_indices).split(",") if part.strip() != ""]
        if not parts or not all(part.isdigit() for part in parts):
            raise ValueError("--gpu-indices requires comma-separated nonnegative integers (e.g. 0,1)")
        indices = tuple(int(part) for part in parts)
        if len(set(indices)) != len(indices):
            raise ValueError("--gpu-indices must not contain duplicates")
        if gpus is None:
            gpus = len(indices)
        elif gpus != len(indices):
            raise ValueError("--gpu-indices count must match --gpus / --topology")
    if gpus is not None and gpus < 0:
        raise ValueError("--gpus must be nonnegative")
    if timeout_s is not None and (not isfinite(timeout_s) or timeout_s <= 0):
        raise ValueError("--timeout-s must be a positive finite number")
    overrides: dict[str, Any] = {}
    if cpus is not None:
        overrides["cpu_cores"] = cpus
    if ram_mib is not None:
        overrides["ram_mib"] = ram_mib
    if topology is not None:
        overrides["topology"] = topology
    if quiet_host:
        overrides["reserve_node"] = True
    if gpus is not None and gpus > 0:
        resolved_vendor = "amd" if vendor == "rocm" else (vendor or "nvidia")
        gang_val: int | bool = gpus if (gpus > 1 and len(topo_groups) <= 1) else False
        overrides.update(
            accelerator_vendor=resolved_vendor,
            accelerator_count=gpus,
            gpu_indices=indices,
            gang=gang_val,
        )
        if timeout_s is None:
            timeout_s = 21600.0
    elif gpus == 0 or vendor == "cpu":
        overrides.update(accelerator_vendor=None, accelerator_count=0, gpu_indices=(), gang=False)
    elif vendor is not None:
        overrides["accelerator_vendor"] = "amd" if vendor == "rocm" else vendor
    resources = ResourceSpec(**overrides) if overrides else None
    return resources, overrides, timeout_s, explicit_timeout


def _stage_dag(options: argparse.Namespace, *, cache_dir: Path) -> StageDAG:
    from looplab.runtime.stage_dag import StageDAG

    resources, overrides, timeout_s, explicit_timeout = _stage_resources_from_options(options)
    if options.stages:
        if options.cmd is not None or options.stage:
            raise ValueError("Choose a stage manifest or inline Bash commands")
        import yaml

        dag = StageDAG.from_yaml(options.stages, cache_dir=cache_dir)
        if not overrides and timeout_s is None:
            return dag
        override_all = bool(getattr(options, "override_all", False))
        explicit_res_ids: set[str] = set()
        explicit_timeout_ids: set[str] = set()
        if not override_all:
            raw_doc = yaml.safe_load(Path(options.stages).read_text(encoding="utf-8"))
            if isinstance(raw_doc, dict) and isinstance(raw_doc.get("stages"), list):
                for raw_stage in raw_doc["stages"]:
                    if not isinstance(raw_stage, dict):
                        continue
                    sid = raw_stage.get("stage_id") or raw_stage.get("id")
                    if isinstance(sid, str):
                        if "resources" in raw_stage:
                            explicit_res_ids.add(sid)
                        if "timeout_s" in raw_stage:
                            explicit_timeout_ids.add(sid)
        patched = []
        for spec in dag.stages:
            merged_res = spec.resources
            apply_res = bool(overrides) and (override_all or spec.stage_id not in explicit_res_ids)
            if apply_res:
                res_patch = dict(overrides)
                if (
                    "gpu_indices" not in res_patch
                    and "accelerator_count" in res_patch
                    and merged_res.gpu_indices
                    and len(merged_res.gpu_indices) != res_patch["accelerator_count"]
                ):
                    res_patch["gpu_indices"] = ()
                merged_res = replace(merged_res, **res_patch)
            if explicit_timeout:
                merged_timeout = (
                    timeout_s
                    if (override_all or spec.stage_id not in explicit_timeout_ids)
                    else spec.timeout_s
                )
            elif timeout_s is not None and spec.timeout_s is None and apply_res and merged_res.accelerator_count > 0:
                merged_timeout = timeout_s
            else:
                merged_timeout = spec.timeout_s
            patched.append(replace(spec, resources=merged_res, timeout_s=merged_timeout))
        return StageDAG(patched, cache_dir=cache_dir)

    commands = {}
    for declaration in options.stage or ():
        name, separator, command = declaration.partition("=")
        if not separator or not name or not command.strip() or name in commands:
            raise ValueError("--stage requires a unique ID and a nonempty command (ID=COMMAND)")
        commands[name] = command
    if options.cmd is not None:
        if not options.cmd.strip() or "train" in commands:
            raise ValueError("--cmd supplies the train stage and requires a nonempty command")
        # A shorthand train follows prep and precedes any subsequent inline stages.
        commands = {"train": options.cmd, **commands}
        if "prep" in commands:
            commands = {"prep": commands["prep"], **commands}
    roles = {"prep": "prepare", "train": "fit", "eval": "postprocess", "post": "postprocess"}
    stages = []
    for name, command in commands.items():
        if "\0" in command:
            raise ValueError("Bash commands cannot contain NUL bytes")
        stages.append(StageSpec(
            name,
            roles.get(name, "fit"),
            ("bash", "-c", command),
            needs=(stages[-1].stage_id,) if stages else (),
            cache="declared",
            resources=resources or ResourceSpec(),
            timeout_s=timeout_s,
        ))
    return StageDAG(stages, cache_dir=cache_dir)


def _expand_start_shorthand(
    arguments: dict, options: argparse.Namespace, client: LoopLabClient | None = None,
) -> dict:
    """Expand 1-line `ll start <id> --preset ... --contract ...` flags into a canonical StartCommand."""
    from looplab.protocol.dto import to_wire
    from looplab.runtime.project_config import discover_project_config

    dev_cap = getattr(options, "device_hours_cap", None)
    usd_cap = getattr(options, "usd_cap", None)
    prefetch_depth = getattr(options, "prefetch_depth", None)
    if dev_cap is not None and (not isfinite(dev_cap) or dev_cap < 0):
        raise ValueError("--device-hours-cap must be a finite nonnegative number")
    if usd_cap is not None and (not isfinite(usd_cap) or usd_cap < 0):
        raise ValueError("--usd-cap must be a finite nonnegative number")
    if prefetch_depth is not None and int(prefetch_depth) < 0:
        raise ValueError("--prefetch-depth must be a nonnegative integer (>= 0)")

    shorthand_triggered = any((
        getattr(options, "contract_ids", None),
        getattr(options, "all_contracts", False),
        getattr(options, "workspace", None) is not None,
        getattr(options, "task_key", None) is not None,
        getattr(options, "endpoint", None) is not None,
        getattr(options, "direction", None) is not None,
        getattr(options, "release_id", None) is not None,
        dev_cap is not None,
        usd_cap is not None,
        prefetch_depth is not None,
        getattr(options, "no_contract", False),
        "preset" in arguments,
        "domain" in arguments,
    ))
    if options.request is not None or "create_spec" in arguments or not shorthand_triggered:
        if any(v is not None for v in (dev_cap, usd_cap, prefetch_depth)):
            patched = dict(arguments)
            proto = dict(patched.get("protocol") or {})
            if dev_cap is not None:
                proto["device_hours_cap"] = float(dev_cap)
            if usd_cap is not None:
                proto["usd_cap"] = float(usd_cap)
            if prefetch_depth is not None:
                proto["prefetch_depth"] = int(prefetch_depth)
            patched["protocol"] = proto
            return patched
        return arguments
    study_id = arguments.pop("study_id", None)
    if not study_id:
        raise ValueError("Shorthand study creation requires a study ID: ll start <study_id> --contract <id>")
    ws = _resolve_effective_workspace(getattr(options, "workspace", None), client, require_safe_root=False)
    discovered_map: dict[str, dict[str, Any]] = {}
    raw_cfg_warnings: tuple[str, ...] = ()
    if (ws / ".looplab" / "evaluators.yaml").is_file():
        cfg = discover_project_config(ws)
        discovered_map = {item.contract.eval_contract_id: to_wire(item.contract) for item in cfg.evaluators}
        raw_cfg_warnings = cfg.warnings
    protocol = dict(arguments.get("protocol") or {})
    contracts: list[dict[str, Any]] = list(protocol.get("eval_contracts") or [])
    requested_contracts = list(getattr(options, "contract_ids", None) or ())
    if getattr(options, "all_contracts", False) and discovered_map:
        existing_ids = {c["eval_contract_id"] for c in contracts}
        for cid, c_wire in discovered_map.items():
            if cid not in existing_ids:
                contracts.append(c_wire)
                existing_ids.add(cid)
    if requested_contracts:
        existing_ids = {c["eval_contract_id"] for c in contracts}
        for cid in requested_contracts:
            if cid in existing_ids:
                continue
            if cid in discovered_map:
                contracts.append(discovered_map[cid])
            else:
                contracts.append({
                    "eval_contract_id": cid,
                    "closure_sha256": cid,
                    "release_id": getattr(options, "release_id", None) or "dev",
                    "endpoint": getattr(options, "endpoint", None) or "score",
                    "direction": getattr(options, "direction", None) or "max",
                })
            existing_ids.add(cid)
    elif not contracts and not getattr(options, "no_contract", False):
        if discovered_map:
            contracts.extend(discovered_map.values())
        else:
            raise ValueError(
                "Study creation requires at least one --contract <id> or .looplab/evaluators.yaml "
                "(pass --no-contract to explicitly create a study without eval_contracts)"
            )
    registered_ids = [str(c["eval_contract_id"]) for c in contracts if c.get("eval_contract_id")]
    skipped_ids = [cid for cid in discovered_map if cid not in set(registered_ids)]
    options._registered_contracts = registered_ids
    options._skipped_project_contracts = skipped_ids
    if raw_cfg_warnings:
        # Filter warnings to registered contracts (avoiding irrelevant noise from skipped contracts)
        # and collapse >2 evaluator normalization notices into one clean summary line.
        relevant_warnings = [
            w for w in raw_cfg_warnings
            if not skipped_ids or not any(f"Evaluator '{scid}'" in w for scid in skipped_ids)
        ]
        norm_warns = [w for w in relevant_warnings if "normalized to EXPLORATORY" in w]
        other_warns = [w for w in relevant_warnings if "normalized to EXPLORATORY" not in w]
        if len(norm_warns) > 2:
            collapsed_warn = (
                f"Normalized {len(norm_warns)} evaluators without protected_release_digest to EXPLORATORY "
                "(produces VALID_OBSERVED). Hint: set inferential_tier: EXPLORATORY in .looplab/evaluators.yaml."
            )
            options._config_warnings = (*other_warns, collapsed_warn)
        else:
            options._config_warnings = tuple(relevant_warnings)
    protocol["eval_contracts"] = contracts
    if dev_cap is not None:
        protocol["device_hours_cap"] = float(dev_cap)
    if usd_cap is not None:
        protocol["usd_cap"] = float(usd_cap)
    if prefetch_depth is not None:
        protocol["prefetch_depth"] = int(prefetch_depth)
    result = dict(arguments)
    result["create_spec"] = {"study_id": study_id, "task_key": getattr(options, "task_key", None) or "default"}
    result.setdefault("domain", "ml")
    result["protocol"] = protocol
    return result


def _command_arguments(verb: str, options: argparse.Namespace, source: TextIO, client: LoopLabClient) -> dict:
    flags = vars(options).copy()
    for internal in ("verb", "as_json", "as_table", "request", "subject", "stages", "cmd", "stage", "eval_contract_id",
                     "branch_parents", "branch_control", "branch_hypothesis", "forbid_dirty_git", "telemetry",
                     "gpus", "topology", "vendor", "cpus", "ram_mib", "gpu_indices", "stage_timeout_s",
                     "quiet_host", "override_all", "workspace", "contract_ids", "all_contracts", "task_key",
                     "endpoint", "direction", "release_id", "device_hours_cap", "usd_cap", "prefetch_depth",
                     "no_contract", "wait_any", "recipe", "only_arms", "abort", "require_report",
                     "preview", "priority", "allow_gpu_indices", "submission_id",
                     "global_socket", "global_url", "global_state_dir", "state_dir",
                     "_config_warnings", "_registered_contracts", "_skipped_project_contracts"):
        flags.pop(internal, None)
    arguments = {**_read_request(options.request, source), **flags}
    subject = getattr(options, "subject", None)
    if subject:
        field = "targets" if verb == "wait" else "study_id"
        if field in arguments and arguments[field] != subject:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Conflicting values for {field}")
        arguments[field] = subject
    if verb == "finish":
        if getattr(options, "abort", False):
            if "intent" in arguments and arguments["intent"] != "abort":
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Conflicting --abort and --intent")
            arguments["intent"] = "abort"
        elif options.request is None and "intent" not in arguments:
            arguments["intent"] = "complete"
        req_rep = getattr(options, "require_report", None)
        if req_rep is False:
            arguments["skip_report_obligations"] = True
        elif req_rep is True:
            arguments.pop("skip_report_obligations", None)
    if verb == "wait" and getattr(options, "wait_any", False):
        arguments["mode"] = "any"
    if verb == "start":
        arguments = _expand_start_shorthand(arguments, options, client=client)
        proto_obj = arguments.get("protocol")
        if isinstance(proto_obj, Mapping) and proto_obj.get("prefetch_depth") is not None:
            if int(proto_obj["prefetch_depth"]) < 0:
                raise ValueError("--prefetch-depth must be a nonnegative integer (>= 0)")
        if (
            "create_spec" in arguments
            and not getattr(options, "no_contract", False)
            and (
                options.request is not None
                or (isinstance(arguments.get("protocol"), Mapping) and "eval_contracts" in arguments["protocol"])
            )
            and not (arguments.get("protocol") or {}).get("eval_contracts")
        ):
            raise ValueError(
                "Study creation requires at least one eval_contracts entry "
                "(pass --no-contract to explicitly create a study without eval_contracts)"
            )
    if verb == "submit":
        if getattr(options, "only_arms", None) and getattr(options, "recipe", None) is None:
            raise ValueError("--only-arm requires --recipe <file>")
        if "kind" not in arguments and (
            "arms" in arguments
            or str(arguments.get("schema_version") or "").startswith("looplab.recipe/")
        ):
            raw_req = str(options.request or "<recipe_file>").lstrip("@")
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST,
                f"Multi-arm recipe detected in --request; submit recipes with "
                f"'ll submit --recipe {raw_req} --preview' (then remove --preview to submit).",
            )
    if verb == "submit" and (options.stages or options.stage or options.cmd is not None):
        stages = _stage_dag(options, cache_dir=_state_dir() / "stage-cache").stages
        if not arguments.get("payload"):
            arguments = _staged_arguments(arguments, options, stages, client)
        elif options.forbid_dirty_git:
            raise ValueError("The Git guard requires a locally captured source, not a supplied digest")
        if arguments.get("kind") not in {"experiment", "eval"} or not isinstance(arguments.get("payload"), Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage options need an experiment or eval payload")
        payload = dict(arguments["payload"])
        if options.eval_contract_id and payload.get("eval_contract_id") != options.eval_contract_id:
            raise ValueError("--eval-contract-id conflicts with the explicit payload")
        if getattr(options, "priority", None) is not None and arguments.get("kind") == "experiment":
            from looplab.runtime.multi_arm import parse_priority

            payload["priority"] = parse_priority(options.priority)
        arguments["payload"] = {**payload, "stages": stages}
    elif verb == "submit" and options.eval_contract_id:
        raise ValueError("--eval-contract-id requires a stage option")
    return arguments


def _study_context(client: LoopLabClient, study_id: str) -> tuple[dict, dict, dict]:
    status = client.status(study_id=study_id, detail="full")
    study = next((row for row in status.get("studies", ()) if row["study_id"] == study_id), None)
    revision = next((row for row in status.get("revisions", ()) if study and (
        row["study_id"], row["protocol_rev"]) == (study_id, study["protocol_rev"])), None)
    if study is None or revision is None:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The active study protocol is unavailable")
    return status, study, revision


def _contract_id(revision: Mapping, selected: str | None, *, exploratory_auto: bool = False) -> str:
    selected = selected or os.getenv("LOOPLAB_EVAL_CONTRACT_ID")
    rows = revision.get("eval_contracts", ())
    contracts = [row["eval_contract_id"] for row in rows]
    if not contracts:
        raise ValueError("Study has no eval_contracts. Add an exploratory contract via ll submit --kind amend")
    choices = ", ".join(contracts)
    if selected is not None and selected not in contracts:
        raise ValueError(f"Unknown --eval-contract-id {selected!r}. Active contracts: {choices}")
    if exploratory_auto:
        exploratory = [row["eval_contract_id"] for row in rows
                       if row.get("inferential_tier", "EXPLORATORY") == "EXPLORATORY"
                       and not row.get("protected_release_digest")]
        if not exploratory or selected is not None and selected not in exploratory:
            raise ValueError(f"Observations require an exploratory contract. Active contracts: {choices}")
        if len(exploratory) == 1:
            return exploratory[0]
    if selected is not None:
        return selected
    if len(contracts) == 1:
        return contracts[0]
    raise ValueError(f"Multiple active evaluation contracts ({choices}). Pass --eval-contract-id")


def _fences(study: Mapping) -> dict:
    return {name: study[name] for name in ("protocol_rev", "driver_term")
            if type(study.get(name)) is int and study[name] > 0}


def _require_clean_source(options: argparse.Namespace, workspace: Path) -> None:
    if getattr(options, "forbid_dirty_git", False):
        from looplab.runtime.workspace import checked_git_provenance

        checked_git_provenance(workspace, forbid_dirty_git=True)


def _mount_fstype(target: Path) -> str:
    mounts = Path("/proc/mounts")
    if not mounts.is_file():
        return ""
    best_len = -1
    best_fs = ""
    text = str(target)
    try:
        lines = mounts.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = parts[1].replace("\\040", " ")
        matches = text == mountpoint or text.startswith(mountpoint.rstrip("/") + "/")
        if matches and len(mountpoint) > best_len:
            best_len = len(mountpoint)
            best_fs = parts[2]
    return best_fs


def _shared_root_paths() -> set[Path]:
    roots = {Path("/")}
    for candidate in ("/tmp", "/var/tmp", "/dev/shm", "/home"):
        p = Path(candidate)
        if p.exists():
            roots.add(p.resolve())
    with suppress(OSError, RuntimeError):
        roots.add(Path.home().resolve())
    return roots


def _validate_safe_snapshot_workspace(workspace: Path) -> None:
    if workspace in _shared_root_paths():
        raise ValueError(
            f"Refusing to snapshot shared root directory {str(workspace)!r} by default; "
            "cd into a project directory or pass --workspace <PROJECT_DIR> explicitly"
        )
    fstype = _mount_fstype(workspace)
    if fstype.startswith("fuse.") or fstype in {"fuse", "nfs", "nfs4", "cifs", "smb3", "glusterfs", "ceph"}:
        raise ValueError(
            f"Refusing to snapshot remote/FUSE mount {str(workspace)!r} ({fstype}) by default; "
            "use a local working directory or pass --workspace <PROJECT_DIR> explicitly"
        )


def _resolve_effective_workspace(
    explicit: Path | str | None,
    client: LoopLabClient | None = None,
    *,
    require_safe_root: bool = False,
    strict: bool = False,
) -> Path:
    if explicit is not None and str(explicit).strip():
        return Path(explicit).resolve(strict=strict)
    for env_key in ("LOOPLAB_WORKSPACE", "LOOPLAB_PROJECT_DIR"):
        env_raw = os.getenv(env_key, "").strip()
        if env_raw:
            return Path(env_raw).resolve(strict=strict)
    cwd = Path.cwd().resolve()
    shared_roots = _shared_root_paths()
    for candidate in (cwd, *cwd.parents):
        if candidate in shared_roots:
            break
        if (candidate / ".looplab").is_dir():
            if require_safe_root:
                _validate_safe_snapshot_workspace(candidate)
            return candidate
    if client is not None:
        health = _probe_health_api(client)
        raw_daemon_ws = health.get("workspace") if isinstance(health, Mapping) else None
        if isinstance(raw_daemon_ws, str) and raw_daemon_ws.strip():
            daemon_ws = Path(raw_daemon_ws.strip())
            if daemon_ws.is_dir():
                resolved_daemon = daemon_ws.resolve()
                if require_safe_root:
                    _validate_safe_snapshot_workspace(resolved_daemon)
                return resolved_daemon
    if require_safe_root:
        _validate_safe_snapshot_workspace(cwd)
    return cwd


def _resolve_workspace(
    options: argparse.Namespace, *, strict: bool = False, client: LoopLabClient | None = None,
) -> Path:
    return _resolve_effective_workspace(
        getattr(options, "workspace", None), client, require_safe_root=True, strict=strict,
    )


def _resolve_cas_store(
    client: LoopLabClient | None = None, state_dir: Path | None = None,
) -> ArtifactStore:
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore

    if client is not None:
        svc_art = getattr(getattr(client, "_service", None), "artifacts", None)
        if svc_art is not None:
            return svc_art
    if state_dir is not None:
        return LocalCASArtifactStore(_outside_git(Path(state_dir) / "artifacts"))
    if os.getenv("LOOPLAB_STATE_DIR"):
        return LocalCASArtifactStore(_outside_git(_state_dir() / "artifacts"))
    if sock_env := os.getenv("LOOPLAB_SOCKET"):
        sock_parent = Path(sock_env).resolve().parent
        if (sock_parent / "artifacts").is_dir() or (sock_parent / "authority.sqlite").is_file():
            return LocalCASArtifactStore(_outside_git(sock_parent / "artifacts"))
    if client is not None:
        health = _probe_health_api(client)
        if isinstance(health, Mapping) and health.get("state_dir"):
            h_dir = Path(str(health["state_dir"]))
            if h_dir.is_dir():
                return LocalCASArtifactStore(_outside_git(h_dir / "artifacts"))
    return LocalCASArtifactStore(_outside_git(_state_dir() / "artifacts"))


def _source_reference(
    workspace: Path, namespace: str, *, forbid_dirty_git: bool = False,
    snapshot_include: Sequence[str] | None = None,
    client: LoopLabClient | None = None,
    state_dir: Path | None = None,
) -> tuple[ArtifactRef, dict, list[dict]]:
    from looplab.runtime.managed_stage import _capture, _put_json
    from looplab.runtime.workspace import _load_workspace_snapshot_includes, snapshot_workspace

    store = _resolve_cas_store(client, state_dir)
    access = AccessContext("local-runtime", namespace, role="owner")
    resolved_scratch = resolve_scratch_dir(state_dir=state_dir)
    excluded = frozenset({workspace / ".venv", _state_dir().resolve(), resolved_scratch})
    effective_includes = _load_workspace_snapshot_includes(workspace, snapshot_include)
    with scratch_tempdir(prefix="looplab-frozen-source-", scratch_dir=resolved_scratch) as directory:
        frozen = Path(directory) / "source"
        snapshot = snapshot_workspace(
            workspace, frozen, excluded=excluded, forbid_dirty_git=forbid_dirty_git,
            snapshot_include=effective_includes,
        )
        manifest_doc: dict[str, object] = {"source": _capture(frozen, store, access)}
        if effective_includes:
            manifest_doc["snapshot_include"] = list(effective_includes)
        reference = _put_json(store, access, manifest_doc)
        skills = [
            {"id": row["id"], "sha256": row["sha256"]}
            for row in guide.skill_index(frozen) if row["id"].startswith("project/")
        ]
    provenance = {
        "git_head_sha": snapshot.git_head_sha,
        "git_branch": snapshot.git_branch,
        "git_dirty": snapshot.git_dirty,
    }
    return reference, provenance, skills


def _staged_arguments(arguments: dict, options: argparse.Namespace, stages: tuple[StageSpec, ...],
                      client: LoopLabClient) -> dict:
    study_id = arguments.get("study_id") or os.getenv("LOOPLAB_STUDY_ID")
    if not study_id or arguments.get("kind", "experiment") != "experiment":
        raise ValueError("Provide a study ID or an explicit experiment or eval payload")
    snapshot, study, revision = _study_context(client, study_id)
    contract = _contract_id(revision, options.eval_contract_id)
    attempt = arguments.get("idempotency_key") or uuid4().hex
    experiment = os.getenv("LOOPLAB_EXPERIMENT_ID") or attempt
    workspace = _resolve_workspace(options, client=client)
    source, provenance, skills = _source_reference(
        workspace, snapshot["namespace_id"],
        forbid_dirty_git=getattr(options, "forbid_dirty_git", False),
        client=client,
    )
    est_dev_hours = sum(
        spec.resources.accelerator_count * (spec.timeout_s or 0.0) for spec in stages
    ) / 3600.0
    payload: dict[str, Any] = {
        "eval_contract_id": contract,
        "source_digest": source.sha256, "source_ref": source,
        "git_provenance": provenance, "project_skill_index": skills,
        "applied_config_digest": content_digest(stages), "stages": stages,
        "experiment_id": experiment, "attempt_id": attempt,
        "arm_name": os.getenv("LOOPLAB_ARM_NAME") or experiment,
    }
    if est_dev_hours > 0:
        payload["estimated_device_hours"] = est_dev_hours
    return {**_fences(study), **arguments, "study_id": study_id, "kind": "experiment",
            "idempotency_key": attempt, "payload": payload}


def _verify_state(root: Path) -> Reply:
    """Check a quiescent state tree through private snapshots, including any WAL."""
    from contextlib import closing
    import sqlite3
    import stat

    from looplab.adapters.authority.state_backup import _allowed as allowed_journal
    from looplab.runtime.workspace import directory_fd, secure_regular

    root = Path(root).absolute()
    rows = []
    deadline = monotonic() + 60.0
    unmanaged_dirs = frozenset({
        "runs", "stage-work", "stage-cache", "artifacts", "adopted-artifacts",
        "processes", "worktrees", ".boundaries",
    })

    def identity(path: Path) -> tuple | None:
        try:
            with directory_fd(path.parent) as parent:
                info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Unsafe SQLite file or sidecar")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def check_database(path: Path) -> None:
        row = {"path": str(path.relative_to(root))}
        paths = {suffix: Path(str(path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
        try:
            before = {suffix: identity(item) for suffix, item in paths.items()}
            if before[""] is None or before[""][2] < 100:
                raise ValueError("Missing or empty database")
            with scratch_tempdir(prefix="looplab-state-check-", state_dir=root) as directory:
                copied = Path(directory) / "snapshot.sqlite"
                for suffix in ("", "-wal", "-journal"):
                    if before[suffix] is None:
                        continue
                    target = Path(str(copied) + suffix)
                    with secure_regular(paths[suffix]) as stream, target.open("xb") as writer:
                        while chunk := stream.read(1024 * 1024):
                            if monotonic() >= deadline:
                                raise TimeoutError("State verification deadline exceeded")
                            writer.write(chunk)
                    if target.stat().st_size != before[suffix][2]:
                        raise ValueError("Incomplete SQLite snapshot")
                after = {suffix: identity(item) for suffix, item in paths.items()}
                if before != after:
                    raise ValueError("State changed during verification")
                # SQLite may reconstruct the shared-memory index in the private directory.
                with closing(sqlite3.connect(copied, timeout=1)) as db:
                    db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
                    db.execute("PRAGMA query_only=ON")
                    result = [record[0] for record in db.execute("PRAGMA quick_check(10)")]
                if monotonic() >= deadline:
                    raise TimeoutError("State verification deadline exceeded")
                row["status"] = "OK" if result == ["ok"] else "CORRUPT"
                if result != ["ok"]:
                    row["diagnostics"] = result[:10]
        except (OSError, sqlite3.Error, ValueError) as error:
            row.update(status="UNREADABLE", reason=f"{type(error).__name__}: {error}")
        rows.append(row)

    pending = [root]
    while pending:
        directory = pending.pop()
        if monotonic() >= deadline:
            rows.append({"path": str(directory.relative_to(root)), "status": "TIMEOUT"})
            break
        try:
            with directory_fd(directory) as descriptor:
                for name in sorted(os.listdir(descriptor)):
                    path = directory / name
                    rel_posix = path.relative_to(root).as_posix()
                    info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        rows.append({"path": str(path.relative_to(root)), "status": "UNSAFE_SYMLINK"})
                    elif stat.S_ISDIR(info.st_mode):
                        if directory == root and name in unmanaged_dirs:
                            continue
                        pending.append(path)
                    elif allowed_journal(rel_posix) or path.suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
                        check_database(path)
        except (OSError, ValueError) as error:
            rows.append({
                "path": str(directory.relative_to(root)), "status": "UNREADABLE",
                "reason": f"{type(error).__name__}: {error}",
            })
    ok = bool(rows) and all(item["status"] == "OK" for item in rows)
    return Reply(200 if ok else 422, {
        "ok": ok, "databases": rows, "count": len(rows),
        "checked": sum(row["status"] == "OK" for row in rows),
    })


def _compact_amend_reply(reply: Reply, *, full: bool) -> Reply:
    if full or reply.status >= 400 or not isinstance(reply.body, Mapping):
        return reply
    response = reply.body.get("response")
    if not isinstance(response, Mapping):
        return reply
    protocol = response.get("protocol")
    if not isinstance(protocol, Mapping) or "blade_manifests" not in protocol:
        return reply
    manifests = protocol.get("blade_manifests", ())
    slim_protocol = {k: v for k, v in protocol.items() if k != "blade_manifests"}
    slim_protocol["blade_count"] = len(manifests) if isinstance(manifests, (list, tuple)) else 0
    return Reply(reply.status, {**reply.body, "response": {**response, "protocol": slim_protocol}})


def _resolve_plan_prefixes(plan: Mapping[str, Any], snapshot: Mapping[str, Any], study_id: str) -> dict[str, Any]:
    attempts = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
    resolved = dict(plan)
    if isinstance(raw_attempts := resolved.get("attempts"), Mapping):
        mapped_attempts: dict[str, Any] = {}
        for raw_id, change in raw_attempts.items():
            full_id = _resolve_attempt_id(str(raw_id), attempts, study_id)
            if full_id in mapped_attempts:
                raise ValueError(f"Duplicate attempt target {full_id!r} in --plan")
            if isinstance(change, Mapping) and isinstance(rep := change.get("replacement"), str):
                change = {**change, "replacement": _resolve_attempt_id(rep, attempts, study_id)}
            mapped_attempts[full_id] = change
        resolved["attempts"] = mapped_attempts
    if isinstance(raw_strategy := resolved.get("strategy"), Mapping):
        strategy_copy = dict(raw_strategy)
        if isinstance(anchor := strategy_copy.get("anchor_attempt_id"), str) and anchor:
            strategy_copy["anchor_attempt_id"] = _resolve_attempt_id(anchor, attempts, study_id)
        resolved["strategy"] = strategy_copy
    if isinstance(gate := resolved.get("runtime_gate"), str) and gate:
        resolved["runtime_gate"] = _resolve_attempt_id(gate, attempts, study_id)
    return resolved


def _validate_plan_preview(
    plan: Mapping[str, Any], reason: str, snapshot: Mapping[str, Any],
    study: Mapping[str, Any], revision: Mapping[str, Any],
) -> None:
    from looplab.protocol.dto import experiment_strategy_defaults

    is_cancel_only = (
        isinstance(plan, Mapping)
        and bool(plan)
        and not (set(plan) - {"attempts", "stages"})
        and isinstance(plan.get("attempts", {}), Mapping)
        and isinstance(plan.get("stages", {}), Mapping)
        and bool(plan.get("attempts") or plan.get("stages"))
        and all(isinstance(v, Mapping) and v.get("action") == "cancel" for v in plan.get("attempts", {}).values())
        and all(isinstance(v, Mapping) and v.get("action") == "cancel" for v in plan.get("stages", {}).values())
    )
    allowed_study = study.get("state") == "OPEN" or (
        is_cancel_only and study.get("state") in {"DRAINING", "ABORTING"}
    )
    if not allowed_study:
        raise ValueError(f"Plan amendments require an OPEN study (state={study.get('state')!r})")
    if (
        not isinstance(plan, Mapping)
        or set(plan) - {"attempts", "cards", "stages", "runtime_gate", "strategy", "pipeline", "obligations"}
        or not reason.strip() or len(reason) > 256
        or len(canonical_json(plan)) > 65536
        or not isinstance(plan.get("strategy", {}), Mapping)
    ):
        raise ValueError("Invalid plan update or reason")
    study_id = study["study_id"]
    contract_ids = {row["eval_contract_id"] for row in revision.get("eval_contracts", ())}
    merged_strategy = {**revision.get("experiment_strategy", {}), **plan.get("strategy", {})}
    experiment_strategy_defaults(merged_strategy, contract_ids)
    attempts = {r["attempt_id"]: r for r in snapshot.get("attempts", ()) if r.get("study_id") == study_id}
    cards = {r["card_id"]: r for r in snapshot.get("cards", ()) if r.get("study_id") == study_id}
    stages = {
        s["invocation_key"]: s for s in snapshot.get("stages", ())
        if s.get("attempt_id") in attempts
    }
    if (anchor := merged_strategy.get("anchor_attempt_id")) and (
        anchor not in attempts or attempts[anchor].get("state") not in {"SUCCEEDED", "REUSED"}
    ):
        raise ValueError("Planning anchor must be successful and in this study")
    if "runtime_gate" in plan and plan["runtime_gate"] is not None:
        gate_id = plan["runtime_gate"]
        preflights = [
            s for s in stages.values()
            if s.get("attempt_id") == gate_id and s.get("role") == "preflight"
        ]
        if gate_id not in attempts or len(preflights) != 1:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "A verifiable preflight in this study is required")
    dead_states = {"SUPERSEDED", "CANCELLED", "FAILED", "CRASHED", "SKIPPED"}
    terminal_attempts = {"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED"}
    for kind, available in (("cards", cards), ("attempts", attempts)):
        changes = plan.get(kind, {})
        if not isinstance(changes, Mapping):
            raise ValueError("Expected branch changes by ID")
        for identity, change in changes.items():
            row = available.get(identity)
            if row is None:
                raise ValueError("Branch unavailable in this study")
            if (
                not isinstance(change, Mapping)
                or set(change) - {"action", "priority", "replacement", "reason"}
                or not isinstance(change.get("reason", ""), str)
            ):
                raise ValueError("Expected a branch action and optional priority or replacement")
            action = change.get("action")
            row_plan = row.get("plan") if isinstance(row.get("plan"), Mapping) else {}
            priority = change.get("priority", row_plan.get("priority", 0))
            parked = bool(row_plan.get("parked", False))
            if (
                action not in ("park", "resume", "reprioritize", "supersede", "cancel")
                or type(priority) is not int or not -10000 <= priority <= 10000
                or (action == "reprioritize" and "priority" not in change)
                or (action == "cancel" and ("priority" in change or "replacement" in change))
                or (action == "resume" and not parked)
                or (action == "park" and parked)
                or ("replacement" in change and action != "supersede")
            ):
                raise ValueError("Invalid action for this branch or priority outside ±10000")
            if "replacement" in change:
                target = change["replacement"]
                if (
                    not isinstance(target, str) or target == identity or target not in available
                    or available[target].get("state") in dead_states
                    or not isinstance(changes.get(target, {}), Mapping)
                    or changes.get(target, {}).get("action") in {"supersede", "cancel"}
                ):
                    raise ValueError("Replacement requires a distinct live branch")
            if kind == "cards":
                if action == "cancel" or row.get("state") not in {"PREPARING", "PREPARED", "STALE"}:
                    raise ValueError("Only pending cards may change")
            elif action == "cancel":
                if row.get("state") in terminal_attempts or row.get("attempt_kind") == "adopted":
                    raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Attempt is settled or unmanaged")
            elif row.get("state") != "READY":
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Only unstarted attempts may change")
    stage_changes = plan.get("stages", {})
    if not isinstance(stage_changes, Mapping):
        raise ValueError("Expected stage changes by invocation key")
    terminal_stages = {"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED", "SKIPPED", "TIMED_OUT"}
    for inv_key, change in stage_changes.items():
        s_row = stages.get(inv_key)
        if s_row is None:
            raise ValueError("Stage unavailable in this study")
        if not isinstance(change, Mapping):
            raise ValueError("Expected a stage change mapping")
        s_action = change.get("action")
        if s_action == "cancel":
            if set(change) - {"action", "reason"}:
                raise ValueError("Stage cancel only accepts action and optional reason")
            if s_row.get("state") in terminal_stages:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Stage is already settled")
        elif s_action == "extend_timeout":
            if set(change) - {"action", "timeout_s", "reason"} or "timeout_s" not in change:
                raise ValueError("Stage extend_timeout requires timeout_s")
            raw_to = change["timeout_s"]
            if isinstance(raw_to, bool) or not isinstance(raw_to, (int, float)) or not isfinite(float(raw_to)):
                raise ValueError("Stage timeout_s must be a finite number")
            new_to = float(raw_to)
            if not 0.0 < new_to <= 604800.0:
                raise ValueError("Stage timeout_s must be in (0, 604800]")
            if s_row.get("state") in terminal_stages:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Stage is already settled")
            old_to = float((s_row.get("spec") or {}).get("timeout_s") or 0.0)
            if new_to <= old_to:
                raise ValueError(
                    f"extend_timeout requires monotonic increase (new timeout_s={new_to}s <= current {old_to}s)"
                )
        else:
            raise ValueError("Stages only support cancel or extend_timeout actions")


def _study_committed_budget(snapshot: Mapping[str, Any], study_id: str) -> tuple[float, float]:
    terminal = {"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED", "TIMED_OUT"}
    study_attempts = [r for r in snapshot.get("attempts", ()) if r.get("study_id") == study_id]
    live = [
        r for r in study_attempts
        if r.get("pending_cost_invocations") or r.get("state") not in terminal
    ]
    hours = (
        sum(float(r.get("device_hours_spent") or 0.0) for r in study_attempts)
        + sum(
            max(0.0, float(r.get("estimated_device_hours") or 0.0) - float(r.get("device_hours_spent") or 0.0))
            for r in live
        )
    )
    usd = (
        sum(float(r.get("usd_spent") or 0.0) for r in study_attempts)
        + sum(
            max(0.0, float(r.get("estimated_usd") or 0.0) - float(r.get("usd_spent") or 0.0))
            for r in live
        )
    )
    return hours, usd


def _amend_protocol(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from dataclasses import fields
    from looplab.protocol.commands import ProtocolSpec, decode_value
    from looplab.protocol.dto import experiment_strategy_defaults, to_wire
    from looplab.runtime.project_config import discover_project_config
    from looplab.runtime.workspace import secure_regular

    study_id = options.study_id or getattr(options, "study_pos", None)
    if not study_id:
        raise ValueError("Provide a study ID via --study <id> or positional argument")
    options.study_id = study_id

    dev_cap = getattr(options, "device_hours_cap", None)
    usd_cap = getattr(options, "usd_cap", None)
    prefetch_depth = getattr(options, "prefetch_depth", None)
    add_contracts = getattr(options, "add_contracts", None)
    proto_file = getattr(options, "protocol_file", None)
    has_protocol_change = any((
        proto_file is not None,
        bool(add_contracts),
        dev_cap is not None,
        usd_cap is not None,
        prefetch_depth is not None,
    ))
    has_plan = options.plan is not None
    if not has_protocol_change and not has_plan:
        raise ValueError(
            "Specify at least one amendment: --device-hours-cap, --usd-cap, --prefetch-depth, "
            "--add-contract, --protocol-file, or --plan"
        )
    if dev_cap is not None and (not isfinite(dev_cap) or dev_cap < 0):
        raise ValueError("--device-hours-cap must be a finite nonnegative number")
    if usd_cap is not None and (not isfinite(usd_cap) or usd_cap < 0):
        raise ValueError("--usd-cap must be a finite nonnegative number")
    if prefetch_depth is not None and int(prefetch_depth) < 0:
        raise ValueError("--prefetch-depth must be a nonnegative integer (>= 0)")

    snapshot, study, revision = _study_context(client, options.study_id)
    from looplab.clients import http_server

    full = getattr(options, "detail", "summary") == "full"
    limit = getattr(http_server, "MAX_COMMAND_BYTES", 1024 * 1024)
    if options.expected_rev is not None and options.expected_rev != study["protocol_rev"]:
        raise ValueError("The study has changed since review")

    cfg_warnings: list[str] = []
    new_protocol: dict[str, Any] | None = None
    old_protocol: dict[str, Any] | None = None
    diff: list[dict[str, Any]] = []
    if has_protocol_change:
        allowed = {item.name for item in fields(ProtocolSpec)}
        current = {key: revision[key] for key in allowed if key in revision}
        for key in ("device_hours_cap", "usd_cap"):
            current[key] = revision.get("budget", {}).get(key)
        old_protocol = to_wire(decode_value(ProtocolSpec, current))
        merged_proto: dict[str, Any] = dict(old_protocol)
        if proto_file is not None:
            with secure_regular(proto_file) as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Protocol file exceeds the command byte limit")
            update = json_object(raw)
            if not update or set(update) - allowed:
                raise ValueError("Protocol file must contain only ProtocolSpec fields")
            merged_proto.update(update)
        if add_contracts:
            ws = _resolve_effective_workspace(
                getattr(options, "workspace", None), client, require_safe_root=False, strict=True,
            )
            cfg = discover_project_config(ws)
            cfg_warnings = list(cfg.warnings)
            discovered = {item.contract.eval_contract_id: to_wire(item.contract) for item in cfg.evaluators}
            existing_contracts = list(merged_proto.get("eval_contracts") or ())
            by_cid = {row["eval_contract_id"]: idx for idx, row in enumerate(existing_contracts)}
            for cid in add_contracts:
                if cid not in discovered:
                    raise ValueError(f"Contract {cid!r} not found in {ws / '.looplab' / 'evaluators.yaml'}")
                if cid in by_cid:
                    existing_contracts[by_cid[cid]] = discovered[cid]
                else:
                    by_cid[cid] = len(existing_contracts)
                    existing_contracts.append(discovered[cid])
            merged_proto["eval_contracts"] = existing_contracts
        if dev_cap is not None:
            merged_proto["device_hours_cap"] = float(dev_cap)
        if usd_cap is not None:
            merged_proto["usd_cap"] = float(usd_cap)
        if prefetch_depth is not None:
            merged_proto["prefetch_depth"] = int(prefetch_depth)

        new_protocol = to_wire(decode_value(ProtocolSpec, merged_proto))
        if new_protocol.get("prefetch_depth") is not None and int(new_protocol["prefetch_depth"]) < 0:
            raise ValueError("--prefetch-depth must be a nonnegative integer (>= 0)")
        experiment_strategy_defaults(
            new_protocol.get("experiment_strategy", {}),
            {row["eval_contract_id"] for row in new_protocol["eval_contracts"]},
        )
        committed_hours, committed_usd = _study_committed_budget(snapshot, options.study_id)
        if (
            new_protocol.get("device_hours_cap") is not None
            and new_protocol.get("device_hours_cap") != old_protocol.get("device_hours_cap")
            and float(new_protocol["device_hours_cap"]) + 1e-9 < committed_hours
        ):
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED,
                f"Cannot set device_hours_cap ({float(new_protocol['device_hours_cap']):.2f}h) below already "
                f"spent + reserved ({committed_hours:.2f}h)",
                guard_id="device_hours_cap",
            )
        if (
            new_protocol.get("usd_cap") is not None
            and new_protocol.get("usd_cap") != old_protocol.get("usd_cap")
            and float(new_protocol["usd_cap"]) + 1e-9 < committed_usd
        ):
            raise ProtocolError(
                ErrorCode.ADMISSION_REFUSED,
                f"Cannot set usd_cap ({float(new_protocol['usd_cap']):.2f}) below already "
                f"spent + reserved ({committed_usd:.2f})",
                guard_id="usd_cap",
            )
        diff = [
            {"field": key, "before": old_protocol.get(key), "after": new_protocol.get(key)}
            for key in sorted(set(old_protocol) | set(new_protocol))
            if old_protocol.get(key) != new_protocol.get(key)
        ]

    resolved_plan: dict[str, Any] | None = None
    default_reasons: list[str] = []
    if add_contracts:
        default_reasons.append(f"Add/update contracts: {', '.join(add_contracts)}")
    if dev_cap is not None:
        default_reasons.append(f"Set device_hours_cap={float(dev_cap):g}h")
    if usd_cap is not None:
        default_reasons.append(f"Set usd_cap={float(usd_cap):g}")
    if prefetch_depth is not None:
        default_reasons.append(f"Set prefetch_depth={int(prefetch_depth)}")
    if proto_file is not None:
        default_reasons.append("Protocol file amendment")

    if has_plan:
        reason = (options.reason or "").strip() or (
            "; ".join(default_reasons) if default_reasons else ("Plan preview" if options.preview else "")
        )
        if not options.plan or not reason:
            raise ValueError("Plan changes require a nonempty --plan and --reason (or --preview)")
        resolved_plan = _resolve_plan_prefixes(options.plan, snapshot, options.study_id)
        _validate_plan_preview(resolved_plan, reason, snapshot, study, revision)
    else:
        reason = (options.reason or "").strip() or "; ".join(default_reasons) or "Protocol amendment"

    payload: dict[str, Any] = {"reason": reason}
    if new_protocol is not None:
        payload["protocol"] = new_protocol
    if resolved_plan is not None:
        payload["plan"] = resolved_plan
    request: dict[str, Any] = {
        "kind": "amend",
        "study_id": options.study_id,
        **_fences(study),
        "payload": payload,
    }
    prefix = "amend-contract-" if (add_contracts and not has_plan and proto_file is None) else "amend-"
    request["idempotency_key"] = options.idempotency_key or (prefix + content_digest(request))
    if len(canonical_json(request)) > limit:
        raise ValueError("Amendment exceeds the command byte limit")

    if options.preview:
        preview_body: dict[str, Any] = {
            "preview": True,
            "validated": True,
            "study_id": options.study_id,
            "protocol_rev": study["protocol_rev"],
            **request,
        }
        if new_protocol is not None:
            preview_body["changed"] = bool(diff or has_plan)
            preview_body["diff"] = diff
            preview_body["protocol"] = new_protocol
        if cfg_warnings:
            preview_body["warnings"] = cfg_warnings
        return Reply(200, preview_body)
    if new_protocol is not None and not has_plan and not add_contracts and not diff:
        return Reply(200, {
            "study_id": options.study_id,
            "protocol_rev": study["protocol_rev"],
            "preview": False,
            "changed": False,
            "diff": [],
            "protocol": new_protocol,
        })
    reply = _compact_amend_reply(client.invoke("submit", request), full=full)
    if cfg_warnings and isinstance(reply.body, dict):
        reply.body["warnings"] = cfg_warnings
    return reply


def _resolve_attempt_id(ref: str, rows: Mapping[str, Mapping], study_id: str | None = None) -> str:
    if ref in rows:
        if study_id is not None and rows[ref].get("study_id") != study_id:
            raise ValueError(f"Attempt {ref!r} belongs to another study; inspect ll lineage --study {study_id}")
        return ref
    if len(ref) >= 8:
        matches = [
            aid for aid, row in rows.items()
            if (study_id is None or row.get("study_id") == study_id)
            and (aid.startswith(ref) or aid.removeprefix("observed-").startswith(ref))
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous attempt prefix {ref!r} matches {len(matches)} attempts; pass more characters"
            )
    raise ValueError(
        f"Unknown or inaccessible attempt {ref!r}; run 'll lineage --study <ID>' to list valid attempt IDs"
    )


def _resolve_attempt_flexible(
    ref: str, snapshot: Mapping[str, Any], study_id: str | None = None,
) -> str:
    """Resolve an attempt by exact attempt_id, arm_name, or unique >=6-char prefix."""
    rows = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
    if ref in rows:
        if study_id is not None and rows[ref].get("study_id") != study_id:
            raise ValueError(f"Attempt {ref!r} belongs to another study; inspect ll lineage --study {study_id}")
        return ref
    exp_arms = {
        str(e["experiment_id"]): str(e.get("arm_name") or "")
        for e in snapshot.get("experiments", ())
        if isinstance(e, Mapping) and e.get("experiment_id")
    }
    candidates = [
        r for r in rows.values()
        if study_id is None or r.get("study_id") == study_id
    ]
    arm_matches = [
        str(r["attempt_id"]) for r in candidates
        if r.get("arm_name") == ref or exp_arms.get(str(r.get("experiment_id") or "")) == ref
    ]
    if len(arm_matches) == 1:
        return arm_matches[0]
    if len(arm_matches) > 1:
        non_eval = [aid for aid in arm_matches if rows[aid].get("attempt_kind") != "eval"]
        pool = non_eval or arm_matches
        if len(pool) == 1:
            return pool[0]
        distinct_exps = {rows[aid].get("experiment_id") for aid in pool}
        if len(distinct_exps) == 1:
            return max(pool, key=lambda aid: (int(rows[aid].get("attempt_no", 1)), aid))
        raise ValueError(
            f"Ambiguous arm name {ref!r} matches {len(pool)} attempts across experiments; "
            "pass --study <ID> or an attempt ID prefix"
        )
    if len(ref) >= 6:
        pref_matches = [
            str(r["attempt_id"]) for r in candidates
            if str(r["attempt_id"]).startswith(ref)
            or str(r["attempt_id"]).removeprefix("observed-").startswith(ref)
        ]
        if len(pref_matches) == 1:
            return pref_matches[0]
        if len(pref_matches) > 1:
            raise ValueError(
                f"Ambiguous attempt prefix {ref!r} matches {len(pref_matches)} attempts; pass more characters"
            )
    raise ValueError(
        f"Unknown or inaccessible attempt {ref!r}; run 'll lineage --study <ID>' to list valid attempt IDs"
    )


def _branch_context(client, study_id, attempt_id=None, metadata=None):
    snapshot = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    rows = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
    if attempt_id is not None:
        resolved_attempt = _resolve_attempt_id(attempt_id, rows, study_id)
        study_id = rows[resolved_attempt]["study_id"]
    else:
        resolved_attempt = None
    study = next((s for s in snapshot.get("studies", ()) if s["study_id"] == study_id), None)
    if study is None:
        raise ValueError("A current study is required; run 'll status' or 'll start'")
    if metadata:
        for field in ("parent_attempt_ids", "compared_to"):
            if field not in metadata:
                continue
            resolved_refs = []
            for ref in metadata[field]:
                try:
                    target_ref = _resolve_attempt_id(ref, rows, study_id)
                except ValueError as exc:
                    raise ValueError(
                        f"Branch references must identify existing attempts in study {study_id!r} ({exc})"
                    ) from None
                if target_ref == resolved_attempt:
                    raise ValueError("Branch references must identify existing attempts in this study")
                resolved_refs.append(target_ref)
            if len(set(resolved_refs)) != len(resolved_refs):
                raise ValueError("Parent attempt IDs must be distinct and nonempty")
            metadata[field] = resolved_refs
    return snapshot, study, rows


def _prepare_branch(client: LoopLabClient, arguments: dict, metadata: dict) -> dict:
    if not metadata:
        return arguments
    if arguments.get("kind") not in {"experiment", "adopt", "eval", "card"}:
        raise ValueError("Branch flags require an attempt or card submission")
    payload = dict(arguments.get("payload") or {})
    metadata = {k: list(v) if isinstance(v, list) else v for k, v in metadata.items()}
    snapshot, study, rows = _branch_context(client, arguments.get("study_id"), None, metadata)
    parents = metadata.get("parent_attempt_ids", [])
    if payload.get("attempt_id") in (*parents, *metadata.get("compared_to", ())):
        raise ValueError("An attempt cannot depend on itself")
    if arguments["kind"] == "eval":
        if metadata.get("hypothesis_id") or metadata.get("compared_to"):
            raise ValueError("An evaluation inherits its design and control")
        if parents and parents != [payload.get("parent_attempt_id")]:
            raise ValueError("An evaluation requires its one frozen parent")
        return arguments
    if arguments["kind"] == "card":
        if metadata.get("compared_to"):
            raise ValueError("The control belongs to the experiment")
        dependencies = dict(payload.get("depends_on") or {})
        if parents:
            if dependencies.get("parent_attempt_ids") not in (None, parents):
                raise ValueError("Explicit card parents differ from --from")
            dependencies["parent_attempt_ids"] = parents
        payload["depends_on"] = dependencies
        if metadata.get("hypothesis_id"):
            if payload.get("hypothesis_id") not in (None, metadata["hypothesis_id"]):
                raise ValueError("Conflicting card hypothesis")
            payload["hypothesis_id"] = metadata["hypothesis_id"]
        return {**arguments, "payload": payload}
    if parents:
        if "parent_attempt_ids" in payload and list(payload["parent_attempt_ids"]) != parents:
            raise ValueError("Explicit parents differ from --from")
        payload["parent_attempt_ids"] = parents
    if metadata.get("compared_to"):
        control = rows[metadata["compared_to"][0]]["experiment_id"]
        if payload.get("control_exp_id") not in (None, control):
            raise ValueError("Explicit control differs from --vs")
        payload["control_exp_id"] = control
    if hypothesis := metadata.get("hypothesis_id"):
        existing = {
            row.get("card_id") for row in snapshot.get("experiments", ())
            if row.get("experiment_id") == payload.get("experiment_id")
        }
        cards = [
            row for row in snapshot.get("cards", ())
            if row.get("study_id") == study["study_id"] and row.get("hypothesis_id") == hypothesis
            and (row.get("state") == "PREPARED" or row.get("card_id") in existing)
            and payload.get("card_id") in (None, row.get("card_id"))
        ]
        if len(cards) != 1:
            raise ValueError("--hyp must identify one prepared card in this study")
        payload["card_id"] = cards[0]["card_id"]
    return {**arguments, "payload": payload}


def _submit_with_branch(client: LoopLabClient, arguments: dict, options: argparse.Namespace) -> Reply:
    return client.invoke("submit", _prepare_branch(client, arguments, _branch_options(options)))


def _load_gate_spec_arg(
    gate_ref: str | None,
    *,
    workspace: Path | None = None,
    client: LoopLabClient | None = None,
) -> dict[str, Any]:
    """Resolve a gate specification from .looplab/gates.yaml (or default_gate), @path, or inline JSON/YAML."""
    from looplab.core.policy import validate_gate_spec
    from looplab.runtime.project_config import load_project_default_gate_id, load_project_gates

    ws = _resolve_effective_workspace(workspace, client, require_safe_root=False)
    token = str(gate_ref or "").strip()
    if not token:
        default_gid = load_project_default_gate_id(ws)
        if not default_gid:
            raise ValueError(
                "--gate requires a gate ID, @file, or JSON/YAML object "
                "(or configure default_gate in .looplab/gates.yaml)"
            )
        token = default_gid
    if not token.startswith(("@", "{")):
        discovered = load_project_gates(ws)
        if token in discovered:
            return dict(discovered[token])
        cand_path = Path(token)
        if cand_path.is_file():
            loaded = _load_spec_input("@" + str(cand_path))
            if not isinstance(loaded, Mapping):
                raise ValueError("Gate file must contain a mapping")
            validate_gate_spec(loaded)
            return dict(loaded)
        raise ValueError(
            f"Gate {token!r} not found in .looplab/gates.yaml (discovered: {sorted(discovered)})"
        )
    loaded_inline = _load_spec_input(token)
    if not isinstance(loaded_inline, Mapping):
        raise ValueError("Gate specification must be a JSON/YAML mapping")
    validate_gate_spec(loaded_inline)
    return dict(loaded_inline)


def verdict_evaluate_cmd(
    client: LoopLabClient,
    *,
    attempt_ref: str,
    gate_ref: str | None,
    study_id: str | None = None,
    vs: str | None = None,
    workspace: Path | None = None,
    record: bool = False,
    on_fail: str = "INCONCLUSIVE",
    summary: str | None = None,
    state_dir: Path | None = None,
) -> Reply:
    """Evaluate a multi-metric gate spec against an attempt (PASS/FAIL/MISSING) and optionally record verdict."""
    from hashlib import sha256

    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.clients.http_server import evaluate_verdict_on_service
    from looplab.runtime.compare import compare_attempts

    gate_spec = _load_gate_spec_arg(gate_ref, workspace=workspace, client=client)
    if getattr(client, "_service", None) is not None:
        actor = getattr(client, "_access", None) or AccessContext("local-owner", "local", "local-cli", "owner")
        return evaluate_verdict_on_service(
            client._service,
            actor,
            attempt_ref=attempt_ref,
            gate_spec=gate_spec,
            study_id=study_id,
            vs=vs,
            record=record,
            on_fail=on_fail,
            summary=summary,
        )
    if client.http is not None:
        http_payload: dict[str, Any] = {
            "attempt_ref": attempt_ref,
            "gate_spec": gate_spec,
            "record": bool(record),
            "on_fail": str(on_fail),
        }
        if study_id is not None:
            http_payload["study_id"] = study_id
        if vs is not None:
            http_payload["vs"] = vs
        if summary is not None:
            http_payload["summary"] = summary
        http_rep = client.http.request("POST", "/api/verdict/evaluate", http_payload)
        err_obj = http_rep.body.get("error") if isinstance(http_rep.body, Mapping) else None
        if http_rep.status != 404 or isinstance(err_obj, Mapping):
            return http_rep

    need_full = (vs is not None and ":" in vs) or (":" in attempt_ref) or study_id is None
    snap = client.status(detail="full") if need_full else client.status(study_id=study_id, detail="full")
    comp = compare_attempts(
        snap, [attempt_ref], anchor_ref=vs, default_study_id=study_id, gate_spec=gate_spec,
    )
    rows = comp.get("rows") or ()
    if not rows:
        raise ValueError(f"Attempt {attempt_ref!r} not found for gate evaluation")
    target_row = rows[0]
    resolved_aid = str(target_row["attempt_id"])
    resolved_study = str(target_row["study_id"])
    gate_eval = dict(target_row["gate_evaluation"])
    status = str(gate_eval["status"])

    out_body: dict[str, Any] = {
        "schema": "looplab.gate_receipt/v1",
        "study_id": resolved_study,
        "attempt_id": resolved_aid,
        "arm_name": target_row.get("arm_name"),
        "anchor": comp.get("anchor"),
        "gate_evaluation": gate_eval,
        "comparability_warnings": comp.get("comparability_warnings", []),
        "recorded_verdict": False,
    }
    if not record:
        return Reply(200, out_body)

    if status == "MISSING":
        return Reply(422, {
            **out_body,
            "error": {
                "code": "ADMISSION_REFUSED",
                "message": (
                    f"Gate {gate_eval.get('gate_id')!r} evaluated to MISSING on {resolved_aid!r}; "
                    "run missing evaluation contract(s) before recording a scientific verdict."
                ),
                "retryable": False,
            },
        })

    raw_receipt = canonical_json({
        "schema": "looplab.gate_receipt/v1",
        "study_id": resolved_study,
        "attempt_id": resolved_aid,
        "gate_evaluation": gate_eval,
    })
    receipt_sha = sha256(raw_receipt).hexdigest()
    artifacts = _resolve_cas_store(client, state_dir)
    ns = str(snap.get("namespace_id") or "local")
    access = getattr(client, "_access", None) or AccessContext("local-owner", ns, "local-cli", "owner")
    artifacts.put(
        BlobPut(media_type="application/json", size_bytes=len(raw_receipt), expected_sha256=receipt_sha),
        (raw_receipt,),
        access,
    )
    del LocalCASArtifactStore

    full_study_snap, study_obj, _ = _study_context(client, resolved_study)
    att_obj = next((a for a in full_study_snap.get("attempts", ()) if a["attempt_id"] == resolved_aid), None)
    if att_obj is None:
        raise ValueError(f"Attempt {resolved_aid!r} is unavailable in study {resolved_study!r}")

    art_req = {
        "study_id": resolved_study,
        "kind": "artifact",
        **_fences(study_obj),
        "idempotency_key": f"gate-art-{resolved_study}-{resolved_aid}-{receipt_sha[:16]}",
        "payload": {
            "artifact": {"sha256": receipt_sha},
            "fact_ref": receipt_sha,
        },
    }
    art_rep = client.invoke("submit", art_req)
    if art_rep.status >= 400:
        return art_rep

    raw_decision = "GO" if status == "PASS" else str(on_fail).upper()
    sci_decision = "INCONCLUSIVE" if raw_decision == "PIVOT" else raw_decision
    ev_refs = list(dict.fromkeys([*(att_obj.get("evidence_refs") or ()), receipt_sha]))
    layer_b_total = int(gate_eval.get("layer_b_total") or 0)
    layer_suffix = (
        f"Layer A: {gate_eval.get('layer_a_passed', 0)}/{gate_eval.get('layer_a_total', 0)}, "
        f"Layer B: {gate_eval.get('layer_b_passed', 0)}/{layer_b_total}; "
        if layer_b_total > 0
        else ""
    )
    auto_summary = summary or (
        f"Gate {gate_eval.get('gate_id')} {status} "
        f"({layer_suffix}pass={gate_eval.get('passed_count')}, fail={gate_eval.get('failed_count')})"
    )
    v_payload: dict[str, Any] = {
        "attempt_id": resolved_aid,
        "scientific_assessment": sci_decision,
        "implementation_assessment": "CLEAN",
        "summary": auto_summary,
        "evidence_refs": ev_refs,
    }
    if raw_decision == "PIVOT":
        v_payload["tactical_decision"] = "PIVOT"
    v_req = {
        "study_id": resolved_study,
        "kind": "verdict",
        **_fences(study_obj),
        "payload": v_payload,
    }
    v_req["idempotency_key"] = "verdict-gate-" + content_digest(v_req)
    v_rep = client.invoke("submit", v_req)
    if v_rep.status >= 400:
        return v_rep
    out_body["recorded_verdict"] = True
    out_body["decision"] = raw_decision
    out_body["gate_receipt_ref"] = receipt_sha
    out_body["verdict_response"] = v_rep.body
    return Reply(200, out_body)


def verdict_evaluate_all_pending_cmd(
    client: LoopLabClient,
    *,
    gate_ref: str | None = None,
    study_id: str | None = None,
    vs: str | None = None,
    workspace: Path | None = None,
    record: bool = False,
    on_fail: str = "INCONCLUSIVE",
    summary: str | None = None,
    state_dir: Path | None = None,
) -> Reply:
    """Batch-evaluate (and optionally record verdicts for) all settled VALID_OBSERVED/VALID_PROTECTED PENDING runs."""
    eff_ws = _resolve_effective_workspace(workspace, client, require_safe_root=False)
    gate_spec = _load_gate_spec_arg(gate_ref, workspace=eff_ws, client=client)
    resolved_gate_id = str(gate_spec.get("gate_id") or gate_ref or "default")
    eff_gate_arg = gate_ref if (gate_ref and str(gate_ref).strip()) else resolved_gate_id

    snap = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    candidates = [
        row for row in (snap.get("attempts") or ())
        if isinstance(row, Mapping)
        and row.get("attempt_kind") != "eval"
        and row.get("state") in {"SUCCEEDED", "REUSED"}
        and row.get("measurement_validity") in {"VALID_OBSERVED", "VALID_PROTECTED"}
        and row.get("scientific_assessment") == "PENDING"
        and row.get("attempt_id")
    ]
    results: list[dict[str, Any]] = []
    skipped_missing: list[str] = []
    errors: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    missing_count = 0
    recorded_count = 0

    for att in candidates:
        aid = str(att["attempt_id"])
        sid = str(att.get("study_id") or study_id or "")
        rep = verdict_evaluate_cmd(
            client,
            attempt_ref=aid,
            gate_ref=eff_gate_arg,
            study_id=sid or None,
            vs=vs,
            workspace=eff_ws,
            record=record,
            on_fail=on_fail,
            summary=summary,
            state_dir=state_dir,
        )
        r_body = rep.body if isinstance(rep.body, Mapping) else {}
        ge = r_body.get("gate_evaluation") if isinstance(r_body.get("gate_evaluation"), Mapping) else {}
        g_status = str(ge.get("status") or ("ERROR" if rep.status >= 400 else "UNKNOWN"))
        if g_status == "PASS":
            passed_count += 1
        elif g_status == "FAIL":
            failed_count += 1
        elif g_status == "MISSING":
            missing_count += 1
            skipped_missing.append(aid)
        if r_body.get("recorded_verdict") is True:
            recorded_count += 1
        if rep.status >= 400 and g_status != "MISSING":
            err_msg = (
                (r_body.get("error") or {}).get("message")
                if isinstance(r_body.get("error"), Mapping)
                else str(r_body)
            )
            errors.append({"attempt_id": aid, "study_id": sid, "http_status": rep.status, "message": err_msg})
        results.append({
            "study_id": sid,
            "attempt_id": aid,
            "arm_name": r_body.get("arm_name") or att.get("arm_name"),
            "gate_status": g_status,
            "passed_count": ge.get("passed_count", 0),
            "failed_count": ge.get("failed_count", 0),
            "missing_count": ge.get("missing_count", 0),
            "layer_a_passed": ge.get("layer_a_passed", 0),
            "layer_a_total": ge.get("layer_a_total", 0),
            "layer_b_passed": ge.get("layer_b_passed", 0),
            "layer_b_failed": ge.get("layer_b_failed", 0),
            "layer_b_missing": ge.get("layer_b_missing", 0),
            "layer_b_total": ge.get("layer_b_total", 0),
            "recorded_verdict": bool(r_body.get("recorded_verdict")),
            "decision": r_body.get("decision"),
            "gate_receipt_ref": r_body.get("gate_receipt_ref"),
        })

    batch_body: dict[str, Any] = {
        "schema": "looplab.gate_batch_receipt/v1",
        "gate_id": resolved_gate_id,
        "study_id": study_id,
        "record": bool(record),
        "on_fail": str(on_fail),
        "total_pending": len(candidates),
        "evaluated_count": len(results),
        "recorded_count": recorded_count,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "missing_count": missing_count,
        "skipped_missing": skipped_missing,
        "errors": errors,
        "results": results,
    }
    return Reply(422 if errors else 200, batch_body)


def _verdict(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from looplab.protocol.commands import VerdictPayload, decode_value

    all_pending = bool(getattr(options, "all_pending", False))
    sdir = getattr(options, "state_dir", None) or getattr(options, "global_state_dir", None)
    if all_pending or options.attempt_id == "evaluate" or getattr(options, "gate", None):
        if all_pending:
            if options.attempt_id not in {None, "evaluate"} or options.eval_target is not None:
                raise ValueError("Do not combine --all-pending with a single <attempt_id> target")
            return verdict_evaluate_all_pending_cmd(
                client,
                gate_ref=getattr(options, "gate", None),
                study_id=options.study_id,
                vs=getattr(options, "vs_anchor", None),
                workspace=getattr(options, "workspace", None),
                record=bool(getattr(options, "record", False)),
                on_fail=str(getattr(options, "on_fail", "INCONCLUSIVE")),
                summary=options.summary,
                state_dir=sdir,
            )
        target_ref = options.eval_target if options.attempt_id == "evaluate" else options.attempt_id
        if not target_ref:
            raise ValueError(
                "Usage: ll verdict evaluate (<attempt_id> | --all-pending) [--gate <gate_id|@file>] [--record]"
            )
        return verdict_evaluate_cmd(
            client,
            attempt_ref=target_ref,
            gate_ref=getattr(options, "gate", None),
            study_id=options.study_id,
            vs=getattr(options, "vs_anchor", None),
            workspace=getattr(options, "workspace", None),
            record=bool(getattr(options, "record", False)),
            on_fail=str(getattr(options, "on_fail", "INCONCLUSIVE")),
            summary=options.summary,
            state_dir=sdir,
        )

    if not options.attempt_id:
        raise ValueError("Provide an <attempt_id>, or use 'll verdict evaluate --all-pending [--record]'")

    if not options.decision or not options.impl or not options.summary:
        raise ValueError("ll verdict requires --decision, --impl, and --summary (or use 'll verdict evaluate --gate')")

    snapshot, study, rows = _branch_context(client, options.study_id, options.attempt_id)
    resolved_id = _resolve_attempt_id(options.attempt_id, rows, study["study_id"])
    attempt = rows[resolved_id]
    decision = "INCONCLUSIVE" if options.decision == "PIVOT" else options.decision
    if options.scope == "implementation" and decision == "KILL":
        raise ValueError("Use INCONCLUSIVE (or --decision PIVOT) for an implementation defect")
    if options.decision == "PIVOT" and options.scope == "hypothesis":
        raise ValueError("A tactical pivot does not refute a hypothesis")
    if decision in {"GO", "KILL"} and options.impl != "CLEAN":
        raise ValueError(
            f"--decision {options.decision} requires --impl CLEAN; to record an implementation failure "
            f"without poisoning the hypothesis kill-list, pass --decision PIVOT (or INCONCLUSIVE) --impl {options.impl}"
        )
    state = attempt.get("state")
    validity = attempt.get("measurement_validity")
    tier = attempt.get("inferential_tier", "EXPLORATORY")
    failed_states = {"FAILED", "CRASHED", "CANCELLED"}
    if state in failed_states:
        if decision != "INCONCLUSIVE" or options.impl == "CLEAN":
            raise ValueError(
                f"Attempt {resolved_id!r} ended in state={state!r}; record an implementation verdict with "
                "--decision PIVOT (or INCONCLUSIVE) and --impl DEFECTIVE_IMPL (or INERT_PATH / LEAKAGE_DETECTED)"
            )
    elif state not in {"SUCCEEDED", "REUSED"}:
        raise ValueError(
            f"A verdict requires a settled attempt (attempt {resolved_id!r} has state={state!r})"
        )
    eligible_validity = (
        state in failed_states and bool(attempt.get("evidence_refs"))
        or validity in {"VALID_OBSERVED", "VALID_PROTECTED"}
        or (
            tier == "EXPLORATORY"
            and (validity == "UNVERIFIED_SELF_REPORTED" or bool(attempt.get("evidence_refs")))
        )
    )
    if not eligible_validity:
        raise ValueError(
            f"A verdict requires a settled measured attempt (attempt {resolved_id!r} has "
            f"tier={tier!r}, measurement_validity={validity!r})"
        )
    att_refs = set(attempt.get("evidence_refs", ()))
    study_refs = set((snapshot.get("study_fact_refs") or {}).get(study["study_id"], ())) | set(
        snapshot.get("fact_refs") or ()
    )
    if options.evidence:
        evidence = list(dict.fromkeys(options.evidence))
        if not (set(evidence) & att_refs):
            evidence = [*attempt.get("evidence_refs", ()), *evidence]
            evidence = list(dict.fromkeys(evidence))
    else:
        evidence = list(attempt.get("evidence_refs", ()))
    if not evidence or not (set(evidence) & att_refs) or not set(evidence) <= (att_refs | study_refs):
        raise ValueError("Supply verified evidence belonging to this attempt")
    payload: dict[str, Any] = {
        "attempt_id": resolved_id, "scientific_assessment": decision,
        "implementation_assessment": options.impl, "summary": options.summary,
        "evidence_refs": evidence,
    }
    if options.decision == "PIVOT":
        payload["tactical_decision"] = "PIVOT"
    decode_value(VerdictPayload, payload)
    request = {
        "study_id": study["study_id"], "kind": "verdict", **_fences(study), "payload": payload,
    }
    request["idempotency_key"] = "verdict-" + content_digest(request)
    return client.invoke("submit", request)


def _cancel(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    if not isfinite(options.wait_timeout_s) or options.wait_timeout_s < 0:
        raise ValueError("--wait-timeout-s must be nonnegative")
    pos_target = getattr(options, "target", None)
    att_flag = getattr(options, "attempt_flag", None)
    stg_flag = getattr(options, "stage_flag", None)
    if pos_target and att_flag and pos_target != att_flag:
        raise ValueError("Specify either positional <target> or --attempt, not conflicting values")
    if not pos_target and not att_flag and not stg_flag:
        raise ValueError(
            "Specify a cancellation target: 'll cancel <attempt_id>', "
            "'ll cancel --attempt <attempt_id>', or 'll cancel --stage <invocation_key>'"
        )
    raw_attempt_ref = att_flag or pos_target
    reason = (options.reason or "").strip() or "Operator requested cancellation"
    terminal_attempts = {"SUCCEEDED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED", "TIMED_OUT"}
    terminal_stages = {"SUCCEEDED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED", "TIMED_OUT", "SKIPPED", "REUSED"}
    submitted: Reply | None = None
    study_id = options.study_id or ""
    attempt_id = ""
    resolved_inv_key = ""
    attempt_row: Mapping[str, Any] = {}
    is_stage_target = False
    for attempt_try in range(4):
        snapshot = client.status(study_id=options.study_id, detail="full") if options.study_id else (
            client.status(detail="full")
        )
        attempts = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
        stages_by_inv = {s["invocation_key"]: s for s in snapshot.get("stages", ())}
        if stg_flag and stg_flag in stages_by_inv:
            resolved_inv_key = stg_flag
            is_stage_target = True
        elif pos_target and not att_flag and not stg_flag and pos_target in stages_by_inv:
            resolved_inv_key = pos_target
            is_stage_target = True
        elif stg_flag and raw_attempt_ref:
            attempt_id = _resolve_attempt_flexible(raw_attempt_ref, snapshot, options.study_id)
            matching_stages = [
                s for s in snapshot.get("stages", ())
                if s.get("attempt_id") == attempt_id and s.get("stage_id") == stg_flag
            ]
            if not matching_stages:
                raise ValueError(f"Unknown stage {stg_flag!r} on attempt {attempt_id!r}")
            chosen_stg = max(matching_stages, key=lambda s: int(s.get("run_no", 1)))
            resolved_inv_key = str(chosen_stg["invocation_key"])
            is_stage_target = True
        elif stg_flag and not raw_attempt_ref:
            raise ValueError(f"Unknown stage invocation_key {stg_flag!r} (pass --attempt <id> --stage <stage_id>)")
        else:
            is_stage_target = False

        if is_stage_target:
            stage_row = stages_by_inv[resolved_inv_key]
            attempt_id = stage_row["attempt_id"]
            attempt_row = attempts[attempt_id]
            study_id = options.study_id or attempt_row["study_id"]
            if stage_row["state"] in terminal_stages:
                return Reply(200, {
                    "study_id": study_id, "attempt_id": attempt_id, "invocation_key": resolved_inv_key,
                    "state": stage_row["state"], "already_terminal": True,
                })
            plan: dict[str, Any] = {"stages": {resolved_inv_key: {"action": "cancel"}}}
        else:
            if not raw_attempt_ref:
                raise ValueError("Specify a cancellation target attempt ID")
            attempt_id = _resolve_attempt_flexible(raw_attempt_ref, snapshot, options.study_id)
            attempt_row = attempts[attempt_id]
            study_id = attempt_row["study_id"]
            if attempt_row["state"] in terminal_attempts:
                return Reply(200, {
                    "study_id": study_id, "attempt_id": attempt_id,
                    "state": attempt_row["state"], "already_terminal": True,
                })
            plan = {"attempts": {attempt_id: {"action": "cancel", "reason": reason}}}
        study = next((s for s in snapshot.get("studies", ()) if s["study_id"] == study_id), None)
        if study is None:
            raise ValueError(f"Study {study_id!r} is unavailable")
        request = {
            "kind": "amend",
            "study_id": study_id,
            **_fences(study),
            "payload": {"reason": reason, "plan": plan},
        }
        request["idempotency_key"] = "cancel-" + content_digest((request, study.get("protocol_rev")))
        submitted = client.invoke("submit", request)
        if submitted.status < 400:
            break
        err_detail = submitted.body.get("error") if isinstance(submitted.body.get("error"), Mapping) else submitted.body
        if submitted.status == 409 and err_detail.get("code") == "PROTOCOL_REV_CONFLICT" and attempt_try < 3:
            continue
        return submitted
    if submitted is not None and submitted.status >= 400:
        return submitted
    wait_target = resolved_inv_key if is_stage_target else attempt_id
    if not options.no_wait and options.wait_timeout_s > 0:
        deadline = monotonic() + options.wait_timeout_s
        client.invoke("wait", {"targets": [wait_target], "timeout_s": min(300.0, options.wait_timeout_s)})
        while monotonic() < deadline:
            snap_check, _, _ = _study_context(client, study_id)
            releasing = [
                s for s in snap_check.get("stages", ())
                if (s["invocation_key"] == resolved_inv_key if is_stage_target else s["attempt_id"] == attempt_id)
                and s.get("release_pending")
            ]
            if not releasing:
                break
            from time import sleep

            sleep(0.05)
    after, _, _ = _study_context(client, study_id)
    updated_attempt = next((a for a in after.get("attempts", ()) if a["attempt_id"] == attempt_id), attempt_row)
    raw_stages = [s for s in after.get("stages", ()) if s["attempt_id"] == attempt_id]
    updated_stages = {
        s["stage_id"]: {
            "state": s["state"],
            "cancel_requested": s.get("cancel_requested", False),
            "release_pending": s.get("release_pending", False),
        }
        for s in raw_stages
    }
    if not options.no_wait and options.wait_timeout_s > 0:
        if is_stage_target:
            target_stage = next((s for s in raw_stages if s["invocation_key"] == resolved_inv_key), None)
            settled_ok = bool(
                target_stage and target_stage["state"] in terminal_stages and not target_stage.get("release_pending")
            )
        else:
            settled_ok = (
                updated_attempt["state"] in terminal_attempts
                and not any(s.get("release_pending") for s in raw_stages)
            )
        if not settled_ok:
            return Reply(504, {
                "study_id": study_id,
                "attempt_id": attempt_id,
                "state": updated_attempt["state"],
                "stages": updated_stages,
                "timed_out": True,
                "error": {
                    "code": "EXECUTION_UNKNOWN",
                    "message": f"Target {wait_target} did not confirm termination within {options.wait_timeout_s}s",
                    "retryable": True,
                },
            })
    return Reply(200, {
        "study_id": study_id,
        "attempt_id": attempt_id,
        "state": updated_attempt["state"],
        "stages": updated_stages,
    })


def _lineage(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from looplab.runtime.lineage import annotate_graph, dag_layout, project_lineage

    if bool(options.affected_by) != bool(options.defect_stage):
        raise ValueError("Specify both --affected-by and --defect-stage")
    snapshot = client.status(study_id=options.study_id, detail="full") if options.study_id else (
        client.status(detail="full")
    )
    affected_by = options.affected_by
    if affected_by:
        attempts = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
        if affected_by not in attempts and not affected_by.startswith(("artifact:", "sha256:", "external:")):
            with suppress(ValueError):
                affected_by = _resolve_attempt_id(affected_by, attempts, options.study_id)
    graph = project_lineage(snapshot, study_id=options.study_id)
    result = dag_layout(annotate_graph(graph, affected_by, options.defect_stage))
    result["knowledge_available"] = True
    result["items"] = result["nodes"]
    result["next_cursor"] = None
    return Reply(200, result)


def _status_telemetry(client: LoopLabClient, reply: Reply) -> Reply:
    if reply.status >= 400 or not isinstance(reply.body, Mapping):
        return reply
    transport = getattr(client, "http", None)
    if transport is None:
        return Reply(reply.status, {
            **reply.body, "gpu_telemetry": {"status": "UNKNOWN", "devices": []},
        })
    try:
        sample = transport.request("GET", "/api/telemetry")
    except (OSError, ValueError, ProtocolError):
        sample = None
    telemetry = sample.body if sample and sample.status == 200 and isinstance(sample.body, Mapping) else {
        "status": "UNKNOWN", "devices": [],
    }
    return Reply(reply.status, {**reply.body, "gpu_telemetry": telemetry})


def _attach_error_hint(verb: str, reply: Reply, *, as_json: bool = False) -> Reply:
    if reply.status < 400 or not isinstance(reply.body, Mapping) or "hint" in reply.body:
        return reply
    if as_json and "key" in reply.body:
        return reply
    detail = reply.body.get("error") if isinstance(reply.body.get("error"), Mapping) else reply.body
    if not detail.get("code") and isinstance(reply.body.get("arms"), Mapping):
        for arm_rep in reply.body["arms"].values():
            if isinstance(arm_rep, Mapping) and isinstance(arm_rep.get("error"), Mapping):
                detail = arm_rep["error"]
                break
    msg = str(detail.get("message") or reply.body.get("detail") or "")
    hint: str | None = None
    if "No reply arrived from the control plane" in msg:
        url = os.getenv("LOOPLAB_URL")
        sock = os.getenv("LOOPLAB_SOCKET") or (None if url else str(_state_dir() / "control.sock"))
        if sock:
            state = "exists" if Path(sock).exists() else "missing"
            target_desc = f"unix socket {sock} ({state})"
        else:
            target_desc = f"URL {url}"
        hint = (
            f"Endpoint {target_desc} did not respond. Start a daemon with "
            f"'ll serve --state-dir {_state_dir()}' (or 'll ui ...') or export LOOPLAB_STATE_DIR / LOOPLAB_URL."
        )
    elif verb == "finish" and ("intent" in msg or "Missing required field" in msg):
        hint = (
            "Use 'll finish <STUDY_ID>' (defaults to --intent complete) or pass "
            "'--intent complete|abort --summary \"...\"' (or '--abort')."
        )
    elif verb == "pipeline" and (reply.status == 404 or "Not Found" in msg):
        hint = (
            "Pipeline routes (/api/pipeline) were not found on this pre-v2.7 daemon; "
            "upgrade/restart 'll serve' or use 'll status --detail full'."
        )
    elif any(phrase in msg for phrase in (
        "Study is unavailable",
        "The active study protocol is unavailable",
        "The study fence is unavailable",
        "A current study is required",
    )):
        hint = "Run 'll status' to list existing studies or 'll start --request ...' to create the study first."
    elif "Unknown or inaccessible attempt" in msg or "Branch references must identify" in msg:
        hint = "Run 'll lineage --study <STUDY_ID>' to list valid attempt IDs (unique >=8-char prefixes work)."
    elif "Attempt parents differ from the frozen card" in msg:
        hint = (
            "The prepared card bound by '--hyp' already pins different parent_attempt_ids; "
            "omit '--from' to inherit the card's parents, or prepare a new card with '--from <PARENT>'."
        )
    elif "Authority filesystem refused" in msg:
        hint = (
            "For disposable CPU/container runs pass '--volatile-demo', or set "
            "'LOOPLAB_ALLOW_OVERLAY_LOCAL=1' on container overlayfs."
        )
    elif "Unsupported snapshot entry" in msg:
        hint = (
            "The source directory contains sockets, FIFOs, or special files; "
            "cd into your project directory or pass '--workspace <PROJECT_DIR>'."
        )
    elif "has no eval_contracts" in msg or "at least one --contract" in msg:
        hint = (
            "Pass '--contract <id>' (or configure '.looplab/evaluators.yaml') when running 'll start', "
            "or add an evaluation contract via 'll amend'."
        )
    elif "cannot contain user argv" in msg or "trusted evaluator" in msg or "evaluator_ref" in msg:
        hint = (
            "Stages with role='score' must omit user 'argv' and reference a pinned evaluator in "
            "'.looplab/evaluators.yaml' (evaluator_ref: 'contract:<eval_contract_id>')."
        )
    elif "closure_sha256 mismatch" in msg:
        hint = (
            "An evaluator script in '.looplab/evaluators.yaml' changed after pinning; "
            "run 'll doctor --workspace <dir>' and verify or refresh its closure_sha256."
        )
    elif "Absolute path" in msg:
        hint = (
            "Use workspace-relative paths inside stage argv so stages read from the frozen snapshot "
            "instead of the mutable live workspace. Run 'll submit --recipe <file> --preview' to verify."
        )
    elif "Multi-arm recipe detected in --request" in msg:
        hint = "Use 'll submit --recipe <file> --preview' for multi-arm recipes instead of '--request'."
    elif "Unknown keys" in msg or "Unknown top-level recipe keys" in msg:
        hint = "Run 'll submit --recipe <file> --preview' to inspect schema validation errors before submitting."
    elif "Output receipt" in msg:
        hint = (
            "External artifact receipts must match schema 'looplab.output-receipt/v1', stay under 5 KiB, "
            "and contain output_name, bytes, 64-hex sha256, and local_uri or durable_uri."
        )
    elif detail.get("code") == "PROTOCOL_REV_CONFLICT":
        hint = "The study advanced to a newer protocol revision; run 'll status' to refresh fences and retry."
    elif (
        detail.get("code") == "BUDGET_EXCEEDED"
        or (
            detail.get("code") == "ADMISSION_REFUSED"
            and (
                detail.get("guard_id") in {"device_hours_cap", "usd_cap", "device_budget"}
                or "device_hours" in msg
                or "budget" in msg.lower()
            )
        )
    ):
        hint = (
            "Raise the study budget cap in-flight with "
            "'ll amend <STUDY_ID> --device-hours-cap <NEW_HOURS> --reason \"Raise cap\"' "
            "(or inspect active spend/reservations via 'll status <STUDY_ID> --detail full')."
        )
    elif reply.status in {401, 403} or detail.get("code") in {"UNAUTHENTICATED", "FORBIDDEN_CAPABILITY"}:
        hint = (
            "Export LOOPLAB_OWNER_TOKEN (or LOOPLAB_WORKER_TOKEN) when connecting over TCP/HTTP, "
            "or connect via local Unix socket '--socket <state_dir>/control.sock'."
        )
    if hint is None:
        return reply
    return Reply(reply.status, {**reply.body, "hint": hint})


def _print_reply(verb: str, reply: Reply, *, as_json: bool, out: TextIO, as_table: bool = False) -> int:
    reply = _attach_error_hint(verb, reply, as_json=as_json)
    result = reply.body
    if not as_json and reply.status < 400 and isinstance(result, Mapping) and "_rendered_text" in result:
        text = str(result["_rendered_text"])
        out.write(text if text.endswith("\n") else text + "\n")
        return 0
    if as_table and not as_json and reply.status < 400 and isinstance(result, Mapping) and verb != "lineage":
        from looplab.clients.tables import format_reply_table

        print(format_reply_table(verb, result), file=out)
        return 0
    if as_json:
        clean_res = (
            {k: v for k, v in result.items() if not str(k).startswith("_")}
            if isinstance(result, Mapping) else result
        )
        out.write(canonical_json(clean_res).decode())
    elif verb == "status" or reply.status >= 400:
        raw = canonical_json(result)
        print(raw.decode(), end="" if len(raw) == 2048 else "\n", file=out)
    elif verb == "lineage" and "nodes" in result:
        for summary in result.get("strategy_summaries", {}).values():
            print(
                summary["study_id"], "rev", summary.get("protocol_rev"), summary["mode"],
                "anchor", summary["anchor_attempt_id"] or "—",
                "spokes", summary["fanout"], "clean wins", summary["clean_wins_since_anchor"],
                "/", summary["min_clean_wins_to_stack"],
                "READY TO STACK" if summary["ready_for_stack"] else "", file=out,
            )
            gate = summary.get("runtime_gate", {})
            print(summary.get("reason", ""), "runtime", gate.get("git_head_sha", "—"),
                  "fidelity", gate.get("status", "UNBOUND"), gate.get("attempt_id", ""), file=out)
            for card in summary.get("planned_cards", []):
                print("card", card["id"], card["status"], card["priority"], card["reason"], file=out)
        attempt_nodes = sorted(
            (row for row in result["nodes"] if row["kind"] == "attempt"),
            key=lambda row: (row.get("x", 0), row.get("order_index", 0), row["id"]),
        )
        if attempt_nodes:
            print(
                "# anchor | attempt_id | role | contract | verdict | impl | metric | Δmetric | "
                "review | queue | priority | git_sha | fidelity",
                file=out,
            )
        for row in attempt_nodes:
            metric_val = row.get("metric_value")
            metric_str = "—" if metric_val is None else f"{metric_val:.5g}"
            delta = row.get("metric_delta")
            difference = "—" if delta is None else f"{delta:+.5g}"
            overrides = canonical_json(row["launch_overrides"]).decode() if row.get("launch_overrides") else ""
            if len(overrides) > 48:
                overrides = overrides[:45] + "..."
            stage_metrics = row.get("metrics_by_stage") or {}
            endpoint = row.get("endpoint")
            stages_str = ""
            if len(stage_metrics) > 1:
                parts_st: list[str] = []
                for sid, vals in stage_metrics.items():
                    if isinstance(vals, Mapping):
                        if endpoint and endpoint in vals and isinstance(vals[endpoint], (int, float)):
                            parts_st.append(f"{sid}:{vals[endpoint]:.4g}")
                        else:
                            num_items = [
                                f"{mk}={mv:.4g}" if isinstance(mv, float) else f"{mk}={mv}"
                                for mk, mv in list(vals.items())[:2]
                                if isinstance(mv, (int, float))
                            ]
                            parts_st.append(f"{sid}({','.join(num_items)})" if num_items else str(sid))
                    else:
                        parts_st.append(f"{sid}:{vals}")
                joined_st = ",".join(parts_st)
                if len(joined_st) > 64:
                    joined_st = joined_st[:61] + "..."
                stages_str = f"stages=[{joined_st}]"
            git_short = str(row.get("git_head_sha") or "—")[:12]
            reason_short = str(row.get("plan", {}).get("reason", ""))[:32]
            print(
                "⚓" if row.get("is_anchor") else " ", row["id"], row["role"],
                row.get("eval_contract_id") or "—", row["verdict"], row["implementation_assessment"],
                metric_str, "Δ", difference, row.get("review") or "", row.get("plan_status"),
                "priority", row.get("priority"), git_short, row.get("fidelity"),
                reason_short, overrides, stages_str, file=out,
            )
    elif verb == "pipeline" and "shelves" in result:
        from looplab.blades.pipeline_view import format_pipeline

        print(format_pipeline(result), file=out)
    elif "meter" in result:
        for state in ("settled", "pending"):
            if result.get(state):
                print(f"{state.capitalize()}  " + ", ".join(result[state]), file=out)
        meter = canonical_json(result["meter"])
        print(meter.decode(), end="" if len(meter) == 2048 else "\n", file=out)
    else:
        print(canonical_json(result.get("response", result)).decode(), file=out)
    return int(reply.status >= 400)


def _outside_git(path: Path) -> Path:
    resolved = path.resolve()
    if any(part.lower() == ".git" for part in resolved.parts):
        raise ValueError("LoopLab output paths must be outside Git metadata")
    return resolved


def _observe_bash(options: argparse.Namespace, client: LoopLabClient | None, out: TextIO) -> int:
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.runtime.bash_reconcile import adopt_run, wrap_command

    wraps = options.verb == "wrap"
    metadata = _branch_options(options)
    if metadata and not options.study_id:
        raise ValueError("Branch flags require --study-id")
    if wraps:
        argv = options.argv[1:] if options.argv[:1] == ["--"] else options.argv
        if not argv:
            raise ValueError("Supply the command after --")
        run_dir = _outside_git(options.run_dir or _state_dir() / "runs" / uuid4().hex)

    active, study, contract = None, None, None
    access = AccessContext("local-runtime", "local", role="owner")
    if options.study_id:
        active = client or client_from_environment()
        snapshot, study, revision = _study_context(active, options.study_id)
        if wraps and metadata:
            _branch_context(active, options.study_id, metadata=metadata)
        closing_pid = (not wraps and options.target.isascii() and options.target.isdecimal()
                       and study["state"] in {"DRAINING", "ABORTING"})
        if study["state"] != "OPEN" and not closing_pid:
            raise ValueError("The study is closed to new observations")
        contract = _contract_id(revision, options.eval_contract_id, exploratory_auto=True)
        access = AccessContext("local-runtime", snapshot["namespace_id"], role="owner")
        # The local control plane and the CLI share this CAS. Authority verifies
        # all references under its own authenticated namespace on submission.
        storage_path = _outside_git(_state_dir() / "artifacts")
    elif options.eval_contract_id:
        raise ValueError("--eval-contract-id requires --study-id")
    else:
        storage_path = None if wraps else _outside_git(options.store or _state_dir() / "adopted-artifacts")
    if active and not wraps and options.store:
        raise ValueError("Study observations use the control plane's artifact store (LOOPLAB_STATE_DIR)")
    store = LocalCASArtifactStore(storage_path) if storage_path else None

    existing_attempt: Mapping[str, Any] | None = None
    if wraps:
        env = dict.fromkeys(("LOOPLAB_OWNER_TOKEN", "LOOPLAB_WORKER_TOKEN", "LOOPLAB_SOCKET"), None)
        observation = wrap_command(argv, run_dir, cwd=options.cwd, env=env, store=store, access=access,
                                   metrics_file=options.metrics_file, max_artifact_bytes=options.max_artifact_bytes)
        exit_code = observation.exit_code
        result = 1 if exit_code is None else 128 - exit_code if exit_code < 0 else exit_code
    else:
        observation = adopt_run(options.target, store=store, access=access, run_dir=options.run_dir,
                                metrics_file=options.metrics_file, max_artifact_bytes=options.max_artifact_bytes)
        if observation.pid is None and (options.run_dir or options.exit_code is not None):
            raise ValueError("--run-dir and --exit-code require a PID")
        if observation.pid is not None and observation.process_start_time is None and active:
            import psutil

            matched_rows = [
                r for r in snapshot["attempts"]
                if r.get("study_id") == options.study_id
                and r.get("observed_process", {}).get("pid") == observation.pid
                and r.get("observed_process", {}).get("boot_id") == observation.boot_id
                and r["state"] in {"RUNNING", "UNKNOWN"}
            ]
            if len(matched_rows) != 1 or psutil.pid_exists(observation.pid):
                raise ValueError("Cannot identify a previously observed stopped PID")
            if options.exit_code is None:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    f"Observed PID {observation.pid} has exited; pass --exit-code N to finalize the attempt",
                )
            existing_attempt = matched_rows[0]
            previous = existing_attempt["observed_process"]
            directory = Path(previous["run_dir"])
            if options.run_dir and options.run_dir.resolve() != directory:
                raise ValueError("Observation directory changed")
            finished = adopt_run(directory, store=store, access=access, metrics_file=options.metrics_file,
                                 max_artifact_bytes=options.max_artifact_bytes)
            observation = replace(finished, pid=observation.pid, boot_id=observation.boot_id,
                                  process_start_time=previous["started"], observe_only=False,
                                  exit_code=options.exit_code)
        elif options.exit_code is not None:
            raise ValueError("--exit-code requires an observed stopped PID")
        result = int(observation.run_dir is None or not observation.run_dir.is_dir())

    body = observation.wire()
    observed = observation.exit_code is not None if wraps else not result
    if active is not None and observed:
        try:
            receipt = _submit_observation(
                active, study, contract, store, access, observation, metadata,
                existing_attempt=existing_attempt,
            )
        except ProtocolError as error:
            receipt = Reply.refusal(error)
        except (OSError, ValueError) as error:
            receipt = Reply.refusal(ProtocolError(ErrorCode.INVALID_REQUEST, str(error)))
        body["submission"] = receipt.body
        if receipt.status >= 400:
            result = result or 1
    print(canonical_json(body).decode(), file=out)
    return result


def _submit_observation(client: LoopLabClient, study: Mapping, contract: str, store: ArtifactStore,
                        access: AccessContext, observation: BashObservation,
                        metadata: dict | None = None,
                        *, existing_attempt: Mapping[str, Any] | None = None) -> Reply:
    # Keep process evidence self-reported. The observation manifest preserves
    # the runtime's actual provenance even on authorities with adoption-only receipts.
    manifest = {
        "provenance_level": observation.provenance_level,
        "measurement_validity": observation.measurement_validity,
        "exit_code": observation.exit_code,
        "observe_only": observation.observe_only,
        "metrics": observation.metrics,
        "artifacts": observation.artifacts, "external_artifacts": observation.external_artifacts,
        "accelerator_count": observation.accelerator_count, "pid": observation.pid,
        "process_start_time": observation.process_start_time, "boot_id": observation.boot_id,
        "run_dir": str(observation.run_dir),
    }
    recorded = store.put(BlobPut(media_type="application/json"), [canonical_json(manifest)], access)
    if not recorded.verified:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The observation manifest could not be verified")
    source = content_digest((str(observation.run_dir), observation.pid, observation.process_start_time,
                             observation.argv, manifest))
    if observation.pid is not None:
        source = content_digest((observation.boot_id, observation.pid, observation.process_start_time))
    identity = content_digest((study["study_id"], contract, source))
    exp_id = existing_attempt["experiment_id"] if existing_attempt is not None else ("observed-exp-" + identity)
    att_id = existing_attempt["attempt_id"] if existing_attempt is not None else ("observed-" + identity)
    delivery = content_digest((att_id, recorded.ref, study["driver_term"], metadata or {}))
    arguments = {
        "study_id": study["study_id"], "kind": "adopt", "idempotency_key": "observe-" + delivery,
        **_fences(study),
        "payload": {
            "experiment_id": exp_id, "attempt_id": att_id,
            "arm_name": observation.run_dir.name if observation.run_dir else f"PID {observation.pid}",
            "eval_contract_id": contract,
            "source_digest": source, "applied_config_digest": content_digest(observation.argv),
            "artifacts": (*observation.artifacts.values(), recorded.ref),
            "self_reported_metrics": observation.metrics,
            "observed_exit_code": observation.exit_code,
            "wrapped": observation.provenance_level == "WRAPPED_OBSERVED",
            "observed_pid": observation.pid, "observed_boot_id": observation.boot_id,
            "observed_process_start_time": observation.process_start_time,
            "observed_run_dir": str(observation.run_dir) if observation.pid is not None else None,
            "observed_device_hours": max(0.0, float(observation.metrics.get("gpu_hours_cum", 0.0))),
            "observed_accelerator_count": observation.accelerator_count,
            "progress": observation.metrics, "update_existing": observation.pid is not None,
            "observe_only": observation.observe_only and observation.pid is not None,
        },
    }
    return client.invoke("submit", _prepare_branch(client, arguments, metadata or {}))


class _BoundaryLauncher(Protocol):
    def __call__(
        self, boundary: BoundaryReceipt, argv: Sequence[str], cwd: Path, env: Mapping[str, str],
        stdout: Path, stderr: Path, *, timeout_s: float | None = None,
    ) -> tuple[int, bool]: ...


_EvaluatorResolver = Callable[[Mapping[str, Any]], Sequence[str]]


def _isolation_runtime() -> tuple[IsolationProvider, _BoundaryLauncher | None, _EvaluatorResolver | None]:
    """Load an operator-installed provider and its boundary-aware stage launcher.

    The launcher takes a BoundaryReceipt followed by the StageExecutor arguments.
    It stages inputs and collects outputs using the prepared boundary, returning
    an exit code and timeout flag. An optional resolver accepts the active
    authority-owned EvalContract wire record.
    """
    from looplab.adapters.isolation.profiles import ProfileIsolationProvider

    reference = os.getenv("LOOPLAB_ISOLATION_FACTORY")
    if reference:
        module, separator, factory = reference.partition(":")
        if not separator or not module or not factory:
            raise ValueError("Use module:callable for LOOPLAB_ISOLATION_FACTORY")
        runtime = getattr(import_module(module), factory)()
        return runtime.isolation, getattr(runtime, "launch_stage", None), getattr(runtime, "resolve_evaluator", None)
    return ProfileIsolationProvider(), None, None


def _isolated_refusal(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, message)


def _load_stage_isolation(
    options: argparse.Namespace,
) -> tuple[IsolationContour | None, IsolationProvider, _BoundaryLauncher | None, _EvaluatorResolver | None]:
    """Load the runtime and reject an explicitly requested boundary without a launcher."""
    requested = IsolationContour(options.profile) if options.profile else None
    if options.isolated and requested == IsolationContour.L0:
        raise _isolated_refusal("L0 cannot physically isolate a command")
    needs_boundary = options.isolated or requested not in {None, IsolationContour.L0}
    try:
        provider, launch_bound, resolve_evaluator = _isolation_runtime()
    except (OSError, ValueError, ImportError, AttributeError) as error:
        if needs_boundary:
            raise _isolated_refusal("The configured physical isolation runtime could not load") from error
        raise
    if needs_boundary and not callable(launch_bound):
        raise _isolated_refusal("No physical isolation launcher is configured")
    return requested, provider, launch_bound, resolve_evaluator


def _stage_profile(
    options: argparse.Namespace, requested: IsolationContour | None, study: Mapping[str, Any],
    revision: Mapping[str, Any], launcher: _BoundaryLauncher | None,
) -> tuple[IsolationContour, tuple[str, ...]]:
    """Resolve the execution contour and capabilities required by the active study."""
    from looplab.adapters.isolation.profiles import PROFILE_REQUIREMENTS

    if study["state"] != "OPEN":
        raise ValueError("The study is closed to new execution")
    minimum = IsolationContour(revision["isolation_minimum"])
    default = IsolationContour.L2_HOST if options.isolated and minimum == IsolationContour.L0 else minimum
    contour = requested or default
    required = tuple(sorted(set(revision["required_capabilities"]) | PROFILE_REQUIREMENTS[contour]))
    if minimum != IsolationContour.L0 and contour != minimum:
        raise _isolated_refusal("The selected profile does not match the study protocol")
    isolated = contour != IsolationContour.L0
    if (study["mode"] == "isolated" or required or isolated) and (not isolated or not callable(launcher)):
        raise _isolated_refusal("The study requires a bound physical isolation launcher")
    return contour, required


def _stage_requests(
    dag: StageDAG, provider: IsolationProvider, contour: IsolationContour, required: tuple[str, ...],
) -> dict[str, IsolationRequest]:
    """Validate every stage's evaluator and resource constraints before execution."""
    isolated = contour != IsolationContour.L0
    requests = {}
    for spec in dag.stages:
        if spec.role == "score" and not spec.evaluator_ref:
            raise _isolated_refusal("Score stages must name an authority-owned evaluator")
        if not isolated and (spec.resources.accelerator_count or spec.resources.exclusive):
            raise _isolated_refusal("Local cooperative execution cannot enforce device reservations")
        request = IsolationRequest(contour, required, spec.resources)
        supported = provider.probe(request)
        if contour not in supported.contours or not set(required) <= set(supported.capabilities):
            raise _isolated_refusal("The requested isolation profile or capabilities are unavailable")
        requests[spec.stage_id] = request
    return requests


@dataclass
class _StageExecution:
    """Attest and destroy each stage boundary, retaining the first protocol refusal."""

    provider: IsolationProvider
    launcher: _BoundaryLauncher | None
    contour: IsolationContour
    required: tuple[str, ...]
    requests: Mapping[str, IsolationRequest]
    attempt: str
    scope: str
    refusal: ProtocolError | None = None

    def __call__(
        self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: Path, stderr: Path,
        *, timeout_s: float | None = None,
    ) -> tuple[int, bool]:
        from looplab.runtime.bash_reconcile import run_command

        if self.refusal is not None:
            raise self.refusal
        name = env["LOOPLAB_STAGE_ID"]
        fence = ExecutionFence(self.attempt, 1)
        invocation = content_digest((self.scope, self.attempt, name))
        plan = BoundaryPlan(self.requests[name], invocation, fence, {
            "stage_id": name, "argv": argv, "cwd": str(cwd), "stage_dir": env["LOOPLAB_STAGE_DIR"],
        })
        boundary = None
        try:
            boundary = self.provider.prepare(plan, ActionKey(invocation))
            attestation = self.provider.attest(boundary.ref, boundary.nonce)
            if (not boundary.nonce or attestation.nonce != boundary.nonce
                or not attestation.evidence_ref or attestation.contour != self.contour
                or any(getattr(attestation, capability, False) is not True for capability in self.required)):
                raise _isolated_refusal("The prepared boundary could not be attested")
            if self.contour == IsolationContour.L0:
                return run_command(argv, cwd, env, stdout, stderr, timeout_s=timeout_s)
            if self.launcher is None:
                raise _isolated_refusal("No physical isolation launcher is configured")
            return self.launcher(boundary, argv, cwd, env, stdout, stderr, timeout_s=timeout_s)
        except ProtocolError as error:
            self.refusal = error
            raise
        finally:
            if boundary is not None:
                self._destroy(boundary, fence)

    def _destroy(self, boundary: BoundaryReceipt, fence: ExecutionFence) -> None:
        """Stop later stage launches when teardown cannot be proved."""
        try:
            if not self.provider.destroy(boundary.ref, fence).destroyed:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Boundary teardown could not be verified")
        except ProtocolError as error:
            self.refusal = self.refusal or error
            raise
        except OSError as error:
            failure = ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Boundary teardown could not be verified")
            self.refusal = self.refusal or failure
            raise failure from error


def _protected_evaluator(
    revision: Mapping[str, Any], resolve: _EvaluatorResolver | None,
) -> Callable[[str], Sequence[str]]:
    """Resolve a protected evaluator from the active authority revision and owner-installed runtime."""

    def evaluator(ref: str) -> Sequence[str]:
        contract = next(
            (row for row in revision["eval_contracts"] if ref == "contract:" + row["eval_contract_id"]), None,
        )
        if contract is None or not callable(resolve):
            raise _isolated_refusal("A protected stage requires an isolated, authority-bound evaluator")
        return resolve(contract)

    return evaluator


def _run_stages(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    """Validate the study, snapshot its source, and run stages under the selected contour."""
    from looplab.runtime.workspace import snapshot_tree

    requested, provider, launch_bound, resolve_evaluator = _load_stage_isolation(options)
    snapshot, study, revision = _study_context(client, options.study_id)
    contour, required = _stage_profile(options, requested, study, revision, launch_bound)
    isolated = contour != IsolationContour.L0
    attempt = uuid4().hex
    workspace = _resolve_workspace(options, strict=True, client=client)
    _require_clean_source(options, workspace)
    run_dir = _outside_git(options.run_dir or _state_dir() / "runs" / attempt)
    scope = content_digest((snapshot["namespace_id"], options.study_id))
    cache_dir = _outside_git(options.cache_dir or _state_dir() / "stage-cache" / scope)
    dag = _stage_dag(options, cache_dir=cache_dir)
    requests = _stage_requests(dag, provider, contour, required)
    execution = _StageExecution(provider, launch_bound, contour, required, requests, attempt, scope)

    resolved_scratch = resolve_scratch_dir(state_dir=_state_dir())
    excluded = {workspace / ".venv", _state_dir().resolve(), resolved_scratch}
    if isolated:
        excluded.update(workspace / name for name in ("eval", "Lockbox", "lockbox"))
    source_exclusions = frozenset(path for path in excluded if path != workspace and path.is_relative_to(workspace))
    with scratch_tempdir(prefix="looplab-run-source-", scratch_dir=resolved_scratch) as directory:
        source = workspace
        if options.forbid_dirty_git or any(path.exists() or path.is_symlink() for path in source_exclusions):
            source = Path(directory) / "source"
            snapshot_tree(
                workspace, source, excluded=source_exclusions | {cache_dir, run_dir},
                forbid_dirty_git=options.forbid_dirty_git,
            )
        runs = dag.run(
            source, run_dir, resume_of=options.resume_of, resume_from=options.resume_from,
            resume_from_checkpoint=options.resume_from_checkpoint, executor=execution,
            evaluator=_protected_evaluator(revision, resolve_evaluator if isolated else None),
            env={name: os.environ[name] for name in ("PATH", "CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES",
                                                     "ROCR_VISIBLE_DEVICES") if name in os.environ},
            measurement_digest=revision["measurement_digest"],
            runtime_digest=content_digest((scope, contour, required, os.getenv("LOOPLAB_ISOLATION_FACTORY"))),
        )
    if execution.refusal is not None:
        raise execution.refusal
    return Reply(200, {
        "study_id": options.study_id, "attempt_id": run_dir.name, "profile": contour,
        "run_dir": str(run_dir), "stages": {name: result.wire() for name, result in runs.items()},
    })


def _resolve_local_processes_dir(client: LoopLabClient | None = None, state_dir: Path | None = None) -> Path:
    if client is not None and getattr(client, "_service", None) is not None:
        custody = getattr(client._service.compute, "_custody", None)
        proc_dir = getattr(custody, "path", None)
        if proc_dir is not None and Path(proc_dir).is_dir():
            return Path(proc_dir)
    if state_dir is not None:
        return Path(state_dir).resolve() / "processes"
    if os.getenv("LOOPLAB_STATE_DIR"):
        return _state_dir().resolve() / "processes"
    if sock_env := os.getenv("LOOPLAB_SOCKET"):
        sock_parent = Path(sock_env).resolve().parent
        if (sock_parent / "processes").is_dir():
            return sock_parent / "processes"
    if client is not None:
        health = _probe_health_api(client)
        if isinstance(health, Mapping) and health.get("state_dir"):
            h_proc = Path(str(health["state_dir"])) / "processes"
            if h_proc.is_dir():
                return h_proc
    return _state_dir().resolve() / "processes"


def _stage_log_summary(
    row: Mapping[str, Any], *, full: bool = False, proc_dir: Path | None = None,
) -> dict[str, Any]:
    invocation = str(row.get("invocation_key", ""))
    base_proc = proc_dir if proc_dir is not None else (_state_dir().resolve() / "processes")
    log_file = base_proc / (content_digest(invocation) + ".log") if invocation else None
    is_regular = bool(log_file is not None and not log_file.is_symlink() and log_file.is_file())
    log_path = str(log_file) if log_file is not None else None
    tail: str | None = row.get("log_tail") if isinstance(row.get("log_tail"), str) else None
    failed_states = {
        StageState.FAILED, StageState.CRASHED,
        "FAILED", "CRASHED", "TIMED_OUT",
    }
    non_ok_states = {StageState.SUCCEEDED, StageState.REUSED, "SUCCEEDED", "REUSED"}
    if tail is None and row.get("state") not in non_ok_states and is_regular and log_file is not None:
        try:
            data = log_file.read_bytes()[-8192:].decode("utf-8", errors="replace")
            lines = data.splitlines()[-20:]
            if lines:
                tail = "\n".join(lines)
        except OSError:
            tail = None
    att_id = str(row.get("attempt_id") or "")
    stg_id = str(row.get("stage_id") or "")
    logs_cmd_hint = f"ll logs {att_id} --stage {stg_id}" if (att_id and stg_id) else None
    ext_ckpt = row.get("external_checkpoint") if isinstance(row.get("external_checkpoint"), Mapping) else {}
    settle_err = ext_ckpt.get("settlement_error") or ext_ckpt.get("preparation_error")
    if full:
        enriched = dict(row)
        if log_path is not None:
            enriched["log_path"] = log_path
        if tail is not None:
            enriched["log_tail"] = tail
        if settle_err:
            enriched["settlement_error"] = str(settle_err)
        if logs_cmd_hint and row.get("state") in failed_states:
            enriched["logs_cmd"] = logs_cmd_hint
        return enriched
    summary: dict[str, Any] = {
        "state": row["state"],
        "exit_code": row.get("exit_code"),
        "invocation_key": invocation,
    }
    if log_path is not None:
        summary["log_path"] = log_path
    if row.get("output_manifest_ref"):
        summary["output_manifest_ref"] = row["output_manifest_ref"]
    if tail is not None:
        summary["log_tail"] = tail
    if settle_err:
        summary["settlement_error"] = str(settle_err)
    if logs_cmd_hint and row.get("state") in failed_states:
        summary["logs_cmd"] = logs_cmd_hint
    return summary


def _enrich_status_gate_summary(client: LoopLabClient, reply: Reply, *, workspace: Path | None = None) -> Reply:
    if reply.status >= 400 or not isinstance(reply.body, Mapping):
        return reply
    raw_attempts = reply.body.get("attempts")
    if not isinstance(raw_attempts, (list, tuple)) or not raw_attempts:
        return reply
    from looplab.core.policy import evaluate_gate_spec
    from looplab.runtime.project_config import load_project_default_gate_id, load_project_gates

    gate_by_study: dict[str, Mapping[str, object]] = {}
    for rev in reply.body.get("revisions") or ():
        if not isinstance(rev, Mapping):
            continue
        sid = str(rev.get("study_id") or "")
        strat = rev.get("experiment_strategy")
        if sid and isinstance(strat, Mapping) and isinstance(strat.get("gate_spec"), Mapping):
            gate_by_study[sid] = strat["gate_spec"]

    default_gate_spec: Mapping[str, object] | None = None
    with suppress(Exception):
        eff_ws = _resolve_effective_workspace(workspace, client, require_safe_root=False)
        gid = load_project_default_gate_id(eff_ws)
        if gid:
            gates_map = load_project_gates(eff_ws)
            if gid in gates_map:
                default_gate_spec = gates_map[gid]

    if not gate_by_study and default_gate_spec is None:
        return reply

    changed = False
    updated_attempts: list[Any] = []
    for att in raw_attempts:
        if (
            not isinstance(att, Mapping)
            or att.get("attempt_kind") == "eval"
            or att.get("state") not in {"SUCCEEDED", "REUSED"}
            or att.get("measurement_validity") not in {"VALID_OBSERVED", "VALID_PROTECTED"}
            or not isinstance(att.get("metrics"), Mapping)
            or not att.get("metrics")
        ):
            updated_attempts.append(att)
            continue
        sid = str(att.get("study_id") or "")
        gspec = gate_by_study.get(sid) or default_gate_spec
        if gspec is None:
            updated_attempts.append(att)
            continue
        try:
            ge = evaluate_gate_spec(
                gspec,
                candidate_metrics=att["metrics"],
                measurement_validity=str(att.get("measurement_validity") or "NOT_MEASURED"),
            )
            if int(ge.get("checks_passed", 0)) + int(ge.get("checks_failed", 0)) <= 0:
                updated_attempts.append(att)
                continue
            enriched = dict(att)
            enriched["gate_summary"] = {
                "gate_id": ge.get("gate_id"),
                "status": ge.get("status"),
                "layer_a_passed": ge.get("layer_a_passed", 0),
                "layer_a_total": ge.get("layer_a_total", 0),
                "layer_b_passed": ge.get("layer_b_passed", 0),
                "layer_b_failed": ge.get("layer_b_failed", 0),
                "layer_b_missing": ge.get("layer_b_missing", 0),
                "layer_b_total": ge.get("layer_b_total", 0),
            }
            updated_attempts.append(enriched)
            changed = True
        except Exception:  # noqa: BLE001 — optional display enrichment must never fail status
            updated_attempts.append(att)
    if not changed:
        return reply
    return Reply(reply.status, {**reply.body, "attempts": updated_attempts})


def _enrich_status_failed_logs(client: LoopLabClient, reply: Reply) -> Reply:
    if reply.status >= 400 or not isinstance(reply.body, Mapping):
        return reply
    raw_stages = reply.body.get("stages")
    if not isinstance(raw_stages, (list, tuple)) or not raw_stages:
        return reply
    failed_states = {"FAILED", "CRASHED", "TIMED_OUT"}
    if not any(isinstance(s, Mapping) and s.get("state") in failed_states for s in raw_stages):
        return reply
    proc_dir = _resolve_local_processes_dir(client)
    updated_stages: list[Any] = []
    for s in raw_stages:
        if not isinstance(s, Mapping) or s.get("state") not in failed_states:
            updated_stages.append(s)
            continue
        updated_stages.append(_stage_log_summary(s, full=True, proc_dir=proc_dir))
    return Reply(reply.status, {**reply.body, "stages": updated_stages})


def _run_managed(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    if options.isolated or options.profile not in (None, "L0"):
        raise _isolated_refusal("Use a service configured with an isolated compute backend")
    if any((options.run_dir, options.cache_dir, options.resume_of, options.resume_from,
            options.resume_from_checkpoint)):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Local cache and resume options require --detached")
    if not isfinite(options.wait_timeout_s) or options.wait_timeout_s < 0:
        raise ValueError("Invalid wait deadline")
    dag = _stage_dag(options, cache_dir=_state_dir() / "stage-cache")
    arguments = _staged_arguments(
        {"study_id": options.study_id, "idempotency_key": options.idempotency_key}, options, dag.stages, client,
    )
    submitted = _submit_with_branch(client, arguments, options)
    if submitted.status >= 400:
        return submitted
    attempt = submitted.body["response"]["attempt"]["attempt_id"]
    if options.no_wait:
        return Reply(200, {"study_id": options.study_id, "attempt_id": attempt, "state": "READY", "stages": {}})
    deadline = monotonic() + options.wait_timeout_s if options.wait_timeout_s else None
    while True:
        remaining = deadline - monotonic() if deadline is not None else 300
        if remaining <= 0:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, f"Attempt {attempt} is still pending", retryable=True)
        wait = client.invoke("wait", {"targets": [attempt], "timeout_s": min(300, remaining)})
        if wait.status >= 400:
            return wait
        if not wait.body["timed_out"]:
            break
    snapshot, _, _ = _study_context(client, options.study_id)
    attempt_row = next((row for row in snapshot.get("attempts", ()) if row["attempt_id"] == attempt), {})
    full = getattr(options, "detail", "summary") == "full"
    rows = {
        row["stage_id"]: _stage_log_summary(row, full=full)
        for row in snapshot["stages"]
        if row["attempt_id"] == attempt
    }
    body: dict[str, Any] = {
        "study_id": options.study_id,
        "attempt_id": attempt,
        "state": attempt_row.get("state"),
        "metrics": attempt_row.get("metrics", {}),
        "measurement_validity": attempt_row.get("measurement_validity"),
        "stages": rows,
    }
    if body["state"] in {"FAILED", "CRASHED"}:
        body["hint"] = (
            f"Inspect stage log_tail/log_path above, record an implementation verdict with "
            f"'ll verdict {attempt[:12]} --study {options.study_id} --decision PIVOT --impl DEFECTIVE_IMPL "
            "--summary \"...\"', fix the defect, and submit a new attempt."
        )
    return Reply(200, body)


def _parse_worker_cli_specs(
    raw_workers: Sequence[str], token_file: Path | None,
) -> tuple[list[dict[str, str]], str | None]:
    from urllib.parse import urlparse

    from looplab.adapters.compute.remote_worker import (
        RemoteHTTPComputeBackend, load_worker_token, validate_host_id,
    )

    default_token: str | None = None
    if raw_workers or token_file is not None:
        default_token = load_worker_token(token_file=token_file, env_fallback=True)
    specs: list[dict[str, str]] = []
    seen_hosts: set[str] = set()
    for idx, entry in enumerate(raw_workers, start=1):
        raw = str(entry or "").strip()
        if not raw:
            continue
        sep_idx = raw.find("=")
        scheme_idx = raw.find("://")
        if sep_idx > 0 and (scheme_idx < 0 or sep_idx < scheme_idx):
            host_id = validate_host_id(raw[:sep_idx])
            url = raw[sep_idx + 1:].strip()
        else:
            url = raw
            host_id = ""
            if default_token:
                try:
                    probe = RemoteHTTPComputeBackend(url=url, token=default_token, host_id=f"probe-{idx}")
                    health = probe.health()
                    probed_id = str(health.get("host_id") or "").strip()
                    if probed_id:
                        host_id = validate_host_id(probed_id)
                except (ProtocolError, ValueError):
                    host_id = ""
            if not host_id:
                parsed = urlparse(url)
                raw_host = re.sub(r"[^A-Za-z0-9._-]+", "-", str(parsed.hostname or f"worker-{idx}")).strip("-")
                host_id = validate_host_id(raw_host or f"worker-{idx}")
        if host_id in seen_hosts:
            raise ValueError(f"Duplicate remote worker host_id {host_id!r}")
        seen_hosts.add(host_id)
        specs.append({"host_id": host_id, "url": url, "token": default_token or ""})
    return specs, default_token


def _worker_remote_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from looplab.adapters.compute.remote_worker import (
        RemoteHTTPComputeBackend, load_worker_token, validate_host_id,
    )

    action = str(getattr(options, "worker_action", "serve"))
    if action == "list":
        if client._service is not None:
            compute = client._service.compute
            list_fn = getattr(compute, "list_workers", None)
            workers = list_fn(refresh=True) if callable(list_fn) else []
            local_enabled = bool(getattr(compute, "local_enabled", compute is not None))
            return Reply(200, {"ok": True, "local_enabled": local_enabled, "workers": workers})
        if client.http is None:
            raise ValueError("Listing workers requires an HTTP/Unix control-plane client or in-process service")
        return client.http.request("GET", "/api/workers")
    if action == "detach":
        host_id = str(getattr(options, "host_id", "") or "").strip()
        if not host_id:
            raise ValueError("ll worker detach requires --host-id")
        if client._service is not None:
            unregister_fn = getattr(client._service.compute, "unregister_worker", None)
            if not callable(unregister_fn):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Compute backend does not support dynamic workers")
            return Reply(200, {"ok": True, "host_id": host_id, "removed": bool(unregister_fn(host_id))})
        if client.http is None:
            raise ValueError("Detaching workers requires an HTTP/Unix control-plane client or in-process service")
        return client.http.request("DELETE", f"/api/workers/{quote(host_id, safe='')}")
    if action == "attach":
        url = str(getattr(options, "url", "") or "").strip()
        if not url:
            raise ValueError("ll worker attach requires --url")
        token = load_worker_token(
            token=getattr(options, "token", None),
            token_file=getattr(options, "token_file", None),
            env_fallback=True,
        )
        raw_host_id = str(getattr(options, "host_id", "") or "").strip()
        verify = not bool(getattr(options, "no_verify", False))
        if raw_host_id:
            host_id = validate_host_id(raw_host_id)
        else:
            probe = RemoteHTTPComputeBackend(url=url, token=token, host_id="probe")
            health = probe.health()
            host_id = validate_host_id(str(health.get("host_id") or ""))
        tok_file = getattr(options, "token_file", None)
        payload: dict[str, Any] = {"url": url, "host_id": host_id, "token": token, "verify": verify}
        if tok_file is not None:
            payload["token_file"] = str(Path(tok_file).resolve())
        if client._service is not None:
            register_fn = getattr(client._service.compute, "register_worker", None)
            if not callable(register_fn):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Compute backend does not support dynamic workers")
            try:
                info = register_fn(
                    url=url, token=token, host_id=host_id, verify=verify,
                    token_file=(str(Path(tok_file).resolve()) if tok_file is not None else None),
                )
            except TypeError:
                info = register_fn(url=url, token=token, host_id=host_id, verify=verify)
            return Reply(200, {"ok": True, "worker": info})
        if client.http is None:
            raise ValueError("Attaching workers requires an HTTP/Unix control-plane client or in-process service")
        return client.http.request("POST", "/api/workers", payload)
    raise ValueError(f"Unsupported worker action: {action!r}")


def _serve(options: argparse.Namespace) -> int:
    from fastapi import FastAPI

    from looplab.adapters.agents.exec_backend import BackendRegistry
    from looplab.bootstrap import LocalRuntime, build_local_runtime
    from looplab.clients.http_server import HeaderAuth, create_app, serve

    tcp = any(value is not None for value in (options.host, options.port, options.cert, options.key))
    tcp = tcp or options.allow_loopback_http or options.no_unix_socket
    host = options.host if options.host is not None else "127.0.0.1"
    port = options.port if options.port is not None else 8765
    if (options.cert or options.key) and ((options.socket and not options.no_unix_socket)
                                          or options.allow_loopback_http):
        raise ValueError("TLS uses a dedicated TCP listener. Remove --socket and --allow-loopback-http")
    if tcp:
        from looplab.clients.http_server import validate_tcp
        validate_tcp(host, port, options.cert, options.key, options.allow_loopback_http)
        if not (os.getenv("LOOPLAB_OWNER_TOKEN") or os.getenv("LOOPLAB_WORKER_TOKEN")):
            raise ProtocolError(ErrorCode.UNAUTHENTICATED, "TCP requires LOOPLAB_OWNER_TOKEN or LOOPLAB_WORKER_TOKEN")
    worker_specs, default_worker_token = _parse_worker_cli_specs(
        getattr(options, "workers", ()), getattr(options, "worker_token_file", None),
    )
    enable_local_compute = not bool(getattr(options, "no_local_compute", False))
    runtime: LocalRuntime | None = None
    if options.factory:
        if options.factory.count(":") != 1:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Use module:callable for the service factory")
        module, factory = options.factory.split(":")
        target = getattr(import_module(module), factory)()
        if isinstance(target, LocalRuntime):
            runtime = target
            service = runtime.service
        else:
            service = target
    else:
        registry = BackendRegistry.from_yaml(options.agent_registry) if options.agent_registry else None
        serve_workspace = getattr(options, "workspace", None)
        if serve_workspace is None and not os.getenv("LOOPLAB_PROJECT_DIR"):
            cfg_probe = Path.cwd() / ".looplab"
            if any(
                (cfg_probe / fname).is_file()
                for fname in ("evaluators.yaml", "reporting.yaml", "publisher.yaml")
            ):
                serve_workspace = Path.cwd()
        runtime = build_local_runtime(
            options.state_dir, namespace_id=options.namespace, volatile_demo=options.volatile_demo,
            agent_registry=registry, workspace=serve_workspace,
            remote_workers=worker_specs or None, enable_local_compute=enable_local_compute,
            worker_token_file=getattr(options, "worker_token_file", None),
            default_worker_token=default_worker_token,
            min_free_disk_gib=getattr(options, "min_free_disk_gib", None),
            min_root_free_gib=getattr(options, "min_root_free_gib", None),
            min_shm_free_gib=getattr(options, "min_shm_free_gib", None),
            min_state_free_gib=getattr(options, "min_state_free_gib", None),
            scratch_dir=getattr(options, "scratch_dir", None),
            auto_report_obligations=getattr(options, "auto_report_obligations", None),
            report_max_silence_hours=getattr(options, "report_max_silence_hours", None),
            report_target_ref=getattr(options, "report_target_ref", None),
        )
        service = runtime.service
    try:
        state_dir = runtime.state_dir if runtime is not None else options.state_dir
        unix_socket = None if options.no_unix_socket or options.cert or options.key else (
            options.socket or str(state_dir / "control.sock")
        )
        if isinstance(service, FastAPI):
            app = service
        else:
            owners, workers, unix_owners = {}, {}, {}
            namespace = runtime.namespace_id if runtime is not None else options.namespace
            owner_principal = runtime.owner.principal_id if runtime is not None else "local-owner"
            if owner := os.getenv("LOOPLAB_OWNER_TOKEN"):
                owners[owner] = AccessContext(owner_principal, namespace, owner_principal, "owner")
            if worker := os.getenv("LOOPLAB_WORKER_TOKEN"):
                workers[worker] = AccessContext("local-worker", namespace, "local-worker",
                                               capabilities=("read", "claim", "ack", "read_events"))
            if unix_socket:
                uid = os.getuid()
                unix_owners[uid] = AccessContext(owner_principal, namespace, f"unix:{uid}", "owner")
            if not (owners or workers or unix_owners):
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, "Configure an owner or worker token before serving")
            readonly_loopback = (
                bool(getattr(options, "ui_readonly_loopback", False))
                or os.getenv("LOOPLAB_UI_ANONYMOUS", "").strip().lower() == "readonly"
            )
            readonly_access = None
            if readonly_loopback:
                from ipaddress import ip_address
                if not ip_address(host).is_loopback:
                    raise ValueError("--ui-readonly-loopback is only permitted on loopback hosts (127.0.0.1 / ::1)")
                readonly_access = AccessContext(
                    "loopback-viewer", namespace, "loopback-ro", "worker",
                    capabilities=("read", "read:attempt_evidence"),
                )
            auth = HeaderAuth(
                owners=owners, workers=workers, unix_owners=unix_owners,
                readonly_loopback_access=readonly_access,
            )
            if options.verb == "ui" and runtime is not None:
                app = runtime.create_web_app(auth=auth)
            elif options.verb == "ui":
                from looplab.web.app import create_app as create_web_app

                app = create_web_app(service, auth=auth)
                app.state.state_dir = str(state_dir)
            elif runtime is not None:
                app = runtime.create_http_app(auth=auth)
            else:
                app = create_app(service, auth=auth)
                app.state.state_dir = str(state_dir)
                from looplab.web.app import mount_json_projections

                mount_json_projections(app, service)
        if runtime is not None:
            if runtime.external_pack_errors:
                for pack_err in runtime.external_pack_errors:
                    print(
                        f"WARNING: external pack installer failed: {canonical_json(pack_err).decode()}",
                        file=sys.stderr,
                    )
            app.state.external_pack_errors = runtime.external_pack_errors
            app.state.on_mutation = runtime.supervisor.wake
            app.router.on_startup.append(runtime.supervisor.start)
        if default_worker_token:
            app.state.worker_token = default_worker_token
        serve(app, host=host, port=port, unix_socket=unix_socket, tcp=tcp,
              allow_loopback_http=options.allow_loopback_http,
              certificate=options.cert, private_key=options.key)
        return 0
    finally:
        if runtime is not None:
            try:
                runtime.close()
            except TimeoutError as exc:
                from contextlib import closing, suppress

                print(f"WARNING: {exc}; forcing passive WAL checkpoint before exit", file=sys.stderr)
                with suppress(Exception):
                    with closing(runtime.authority._connect()) as conn:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")


def _recover_local(options: argparse.Namespace) -> Reply:
    from looplab.bootstrap import LocalRuntime, build_local_runtime
    from looplab.clients.http_server import _socket_lock

    def process_id(handle: Mapping) -> int | None:
        pid = str(handle.get("native_id", "")).partition(":")[0]
        return int(pid) if pid.isdecimal() else None

    def open_runtime() -> LocalRuntime:
        if options.factory:
            if options.factory.count(":") != 1:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Use module:callable for the service factory")
            module, factory = options.factory.split(":")
            target = getattr(import_module(module), factory)()
            if not isinstance(target, LocalRuntime):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "recover-local factory must return a LocalRuntime")
            return target
        return build_local_runtime(
            options.state_dir, namespace_id=options.namespace, volatile_demo=options.volatile_demo,
        )

    if sum((bool(options.invocation), options.all, options.list)) != 1 or options.list and options.cancel:
        raise ValueError("Choose one invocation, --all or read-only --list")
    address = Path(options.socket) if options.socket else options.state_dir / "control.sock"
    with _socket_lock(address), open_runtime() as runtime:
        if options.list or options.all:
            targets = runtime.supervisor.recovery_targets()
            if options.list:
                return Reply(200, {"stages": [{
                    "invocation_key": stage.invocation_key, "stage_id": stage.stage_id, "state": stage.state,
                    "pid": process_id(stage.native_handle),
                } for stage in targets]})
            outcomes = []
            for stage in targets:
                try:
                    row = runtime.supervisor.recover_local_execution(stage.invocation_key, cancel=options.cancel)
                    outcomes.append(json_object(canonical_json(row)))
                except ProtocolError as exc:
                    outcomes.append({"invocation_key": stage.invocation_key, "error": str(exc)})
            return Reply(503 if any("error" in row for row in outcomes) else 200, {"stages": outcomes})
        stage = runtime.supervisor.recover_local_execution(options.invocation, cancel=options.cancel)
        return Reply(200, {"stage": json_object(canonical_json(stage))})


def _pipeline(options: argparse.Namespace, client: LoopLabClient, stdin: TextIO) -> Reply:
    if client.http is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Pipeline controls require a UI control plane")
    study = "?" + urlencode({"study_id": options.study_id}) if options.study_id else ""
    if options.operation == "run":
        if not (options.study_id and options.blade_id and options.action_id) or options.enforcement:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Provide the study, blade ID, and action ID")
        return client.http.request("POST", "/api/blades/" + quote(options.blade_id, safe="") + "/run", {
            "study_id": options.study_id, "action_id": options.action_id,
            "inputs": _read_request(options.request, stdin),
        })
    if options.request or options.action_id:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Manual inputs require pipeline run")
    if options.operation == "show":
        return client.http.request("GET", "/api/pipeline" + study)
    if not options.blade_id or not options.enforcement:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Provide the blade ID and enforcement")
    return client.http.request("PUT", "/api/pipeline/" + quote(options.blade_id, safe="") + study,
                               {"enforcement": options.enforcement})


def _load_spec_input(raw: str) -> Any:
    """Parse an inline JSON/YAML spec string or @path file safely."""
    import json
    import yaml

    from looplab.runtime.workspace import secure_regular

    text = raw.strip()
    if text.startswith("@"):
        path = Path(text[1:])
        with secure_regular(path) as stream:
            data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            raise ValueError("Specification file exceeds 256 KiB limit")
        content = data.decode("utf-8")
        return json.loads(content) if path.suffix.lower() == ".json" else yaml.safe_load(content)
    return yaml.safe_load(text)


def _resolve_recipe_path(recipe_path: Path, workspace: Path) -> Path:
    if recipe_path.is_file():
        return recipe_path
    raw_text = str(recipe_path)
    if raw_text.startswith("@") and len(raw_text) > 1:
        stripped = Path(raw_text[1:])
        if stripped.is_file():
            return stripped
        ws_stripped = workspace / stripped
        if not stripped.is_absolute() and ws_stripped.is_file():
            return ws_stripped
        recipe_path = stripped
    elif not recipe_path.is_absolute() and (workspace / recipe_path).is_file():
        return workspace / recipe_path
    templates_dir = workspace / ".looplab" / "templates"
    if templates_dir.is_dir():
        for candidate in (
            templates_dir / recipe_path.name,
            templates_dir / f"{recipe_path.name}.yaml",
            templates_dir / f"{recipe_path.name}.yml",
            templates_dir / f"{recipe_path.name}.json",
        ):
            if candidate.is_file():
                return candidate
    return recipe_path


def _submit_recipe(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from looplab.runtime.multi_arm import (
        load_recipe_file, parse_priority, preview_multi_arm, submit_multi_arm,
    )

    workspace = _resolve_effective_workspace(
        getattr(options, "workspace", None), client, require_safe_root=True, strict=True,
    )
    resolved_recipe = _resolve_recipe_path(options.recipe, workspace)
    recipe = load_recipe_file(resolved_recipe)
    only_arms = tuple(getattr(options, "only_arms", None) or ()) or None
    if options.preview:
        from looplab.runtime.project_config import discover_project_config

        body = preview_multi_arm(
            recipe,
            workspace=workspace,
            client=client,
            allow_gpu_indices=bool(options.allow_gpu_indices),
            forbid_dirty_git=bool(options.forbid_dirty_git),
            only_arms=only_arms,
        )
        try:
            cfg = discover_project_config(workspace)
            if cfg.warnings:
                body = {**body, "warnings": [*body.get("warnings", ()), *cfg.warnings]}
        except Exception:  # noqa: BLE001 — preview already surfaces config errors
            pass
        return Reply(200 if body["ready"] else 422, body)
    priority_override = parse_priority(options.priority) if options.priority is not None else None
    replies = submit_multi_arm(
        client,
        recipe,
        workspace=workspace,
        forbid_dirty_git=bool(options.forbid_dirty_git),
        submission_id=options.submission_id,
        strict_snapshot_paths=True,
        allow_gpu_indices=bool(options.allow_gpu_indices),
        priority_override=priority_override,
        only_arms=only_arms,
    )
    first_error = next((r.status for r in replies.values() if r.status >= 400), None)
    attempt_ids = [
        r.body.get("response", {}).get("attempt", {}).get("attempt_id")
        for r in replies.values()
        if r.status < 400
    ]
    out_body: dict[str, Any] = {
        "study_id": recipe.get("study_id") or recipe.get("common", {}).get("study_id"),
        "attempt_ids": [aid for aid in attempt_ids if aid],
        "arms": {arm_id: r.body for arm_id, r in replies.items()},
    }
    if only_arms is not None:
        out_body["selected_arms"] = list(replies)
    return Reply(first_error if first_error is not None else 200, out_body)


def _parse_csv_stage_flags(values: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or ():
        for tok in str(raw).split(","):
            clean = tok.strip()
            if clean and clean not in out:
                out.append(clean)
    return out


def _stage_retry(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    import json
    import re

    from looplab.protocol.commands import decode_value
    from looplab.protocol.dto import to_wire
    from looplab.runtime.managed_stage import read_source_snapshot_includes
    from looplab.runtime.multi_arm import load_recipe_file, parse_priority, plan_multi_arm
    from looplab.runtime.receipts import validate_output_receipt
    from looplab.runtime.workspace import lint_stage_argv_paths, secure_regular

    pos_att = getattr(options, "attempt_id", None)
    flag_att = getattr(options, "from_attempt", None)
    if pos_att and flag_att and pos_att != flag_att:
        raise ValueError("Specify either positional <attempt_id> or --from-attempt, not conflicting values")
    raw_att_ref = flag_att or pos_att
    if not raw_att_ref:
        raise ValueError("Provide a source attempt ID (positional <attempt_id> or --from-attempt <attempt_id>)")

    into_study = str(getattr(options, "into_study", "") or "").strip() or None
    need_full_ns = bool(into_study) or not options.study_id
    snapshot = client.status(detail="full") if need_full_ns else client.status(study_id=options.study_id, detail="full")
    resolved_attempt = _resolve_attempt_flexible(raw_att_ref, snapshot, options.study_id)
    rows = {r["attempt_id"]: r for r in snapshot.get("attempts", ())}
    attempt_row = rows[resolved_attempt]
    source_study = next((s for s in snapshot.get("studies", ()) if s["study_id"] == attempt_row["study_id"]), None)
    if source_study is None:
        raise ValueError("A current study is required; run 'll status' or 'll start'")
    target_study = (
        next((s for s in snapshot.get("studies", ()) if s["study_id"] == into_study), None)
        if into_study is not None
        else source_study
    )
    if target_study is None:
        raise ValueError(f"Target --into-study {into_study!r} is unavailable; create it first with 'll start'")
    if attempt_row.get("state") in {"RUNNING", "STARTING", "GRANTED"}:
        raise ValueError(
            f"Attempt {resolved_attempt!r} is currently {attempt_row.get('state')!r}; "
            "wait for it to settle or run 'll cancel' before retrying stages"
        )
    source_study_id = str(source_study["study_id"])
    target_study_id = str(target_study["study_id"])
    cross_study = target_study_id != source_study_id
    allow_completed = bool(getattr(options, "allow_completed_study", False))
    experiments = {row["experiment_id"]: row for row in snapshot.get("experiments", ())}
    experiment = experiments.get(attempt_row["experiment_id"])
    if experiment is None:
        raise ValueError(f"Experiment metadata for attempt {resolved_attempt!r} is unavailable")
    raw_stage_rows = [row for row in snapshot.get("stages", ()) if row["attempt_id"] == resolved_attempt]
    if not raw_stage_rows:
        raise ValueError(f"Attempt {resolved_attempt!r} has no stage definitions to retry")

    # Deduplicate multiple run_no records per stage_id, keeping max(run_no) in original stage order.
    by_stage_id: dict[str, dict[str, Any]] = {}
    stage_order_ids: list[str] = []
    for row in raw_stage_rows:
        sid = str(row["stage_id"])
        if sid not in by_stage_id:
            stage_order_ids.append(sid)
            by_stage_id[sid] = row
        elif int(row.get("run_no", 1)) >= int(by_stage_id[sid].get("run_no", 1)):
            by_stage_id[sid] = row

    # Optional --from-recipe recompilation of stage specs for this arm
    recipe_specs_by_id: dict[str, StageSpec] = {}
    recipe_path_opt = getattr(options, "from_recipe", None)
    if recipe_path_opt is not None:
        rec_ws = _resolve_effective_workspace(
            getattr(options, "workspace", None), client, require_safe_root=True, strict=True,
        )
        resolved_rec_file = _resolve_recipe_path(Path(recipe_path_opt), rec_ws)
        rec_doc = load_recipe_file(resolved_rec_file, workspace=rec_ws)
        planned_arms = plan_multi_arm(rec_doc, workspace=rec_ws)
        arm_key = str(experiment.get("arm_name") or "")
        if arm_key in planned_arms:
            chosen_arm_specs = planned_arms[arm_key]
        elif len(planned_arms) == 1:
            chosen_arm_specs = next(iter(planned_arms.values()))
        else:
            raise ValueError(
                f"Arm {arm_key!r} not found in --from-recipe {resolved_rec_file.name}; "
                f"available arms: {sorted(planned_arms)}"
            )
        for r_spec in chosen_arm_specs:
            recipe_specs_by_id[r_spec.stage_id] = r_spec
            if r_spec.stage_id not in by_stage_id:
                stage_order_ids.append(r_spec.stage_id)
                by_stage_id[r_spec.stage_id] = {
                    "stage_id": r_spec.stage_id,
                    "role": r_spec.role,
                    "state": "WAITING",
                    "spec": to_wire(r_spec),
                }

    stage_rows = [by_stage_id[sid] for sid in stage_order_ids]
    root_stages: list[str] = []
    if getattr(options, "from_stage", None):
        root_stages.append(str(options.from_stage).strip())
    for st_tok in _parse_csv_stage_flags(getattr(options, "retry_stages", None)):
        if st_tok not in root_stages:
            root_stages.append(st_tok)
    if not root_stages:
        raise ValueError("Specify at least one stage to retry via --stage <STAGE_ID> or --from <STAGE_ID>")
    unknown_roots = [s for s in root_stages if s not in by_stage_id]
    if unknown_roots:
        raise ValueError(
            f"Unknown stage {unknown_roots[0]!r} in attempt {resolved_attempt!r}; "
            f"available stages: {sorted(by_stage_id)}"
        )

    skip_set = set(_parse_csv_stage_flags(getattr(options, "skip_stages", None)))
    unknown_skips = sorted(s for s in skip_set if s not in by_stage_id)
    if unknown_skips:
        raise ValueError(
            f"Unknown --skip-stage {unknown_skips[0]!r} in attempt {resolved_attempt!r}; "
            f"available stages: {sorted(by_stage_id)}"
        )
    if skip_set & set(root_stages):
        overlap = sorted(skip_set & set(root_stages))
        raise ValueError(f"Stage(s) {overlap} cannot be passed to both --stage/--from and --skip-stage")

    # Build dependency and dependent adjacency across effective specs
    parents_of: dict[str, set[str]] = {sid: set() for sid in by_stage_id}
    dependents: dict[str, list[str]] = {sid: [] for sid in by_stage_id}
    for sid, row in by_stage_id.items():
        base_spec = to_wire(recipe_specs_by_id[sid]) if sid in recipe_specs_by_id else (row.get("spec") or {})
        deps = set(base_spec.get("needs") or ())
        for binding in (base_spec.get("inputs") or {}).values():
            if isinstance(binding, str) and binding.startswith("stage:"):
                dep_id = binding.removeprefix("stage:").partition("/")[0]
                if dep_id:
                    deps.add(dep_id)
        for dep_id in deps:
            if dep_id in by_stage_id:
                parents_of[sid].add(dep_id)
                dependents[dep_id].append(sid)

    only_stage = bool(getattr(options, "only_stage", False))
    downstream: set[str] = set()
    if only_stage:
        downstream = set(root_stages)
    else:
        stack = list(root_stages)
        while stack:
            current = stack.pop()
            if current in downstream or current in skip_set:
                continue
            downstream.add(current)
            stack.extend(dependents.get(current, ()))
    downstream -= skip_set
    if not downstream:
        raise ValueError("No stages remain to execute after applying --skip-stage")

    # Ancestors needed by retried downstream stages
    needed_ancestors: set[str] = set()
    anc_stack = [dep for sid in downstream for dep in parents_of.get(sid, ()) if dep not in downstream]
    while anc_stack:
        cur_anc = anc_stack.pop()
        if cur_anc in needed_ancestors or cur_anc in skip_set:
            continue
        needed_ancestors.add(cur_anc)
        anc_stack.extend(d for d in parents_of.get(cur_anc, ()) if d not in downstream)

    # Parse optional --receipt STAGE=PATH overrides for upstream stages.
    receipt_overrides: dict[str, Path] = {}
    for entry in options.receipt or ():
        stage_name, sep, path_text = str(entry).partition("=")
        if not sep or not stage_name.strip() or not path_text.strip():
            raise ValueError("--receipt requires STAGE=PATH format")
        receipt_overrides[stage_name.strip()] = Path(path_text.strip())

    reuse_stages: dict[str, dict[str, Any]] = {}
    omitted_stages: set[str] = set()
    cas_store: ArtifactStore | None = None
    access = AccessContext("local-runtime", snapshot["namespace_id"], role="owner")
    for row in stage_rows:
        sid = row["stage_id"]
        if sid in downstream:
            continue
        if sid in skip_set:
            omitted_stages.add(sid)
            continue
        origin_attempt = str(row.get("reused_from_attempt") or resolved_attempt)
        if sid in receipt_overrides:
            r_path = receipt_overrides[sid]
            with secure_regular(r_path) as stream:
                raw_receipt = json.loads(stream.read(8192).decode("utf-8"))
            validated = validate_output_receipt(raw_receipt)
            if cas_store is None:
                cas_store = _resolve_cas_store(client)
            receipt_put = cas_store.put(BlobPut(media_type="application/json"), [canonical_json(validated)], access)
            if not receipt_put.verified:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Could not persist output receipt in CAS")
            spec_outputs = (row.get("spec") or {}).get("outputs") or {}
            out_key = next(iter(spec_outputs), None) or str(validated["output_name"])
            manifest_doc = {
                "invocation": row.get("invocation_key", ""),
                "stage_id": sid,
                "attempt_id": resolved_attempt,
                "outputs": {
                    out_key: {
                        "is_directory": False,
                        "entries": [{"path": ".", "sha256": receipt_put.ref.sha256}],
                    },
                },
            }
            manifest_bytes = canonical_json(manifest_doc)
            manifest_put = cas_store.put(BlobPut(media_type="application/json"), [manifest_bytes], access)
            if not manifest_put.verified:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Could not persist reused stage manifest in CAS")
            reuse_stages[sid] = {
                "from_attempt_id": resolved_attempt,
                "output_manifest_ref": manifest_put.ref.sha256,
            }
        else:
            is_optional = bool((row.get("spec") or {}).get("optional", False))
            if row.get("state") not in {"SUCCEEDED", "REUSED"}:
                if only_stage and sid not in needed_ancestors:
                    omitted_stages.add(sid)
                    continue
                if is_optional:
                    reuse_stages[sid] = {
                        "from_attempt_id": origin_attempt,
                        "skipped_optional": True,
                    }
                    continue
                raise ValueError(
                    f"Upstream stage {sid!r} ended in state {row.get('state')!r} and cannot be reused; "
                    f"retry from {sid!r}, pass --skip-stage {sid}, or pass --receipt {sid}=<output_receipt.json>"
                )
            entry_info: dict[str, Any] = {"from_attempt_id": origin_attempt}
            if row.get("output_manifest_ref"):
                entry_info["output_manifest_ref"] = row["output_manifest_ref"]
            if row.get("external_checkpoint"):
                entry_info["external_checkpoint"] = row["external_checkpoint"]
            reuse_stages[sid] = entry_info

    # Parse optional --with-spec and --timeout-s patches for retried stages.
    default_target_stage = root_stages[0]
    patch_by_stage: dict[str, dict[str, Any]] = {}
    if options.with_spec:
        loaded = _load_spec_input(options.with_spec)
        if not isinstance(loaded, Mapping):
            raise ValueError("--with-spec must be a JSON/YAML mapping")
        if "stages" in loaded and isinstance(loaded["stages"], Mapping):
            patch_by_stage = {str(k): dict(v) for k, v in loaded["stages"].items() if isinstance(v, Mapping)}
        elif all(k in by_stage_id for k in loaded):
            patch_by_stage = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, Mapping)}
        else:
            patch_by_stage = {default_target_stage: dict(loaded)}
    for raw_to_spec in getattr(options, "stage_timeouts", None) or ():
        tok = str(raw_to_spec).strip()
        if "=" in tok:
            to_stage, _, to_val = tok.partition("=")
            to_stage = to_stage.strip()
        else:
            to_stage, to_val = default_target_stage, tok
        if to_stage not in downstream:
            raise ValueError(
                f"--timeout-s target stage {to_stage!r} is not in the retried stage set {sorted(downstream)}"
            )
        parsed_to = float(to_val)
        if not isfinite(parsed_to) or not 0.0 < parsed_to <= 604800.0:
            raise ValueError("--timeout-s must be a finite number in (0, 604800]")
        patch_by_stage.setdefault(to_stage, {})["timeout_s"] = parsed_to

    active_revision = next(
        (
            rev for rev in snapshot.get("revisions", ())
            if rev.get("study_id") == target_study_id and rev.get("protocol_rev") == target_study.get("protocol_rev")
        ),
        {},
    )
    merged_includes: tuple[str, ...] = ()
    fresh_source_ref: ArtifactRef | None = None
    fresh_provenance: dict[str, Any] | None = None
    fresh_skills: list[dict[str, Any]] | None = None
    fresh_ws: Path | None = None
    explicit_sref = str(getattr(options, "explicit_source_ref", "") or "").strip().lower()
    reuse_snap = bool(getattr(options, "reuse_snapshot", False))
    want_fresh_snapshot = (
        not reuse_snap
        and not explicit_sref
        and (
            bool(getattr(options, "with_snapshot", False))
            or (
                getattr(options, "verb", "") == "retry-stage"
                and (options.workspace is not None or recipe_path_opt is not None)
            )
        )
    )
    if explicit_sref:
        clean_sha = explicit_sref.removeprefix("sha256:").removeprefix("artifact:")
        if not re.fullmatch(r"[0-9a-f]{64}", clean_sha):
            raise ValueError("--source-ref must be a 64-character lowercase hex SHA-256 digest")
        fresh_source_ref = ArtifactRef(clean_sha)
    elif want_fresh_snapshot:
        fresh_ws = (
            Path(options.workspace).resolve(strict=True)
            if options.workspace is not None
            else _resolve_workspace(options, strict=True, client=client)
        )
        if cas_store is None:
            cas_store = _resolve_cas_store(client)
        inherited_inc: list[str] = []
        candidate_refs: list[Any] = [attempt_row.get("source_ref")]
        if isinstance(active_revision.get("pipeline_spec"), Mapping):
            candidate_refs.append(active_revision["pipeline_spec"].get("source_ref"))
        for row in stage_rows:
            spec_obj = row.get("spec")
            if isinstance(spec_obj, Mapping) and spec_obj.get("source_ref"):
                candidate_refs.append(spec_obj["source_ref"])
        for cref in candidate_refs:
            for item in read_source_snapshot_includes(cas_store, access, cref):
                if item not in inherited_inc:
                    inherited_inc.append(item)
        for extra_inc in getattr(options, "snapshot_includes", None) or ():
            clean_inc = str(extra_inc).strip()
            if clean_inc and clean_inc not in inherited_inc:
                inherited_inc.append(clean_inc)
        merged_includes = tuple(inherited_inc)
        if not getattr(options, "preview", False):
            fresh_source_ref, fresh_provenance, fresh_skills = _source_reference(
                fresh_ws, snapshot["namespace_id"],
                forbid_dirty_git=bool(getattr(options, "forbid_dirty_git", False)),
                snapshot_include=merged_includes or None,
                client=client,
            )

    rev_pipeline_stages = (
        active_revision.get("pipeline_spec", {}).get("stages", {})
        if isinstance(active_revision.get("pipeline_spec"), Mapping)
        else {}
    )
    updated_specs: list[StageSpec] = []
    for row in stage_rows:
        sid = row["stage_id"]
        if sid in omitted_stages:
            continue
        if sid in downstream and sid in recipe_specs_by_id:
            spec_wire = dict(to_wire(recipe_specs_by_id[sid]))
        else:
            spec_wire = dict(row.get("spec") or {})
        if omitted_stages:
            if "needs" in spec_wire and isinstance(spec_wire["needs"], Sequence):
                spec_wire["needs"] = [n for n in spec_wire["needs"] if str(n) not in omitted_stages]
            if "inputs" in spec_wire and isinstance(spec_wire["inputs"], Mapping):
                spec_wire["inputs"] = {
                    ik: iv
                    for ik, iv in spec_wire["inputs"].items()
                    if not (
                        isinstance(iv, str)
                        and iv.startswith("stage:")
                        and iv.removeprefix("stage:").partition("/")[0] in omitted_stages
                    )
                }
        if sid in downstream:
            if (
                sid not in recipe_specs_by_id
                and isinstance(rev_pipeline_stages, Mapping)
                and isinstance(rev_pipeline_stages.get(sid), Mapping)
            ):
                rev_patch = rev_pipeline_stages[sid]
                if "env" in rev_patch and isinstance(rev_patch["env"], Mapping):
                    spec_wire["env"] = {**dict(spec_wire.get("env") or {}), **dict(rev_patch["env"])}
                for key, val in rev_patch.items():
                    if key != "env":
                        spec_wire[key] = val
            if sid in patch_by_stage:
                patch = patch_by_stage[sid]
                if spec_wire.get("role") == "score" and "argv" in patch and patch["argv"]:
                    raise ValueError(f"Score stage {sid!r} cannot contain user argv")
                if "env" in patch and isinstance(patch["env"], Mapping):
                    spec_wire["env"] = {**dict(spec_wire.get("env") or {}), **dict(patch["env"])}
                for key, val in patch.items():
                    if key != "env":
                        spec_wire[key] = val
            if fresh_source_ref is not None:
                spec_wire["source_ref"] = to_wire(fresh_source_ref)
        updated_specs.append(decode_value(StageSpec, spec_wire))

    lint_ws = fresh_ws or (
        Path(options.workspace).resolve(strict=True)
        if getattr(options, "workspace", None) is not None
        else None
    )
    if lint_ws is not None:
        downstream_specs = tuple(s for s in updated_specs if s.stage_id in downstream)
        findings = lint_stage_argv_paths(downstream_specs, lint_ws)
        if findings:
            first = findings[0]
            raise ValueError(f"Stage {first['stage_id']!r}: {first['reason']} ({first['hint']})")

    fit_is_reused = any(
        str(row.get("role") or "") == "fit" and str(row["stage_id"]) in reuse_stages
        for row in stage_rows
    )
    # Preserve attempt-level fit provenance (and runtime_gate compatibility) whenever fit is REUSED;
    # update attempt-level source_ref only when fit itself is being re-executed!
    update_attempt_source = fresh_source_ref is not None and not fit_is_reused
    parent_sref_raw = attempt_row.get("source_ref")
    effective_source_ref: Any = fresh_source_ref if update_attempt_source else parent_sref_raw
    effective_source_digest = (
        fresh_source_ref.sha256 if update_attempt_source else str(attempt_row["source_digest"])
    )
    effective_provenance = (
        fresh_provenance
        if (update_attempt_source and fresh_provenance is not None)
        else dict(attempt_row.get("git_provenance") or {})
    )
    effective_skills = (
        fresh_skills
        if (fresh_skills is not None and (update_attempt_source or not attempt_row.get("project_skill_index")))
        else list(attempt_row.get("project_skill_index") or ())
    )
    plan_metadata: dict[str, Any] = {}
    if skip_set:
        plan_metadata["skipped_deps"] = sorted(skip_set)
    if fresh_source_ref is not None and fit_is_reused:
        plan_metadata["downstream_source_provenance"] = {
            "source_digest": fresh_source_ref.sha256,
            "git_provenance": fresh_provenance or {},
            "stages": sorted(downstream),
        }

    same_exp_nos = [
        int(r.get("attempt_no", 1))
        for r in rows.values()
        if r.get("experiment_id") == attempt_row["experiment_id"] and not cross_study
    ]
    next_no = max(same_exp_nos, default=1) + (0 if cross_study else 1)
    base_stem = str(experiment.get("arm_name") if cross_study else attempt_row["experiment_id"])
    retry_digest = content_digest((
        target_study_id, resolved_attempt, tuple(root_stages), next_no, updated_specs, reuse_stages,
    ))[:10]
    new_attempt_id = (
        f"{base_stem}-r{next_no}-{retry_digest}"
        if (not cross_study and next_no > 2 and resolved_attempt.startswith(base_stem))
        else f"{resolved_attempt}-r{next_no}-{retry_digest}"
    )
    target_experiment_id = new_attempt_id if cross_study else str(attempt_row["experiment_id"])
    active_cids = {str(c.get("eval_contract_id")) for c in active_revision.get("eval_contracts", ())}
    orig_cid = str(experiment["eval_contract"]["eval_contract_id"])
    target_cid = orig_cid if (not cross_study or orig_cid in active_cids) else _contract_id(active_revision, None)

    est_hours = sum(
        s.resources.accelerator_count * (s.timeout_s or 0.0)
        for s in updated_specs
        if s.stage_id in downstream
    ) / 3600.0
    stage_source_digest = fresh_source_ref.sha256 if fresh_source_ref is not None else effective_source_digest
    if getattr(options, "preview", False):
        return Reply(200, {
            "preview": True,
            "study_id": target_study_id,
            "source_study_id": source_study_id,
            "retry_of_attempt_id": resolved_attempt,
            "attempt_id": new_attempt_id,
            "reused_stages": sorted(reuse_stages),
            "retried_stages": sorted(downstream),
            "skipped_stages": sorted(skip_set),
            "reuse_details": reuse_stages,
            "estimated_device_hours": est_hours,
            "source_digest": effective_source_digest,
            "stage_source_digest": stage_source_digest,
            "snapshot_include": list(merged_includes),
            "allow_completed_study": allow_completed,
            "stages": [to_wire(s) for s in updated_specs],
        })
    payload: dict[str, Any] = {
        "experiment_id": target_experiment_id,
        "attempt_id": new_attempt_id,
        "arm_name": experiment["arm_name"],
        "eval_contract_id": target_cid,
        "source_digest": effective_source_digest,
        "applied_config_digest": content_digest(updated_specs),
        "stages": updated_specs,
        "retry_of_attempt_id": resolved_attempt,
        "reuse_stages": reuse_stages,
    }
    if allow_completed:
        payload["allow_completed_study"] = True
    if plan_metadata:
        payload["plan_metadata"] = plan_metadata
    if effective_source_ref:
        payload["source_ref"] = effective_source_ref
    if effective_provenance:
        payload["git_provenance"] = effective_provenance
    if effective_skills:
        payload["project_skill_index"] = effective_skills
    if not cross_study and experiment.get("control_exp_id"):
        payload["control_exp_id"] = experiment["control_exp_id"]
    if not cross_study and attempt_row.get("parent_attempt_ids"):
        payload["parent_attempt_ids"] = list(attempt_row["parent_attempt_ids"])
    if options.priority is not None:
        payload["priority"] = parse_priority(options.priority)
    if est_hours > 0:
        payload["estimated_device_hours"] = est_hours

    request = {
        **_fences(target_study),
        "study_id": target_study_id,
        "kind": "experiment",
        "idempotency_key": options.idempotency_key or f"retry-{new_attempt_id}",
        "payload": payload,
    }
    reply = client.invoke("submit", request)
    if reply.status < 400:
        return Reply(reply.status, {
            **reply.body,
            "study_id": target_study_id,
            "reused_stages": sorted(reuse_stages),
            "retried_stages": sorted(downstream),
            "skipped_stages": sorted(skip_set),
            "retry_of_attempt_id": resolved_attempt,
            "attempt_id": new_attempt_id,
            "source_digest": effective_source_digest,
            "stage_source_digest": stage_source_digest,
            "git_provenance": effective_provenance,
            **(
                {"downstream_git_provenance": fresh_provenance}
                if (fresh_provenance is not None and fit_is_reused)
                else {}
            ),
        })
    return reply


def _stage_cleanup(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    import fcntl
    import re

    from looplab.runtime.managed_stage import prune_completed_stage_work

    status_reply = client.invoke("status", {"detail": "full"})
    if status_reply.status >= 400:
        return status_reply
    snapshot = status_reply.body
    stages = list(snapshot.get("stages") or ())
    attempts_by_id = {
        str(row["attempt_id"]): row
        for row in snapshot.get("attempts") or ()
        if isinstance(row, Mapping) and row.get("attempt_id")
    }
    raw_sdir = getattr(options, "state_dir", None) or getattr(options, "global_state_dir", None) or _state_dir()
    state_dir = Path(raw_sdir).resolve()
    report = prune_completed_stage_work(
        state_dir / "stage-work",
        stages,
        attempts_by_id=attempts_by_id,
        locks_dir=state_dir / "locks",
        study_id=options.study_id,
        keep_last=int(options.keep_last),
        keep_failed=bool(getattr(options, "keep_failed", False)),
        older_than_hours=float(options.older_than_hours),
        dry_run=bool(options.dry_run),
    )
    # Also prune legacy per-invocation launch-<64hex>.lock files at root of state_dir (never locks/launch-shard-*.lock).
    legacy_re = re.compile(r"launch-[0-9a-f]{64}\.lock\Z")
    removed_locks = 0
    if state_dir.is_dir():
        for entry in sorted(state_dir.iterdir(), key=lambda p: p.name):
            if not legacy_re.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
                continue
            if options.dry_run:
                removed_locks += 1
                continue
            try:
                with entry.open("a") as lock_fh:
                    fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    entry.unlink(missing_ok=True)
                    removed_locks += 1
            except OSError:
                continue
    report["removed_legacy_locks"] = removed_locks
    if not options.dry_run:
        keep_last_int = int(options.keep_last)
        keep_failed_b = bool(getattr(options, "keep_failed", False))
        term_att = {"SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "SUPERSEDED"}
        term_stg = {"SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "TIMED_OUT", "SKIPPED"}
        active_att_ids = {
            aid for aid, arow in attempts_by_id.items()
            if str(arow.get("state") or "") not in term_att
        }
        protected_invocations = sorted({
            str(s.get("invocation_key") or "")
            for s in stages
            if isinstance(s, Mapping)
            and str(s.get("invocation_key") or "").strip()
            and (
                str(s.get("attempt_id") or "") in active_att_ids
                or str(s.get("state") or "") not in term_stg
                or not (bool(s.get("termination_confirmed", False)) or str(s.get("state") or "") == "REUSED")
                or bool(s.get("release_pending", False))
            )
        })
        if getattr(client, "_service", None) is not None:
            prune_fn = getattr(client._service.compute, "prune_workers", None)
            if callable(prune_fn):
                report["remote_workers"] = prune_fn(
                    keep_last=keep_last_int,
                    keep_failed=keep_failed_b,
                    protected_invocations=protected_invocations,
                )
        elif client.http is not None:
            with suppress(Exception):
                w_rep = client.http.request(
                    "POST",
                    "/api/workers/prune",
                    {
                        "keep_last": keep_last_int,
                        "keep_failed": keep_failed_b,
                        "protected_invocations": protected_invocations,
                    },
                )
                if w_rep.status < 400 and isinstance(w_rep.body, Mapping) and "workers" in w_rep.body:
                    report["remote_workers"] = dict(w_rep.body["workers"])
    return Reply(200, report)


def _study_compact(options: argparse.Namespace) -> Reply:
    from looplab.adapters.authority.sqlite_store import SQLiteAuthorityStore, check_local_filesystem
    from looplab.clients.http_server import _socket_lock

    raw_sdir = getattr(options, "state_dir", None) or getattr(options, "global_state_dir", None) or _state_dir()
    state_dir = Path(raw_sdir).resolve()
    db_path = state_dir / "authority.sqlite"
    if not db_path.is_file():
        raise ValueError(f"Authority database not found at {db_path}")
    # Refuse FUSE/NFS/network mounts while allowing existing local/tmpfs/container-overlay state dirs.
    check_local_filesystem(db_path, volatile_demo=True, local_demo_only=True)
    target_study = getattr(options, "study_id", None) or getattr(options, "study_pos", None)
    study_filter = [str(target_study)] if target_study else None
    archive_dir = Path(options.archive_dir).resolve() if getattr(options, "archive_dir", None) else (
        state_dir / "archives"
    )
    store = SQLiteAuthorityStore(db_path, volatile_demo=True)
    if options.vacuum and not options.dry_run:
        sock_path = Path(os.getenv("LOOPLAB_SOCKET") or (state_dir / "control.sock"))
        with _socket_lock(sock_path):
            report = store.compact_completed_studies(
                archive_dir=archive_dir, study_ids=study_filter, dry_run=False, vacuum=True,
            )
    else:
        report = store.compact_completed_studies(
            archive_dir=archive_dir, study_ids=study_filter,
            dry_run=bool(options.dry_run), vacuum=False,
        )
    return Reply(200, report)


def _study_amend_pipeline(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    import json

    from looplab.protocol.dto import to_wire
    from looplab.runtime.workspace import lint_stage_argv_paths

    resolved_sid = getattr(options, "study_id", None) or getattr(options, "study_flag", None)
    if not resolved_sid:
        raise ValueError("Provide a study ID (positional or --study <id>)")
    options.study_id = resolved_sid
    snapshot, study, _ = _study_context(client, resolved_sid)
    if options.expected_rev is not None and options.expected_rev != study["protocol_rev"]:
        raise ValueError("The study has changed since review")

    stage_patches: dict[str, Any] = {}
    added_stages: list[dict[str, Any]] = []
    if options.spec:
        loaded = _load_spec_input(options.spec)
        if not isinstance(loaded, Mapping):
            raise ValueError("--spec must be a JSON/YAML mapping")
        if "stages" in loaded and isinstance(loaded["stages"], Mapping):
            stage_patches = {str(k): dict(v) for k, v in loaded["stages"].items() if isinstance(v, Mapping)}
        elif options.stage_id:
            stage_patches[options.stage_id] = dict(loaded)
        else:
            stage_patches = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, Mapping)}
    elif options.stage_id and options.argv:
        parsed_argv = json.loads(options.argv)
        if not isinstance(parsed_argv, list) or not all(isinstance(x, str) for x in parsed_argv):
            raise ValueError("--argv must be a JSON array of strings")
        stage_patches[options.stage_id] = {"argv": parsed_argv}
    for raw_add in getattr(options, "add_stages", ()) or ():
        parsed_add = _load_spec_input(raw_add)
        if isinstance(parsed_add, list):
            added_stages.extend(dict(item) for item in parsed_add if isinstance(item, Mapping))
        elif isinstance(parsed_add, Mapping):
            added_stages.append(dict(parsed_add))
        else:
            raise ValueError("--add-stage must be a JSON/YAML StageSpec object or list of objects")
    if not stage_patches and not added_stages:
        raise ValueError(
            "Provide --spec <JSON|YAML|@FILE>, --add-stage <JSON|YAML|@FILE>, or both --stage <ID> and --argv '<JSON>'"
        )

    lint_ws: Path | None = None
    if options.workspace is not None:
        lint_ws = Path(options.workspace).resolve(strict=True)
    elif options.with_snapshot:
        lint_ws = _resolve_workspace(options, strict=True, client=client)
    if lint_ws is not None:
        probe_stages = tuple(
            StageSpec(str(sid), "postprocess", tuple(patch["argv"]))
            for sid, patch in stage_patches.items()
            if isinstance(patch.get("argv"), (list, tuple)) and patch["argv"]
        ) + tuple(
            StageSpec(str(item.get("stage_id", "added")), str(item.get("role", "postprocess")), tuple(item["argv"]))
            for item in added_stages
            if isinstance(item.get("argv"), (list, tuple)) and item["argv"]
        )
        if probe_stages:
            findings = lint_stage_argv_paths(probe_stages, lint_ws)
            if findings:
                first = findings[0]
                raise ValueError(f"Stage {first['stage_id']!r}: {first['reason']} ({first['hint']})")

    pipeline_patch: dict[str, Any] = {"apply_to_waiting": True}
    if stage_patches:
        pipeline_patch["stages"] = stage_patches
    if added_stages:
        pipeline_patch["add_stages"] = added_stages
    if options.attempt_ids:
        pipeline_patch["attempt_ids"] = [
            _resolve_attempt_flexible(raw_id, snapshot, options.study_id) for raw_id in options.attempt_ids
        ]
    if options.with_snapshot:
        from looplab.runtime.managed_stage import read_source_snapshot_includes

        ws = lint_ws if lint_ws is not None else _resolve_workspace(options, strict=True, client=client)
        cas_store = _resolve_cas_store(client)
        access = AccessContext("local-runtime", snapshot["namespace_id"], role="owner")
        inherited_inc: list[str] = []
        active_rev = next(
            (
                rev for rev in snapshot.get("revisions", ())
                if rev.get("study_id") == options.study_id and rev.get("protocol_rev") == study.get("protocol_rev")
            ),
            {},
        )
        candidate_refs: list[Any] = []
        if isinstance(active_rev.get("pipeline_spec"), Mapping):
            candidate_refs.append(active_rev["pipeline_spec"].get("source_ref"))
        target_aids = set(pipeline_patch.get("attempt_ids") or ())
        for att_row in snapshot.get("attempts", ()):
            if att_row.get("study_id") != options.study_id:
                continue
            if target_aids and att_row.get("attempt_id") not in target_aids:
                continue
            if att_row.get("source_ref"):
                candidate_refs.append(att_row["source_ref"])
        for cref in candidate_refs:
            for item in read_source_snapshot_includes(cas_store, access, cref):
                if item not in inherited_inc:
                    inherited_inc.append(item)
        for extra_inc in getattr(options, "snapshot_includes", None) or ():
            clean_inc = str(extra_inc).strip()
            if clean_inc and clean_inc not in inherited_inc:
                inherited_inc.append(clean_inc)
        fresh_source, _, _ = _source_reference(
            ws, snapshot["namespace_id"], snapshot_include=tuple(inherited_inc) or None, client=client,
        )
        pipeline_patch["source_ref"] = to_wire(fresh_source)

    reason = (options.reason or "").strip() or "Hot pipeline amendment"
    request = {
        "kind": "amend",
        "study_id": options.study_id,
        **_fences(study),
        "payload": {"reason": reason, "plan": {"pipeline": pipeline_patch}},
    }
    request["idempotency_key"] = options.idempotency_key or "amend-pipe-" + content_digest(request)
    if options.preview:
        return Reply(200, {"preview": True, "study_id": options.study_id, "pipeline": pipeline_patch, **request})
    return _compact_amend_reply(client.invoke("submit", request), full=False)


def _queue_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from looplab.runtime.multi_arm import (
        load_recipe_file, parse_priority, submit_multi_arm,
    )

    if options.queue_action == "list":
        snap = client.status(study_id=options.study_id, detail="full") if options.study_id else (
            client.status(detail="full")
        )
        exps = {r["experiment_id"]: r for r in snap.get("experiments", ())}
        stages_by_attempt: dict[str, list[dict[str, Any]]] = {}
        for st in snap.get("stages", ()):
            stages_by_attempt.setdefault(st["attempt_id"], []).append(st)
        rank_map = {"RUNNING": 0, "STARTING": 1, "UNKNOWN": 2, "READY": 3}
        items: list[dict[str, Any]] = []
        for att in snap.get("attempts", ()):
            if att["state"] not in rank_map:
                continue
            plan = att.get("plan") or {}
            parked = bool(plan.get("parked")) and att["state"] == "READY"
            prio = int(plan.get("priority", 0))
            active_stage = next(
                (s["stage_id"] for s in stages_by_attempt.get(att["attempt_id"], ())
                 if s["state"] in {"RUNNING", "STARTING", "GRANTED"}),
                None,
            )
            items.append({
                "attempt_id": att["attempt_id"],
                "study_id": att["study_id"],
                "arm_name": exps.get(att["experiment_id"], {}).get("arm_name", att["attempt_id"]),
                "state": "PARKED" if parked else att["state"],
                "priority": prio,
                "active_stage": active_stage,
                "progress": att.get("progress", {}),
                "_sort": (4 if parked else rank_map[att["state"]], -prio, att["attempt_id"]),
            })
        items.sort(key=lambda row: row["_sort"])
        for row in items:
            row.pop("_sort", None)
        return Reply(200, {"study_id": options.study_id, "count": len(items), "queue": items})

    priority = parse_priority(options.priority)
    if options.attempt:
        snap, study, _ = _study_context(client, options.study_id)
        attempts = {r["attempt_id"]: r for r in snap.get("attempts", ())}
        aid = _resolve_attempt_id(options.attempt, attempts, options.study_id)
        att_row = attempts[aid]
        is_parked = bool((att_row.get("plan") or {}).get("parked"))
        action = "resume" if is_parked else "reprioritize"
        plan = {"attempts": {aid: {"action": action, "priority": priority, "reason": options.reason}}}
        request = {
            "kind": "amend",
            "study_id": options.study_id,
            **_fences(study),
            "payload": {"reason": options.reason, "plan": plan},
        }
        request["idempotency_key"] = "inject-" + content_digest((request, study.get("protocol_rev")))
        return _compact_amend_reply(client.invoke("submit", request), full=False)

    if options.recipe:
        ws = _resolve_effective_workspace(
            options.workspace, client, require_safe_root=True, strict=True,
        )
        recipe = load_recipe_file(_resolve_recipe_path(options.recipe, ws))
        if options.study_id:
            recipe["study_id"] = options.study_id
        only_arms = tuple(getattr(options, "only_arms", None) or ()) or None
        replies = submit_multi_arm(
            client, recipe, workspace=ws, strict_snapshot_paths=True,
            allow_gpu_indices=bool(options.allow_gpu_indices), priority_override=priority,
            only_arms=only_arms,
        )
        first_err = next((r.status for r in replies.values() if r.status >= 400), None)
        return Reply(
            first_err if first_err is not None else 200,
            {"study_id": options.study_id, "priority": priority, "arms": {k: v.body for k, v in replies.items()}},
        )

    # Inline --cmd urgent injection.
    res = ResourceSpec(
        cpu_cores=options.cpus if options.cpus is not None else 1,
        ram_mib=options.ram_mib if options.ram_mib is not None else 0,
        accelerator_vendor="nvidia" if (options.gpus or 0) > 0 else None,
        accelerator_count=options.gpus or 0,
        gang=(options.gpus if (options.gpus or 0) > 1 else False),
    )
    stages = (StageSpec("fit", "fit", ("bash", "-c", options.cmd), resources=res),)
    staged = _staged_arguments({"study_id": options.study_id}, options, stages, client)
    staged["payload"] = {**staged["payload"], "priority": priority}
    return client.invoke("submit", staged)


_PATH_PROBE_CODE = "import os, sys; os.stat(sys.argv[1])"
_DISK_USAGE_PROBE_CODE = (
    "import json, shutil, sys; u = shutil.disk_usage(sys.argv[1]); "
    "print(json.dumps({'free': u.free, 'total': u.total}))"
)


def _probe_path_subprocess(path: str, timeout_s: float) -> dict[str, Any]:
    """Run os.stat(path) in an isolated child subprocess with finite timeout (immune to FUSE D-state)."""
    import subprocess

    env = {
        "CUDA_VISIBLE_DEVICES": "",
        "PATH": os.environ.get("PATH", ""),
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PATH_PROBE_CODE, path],
            capture_output=True, text=True, timeout=timeout_s, env=env,
        )
    except subprocess.TimeoutExpired:
        return {"check": "path_probe", "path": path, "ok": False, "error": "timeout", "timeout_s": timeout_s}
    except OSError as exc:
        return {"check": "path_probe", "path": path, "ok": False, "error": str(exc), "timeout_s": timeout_s}
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"exit {proc.returncode}"
        return {"check": "path_probe", "path": path, "ok": False, "error": err, "timeout_s": timeout_s}
    return {"check": "path_probe", "path": path, "ok": True, "timeout_s": timeout_s}


def _probe_disk_usage_subprocess(path: str, req_gib: float, timeout_s: float = 2.0) -> dict[str, Any]:
    """Run shutil.disk_usage(path) in a bounded child subprocess so hung FUSE mounts never stall doctor."""
    import json
    import subprocess

    env = {
        "CUDA_VISIBLE_DEVICES": "",
        "PATH": os.environ.get("PATH", ""),
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _DISK_USAGE_PROBE_CODE, path],
            capture_output=True, text=True, timeout=timeout_s, env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "check": "disk_path", "path": path, "ok": False, "error": "timeout",
            "min_free_gib": req_gib, "timeout_s": timeout_s,
        }
    except OSError as exc:
        return {
            "check": "disk_path", "path": path, "ok": False, "error": str(exc),
            "min_free_gib": req_gib, "timeout_s": timeout_s,
        }
    if proc.returncode != 0:
        err = proc.stderr.strip() or f"exit {proc.returncode}"
        return {
            "check": "disk_path", "path": path, "ok": False, "error": err,
            "min_free_gib": req_gib, "timeout_s": timeout_s,
        }
    try:
        payload = json.loads(proc.stdout.strip())
        fgib = round(float(payload["free"]) / (1024**3), 2)
    except (ValueError, KeyError, TypeError) as exc:
        return {
            "check": "disk_path", "path": path, "ok": False, "error": str(exc),
            "min_free_gib": req_gib, "timeout_s": timeout_s,
        }
    return {
        "check": "disk_path", "path": path, "ok": fgib >= req_gib,
        "free_gib": fgib, "min_free_gib": req_gib, "timeout_s": timeout_s,
    }


def _probe_health_api(client: LoopLabClient | None) -> dict[str, Any] | None:
    if client is None:
        return None
    if getattr(client, "_service", None) is not None:
        svc = client._service
        custody = getattr(svc.compute, "_custody", None)
        proc_path = getattr(custody, "path", None)
        inferred_sdir = str(Path(proc_path).parent) if proc_path is not None else None
        out: dict[str, Any] = {
            "ok": True,
            "version": _LOOPLAB_VERSION,
            "publisher_configured": svc.publisher is not None,
        }
        if inferred_sdir is not None:
            out["state_dir"] = inferred_sdir
        svc_ws = getattr(svc, "_workspace", None)
        if svc_ws is not None:
            out["workspace"] = str(svc_ws)
        return out
    if client.http is not None:
        try:
            resp = client.http.request("GET", "/api/health")
            if resp.status < 400 and isinstance(resp.body, Mapping):
                return dict(resp.body)
        except Exception:  # noqa: BLE001
            return None
    return None


def compare_cmd(
    client: LoopLabClient,
    *,
    target_refs: Sequence[str] = (),
    study_id: str | None = None,
    vs: str | None = None,
    metrics: Sequence[str] | None = None,
    gate_ref: str | None = None,
    workspace: Path | None = None,
    out_format: str | None = None,
    out_path: Path | None = None,
    all_metrics: bool = False,
    max_cols: int | None = None,
    valid_only: bool = False,
) -> Reply:
    import json

    from looplab.runtime.compare import (
        compare_attempts,
        format_comparison_gate_matrix,
        format_comparison_markdown,
        format_comparison_table,
    )

    gate_spec = _load_gate_spec_arg(gate_ref, workspace=workspace, client=client) if gate_ref else None
    need_full = (
        study_id is None
        or (vs is not None and ":" in vs)
        or any(":" in str(t) for t in target_refs)
    )
    snap = client.status(detail="full") if need_full else client.status(study_id=study_id, detail="full")
    report = compare_attempts(
        snap, target_refs, anchor_ref=vs, default_study_id=study_id, metrics=metrics, gate_spec=gate_spec,
    )
    if valid_only and isinstance(report.get("rows"), list):
        report = {
            **report,
            "rows": [
                r for r in report["rows"]
                if isinstance(r, Mapping)
                and (
                    r.get("is_anchor")
                    or r.get("measurement_validity") in {"VALID_OBSERVED", "VALID_PROTECTED"}
                )
            ],
        }
    eff_max_cols = None if (metrics or all_metrics) else max_cols
    rendered: str | None = None
    if out_format == "gate-matrix":
        rendered = format_comparison_gate_matrix(report, gate_spec=gate_spec)
    elif out_format == "markdown":
        rendered = format_comparison_markdown(report, max_cols=eff_max_cols)
    elif out_format == "table":
        rendered = format_comparison_table(report, max_cols=eff_max_cols)
    if rendered is not None:
        report = {**report, "_rendered_text": rendered}
    if out_path is not None:
        target_out = _outside_git(Path(out_path))
        target_out.parent.mkdir(parents=True, exist_ok=True)
        if rendered is not None:
            content_out = rendered if rendered.endswith("\n") else rendered + "\n"
            target_out.write_text(content_out, encoding="utf-8")
        else:
            clean_rep = {k: v for k, v in report.items() if not str(k).startswith("_")}
            target_out.write_text(json.dumps(clean_rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return Reply(200, report)


def runs_cmd(
    client: LoopLabClient,
    *,
    study_id: str | None = None,
    active_only: bool = False,
    failed_only: bool = False,
    show_all: bool = False,
    limit: int = 25,
    include_stages: bool = False,
    as_json: bool = False,
) -> Reply:
    """Build a unified compact active/recent attempts, DAG progress, and GPU telemetry summary."""
    from urllib.parse import urlencode
    from looplab.clients.tables import format_runs_table
    from looplab.runtime.runs_view import build_runs_payload, collect_service_gpu_devices

    max_items = max(1, int(limit))
    if getattr(client, "_service", None) is None and client.http is not None:
        q_params: dict[str, str] = {"limit": str(max_items)}
        if study_id:
            q_params["study_id"] = study_id
        if active_only:
            q_params["active"] = "1"
        if failed_only:
            q_params["failed"] = "1"
        if show_all:
            q_params["all"] = "1"
        if include_stages:
            q_params["stages"] = "1"
        with suppress(Exception):
            r_rep = client.http.request("GET", f"/api/runs?{urlencode(q_params)}")
            if r_rep.status < 400 and isinstance(r_rep.body, Mapping) and r_rep.body.get("schema") == "looplab.runs/v1":
                body = dict(r_rep.body)
                if not as_json:
                    body["_rendered_text"] = format_runs_table(body)
                return Reply(200, body)

    snap = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    telemetry_devices: list[Mapping[str, Any]] = []
    extra_runs_kwargs: dict[str, Any] = {}
    if getattr(client, "_service", None) is not None:
        svc = client._service
        telemetry_devices.extend(collect_service_gpu_devices(svc))
        ns_id = (
            getattr(getattr(client, "_access", None), "namespace_id", None)
            or str(snap.get("namespace_id") or "local")
        )
        extra_runs_kwargs["now_utc"] = svc._authority_now()
        extra_runs_kwargs["reporting_config"] = getattr(svc, "_reporting_config", None)
        extra_runs_kwargs["external_publications"] = svc._external_publications(ns_id, study_id)
    elif client.http is not None:
        with suppress(Exception):
            t_rep = client.http.request("GET", "/api/telemetry")
            if t_rep.status < 400 and isinstance(t_rep.body, Mapping):
                for d_item in t_rep.body.get("devices") or ():
                    if isinstance(d_item, Mapping):
                        telemetry_devices.append(d_item)

    body = build_runs_payload(
        snap,
        telemetry_devices=telemetry_devices,
        study_id=study_id,
        active_only=active_only,
        failed_only=failed_only,
        show_all=show_all,
        limit=max_items,
        include_stages=include_stages,
        **extra_runs_kwargs,
    )
    if not as_json:
        body["_rendered_text"] = format_runs_table(body)
    return Reply(200, body)


def leaderboard_cmd(
    client: LoopLabClient,
    *,
    study_id: str | None = None,
    anchor_ref: str | None = None,
    sort_by: str | None = None,
    direction: str | None = None,
    gate_ref: str | None = None,
    include_partial_valid: bool = False,
    limit: int = 30,
    workspace: Path | None = None,
    as_markdown: bool = False,
    out_path: Path | None = None,
    as_json: bool = False,
) -> Reply:
    """Rank VALID_OBSERVED / VALID_PROTECTED attempts using `build_leaderboard`."""
    import json
    from urllib.parse import urlencode
    from looplab.runtime.compare import (
        build_leaderboard,
        format_leaderboard_markdown,
        format_leaderboard_table,
    )

    gate_spec = _load_gate_spec_arg(gate_ref, workspace=workspace, client=client) if gate_ref else None
    max_items = max(1, int(limit))
    report: dict[str, Any] | None = None
    if gate_spec is None and getattr(client, "_service", None) is None and client.http is not None:
        q_params: dict[str, str] = {"limit": str(max_items)}
        if study_id:
            q_params["study_id"] = study_id
        if anchor_ref:
            q_params["anchor"] = anchor_ref
        if sort_by:
            q_params["sort_by"] = sort_by
        if direction:
            q_params["direction"] = direction
        if include_partial_valid:
            q_params["include_partial_valid"] = "1"
        with suppress(Exception):
            lb_rep = client.http.request("GET", f"/api/leaderboard?{urlencode(q_params)}")
            if (
                lb_rep.status < 400
                and isinstance(lb_rep.body, Mapping)
                and lb_rep.body.get("schema") == "looplab.leaderboard/v1"
            ):
                report = dict(lb_rep.body)

    if report is None:
        need_full = study_id is None or (anchor_ref is not None and ":" in anchor_ref)
        snap = client.status(detail="full") if need_full else client.status(study_id=study_id, detail="full")
        report = build_leaderboard(
            snap,
            study_id=study_id,
            anchor_ref=anchor_ref,
            sort_by=sort_by,
            direction=direction,
            gate_spec=gate_spec,
            include_partial_valid=include_partial_valid,
            limit=max_items,
        )

    rendered: str | None = None
    if as_markdown:
        rendered = format_leaderboard_markdown(report)
    elif not as_json:
        rendered = format_leaderboard_table(report)
    if rendered is not None:
        report = {**report, "_rendered_text": rendered}
    if out_path is not None:
        target_out = _outside_git(Path(out_path))
        target_out.parent.mkdir(parents=True, exist_ok=True)
        if rendered is not None:
            content_out = rendered if rendered.endswith("\n") else rendered + "\n"
            target_out.write_text(content_out, encoding="utf-8")
        else:
            clean_rep = {k: v for k, v in report.items() if not str(k).startswith("_")}
            target_out.write_text(json.dumps(clean_rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return Reply(200, report)


def knowledge_query_cmd(
    client: LoopLabClient,
    *,
    query_text: str | None = None,
    kind: str = "Lesson",
    domain: str | None = None,
    study_id: str | None = None,
    proven: bool = False,
    state_dir: Path | None = None,
) -> Reply:
    from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
    from looplab.protocol.dto import GraphQuery, RetrievalQuery, to_wire

    q_clean = (query_text or "").strip()
    snap = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    ns = str(snap.get("namespace_id") or "local")
    incarnation = str(snap.get("store_incarnation_id") or "")
    if kind == "Kill-List":
        guards = [
            g for g in (snap.get("guards") or ())
            if isinstance(g, Mapping)
            and g.get("guard_kind") in {"KILL_LIST_BAN", "EXACT_REPEAT_BLOCK"}
            and (domain is None or g.get("domain_id") == domain)
            and (not q_clean or q_clean.lower() in canonical_json(g).decode().lower())
        ]
        return Reply(200, {"kind": kind, "query": q_clean, "count": len(guards), "items": guards})

    # 1. Use attached in-process knowledge store if available on client._service
    kg_store = getattr(getattr(client, "_service", None), "knowledge", None)
    opened_local_kg: SQLiteKnowledgeStore | None = None
    if kg_store is None:
        sdir = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
        if incarnation and (sdir / f"knowledge-{incarnation}.sqlite").is_file():
            opened_local_kg = SQLiteKnowledgeStore(sdir / f"knowledge-{incarnation}.sqlite")
            kg_store = opened_local_kg
        elif sdir.is_dir():
            kg_files = sorted(sdir.glob("knowledge-*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
            if kg_files:
                opened_local_kg = SQLiteKnowledgeStore(kg_files[0])
                kg_store = opened_local_kg
    try:
        if kg_store is not None:
            actor = getattr(client, "_access", None) or AccessContext("local-owner", ns, "local-kg", "owner")
            if opened_local_kg is not None:
                with suppress(Exception):
                    opened_local_kg.grant_access(ns, actor.principal_id)
            type_ids = () if kind == "All" else (kind,)
            domain_ids = (domain,) if domain else ()
            if q_clean:
                page = kg_store.search(
                    RetrievalQuery(ns, q_clean, domain_ids=domain_ids, limit=100), actor,
                )
                full_by_id = {
                    str(ent["entity_id"]): to_wire(ent)
                    for ent in kg_store.query(
                        GraphQuery(ns, type_ids=type_ids, domain_ids=domain_ids, limit=100), actor,
                    ).entities
                    if isinstance(ent, Mapping) and ent.get("entity_id")
                }
                raw_items = []
                for it in page.items:
                    w = to_wire(it)
                    if kind != "All" and isinstance(w, Mapping) and w.get("type_id") != kind:
                        continue
                    if isinstance(w, Mapping):
                        eid = str(w.get("entity_id") or "")
                        if eid in full_by_id and isinstance(full_by_id[eid], Mapping):
                            w = {**dict(full_by_id[eid]), **dict(w)}
                    raw_items.append(w)
            elif kind == "Problem" and proven:
                page = kg_store.proven_problems(
                    GraphQuery(ns, type_ids=("Problem",), domain_ids=domain_ids, limit=100), actor,
                )
                raw_items = [to_wire(it) for it in (page.entities or page.items)]
            else:
                page = kg_store.query(
                    GraphQuery(ns, type_ids=type_ids, domain_ids=domain_ids, limit=100), actor,
                )
                raw_items = [to_wire(it) for it in (page.entities or page.items)]
            if study_id:
                raw_items = [
                    it for it in raw_items
                    if not isinstance(it, Mapping)
                    or it.get("study_id") in (None, study_id)
                    or (isinstance(it.get("payload"), Mapping) and it["payload"].get("study_id") == study_id)
                    or study_id in canonical_json(it).decode()
                ]
            return Reply(200, {"kind": kind, "query": q_clean, "count": len(raw_items), "items": raw_items})
    finally:
        if opened_local_kg is not None:
            opened_local_kg.close()

    # 2. Fallback over HTTP /api/knowledge or authority snapshot
    if client.http is not None and kind in {"Problem", "Lesson", "Concept", "Hypothesis", "Attempt", "Study"}:
        params: dict[str, str] = {"kind": kind}
        if domain:
            params["domain"] = domain
        if study_id:
            params["study_id"] = study_id
        if proven:
            params["proven"] = "true"
        if q_clean:
            params["q"] = q_clean
        http_rep = client.http.request("GET", "/api/knowledge?" + urlencode(params))
        if http_rep.status < 400 and isinstance(http_rep.body, Mapping):
            items_list = list(http_rep.body.get("items") or ())
            return Reply(200, {"kind": kind, "query": q_clean, "count": len(items_list), "items": items_list})

    pool_key = {
        "Problem": "problems", "Attempt": "attempts", "Study": "studies", "Experiment": "experiments", "Card": "cards",
    }.get(kind, "")
    fallback_items = [
        it for it in (snap.get(pool_key) or ())
        if not q_clean or q_clean.lower() in canonical_json(it).decode().lower()
    ]
    return Reply(200, {"kind": kind, "query": q_clean, "count": len(fallback_items), "items": fallback_items})


def _knowledge_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    action = options.knowledge_action
    if action == "query":
        sdir = getattr(options, "state_dir", None) or getattr(options, "global_state_dir", None)
        return knowledge_query_cmd(
            client,
            query_text=options.query_text,
            kind=options.kind,
            domain=options.domain,
            study_id=options.study_id,
            proven=bool(options.proven),
            state_dir=sdir,
        )
    _, study, _ = _study_context(client, options.study_id)
    if action == "problem":
        payload: dict[str, Any] = {
            "problem_id": options.problem_id,
            "state": options.state,
            "criteria_met": bool(options.criteria_met),
        }
        if options.resolution_criteria:
            payload["resolution_criteria"] = options.resolution_criteria
        if options.severity:
            payload["severity"] = options.severity
        if options.evidence_ref:
            payload["evidence_ref"] = options.evidence_ref
        if options.question_ids:
            payload["question_ids"] = list(options.question_ids)
        req = {
            "kind": "problem",
            "study_id": options.study_id,
            **_fences(study),
            "payload": payload,
        }
        req["idempotency_key"] = "kg-prob-" + content_digest(req)
        return client.invoke("submit", req)
    # action == "lesson"
    snap = client.status(study_id=options.study_id, detail="full")
    ev_refs = list(options.evidence_refs or ())
    scope: dict[str, Any] = {"scope_key": options.scope_key, "summary": options.summary, "study_id": options.study_id}
    if options.attempt_id:
        attempts_map = {r["attempt_id"]: r for r in snap.get("attempts", ())}
        resolved_aid = _resolve_attempt_id(options.attempt_id, attempts_map, options.study_id)
        scope["attempt_id"] = resolved_aid
        if not ev_refs:
            ev_refs = list(attempts_map[resolved_aid].get("evidence_refs") or ())
    if not ev_refs:
        study_facts = (snap.get("study_fact_refs") or {}).get(options.study_id) or snap.get("fact_refs") or ()
        if study_facts:
            ev_refs = [str(study_facts[-1])]
    l_payload: dict[str, Any] = {
        "lesson_id": options.lesson_id,
        "direction_assessment": options.direction,
        "implementation_status": options.impl_status,
        "applicability_scope": scope,
        "evidence_refs": ev_refs,
    }
    l_req = {
        "kind": "lesson",
        "study_id": options.study_id,
        **_fences(study),
        "payload": l_payload,
    }
    l_req["idempotency_key"] = "kg-les-" + content_digest(l_req)
    return client.invoke("submit", l_req)


def build_and_store_bundle_cmd(
    client: LoopLabClient,
    attempt_id: str,
    *,
    study_id: str | None = None,
    state_dir: Path | None = None,
    out_path: Path | None = None,
    control_attempt_id: str | None = None,
) -> Reply:
    from hashlib import sha256
    import json

    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.protocol.dto import BlobPut
    from looplab.runtime.receipts import build_report_bundle

    need_full = study_id is None or (control_attempt_id is not None and ":" in control_attempt_id)
    snap = client.status(detail="full") if need_full else client.status(study_id=study_id, detail="full")
    attempts_map = {r["attempt_id"]: r for r in snap.get("attempts", ())}
    resolved_aid = _resolve_attempt_id(attempt_id, attempts_map, study_id)
    artifacts = None
    access = getattr(client, "_access", None)
    if getattr(client, "_service", None) is not None and client._service.artifacts is not None:
        artifacts = client._service.artifacts
    else:
        sdir = Path(state_dir).resolve() if state_dir is not None else _state_dir().resolve()
        art_dir = sdir / "artifacts"
        if art_dir.is_dir():
            artifacts = LocalCASArtifactStore(art_dir)
            if access is None:
                ns = str(snap.get("namespace_id") or "local")
                access = AccessContext("local-owner", ns, "local-cli", "owner")
    bundle = build_report_bundle(
        snap, resolved_aid, artifacts=artifacts, access=access, control_attempt_id=control_attempt_id,
    )
    raw = canonical_json(bundle)
    bundle_sha = sha256(raw).hexdigest()
    if artifacts is not None and access is not None:
        try:
            put_rcpt = artifacts.put(
                BlobPut(media_type="application/json", size_bytes=len(raw), expected_sha256=bundle_sha),
                (raw,),
                access,
            )
            bundle_sha = put_rcpt.ref.sha256
        except Exception:  # noqa: BLE001 — read-only CAS still returns deterministic digest
            pass
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return Reply(200, {"bundle_ref": bundle_sha, "attempt_id": resolved_aid, "bundle": bundle})


def report_ack_cmd(client: LoopLabClient, *, obligation_id: str, card_payload: Mapping[str, Any]) -> Reply:
    snap = client.status(detail="full")
    obs = {row["obligation_id"]: row for row in snap.get("obligations", ())}
    matched_id = obligation_id
    if matched_id not in obs:
        prefix_matches = [oid for oid in obs if oid.startswith(obligation_id)]
        if len(prefix_matches) != 1:
            raise ValueError(f"Report obligation {obligation_id!r} not found or ambiguous")
        matched_id = prefix_matches[0]
    ob = obs[matched_id]
    study_id = ob["study_id"]
    claim_rev = (ob.get("claim") or {}).get("claim_rev")
    if ob.get("state") in {"PENDING", "OPEN", "RETRY_WAIT"} or claim_rev is None:
        claim_reply = client.invoke("next", {
            "study_id": study_id,
            "kinds": [ob["kind"]],
            "claim": True,
            "target_obligation_id": matched_id,
            "idempotency_key": f"report-claim-{matched_id}-{ob.get('claim_rev', 0)}",
        })
        if claim_reply.status >= 400:
            return claim_reply
        ob = claim_reply.body.get("response", {}).get("obligation", ob)
        claim_rev = (ob.get("claim") or {}).get("claim_rev")
    ack_reply = client.invoke("ack", {
        "obligation_id": matched_id,
        "claim_rev": int(claim_rev or 1),
        "status": "ok",
        "envelope": ob["envelope"],
        "payload": dict(card_payload),
        "idempotency_key": "report-ack-" + content_digest((matched_id, claim_rev, card_payload)),
    })
    if ack_reply.status >= 400:
        return ack_reply
    acked_ob = ack_reply.body.get("response", {}).get("obligation", {})
    rcpt = acked_ob.get("receipt") or {}
    if acked_ob.get("state") != "SATISFIED" or not rcpt.get("accepted"):
        return Reply(422, {
            "obligation": acked_ob,
            "accepted": False,
            "reason": rcpt.get("reason") or "Report obligation failed acceptance verification",
        })
    return Reply(200, {"obligation": acked_ob, "accepted": True, "evidence_ref": rcpt.get("evidence_ref")})


def _eval_validation_json(doc: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Fail-closed evaluation of a validator JSON summary."""
    err_val = doc.get("errors")
    err_cnt = doc.get("errors_count")
    has_errors = (
        (type(err_val) is int and err_val > 0)
        or (isinstance(err_val, (list, tuple)) and len(err_val) > 0)
        or (type(err_cnt) is int and err_cnt > 0)
        or doc.get("overall_ok") is False
        or doc.get("passed") is False
        or doc.get("ok") is False
        or doc.get("validator_passed") is False
    )
    if has_errors:
        reason = str(doc.get("reason") or doc.get("error") or "Validation report recorded errors")
        return False, reason
    has_positive = (
        doc.get("overall_ok") is True
        or doc.get("passed") is True
        or doc.get("ok") is True
        or doc.get("validator_passed") is True
        or (type(err_val) is int and err_val == 0)
        or (isinstance(err_val, (list, tuple)) and len(err_val) == 0)
        or (type(err_cnt) is int and err_cnt == 0)
    )
    if not has_positive:
        return False, "Validation report lacks an explicit pass indicator (errors=0 / overall_ok=true / passed=true)"
    return True, None


def _run_reporting_validator_cmd(
    *,
    validator_cmd: Sequence[str] | None,
    validator_script: str | None,
    workspace: Path,
    study_id: str,
    target_ref: str | None,
    version: str | None,
    timeout_s: float = 30.0,
) -> tuple[bool, dict[str, Any], str | None]:
    """Run configured project report validator command strictly on CPU (CUDA_VISIBLE_DEVICES='')."""
    import json
    import subprocess

    from looplab.runtime.workspace import contained_path

    if not validator_cmd and not validator_script:
        return False, {}, "No validator_cmd or validator_script configured in .looplab/reporting.yaml"
    page_id = ""
    if target_ref and ":" in target_ref:
        page_id = target_ref.rpartition(":")[2].strip()
    elif target_ref:
        page_id = target_ref.strip()
    with scratch_tempdir(prefix="looplab-rep-pub-val-") as tmp:
        output_json = Path(tmp) / "validator_output.json"
        subs = {
            "study_id": study_id,
            "target_ref": target_ref or "",
            "page_id": page_id,
            "version": version or "",
            "output_json": str(output_json),
        }
        if validator_cmd:
            argv = [str(tok).format(**subs) for tok in validator_cmd]
        else:
            script_p = Path(str(validator_script))
            if not script_p.is_absolute():
                script_p = contained_path(workspace, str(validator_script))
            argv = [sys.executable, str(script_p)]
        env = {
            **os.environ,
            "CUDA_VISIBLE_DEVICES": "",
            "LOOPLAB_STUDY_ID": study_id,
            "LOOPLAB_REPORT_TARGET_REF": target_ref or "",
            "LOOPLAB_REPORT_PAGE_ID": page_id,
            "LOOPLAB_REPORT_VERSION": version or "",
            "LOOPLAB_REPORT_OUTPUT_JSON": str(output_json),
        }
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=max(1.0, float(timeout_s)),
                cwd=str(workspace), env=env,
            )
        except subprocess.TimeoutExpired:
            return False, {"timed_out": True}, "Configured report validator timed out"
        except OSError as exc:
            return False, {"error": str(exc)}, f"Configured report validator failed to start: {exc}"

        parsed: dict[str, Any] = {}
        for raw_src in (
            output_json.read_text(encoding="utf-8") if output_json.is_file() else "",
            proc.stdout.strip(),
        ):
            if raw_src:
                try:
                    val = json.loads(raw_src)
                    if isinstance(val, Mapping):
                        parsed = dict(val)
                        break
                except ValueError:
                    continue
        if proc.returncode != 0:
            reason = str(
                parsed.get("reason")
                or proc.stderr.strip()
                or f"Report validator exited with status {proc.returncode}"
            )
            parsed.setdefault("exit_code", proc.returncode)
            parsed["overall_ok"] = False
            return False, parsed, reason
        if parsed:
            ok_json, reason_json = _eval_validation_json(parsed)
            if not ok_json:
                return False, parsed, reason_json
            return True, parsed, None
        return True, {"exit_code": 0, "overall_ok": True}, None


def report_status_cmd(
    client: LoopLabClient,
    *,
    study_id: str | None = None,
    workspace: Path | None = None,
    as_table: bool = False,
) -> Reply:
    """Inspect current reporting freshness, pending obligations, and REPORT_STALE alerts."""
    from looplab.clients.tables import format_report_status_table
    from looplab.core.policy import compute_reporting_debt
    from looplab.runtime.project_config import load_project_reporting

    snap = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    local_reporting: dict[str, object] = {}
    eff_rep_ws = _resolve_effective_workspace(workspace, client, require_safe_root=False)
    if workspace is not None or (eff_rep_ws / ".looplab").is_dir():
        with suppress(Exception):
            local_reporting = load_project_reporting(eff_rep_ws)
    server_debt = snap.get("reporting_debt") if isinstance(snap.get("reporting_debt"), Mapping) else None
    if server_debt is not None and not local_reporting:
        debt = dict(server_debt)
    else:
        ext_pubs: tuple[Mapping[str, object], ...] = ()
        now_utc = None
        merged_cfg: dict[str, object] = {}
        if getattr(client, "_service", None) is not None:
            svc = client._service
            merged_cfg.update(getattr(svc, "_reporting_config", {}) or {})
            ns_id = (
                getattr(getattr(client, "_access", None), "namespace_id", None)
                or str(snap.get("namespace_id") or "local")
            )
            ext_pubs = svc._external_publications(ns_id, study_id)
            now_utc = svc._authority_now()
        merged_cfg.update(local_reporting)
        debt = compute_reporting_debt(
            snap,
            reporting_config=merged_cfg or None,
            study_id=study_id,
            now_utc=now_utc,
            external_publications=ext_pubs,
        )
    body: dict[str, Any] = {
        "schema": "looplab.reporting-status/v1",
        "study_id": study_id,
        "reporting_debt": debt,
        "pending_report_obligations": list(debt.get("open_obligations") or ()),
        "report_stale": bool(debt.get("report_stale")),
    }
    if as_table:
        body["_rendered_text"] = format_report_status_table(body)
    return Reply(200, body)


def report_record_cmd(
    client: LoopLabClient,
    *,
    study_id: str | None = None,
    obligation_id: str | None = None,
    target_ref: str | None = None,
    connector_id: str | None = None,
    version: str | None = None,
    attempt_ids: Sequence[str] | None = None,
    validation_report_path: Path | None = None,
    validation_passed: bool | None = None,
    run_validator: bool = False,
    evidence_ref: str | None = None,
    published_at_utc: str | None = None,
    notes: str | None = None,
    workspace: Path | None = None,
    state_dir: Path | None = None,
) -> Reply:
    """Record a validated external report publication and close open report_publication obligations (fail-closed)."""
    from hashlib import sha256
    import json

    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.core.policy import (
        REPORT_PUBLICATION_KIND,
        find_configured_target,
        policy_for_target,
        resolve_reporting_policy,
    )
    from looplab.protocol.dto import BlobPut
    from looplab.runtime.project_config import load_project_reporting

    snap = client.status(study_id=study_id, detail="full") if study_id else client.status(detail="full")
    all_obs = [row for row in (snap.get("obligations") or ()) if isinstance(row, Mapping)]
    obs_by_id = {str(row["obligation_id"]): row for row in all_obs if row.get("obligation_id")}
    active_states = {"PENDING", "OPEN", "CLAIMED", "RUNNING", "RETRY_WAIT", "NEEDS_BACKFILL"}
    req_target_ref = target_ref.strip() if isinstance(target_ref, str) and target_ref.strip() else None

    def _ob_target_ref(ob_row: Mapping[str, Any]) -> str | None:
        env = ob_row.get("envelope")
        ctx = env.get("context", {}) if isinstance(env, Mapping) else {}
        raw = ctx.get("target_ref") if isinstance(ctx, Mapping) else None
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    explicit_ob: Mapping[str, Any] | None = None
    if obligation_id:
        matched_id = obligation_id
        if matched_id not in obs_by_id:
            pref = [oid for oid in obs_by_id if oid.startswith(obligation_id)]
            if len(pref) != 1:
                raise ValueError(f"Report obligation {obligation_id!r} not found or ambiguous")
            matched_id = pref[0]
        explicit_ob = obs_by_id[matched_id]
        if study_id is None and explicit_ob.get("study_id"):
            study_id = str(explicit_ob["study_id"])

    resolved_study_id = study_id
    if resolved_study_id is None:
        open_rep_obs = [
            row for row in all_obs
            if row.get("kind") == REPORT_PUBLICATION_KIND
            and row.get("state") in active_states
            and row.get("study_id")
        ]
        if req_target_ref is not None:
            matching_target_studies = sorted({
                str(row["study_id"])
                for row in open_rep_obs
                if _ob_target_ref(row) == req_target_ref
            })
            if len(matching_target_studies) == 1:
                resolved_study_id = matching_target_studies[0]
        if resolved_study_id is None:
            indebted_studies = sorted({str(row["study_id"]) for row in open_rep_obs})
            if len(indebted_studies) == 1:
                resolved_study_id = indebted_studies[0]
            else:
                open_studies = [
                    str(s["study_id"]) for s in (snap.get("studies") or ())
                    if isinstance(s, Mapping) and s.get("state") == "OPEN" and s.get("study_id")
                ]
                if len(open_studies) == 1:
                    resolved_study_id = open_studies[0]
                else:
                    raise ValueError("Specify --study <STUDY_ID> or --obligation <OBLIGATION_ID>")

    study_row = next(
        (s for s in (snap.get("studies") or ()) if isinstance(s, Mapping) and s.get("study_id") == resolved_study_id),
        None,
    )
    if study_row is None:
        raise ValueError(f"Study {resolved_study_id!r} is unavailable")
    rev_row = next(
        (
            r for r in (snap.get("revisions") or ())
            if isinstance(r, Mapping)
            and r.get("study_id") == resolved_study_id
            and r.get("protocol_rev") == study_row.get("protocol_rev")
        ),
        None,
    )

    ws_root = _resolve_effective_workspace(workspace, client, require_safe_root=False)
    local_rep_cfg: dict[str, object] = {}
    if getattr(client, "_service", None) is not None:
        local_rep_cfg.update(getattr(client._service, "_reporting_config", {}) or {})
    with suppress(Exception):
        local_rep_cfg.update(load_project_reporting(ws_root))
    base_policy = resolve_reporting_policy(local_rep_cfg or None, rev_row)

    if explicit_ob is not None:
        target_obs = [explicit_ob]
    else:
        study_open_obs = [
            row for row in all_obs
            if row.get("study_id") == resolved_study_id
            and row.get("kind") == REPORT_PUBLICATION_KIND
            and row.get("state") in active_states
        ]
        if req_target_ref is not None:
            exact_matches = [row for row in study_open_obs if _ob_target_ref(row) == req_target_ref]
            if exact_matches:
                target_obs = exact_matches
            elif study_open_obs and all(_ob_target_ref(row) is None for row in study_open_obs):
                target_obs = study_open_obs
            else:
                target_obs = []
        else:
            distinct_refs = sorted({
                ref for ref in (_ob_target_ref(row) for row in study_open_obs) if ref is not None
            })
            if len(distinct_refs) > 1:
                raise ValueError(
                    f"Study {resolved_study_id!r} has multiple open report targets ({', '.join(distinct_refs)}); "
                    "specify --target-ref <REF> or --obligation <OBLIGATION_ID>"
                )
            target_obs = study_open_obs

    ob_ctx_first = (
        target_obs[0].get("envelope", {}).get("context", {})
        if target_obs and isinstance(target_obs[0].get("envelope"), Mapping) else {}
    )
    eff_target_ref = (
        req_target_ref
        or (str(ob_ctx_first.get("target_ref")).strip() if ob_ctx_first.get("target_ref") else None)
        or base_policy.target_ref
    )
    matched_target_cfg = find_configured_target(local_rep_cfg or None, eff_target_ref)
    policy = policy_for_target(base_policy, matched_target_cfg) if matched_target_cfg is not None else base_policy
    eff_connector_id = (
        (connector_id.strip() if isinstance(connector_id, str) and connector_id.strip() else None)
        or (str(ob_ctx_first.get("connector_id")).strip() if ob_ctx_first.get("connector_id") else None)
        or policy.connector_id
    )
    eff_validator_cmd = tuple(policy.validator_cmd)
    if not eff_validator_cmd and isinstance(ob_ctx_first.get("validator_cmd"), (list, tuple)):
        eff_validator_cmd = tuple(str(x) for x in ob_ctx_first["validator_cmd"] if str(x).strip())
    eff_validator_script = policy.validator_script or (
        str(ob_ctx_first["validator_script"]) if ob_ctx_first.get("validator_script") else None
    )

    validation_summary: dict[str, Any] = {}
    validation_report_ref: str | None = None
    report_passed: bool | None = None
    failure_reason: str | None = None

    if validation_report_path is not None:
        raw_bytes = Path(validation_report_path).read_bytes()
        parsed_report = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed_report, Mapping):
            raise ValueError("Validation report file must contain a JSON object")
        validation_summary = dict(parsed_report)
        report_sha = sha256(raw_bytes).hexdigest()
        validation_report_ref = report_sha
        artifacts = None
        access = getattr(client, "_access", None)
        if getattr(client, "_service", None) is not None and client._service.artifacts is not None:
            artifacts = client._service.artifacts
        elif state_dir is not None and (Path(state_dir).resolve() / "artifacts").is_dir():
            artifacts = LocalCASArtifactStore(Path(state_dir).resolve() / "artifacts")
            if access is None:
                ns = str(snap.get("namespace_id") or "local")
                access = AccessContext("local-owner", ns, "local-cli", "owner")
        if artifacts is not None and access is not None:
            with suppress(Exception):
                put_r = artifacts.put(
                    BlobPut(media_type="application/json", size_bytes=len(raw_bytes), expected_sha256=report_sha),
                    (raw_bytes,),
                    access,
                )
                validation_report_ref = put_r.ref.sha256
        report_passed, failure_reason = _eval_validation_json(validation_summary)

    cmd_passed: bool | None = None
    should_run_cmd = bool(run_validator) or (
        validation_report_path is None
        and validation_passed is None
        and bool(eff_validator_cmd or eff_validator_script)
    )
    if should_run_cmd:
        cmd_ok, cmd_summary, cmd_reason = _run_reporting_validator_cmd(
            validator_cmd=eff_validator_cmd or None,
            validator_script=eff_validator_script,
            workspace=ws_root,
            study_id=resolved_study_id,
            target_ref=eff_target_ref,
            version=version,
            timeout_s=float(local_rep_cfg.get("validator_timeout_s", 30.0) or 30.0),
        )
        cmd_passed = cmd_ok
        if cmd_summary:
            validation_summary = {**validation_summary, **cmd_summary}
        if not cmd_ok and failure_reason is None:
            failure_reason = cmd_reason

    if validation_passed is False:
        effective_passed = False
        failure_reason = failure_reason or "Caller indicated validator did not pass (--no-validation-passed)"
    elif report_passed is False or cmd_passed is False:
        effective_passed = False
        failure_reason = failure_reason or "Report validator reported failure (fail-closed)"
    elif report_passed is True or cmd_passed is True or validation_passed is True:
        effective_passed = True
    else:
        effective_passed = False
        failure_reason = (
            "Missing validator confirmation (fail-closed): pass --validation-report <json>, "
            "--run-validator, or --validation-passed"
        )

    val_ver = (
        validation_summary.get("version")
        or validation_summary.get("page_version")
        or validation_summary.get("new_version")
    )
    if not val_ver and isinstance(validation_summary.get("pages"), (list, tuple)):
        for p_item in validation_summary["pages"]:
            if isinstance(p_item, Mapping):
                cand_ver = p_item.get("new_version") or p_item.get("version")
                if cand_ver is not None and str(cand_ver).strip():
                    val_ver = cand_ver
                    break
    eff_version = (
        (str(version).strip() if version is not None and str(version).strip() else None)
        or (str(val_ver).strip() if val_ver is not None and str(val_ver).strip() else None)
    )
    if not eff_target_ref:
        raise ValueError(
            "Report target_ref is required (pass --target-ref or configure target_ref in .looplab/reporting.yaml)",
        )
    if not eff_version:
        if effective_passed:
            raise ValueError(
                "Report version is required (pass --version <VER> or include version in validation report)",
            )
        eff_version = "unverified"

    if attempt_ids is not None:
        covered_ids = [str(a).strip() for a in attempt_ids if str(a).strip()]
    else:
        covered_ids = []
        for ob_item in target_obs:
            o_env = ob_item.get("envelope")
            o_ctx = o_env.get("context", {}) if isinstance(o_env, Mapping) else {}
            for aid in o_ctx.get("pending_attempt_ids") or ():
                if isinstance(aid, str) and aid.strip() and aid.strip() not in covered_ids:
                    covered_ids.append(aid.strip())
        if not covered_ids:
            covered_ids = [
                str(a["attempt_id"]) for a in (snap.get("attempts") or ())
                if isinstance(a, Mapping)
                and a.get("study_id") == resolved_study_id
                and a.get("state") != "SUPERSEDED"
                and a.get("attempt_id")
            ]

    pub_payload: dict[str, Any] = {
        "study_id": resolved_study_id,
        "target_ref": eff_target_ref,
        "connector_id": eff_connector_id,
        "version": eff_version,
        "covered_attempt_ids": covered_ids,
        "validator_passed": effective_passed,
    }
    if published_at_utc:
        pub_payload["published_at_utc"] = published_at_utc
    if evidence_ref:
        pub_payload["evidence_ref"] = evidence_ref
    if validation_report_ref:
        pub_payload["validation_report_ref"] = validation_report_ref
    if validation_summary:
        pub_payload["validation_summary"] = validation_summary
    if failure_reason:
        pub_payload["failure_reason"] = failure_reason
    if notes:
        pub_payload["notes"] = notes

    # Proactive publication when no report_publication obligation is currently open
    if not target_obs:
        if not effective_passed:
            return Reply(422, {
                "accepted": False,
                "validator_passed": False,
                "study_id": resolved_study_id,
                "target_ref": eff_target_ref,
                "version": eff_version,
                "closed_obligations": [],
                "open_obligations": [],
                "reason": failure_reason or "Validation failed (fail-closed)",
            })
        open_req: dict[str, Any] = {
            "kind": "amend",
            "study_id": resolved_study_id,
            **_fences(study_row),
            "payload": {
                "reason": f"Record validated report publication ({eff_target_ref} v{eff_version})",
                "plan": {
                    "obligations": [{
                        "kind": REPORT_PUBLICATION_KIND,
                        "reason": "manual",
                        "target_ref": eff_target_ref,
                        "pending_attempt_ids": covered_ids,
                    }],
                },
            },
        }
        open_req["idempotency_key"] = "report-rec-open-" + content_digest((
            resolved_study_id, eff_target_ref, eff_version, covered_ids, study_row.get("protocol_rev"),
        ))
        open_reply = client.invoke("submit", open_req)
        if open_reply.status >= 400:
            return open_reply
        created_ids = list(open_reply.body.get("response", {}).get("created_obligations") or ())
        fresh_snap = client.status(study_id=resolved_study_id, detail="full")
        fresh_obs = {
            str(r["obligation_id"]): r for r in (fresh_snap.get("obligations") or ())
            if isinstance(r, Mapping) and r.get("obligation_id")
        }
        target_obs = [fresh_obs[oid] for oid in created_ids if oid in fresh_obs]
        if not target_obs:
            target_obs = [
                r for r in fresh_obs.values()
                if r.get("kind") == REPORT_PUBLICATION_KIND
                and r.get("state") in active_states
                and _ob_target_ref(r) == eff_target_ref
            ]

    closed_ids: list[str] = []
    still_open_ids: list[str] = []
    acked_obs: list[dict[str, Any]] = []
    last_reason: str | None = failure_reason
    last_evidence_ref: str | None = evidence_ref
    last_published_at: str | None = published_at_utc

    for ob_item in target_obs:
        oid = str(ob_item["obligation_id"])
        rep = report_ack_cmd(client, obligation_id=oid, card_payload=pub_payload)
        if rep.status >= 400:
            acked_o = rep.body.get("obligation")
            if isinstance(acked_o, Mapping):
                acked_obs.append(dict(acked_o))
            still_open_ids.append(oid)
            err_msg = (rep.body.get("error") or {}).get("message") if isinstance(rep.body.get("error"), Mapping) else ""
            last_reason = str(rep.body.get("reason") or err_msg or last_reason or "Validation failed")
        else:
            acked_o = rep.body.get("obligation")
            if isinstance(acked_o, Mapping):
                acked_obs.append(dict(acked_o))
                rcpt = acked_o.get("receipt") if isinstance(acked_o.get("receipt"), Mapping) else {}
                rcpt_p = rcpt.get("payload") if isinstance(rcpt.get("payload"), Mapping) else {}
                if rcpt.get("evidence_ref"):
                    last_evidence_ref = str(rcpt["evidence_ref"])
                if rcpt_p.get("published_at_utc"):
                    last_published_at = str(rcpt_p["published_at_utc"])
            closed_ids.append(oid)

    if still_open_ids or not effective_passed:
        return Reply(422, {
            "accepted": False,
            "validator_passed": False,
            "study_id": resolved_study_id,
            "target_ref": eff_target_ref,
            "version": eff_version,
            "covered_attempt_ids": covered_ids,
            "closed_obligations": closed_ids,
            "open_obligations": still_open_ids,
            "obligations": acked_obs,
            "reason": last_reason or "Report publication rejected by fail-closed validator gate",
        })
    return Reply(200, {
        "accepted": True,
        "validator_passed": True,
        "study_id": resolved_study_id,
        "target_ref": eff_target_ref,
        "connector_id": eff_connector_id,
        "version": eff_version,
        "published_at_utc": last_published_at,
        "covered_attempt_ids": covered_ids,
        "evidence_ref": last_evidence_ref,
        "validation_report_ref": validation_report_ref,
        "closed_obligations": closed_ids,
        "obligations": acked_obs,
    })


def _report_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    import json

    from looplab.runtime.receipts import render_report_bundle_markdown

    sdir = getattr(options, "state_dir", None) or getattr(options, "global_state_dir", None)
    if options.report_action == "bundle":
        return build_and_store_bundle_cmd(
            client,
            options.attempt_id,
            study_id=options.study_id,
            state_dir=sdir,
            out_path=options.out,
            control_attempt_id=getattr(options, "vs_anchor", None),
        )
    if options.report_action == "export":
        b_rep = build_and_store_bundle_cmd(
            client,
            options.attempt_id,
            study_id=options.study_id,
            state_dir=sdir,
            control_attempt_id=getattr(options, "vs_anchor", None),
        )
        if b_rep.status >= 400:
            return b_rep
        bundle = b_rep.body["bundle"]
        gate_eval: dict[str, Any] | None = None
        if getattr(options, "gate", None):
            v_rep = verdict_evaluate_cmd(
                client,
                attempt_ref=b_rep.body["attempt_id"],
                gate_ref=options.gate,
                study_id=bundle.get("study_id"),
                vs=getattr(options, "vs_anchor", None) or (
                    f"{bundle['control_study_id']}:{bundle['control_attempt_id']}"
                    if bundle.get("control_attempt_id") else None
                ),
                workspace=getattr(options, "workspace", None),
                record=False,
            )
            if v_rep.status < 400:
                gate_eval = v_rep.body.get("gate_evaluation")
        if options.export_format == "json":
            export_obj = {
                "bundle_ref": b_rep.body["bundle_ref"],
                "bundle": bundle,
                **({"gate_evaluation": gate_eval} if gate_eval is not None else {}),
            }
            if options.out is not None:
                options.out.parent.mkdir(parents=True, exist_ok=True)
                options.out.write_text(json.dumps(export_obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return Reply(200, export_obj)
        md_text = render_report_bundle_markdown(bundle, gate_evaluation=gate_eval)
        if options.out is not None:
            options.out.parent.mkdir(parents=True, exist_ok=True)
            options.out.write_text(md_text, encoding="utf-8")
        return Reply(200, {
            "bundle_ref": b_rep.body["bundle_ref"],
            "attempt_id": b_rep.body["attempt_id"],
            "format": "markdown",
            "markdown": md_text,
            **({"gate_evaluation": gate_eval} if gate_eval is not None else {}),
            "_rendered_text": md_text,
        })
    if options.report_action == "ack":
        raw_card = Path(options.card_file).read_text(encoding="utf-8")
        parsed_card = json.loads(raw_card)
        if not isinstance(parsed_card, Mapping):
            raise ValueError("Report card file must contain a JSON object")
        return report_ack_cmd(client, obligation_id=options.obligation_id, card_payload=parsed_card)
    if options.report_action in {"record", "publish"}:
        parsed_attempts = (
            [tok.strip() for tok in str(options.attempt_ids).split(",") if tok.strip()]
            if getattr(options, "attempt_ids", None) else None
        )
        return report_record_cmd(
            client,
            study_id=options.study_id,
            obligation_id=options.obligation_id,
            target_ref=options.target_ref,
            connector_id=options.connector_id,
            version=options.version,
            attempt_ids=parsed_attempts,
            validation_report_path=options.validation_report,
            validation_passed=options.validation_passed,
            run_validator=bool(options.run_validator),
            evidence_ref=options.evidence_ref,
            published_at_utc=options.published_at_utc,
            notes=options.notes,
            workspace=options.workspace,
            state_dir=sdir,
        )
    if options.report_action == "status":
        return report_status_cmd(
            client,
            study_id=options.study_id,
            workspace=options.workspace,
            as_table=bool(getattr(options, "as_table", False)) and not bool(getattr(options, "as_json", False)),
        )
    # ll report open <attempt_id>
    snap = client.status(study_id=options.study_id, detail="full") if options.study_id else client.status(detail="full")
    attempts_map = {r["attempt_id"]: r for r in snap.get("attempts", ())}
    resolved_aid = _resolve_attempt_id(options.attempt_id, attempts_map, options.study_id)
    study_id = options.study_id or attempts_map[resolved_aid]["study_id"]
    _, study, _ = _study_context(client, study_id)
    request = {
        "kind": "amend",
        "study_id": study_id,
        **_fences(study),
        "payload": {
            "reason": f"Open author_report_card obligation for {resolved_aid}",
            "plan": {"obligations": [{"kind": "author_report_card", "attempt_id": resolved_aid}]},
        },
    }
    request["idempotency_key"] = "report-open-" + content_digest((study_id, resolved_aid, study.get("protocol_rev")))
    return _compact_amend_reply(client.invoke("submit", request), full=False)


def batch_eval_cmd(
    client: LoopLabClient,
    *,
    study_id: str,
    eval_contract_id: str,
    attempts_raw: str | Sequence[str],
    output_key: str = "predictions",
    from_manifest_raw: str | Mapping[str, str] | None = None,
    cpus: int = 2,
    preview: bool = False,
    workspace: Path | None = None,
) -> Reply:
    from looplab.protocol.dto import to_wire
    from looplab.runtime.project_config import discover_project_config

    snap, study, revision = _study_context(client, study_id)
    active_contracts = {row["eval_contract_id"]: row for row in revision.get("eval_contracts", ())}
    if eval_contract_id not in active_contracts:
        hint = f"ll amend {study_id} --add-contract {eval_contract_id}"
        msg = f"Contract {eval_contract_id!r} is not registered in active ProtocolRevision of study {study_id!r}"
        ws = _resolve_effective_workspace(workspace, client, require_safe_root=False)
        if (ws / ".looplab" / "evaluators.yaml").is_file():
            try:
                cfg = discover_project_config(ws)
                if any(c.eval_contract_id == eval_contract_id for c in cfg.contracts):
                    msg += " (found locally in .looplab/evaluators.yaml)"
            except Exception:  # noqa: BLE001
                pass
        return Reply(422, {
            "error": {"code": "INVALID_REQUEST", "message": msg, "retryable": False},
            "hint": hint,
        })

    if isinstance(attempts_raw, str):
        raw_list = [tok.strip() for tok in attempts_raw.split(",") if tok.strip()]
    else:
        raw_list = [str(tok).strip() for tok in attempts_raw if str(tok).strip()]
    if not raw_list:
        raise ValueError("--attempts requires at least one attempt ID")

    attempts_map = {r["attempt_id"]: r for r in snap.get("attempts", ()) if r.get("study_id") == study_id}
    manifest_overrides: dict[str, str] = {}
    if isinstance(from_manifest_raw, Mapping):
        for k, v in from_manifest_raw.items():
            manifest_overrides[_resolve_attempt_id(str(k), attempts_map, study_id)] = str(v).strip().lower()
    elif isinstance(from_manifest_raw, str) and from_manifest_raw.strip():
        for pair in from_manifest_raw.split(","):
            if "=" not in pair:
                raise ValueError("--from-manifest entries must have format attempt_id=sha256")
            k, v = pair.split("=", 1)
            manifest_overrides[_resolve_attempt_id(k.strip(), attempts_map, study_id)] = v.strip().lower()

    stages_by_attempt: dict[str, list[dict[str, Any]]] = {}
    for st in snap.get("stages", ()):
        stages_by_attempt.setdefault(st["attempt_id"], []).append(st)
    exps_by_id = {r["experiment_id"]: r for r in snap.get("experiments", ())}

    plans: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    for raw_aid in raw_list:
        aid = _resolve_attempt_id(raw_aid, attempts_map, study_id)
        manifest_sha = manifest_overrides.get(aid)
        if not manifest_sha:
            att_stages = stages_by_attempt.get(aid, ())
            predict_stages = [
                st for st in att_stages
                if st.get("state") in {"SUCCEEDED", "REUSED"}
                and st.get("output_manifest_ref")
                and (
                    st.get("role") == "predict"
                    or (isinstance(st.get("spec"), Mapping) and output_key in (st["spec"].get("outputs") or {}))
                )
            ]
            if predict_stages:
                chosen = max(predict_stages, key=lambda s: (s.get("run_no", 1), s.get("role") == "predict"))
                manifest_sha = str(chosen["output_manifest_ref"])
        if not manifest_sha:
            raise ValueError(
                f"Attempt {aid!r} has no settled stage producing output {output_key!r}; "
                "pass --from-manifest <attempt=sha256> or verify the predict stage output."
            )
        contract_sha = str(active_contracts[eval_contract_id].get("closure_sha256") or "")
        eval_suffix = content_digest((aid, eval_contract_id, contract_sha, manifest_sha))[:10]
        eval_aid = f"eval-{aid[:24]}-{eval_contract_id[:16]}-{eval_suffix[:8]}"
        stage_spec = StageSpec(
            "score", "score", (),
            inputs={output_key: f"artifact:{manifest_sha}"},
            resources=ResourceSpec(cpu_cores=max(1, int(cpus)), accelerator_count=0),
            evaluator_ref=f"contract:{eval_contract_id}",
        )
        parent_exp = exps_by_id.get(attempts_map[aid]["experiment_id"])
        eval_payload: dict[str, Any] = {
            "attempt_id": eval_aid,
            "parent_attempt_id": aid,
            "eval_contract_id": eval_contract_id,
            "stages": [to_wire(stage_spec)],
        }
        parent_contract = parent_exp.get("eval_contract") if isinstance(parent_exp, Mapping) else None
        if (
            isinstance(parent_exp, Mapping)
            and isinstance(parent_contract, Mapping)
            and (
                parent_contract.get("eval_contract_id") != eval_contract_id
                or parent_contract.get("closure_sha256") != contract_sha
            )
        ):
            eval_payload["experiment_id"] = f"{parent_exp['experiment_id']}:eval:{eval_contract_id}:{eval_suffix}"
        req: dict[str, Any] = {
            "kind": "eval",
            "study_id": study_id,
            **_fences(study),
            "idempotency_key": "batch-eval-" + content_digest((study_id, aid, eval_contract_id, contract_sha, manifest_sha)),
            "payload": eval_payload,
        }
        plans.append({
            "parent_attempt_id": aid,
            "eval_attempt_id": eval_aid,
            "eval_contract_id": eval_contract_id,
            "manifest_ref": manifest_sha,
            "accelerator_count": 0,
            "cpu_cores": max(1, int(cpus)),
        })
        requests.append(req)

    if preview:
        return Reply(200, {
            "preview": True,
            "study_id": study_id,
            "eval_contract_id": eval_contract_id,
            "count": len(plans),
            "plans": plans,
        })

    eval_attempt_ids: list[str] = []
    results: list[dict[str, Any]] = []
    first_err: int | None = None
    for req in requests:
        reply = client.invoke("submit", req)
        if reply.status >= 400 and first_err is None:
            first_err = reply.status
        else:
            aid_out = reply.body.get("response", {}).get("attempt", {}).get("attempt_id")
            if aid_out:
                eval_attempt_ids.append(aid_out)
        results.append(reply.body)
    return Reply(first_err if first_err is not None else 200, {
        "study_id": study_id,
        "eval_contract_id": eval_contract_id,
        "eval_attempt_ids": eval_attempt_ids,
        "count": len(eval_attempt_ids),
        "results": results,
    })


def _eval_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    return batch_eval_cmd(
        client,
        study_id=options.study_id,
        eval_contract_id=options.eval_contract_id,
        attempts_raw=options.attempts,
        output_key=options.output_key,
        from_manifest_raw=options.from_manifest,
        cpus=options.cpus,
        preview=bool(options.preview),
        workspace=options.workspace,
    )


def review_open_cmd(
    client: LoopLabClient,
    *,
    study_id: str,
    attempts_raw: str | Sequence[str] | None = None,
    role: str = "arbiter",
    cycle_id: str | None = None,
    review_round: int = 1,
    state_dir: Path | None = None,
) -> Reply:
    snap, study, _ = _study_context(client, study_id)
    attempts_map = {r["attempt_id"]: r for r in snap.get("attempts", ()) if r.get("study_id") == study_id}
    if attempts_raw:
        raw_list = (
            [tok.strip() for tok in attempts_raw.split(",") if tok.strip()]
            if isinstance(attempts_raw, str)
            else [str(tok).strip() for tok in attempts_raw if str(tok).strip()]
        )
        target_aids = [_resolve_attempt_id(raw, attempts_map, study_id) for raw in raw_list]
    else:
        target_aids = sorted(
            r["attempt_id"] for r in attempts_map.values()
            if r.get("attempt_kind") != "eval" and r.get("state") in {"SUCCEEDED", "REUSED"}
        )

    bundle_refs: dict[str, str] = {}
    evidence_refs: list[str] = []
    for aid in target_aids:
        att = attempts_map[aid]
        for ref in att.get("evidence_refs") or ():
            if isinstance(ref, str) and ref:
                evidence_refs.append(ref)
        for st in snap.get("stages", ()):
            if st.get("attempt_id") == aid and st.get("output_manifest_ref"):
                evidence_refs.append(str(st["output_manifest_ref"]))
        b_reply = build_and_store_bundle_cmd(client, aid, study_id=study_id, state_dir=state_dir)
        if b_reply.status < 400 and b_reply.body.get("bundle_ref"):
            bref = str(b_reply.body["bundle_ref"])
            bundle_refs[aid] = bref
            evidence_refs.append(bref)
    dedup_refs = sorted(dict.fromkeys(evidence_refs))
    resolved_cycle = (cycle_id or "").strip() or (
        "review-" + content_digest((study_id, study.get("protocol_rev"), role, tuple(target_aids), tuple(dedup_refs)))[:12]
    )
    input_digest = content_digest({
        "study_id": study_id,
        "cycle_id": resolved_cycle,
        "role": role,
        "round": int(review_round),
        "attempt_ids": target_aids,
        "bundle_refs": bundle_refs,
        "allowed_evidence_refs": dedup_refs,
    })
    request = {
        "kind": "amend",
        "study_id": study_id,
        **_fences(study),
        "payload": {
            "reason": f"Open review_cycle {resolved_cycle} ({role})",
            "plan": {
                "obligations": [{
                    "kind": "review_cycle",
                    "cycle_id": resolved_cycle,
                    "role": role,
                    "round": int(review_round),
                    "attempt_ids": target_aids,
                    "bundle_refs": bundle_refs,
                    "allowed_evidence_refs": dedup_refs,
                    "input_digest": input_digest,
                }],
            },
        },
    }
    request["idempotency_key"] = "review-open-" + content_digest((study_id, resolved_cycle, role, review_round))
    reply = client.invoke("submit", request)
    if reply.status >= 400:
        return reply
    created = reply.body.get("response", {}).get("created_obligations", ())
    ob_id = created[0] if created else f"review:{content_digest((study_id, resolved_cycle, role, int(review_round)))}"
    return Reply(200, {
        "study_id": study_id,
        "obligation_id": ob_id,
        "cycle_id": resolved_cycle,
        "role": role,
        "round": int(review_round),
        "input_digest": input_digest,
        "attempt_ids": target_aids,
        "bundle_refs": bundle_refs,
        "allowed_evidence_refs": dedup_refs,
    })


def review_status_cmd(client: LoopLabClient, *, study_id: str) -> Reply:
    snap = client.status(study_id=study_id, detail="full")
    rows: list[dict[str, Any]] = []
    for ob in snap.get("obligations", ()):
        if ob.get("study_id") != study_id or ob.get("kind") != "review_cycle":
            continue
        env = ob.get("envelope") or {}
        ctx = env.get("context") or {}
        rcpt = ob.get("receipt") or {}
        rows.append({
            "obligation_id": ob["obligation_id"],
            "state": ob["state"],
            "cycle_id": ctx.get("cycle_id"),
            "role": ctx.get("role"),
            "round": ctx.get("round"),
            "input_digest": env.get("input_digest"),
            "evidence_ref": rcpt.get("evidence_ref"),
            "accepted": rcpt.get("accepted"),
            "reason": rcpt.get("reason"),
        })
    return Reply(200, {"study_id": study_id, "count": len(rows), "reviews": rows})


def review_ack_cmd(
    client: LoopLabClient,
    *,
    obligation_id: str,
    review_payload: Mapping[str, Any],
    record_knowledge: bool = True,
) -> Reply:
    snap = client.status(detail="full")
    obs = {row["obligation_id"]: row for row in snap.get("obligations", ())}
    matched_id = obligation_id
    if matched_id not in obs:
        prefix_matches = [oid for oid in obs if oid.startswith(obligation_id)]
        if len(prefix_matches) != 1:
            raise ValueError(f"Review obligation {obligation_id!r} not found or ambiguous")
        matched_id = prefix_matches[0]
    ob = obs[matched_id]
    study_id = ob["study_id"]
    claim_rev = (ob.get("claim") or {}).get("claim_rev")
    if ob.get("state") in {"OPEN", "RETRY_WAIT"} or claim_rev is None:
        claim_reply = client.invoke("next", {
            "study_id": study_id,
            "kinds": ["review_cycle"],
            "claim": True,
            "target_obligation_id": matched_id,
            "idempotency_key": f"review-claim-{matched_id}-{ob.get('claim_rev', 0)}",
        })
        if claim_reply.status >= 400:
            return claim_reply
        ob = claim_reply.body.get("response", {}).get("obligation", ob)
        claim_rev = (ob.get("claim") or {}).get("claim_rev")
    ack_reply = client.invoke("ack", {
        "obligation_id": matched_id,
        "claim_rev": int(claim_rev or 1),
        "status": "ok",
        "envelope": ob["envelope"],
        "payload": dict(review_payload),
        "idempotency_key": "review-ack-" + content_digest((matched_id, claim_rev, review_payload)),
    })
    if ack_reply.status >= 400:
        return ack_reply
    acked_ob = ack_reply.body.get("response", {}).get("obligation", {})
    rcpt = acked_ob.get("receipt") or {}
    if acked_ob.get("state") != "SATISFIED" or not rcpt.get("accepted"):
        return Reply(422, {
            "obligation": acked_ob,
            "accepted": False,
            "reason": rcpt.get("reason") or "Review obligation failed acceptance verification",
        })
    evidence_ref = str(rcpt.get("evidence_ref") or "")
    recorded_problems: list[str] = []
    recorded_lessons: list[str] = []
    deltas = review_payload.get("registry_deltas")
    if record_knowledge and deltas and study_id:
        _, study_row, _ = _study_context(client, study_id)
        problems_in: list[Mapping[str, Any]] = []
        lessons_in: list[Mapping[str, Any]] = []
        if isinstance(deltas, Mapping):
            problems_in = [p for p in (deltas.get("problems") or ()) if isinstance(p, Mapping)]
            lessons_in = [ls for ls in (deltas.get("lessons") or ()) if isinstance(ls, Mapping)]
        elif isinstance(deltas, list):
            for entry in deltas:
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("problem_id") or entry.get("kind") == "problem":
                    problems_in.append(entry)
                elif entry.get("lesson_id") or entry.get("kind") == "lesson":
                    lessons_in.append(entry)
        for prob in problems_in:
            pid = str(prob.get("problem_id") or "").strip()
            if not pid:
                continue
            p_payload: dict[str, Any] = {
                "problem_id": pid,
                "state": str(prob.get("state") or "SUSPECTED"),
                "evidence_ref": str(prob.get("evidence_ref") or evidence_ref),
                "criteria_met": bool(prob.get("criteria_met", False)),
            }
            if prob.get("resolution_criteria"):
                p_payload["resolution_criteria"] = str(prob["resolution_criteria"])
            if prob.get("severity"):
                p_payload["severity"] = str(prob["severity"])
            if prob.get("question_ids"):
                p_payload["question_ids"] = list(prob["question_ids"])
            p_req = {
                "kind": "problem",
                "study_id": study_id,
                **_fences(study_row),
                "payload": p_payload,
                "idempotency_key": "rev-prob-" + content_digest((study_id, matched_id, pid, p_payload)),
            }
            p_rep = client.invoke("submit", p_req)
            if p_rep.status < 400:
                recorded_problems.append(pid)
        for les in lessons_in:
            lid = str(les.get("lesson_id") or "").strip()
            if not lid:
                continue
            refs = [str(r) for r in (les.get("evidence_refs") or ()) if str(r).strip()]
            if evidence_ref and evidence_ref not in refs:
                refs.insert(0, evidence_ref)
            scope = dict(les.get("applicability_scope") or {"study_id": study_id})
            l_payload: dict[str, Any] = {
                "lesson_id": lid,
                "direction_assessment": str(les.get("direction_assessment") or "INCONCLUSIVE"),
                "implementation_status": str(les.get("implementation_status") or "VALID_IMPL"),
                "applicability_scope": scope,
                "evidence_refs": refs,
            }
            l_req = {
                "kind": "lesson",
                "study_id": study_id,
                **_fences(study_row),
                "payload": l_payload,
                "idempotency_key": "rev-les-" + content_digest((study_id, matched_id, lid, l_payload)),
            }
            l_rep = client.invoke("submit", l_req)
            if l_rep.status < 400:
                recorded_lessons.append(lid)
    return Reply(200, {
        "obligation": acked_ob,
        "accepted": True,
        "evidence_ref": evidence_ref,
        "recorded_problems": recorded_problems,
        "recorded_lessons": recorded_lessons,
    })


def _review_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    import json

    if options.review_action == "open":
        return review_open_cmd(
            client,
            study_id=options.study_id,
            attempts_raw=options.attempts,
            role=options.role,
            cycle_id=options.cycle_id,
            review_round=options.review_round,
            state_dir=options.state_dir,
        )
    if options.review_action == "status":
        return review_status_cmd(client, study_id=options.study_id)
    raw_text = Path(options.review_file).read_text(encoding="utf-8")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, Mapping):
        raise ValueError("Review file must contain a JSON object")
    return review_ack_cmd(
        client,
        obligation_id=options.obligation_id,
        review_payload=parsed,
        record_knowledge=bool(options.record_knowledge),
    )


def _read_stage_logs_once(
    client: LoopLabClient,
    *,
    attempt_ref: str,
    stage_id: str | None = None,
    study_id: str | None = None,
    offset: int = 0,
    tail_bytes: int = 65536,
    tail_lines: int | None = 100,
    state_dir: Path | None = None,
) -> Reply:
    import time as _time

    from looplab.clients.http_server import read_attempt_stage_logs

    bounded_tail = max(256, min(int(tail_bytes), 262144))
    eff_tail_lines = int(tail_lines) if (tail_lines is not None and int(tail_lines) > 0 and offset <= 0) else None

    if getattr(client, "_service", None) is not None:
        actor = getattr(client, "_access", None) or AccessContext("local-owner", "local", "local-cli", "owner")
        payload = read_attempt_stage_logs(
            client._service,
            actor,
            attempt_ref,
            state_dir=state_dir,
            stage_id=stage_id,
            study_id=study_id,
            offset=int(offset),
            tail_bytes=bounded_tail,
            tail_lines=eff_tail_lines,
        )
        return Reply(200, payload)

    if client.http is not None:
        params: dict[str, Any] = {
            "offset": max(0, int(offset)),
            "tail_bytes": bounded_tail,
        }
        if stage_id:
            params["stage_id"] = stage_id
        if study_id:
            params["study_id"] = study_id
        if eff_tail_lines is not None:
            params["tail_lines"] = eff_tail_lines
        http_rep = client.http.request(
            "GET",
            f"/api/attempts/{quote(str(attempt_ref), safe='')}/logs?" + urlencode(params),
        )
        if http_rep.status < 400 and isinstance(http_rep.body, Mapping):
            return Reply(200, dict(http_rep.body))
        # Distinguish genuine protocol/auth errors (400/401/403) from missing route on a pre-v2.5.1 daemon (404 Not Found).
        err_obj = http_rep.body.get("error") if isinstance(http_rep.body, Mapping) else None
        if http_rep.status != 404 or isinstance(err_obj, Mapping):
            return http_rep

    # Local read-only fallback against processes/<sha256(invocation_key)>.log when connected to an older daemon.
    snap_rep = client.invoke("status", {"study_id": study_id, "detail": "full"} if study_id else {"detail": "full"})
    if snap_rep.status >= 400 or not isinstance(snap_rep.body, Mapping):
        return snap_rep
    snap = snap_rep.body
    resolved_aid = _resolve_attempt_flexible(attempt_ref, snap, study_id)
    att_row = next(r for r in snap.get("attempts", ()) if r["attempt_id"] == resolved_aid)
    att_stages = [s for s in snap.get("stages", ()) if s.get("attempt_id") == resolved_aid]
    if not att_stages:
        raise ValueError(f"Attempt {resolved_aid!r} has no stage executions")
    if stage_id:
        matching = [s for s in att_stages if s.get("stage_id") == stage_id]
        if not matching:
            available = sorted({str(s.get("stage_id")) for s in att_stages})
            raise ValueError(f"Stage {stage_id!r} not found on attempt {resolved_aid!r} (available: {available})")
        chosen = max(matching, key=lambda s: int(s.get("run_no", 1)))
    else:
        failed_set = {"FAILED", "CRASHED", "TIMED_OUT"}
        active_set = {"RUNNING", "STARTING", "GRANTED"}
        failed_cands = [s for s in att_stages if s.get("state") in failed_set]
        active_cands = [s for s in att_stages if s.get("state") in active_set]
        if failed_cands:
            chosen = failed_cands[-1]
        elif active_cands:
            chosen = active_cands[-1]
        else:
            non_skipped = [s for s in att_stages if s.get("state") not in {"SKIPPED", "WAITING", "READY"}]
            chosen = (non_skipped or att_stages)[-1]
    inv_key = str(chosen["invocation_key"])
    proc_dir = _resolve_local_processes_dir(client, state_dir)
    cand_file = proc_dir / (content_digest(inv_key) + ".log")
    if cand_file.is_symlink():
        raise ValueError("Refusing to read symbolic link stage log")
    if not cand_file.is_file():
        return Reply(200, {
            "attempt_id": resolved_aid,
            "study_id": att_row["study_id"],
            "stage_id": chosen["stage_id"],
            "invocation_key": inv_key,
            "state": chosen["state"],
            "exit_code": chosen.get("exit_code"),
            "timed_out": bool(chosen.get("state") == "TIMED_OUT"),
            "offset": 0,
            "next_offset": 0,
            "size_bytes": 0,
            "truncated": False,
            "last_log_age_s": None,
            "text": "",
        })
    st_stat = cand_file.stat()
    size = int(st_stat.st_size)
    age_s = round(max(0.0, _time.time() - float(st_stat.st_mtime)), 1)
    with cand_file.open("rb") as stream:
        if offset > 0:
            start_pos = min(size, max(0, int(offset)))
            stream.seek(start_pos)
            chunk = stream.read(bounded_tail)
            truncated = False
        else:
            start_pos = max(0, size - bounded_tail)
            stream.seek(start_pos)
            chunk = stream.read(bounded_tail)
            truncated = start_pos > 0
    next_pos = start_pos + len(chunk)
    text = chunk.decode("utf-8", errors="replace")
    if eff_tail_lines is not None and offset <= 0:
        lines = text.splitlines()
        if len(lines) > eff_tail_lines:
            trailing_nl = text.endswith("\n")
            text = "\n".join(lines[-eff_tail_lines:]) + ("\n" if trailing_nl else "")
            truncated = True
    return Reply(200, {
        "attempt_id": resolved_aid,
        "study_id": att_row["study_id"],
        "stage_id": chosen["stage_id"],
        "invocation_key": inv_key,
        "state": chosen["state"],
        "exit_code": chosen.get("exit_code"),
        "timed_out": bool(chosen.get("state") == "TIMED_OUT"),
        "offset": start_pos,
        "next_offset": next_pos,
        "size_bytes": size,
        "truncated": truncated,
        "last_log_age_s": age_s,
        "text": text,
    })


def logs_cmd(
    client: LoopLabClient,
    *,
    attempt_ref: str,
    stage_id: str | None = None,
    study_id: str | None = None,
    offset: int = 0,
    tail_bytes: int = 65536,
    tail_lines: int | None = 100,
    follow: bool = False,
    poll_s: float = 0.5,
    state_dir: Path | None = None,
    as_json: bool = False,
    out: TextIO | None = None,
) -> Reply:
    from time import sleep

    rep = _read_stage_logs_once(
        client,
        attempt_ref=attempt_ref,
        stage_id=stage_id,
        study_id=study_id,
        offset=offset,
        tail_bytes=tail_bytes,
        tail_lines=tail_lines,
        state_dir=state_dir,
    )
    if rep.status >= 400 or not isinstance(rep.body, Mapping):
        return rep

    terminal_states = {"SUCCEEDED", "REUSED", "FAILED", "CRASHED", "CANCELLED", "TIMED_OUT", "SKIPPED", "SUPERSEDED"}
    body = dict(rep.body)
    exit_part = f" exit_code={body.get('exit_code')}" if body.get("exit_code") is not None else ""
    header = (
        f"# attempt={body.get('attempt_id')} stage={body.get('stage_id')} "
        f"state={body.get('state')}{exit_part} size_bytes={body.get('size_bytes')}"
    )
    diag_err = body.get("settlement_error") or body.get("preparation_error")
    if diag_err:
        header += f"\n# diagnostic={diag_err}"
    if not follow:
        text_val = str(body.get("text") or "")
        rendered = header + "\n" + text_val if text_val else header + "\n(empty log)\n"
        if not as_json:
            body["_rendered_text"] = rendered
        return Reply(200, body)

    pinned_aid = str(body["attempt_id"])
    pinned_stage = str(body["stage_id"])
    cur_offset = int(body.get("next_offset") or 0)
    chunks: list[str] = [str(body.get("text") or "")]
    if out is not None and not as_json:
        out.write(header + "\n")
        if chunks[0]:
            out.write(chunks[0])
            out.flush()
    cur_state = str(body.get("state") or "")
    step_poll = max(0.05, min(float(poll_s), 5.0))
    while cur_state not in terminal_states:
        sleep(step_poll)
        nxt = _read_stage_logs_once(
            client,
            attempt_ref=pinned_aid,
            stage_id=pinned_stage,
            study_id=str(body.get("study_id") or "") or study_id,
            offset=cur_offset,
            tail_bytes=tail_bytes,
            tail_lines=None,
            state_dir=state_dir,
        )
        if nxt.status >= 400 or not isinstance(nxt.body, Mapping):
            break
        nbody = nxt.body
        piece = str(nbody.get("text") or "")
        if piece:
            chunks.append(piece)
            if out is not None and not as_json:
                out.write(piece)
                out.flush()
        cur_offset = int(nbody.get("next_offset") or cur_offset)
        cur_state = str(nbody.get("state") or cur_state)
        body.update(
            state=cur_state,
            exit_code=nbody.get("exit_code"),
            timed_out=nbody.get("timed_out"),
            next_offset=cur_offset,
            size_bytes=nbody.get("size_bytes", body.get("size_bytes")),
            last_log_age_s=nbody.get("last_log_age_s"),
        )
    body["text"] = "".join(chunks)
    if not as_json and out is None:
        body["_rendered_text"] = header + "\n" + body["text"]
    return Reply(200, body)


def stage_extend_timeout_cmd(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    from dataclasses import fields
    from looplab.protocol.commands import ProtocolSpec, decode_value
    from looplab.protocol.dto import to_wire

    new_to = float(options.timeout_s)
    if not isfinite(new_to) or not 0.0 < new_to <= 604800.0:
        raise ValueError("--timeout-s must be a finite number in (0, 604800]")
    raise_cap = getattr(options, "raise_cap_to", None)
    if raise_cap is not None and (not isfinite(float(raise_cap)) or float(raise_cap) < 0):
        raise ValueError("--raise-cap-to must be a finite nonnegative number")

    snap = client.status(study_id=options.study_id, detail="full") if options.study_id else (
        client.status(detail="full")
    )
    resolved_aid = _resolve_attempt_flexible(options.attempt_id, snap, options.study_id)
    att_row = next(r for r in snap.get("attempts", ()) if r["attempt_id"] == resolved_aid)
    study_id = str(att_row["study_id"])
    full_snap, study, revision = _study_context(client, study_id)
    if options.expected_rev is not None and options.expected_rev != study["protocol_rev"]:
        raise ValueError("The study has changed since review")

    matching_stages = [
        s for s in full_snap.get("stages", ())
        if s.get("attempt_id") == resolved_aid and s.get("stage_id") == options.stage_id
    ]
    if not matching_stages:
        available = sorted({
            str(s.get("stage_id")) for s in full_snap.get("stages", ())
            if s.get("attempt_id") == resolved_aid
        })
        raise ValueError(
            f"Stage {options.stage_id!r} not found on attempt {resolved_aid!r} (available: {available})"
        )
    stage_row = max(matching_stages, key=lambda s: int(s.get("run_no", 1)))
    terminal_stages = {"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "SUPERSEDED", "CRASHED", "SKIPPED", "TIMED_OUT"}
    if stage_row.get("state") in terminal_stages:
        raise ProtocolError(
            ErrorCode.PROTOCOL_REV_CONFLICT,
            f"Stage {options.stage_id!r} on {resolved_aid!r} is already settled ({stage_row.get('state')})",
        )
    spec = stage_row.get("spec") or {}
    old_to = float(spec.get("timeout_s") or 0.0)
    if new_to <= old_to:
        raise ValueError(
            f"extend-timeout requires monotonic increase (new --timeout-s {new_to:g}s <= current {old_to:g}s)"
        )
    accel_count = int((spec.get("resources") or {}).get("accelerator_count") or 0)
    delta_hours = accel_count * (new_to - old_to) / 3600.0
    inv_key = str(stage_row["invocation_key"])

    committed_hours, _ = _study_committed_budget(full_snap, study_id)
    cur_cap = (revision.get("budget") or {}).get("device_hours_cap")
    eff_cap = float(raise_cap) if raise_cap is not None else (float(cur_cap) if cur_cap is not None else None)
    if eff_cap is not None and committed_hours + delta_hours > eff_cap + 1e-9:
        needed = round(committed_hours + delta_hours + 0.01, 2)
        raise ProtocolError(
            ErrorCode.ADMISSION_REFUSED,
            f"Extending {options.stage_id!r} from {old_to:g}s to {new_to:g}s needs +{delta_hours:.2f}h "
            f"(committed {committed_hours:.2f}h + {delta_hours:.2f}h > cap {eff_cap:.2f}h). "
            f"Re-run with '--raise-cap-to {needed:g}'.",
            guard_id="device_hours_cap",
        )

    plan: dict[str, Any] = {
        "stages": {
            inv_key: {
                "action": "extend_timeout",
                "timeout_s": new_to,
            },
        },
    }
    reason = (options.reason or "").strip() or (
        f"Extend stage {options.stage_id} timeout {old_to:g}s -> {new_to:g}s on {resolved_aid[:12]}"
    )
    payload: dict[str, Any] = {"reason": reason, "plan": plan}
    if raise_cap is not None:
        allowed = {item.name for item in fields(ProtocolSpec)}
        current_proto = {key: revision[key] for key in allowed if key in revision}
        for key in ("device_hours_cap", "usd_cap"):
            current_proto[key] = (revision.get("budget") or {}).get(key)
        current_proto["device_hours_cap"] = float(raise_cap)
        payload["protocol"] = to_wire(decode_value(ProtocolSpec, current_proto))

    request: dict[str, Any] = {
        "kind": "amend",
        "study_id": study_id,
        **_fences(study),
        "payload": payload,
    }
    request["idempotency_key"] = options.idempotency_key or (
        "extend-timeout-" + content_digest((study_id, inv_key, new_to, raise_cap, study.get("protocol_rev")))
    )
    summary_fields = {
        "study_id": study_id,
        "attempt_id": resolved_aid,
        "stage_id": options.stage_id,
        "invocation_key": inv_key,
        "stage_state": stage_row.get("state"),
        "old_timeout_s": old_to,
        "new_timeout_s": new_to,
        "delta_device_hours": round(delta_hours, 6),
        "device_hours_cap": eff_cap,
    }
    if getattr(options, "preview", False):
        return Reply(200, {"preview": True, "validated": True, **summary_fields, "request": request})
    reply = _compact_amend_reply(client.invoke("submit", request), full=False)
    if reply.status < 400 and isinstance(reply.body, Mapping):
        return Reply(reply.status, {**reply.body, **summary_fields})
    return reply


def run_doctor(
    *,
    state_dir: Path,
    workspace: Path | None = None,
    client: LoopLabClient | None = None,
    min_free_gib: float = 1.0,
    explicit_state_dir: bool | None = None,
    socket_path: str | None = None,
    auto_resolve_workspace: bool = False,
) -> Reply:
    """Run fast read-only local health, database, disk, control-plane, and .looplab/ diagnostics."""
    import shutil

    from looplab.runtime.project_config import discover_project_config
    from looplab.runtime.workspace import git_provenance

    checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []

    is_explicit_state = True if explicit_state_dir is None else bool(explicit_state_dir)
    initial_state = Path(state_dir).resolve()
    eff_sock = socket_path or os.getenv("LOOPLAB_SOCKET")

    probe_client = client
    if probe_client is None:
        url = os.getenv("LOOPLAB_URL")
        sock = eff_sock or (None if url else str(initial_state / "control.sock"))
        probe_client = LoopLabClient(
            url=url or "http://127.0.0.1:8765",
            unix_socket=sock,
            owner_token=os.getenv("LOOPLAB_OWNER_TOKEN"),
            worker_token=os.getenv("LOOPLAB_WORKER_TOKEN"),
            retries=0,
        )
    health_info = _probe_health_api(probe_client)
    status_reply = probe_client.invoke("status", {"detail": "full"})

    # Resolve actual state_dir: explicit --state-dir/LOOPLAB_STATE_DIR > /api/health > socket.parent > .looplab
    if is_explicit_state:
        resolved_state = initial_state
    elif isinstance(health_info, Mapping) and health_info.get("state_dir"):
        resolved_state = Path(str(health_info["state_dir"])).resolve()
    elif eff_sock:
        resolved_state = Path(str(eff_sock)).resolve().parent
    else:
        resolved_state = initial_state

    disk_anchor = resolved_state if resolved_state.exists() else resolved_state.parent
    anchor_dev: int | None = None
    try:
        anchor_dev = os.stat(disk_anchor).st_dev
    except OSError:
        anchor_dev = None
    try:
        usage = shutil.disk_usage(disk_anchor)
        free_gib = round(usage.free / (1024**3), 2)
        disk_ok = free_gib >= min_free_gib
        checks.append({"check": "disk_space", "ok": disk_ok, "free_gib": free_gib, "min_free_gib": min_free_gib})
        if not disk_ok:
            errors.append(f"Low disk space at {disk_anchor}: {free_gib} GiB free (< {min_free_gib} GiB)")
    except OSError as exc:
        checks.append({"check": "disk_space", "ok": False, "error": str(exc)})
        warnings.append(f"Could not inspect disk space: {exc}")

    seen_devs: set[int] = {anchor_dev} if anchor_dev is not None else set()
    for sys_label, sys_path_str, warn_gib in (("root_disk", "/", 15.0), ("shm_disk", "/dev/shm", 5.0)):
        sys_p = Path(sys_path_str)
        if not sys_p.exists():
            continue
        try:
            sys_dev = os.stat(sys_p).st_dev
            if sys_dev in seen_devs:
                continue
            seen_devs.add(sys_dev)
            sys_usage = shutil.disk_usage(sys_p)
            sys_free = round(sys_usage.free / (1024**3), 2)
            sys_ok = sys_free >= min_free_gib
            checks.append({
                "check": sys_label,
                "path": sys_path_str,
                "ok": sys_ok and sys_free >= warn_gib,
                "free_gib": sys_free,
            })
            if not sys_ok:
                errors.append(f"Low disk space at {sys_path_str}: {sys_free} GiB free (< {min_free_gib} GiB)")
            elif sys_free < warn_gib:
                warnings.append(f"Tight disk space at {sys_path_str}: {sys_free} GiB free (< {warn_gib} GiB advisory)")
        except OSError:
            continue

    if resolved_state.is_dir():
        import sqlite3
        from contextlib import closing

        db_files = sorted(
            p for p in resolved_state.iterdir()
            if p.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
        )
        corrupt_dbs: list[str] = []
        ok_count = 0
        for db_path in db_files:
            if db_path.is_symlink():
                corrupt_dbs.append(f"{db_path.name}: unsafe symlink")
                continue
            if not db_path.is_file():
                continue
            try:
                ro_uri = f"file:{quote(str(db_path))}?mode=ro"
                try:
                    with closing(sqlite3.connect(ro_uri, uri=True, timeout=2.0)) as conn:
                        conn.execute("PRAGMA query_only=ON")
                        qres = [r[0] for r in conn.execute("PRAGMA quick_check(10)")]
                except sqlite3.OperationalError as ro_err:
                    # A closed WAL-mode database on a read-only (0o555) directory without -shm needs immutable=1.
                    has_live_wal = Path(f"{db_path}-wal").exists()
                    if not has_live_wal and any(
                        tok in str(ro_err).lower() for tok in ("readonly", "unable to open")
                    ):
                        imm_uri = f"file:{quote(str(db_path))}?mode=ro&immutable=1"
                        with closing(sqlite3.connect(imm_uri, uri=True, timeout=2.0)) as conn:
                            qres = [r[0] for r in conn.execute("PRAGMA quick_check(10)")]
                    else:
                        raise
                if qres == ["ok"]:
                    ok_count += 1
                else:
                    corrupt_dbs.append(f"{db_path.name}: {qres[:3]}")
            except (OSError, sqlite3.Error) as exc:
                corrupt_dbs.append(f"{db_path.name}: {exc}")
        db_ok = not corrupt_dbs
        checks.append({
            "check": "sqlite_state",
            "ok": db_ok,
            "count": len(db_files),
            "checked": ok_count,
        })
        if not db_ok:
            errors.append(
                f"SQLite integrity check failed ({'; '.join(corrupt_dbs)}); run 'll verify-state'"
            )
    else:
        checks.append({"check": "sqlite_state", "ok": True, "status": "not_initialized"})

    status_body: Mapping[str, Any] | None = None
    err_detail = (
        status_reply.body.get("error")
        if isinstance(status_reply.body, Mapping) and isinstance(status_reply.body.get("error"), Mapping)
        else {}
    )
    is_auth_refusal = status_reply.status in {401, 403} or err_detail.get("code") in {
        "UNAUTHENTICATED", "FORBIDDEN_CAPABILITY",
    }
    if status_reply.status < 400 and isinstance(status_reply.body, Mapping):
        body = status_reply.body
        status_body = body
        open_studies = [r["study_id"] for r in body.get("studies", ()) if r.get("state") == "OPEN"]
        unknown_stages = [s["invocation_key"] for s in body.get("stages", ()) if s.get("state") == "UNKNOWN"]
        active_stages = [
            s["invocation_key"] for s in body.get("stages", ())
            if s.get("state") in {"GRANTED", "STARTING", "RUNNING"}
        ]
        pending_obs = [
            o["obligation_id"] for o in body.get("obligations", ())
            if o.get("state") in {"PENDING", "OPEN", "CLAIMED", "RUNNING", "RETRY_WAIT", "NEEDS_BACKFILL"}
        ]
        checks.append({
            "check": "control_plane",
            "ok": not unknown_stages,
            "reachable": True,
            "authenticated": True,
            "open_studies": open_studies,
            "active_stages": len(active_stages),
            "unknown_stages": unknown_stages,
            "pending_obligations": len(pending_obs),
        })
        if unknown_stages:
            warnings.append(
                f"{len(unknown_stages)} stage(s) in UNKNOWN custody state; inspect with 'll recover-local --list'"
            )
        for att_row in body.get("attempts", ()):
            if not isinstance(att_row, Mapping) or att_row.get("state") != "RUNNING":
                continue
            a_prog = att_row.get("progress") if isinstance(att_row.get("progress"), Mapping) else {}
            if a_prog.get("timeout_risk") is True:
                t_aid = str(att_row.get("attempt_id") or "")
                t_stg = str(a_prog.get("stage_id") or "fit")
                rec_t = a_prog.get("recommended_timeout_s")
                over_t = a_prog.get("projected_overrun_s")
                sug_t = int(rec_t) if type(rec_t) in (int, float) else 54000
                warnings.append(
                    f"TIMEOUT_RISK on running attempt {t_aid!r} stage {t_stg!r} (projected overrun +{over_t}s); "
                    f"extend live deadline with: ll stage extend-timeout {t_aid} --stage {t_stg} --timeout-s {sug_t}"
                )
        # Check 2: stale_open_studies
        if len(open_studies) > 1:
            att_study = {a["attempt_id"]: a["study_id"] for a in body.get("attempts", ())}
            active_study_set = {
                att_study.get(s["attempt_id"]) for s in body.get("stages", ())
                if s.get("state") in {"READY", "GRANTED", "STARTING", "RUNNING"}
            }
            stale_open = [sid for sid in open_studies if sid not in active_study_set]
            checks.append({"check": "stale_open_studies", "ok": not stale_open, "stale_studies": stale_open})
            for sid in stale_open:
                warnings.append(
                    f"Study {sid!r} is OPEN with 0 active stages "
                    f"(hint: ll finish {sid} --intent complete --summary 'Completed')"
                )
        else:
            checks.append({"check": "stale_open_studies", "ok": True, "stale_studies": []})

        # Check 2b: state_hygiene (WAL size, stage-work count, legacy launch locks, settled PENDING verdicts)
        wal_path = resolved_state / "authority.sqlite-wal"
        wal_mib = round(wal_path.stat().st_size / (1024**2), 2) if wal_path.is_file() else 0.0
        sw_dir = resolved_state / "stage-work"
        sw_count = sum(1 for p in sw_dir.iterdir() if p.is_dir()) if sw_dir.is_dir() else 0
        legacy_locks = (
            sum(1 for p in resolved_state.iterdir() if p.name.startswith("launch-") and p.name.endswith(".lock"))
            if resolved_state.is_dir() else 0
        )
        pending_verdict_cnt = sum(
            1 for a in body.get("attempts", ())
            if isinstance(a, Mapping)
            and a.get("attempt_kind") != "eval"
            and a.get("state") in {"SUCCEEDED", "REUSED"}
            and a.get("scientific_assessment") == "PENDING"
        )
        hygiene_ok = wal_mib <= 256.0 and legacy_locks <= 64
        checks.append({
            "check": "state_hygiene",
            "ok": hygiene_ok,
            "authority_wal_mib": wal_mib,
            "stage_work_dirs": sw_count,
            "legacy_launch_locks": legacy_locks,
            "pending_verdict_attempts": pending_verdict_cnt,
        })
        if wal_mib > 256.0:
            warnings.append(
                f"authority.sqlite-wal is {wal_mib} MiB; run 'll study compact' to archive and compact journal pulses"
            )
        if legacy_locks > 64:
            warnings.append(
                f"{legacy_locks} legacy launch-*.lock files in state_dir; run 'll stage cleanup' to remove them"
            )
        if pending_verdict_cnt > 0:
            warnings.append(
                f"{pending_verdict_cnt} settled attempt(s) still have PENDING scientific_assessment "
                "(record verdicts via 'll verdict' or 'll verdict evaluate --all-pending --record')"
            )

        # Check 2c: active study budgets & review_cycle cadence
        study_budgets: dict[str, dict[str, Any]] = {}
        active_revs = {
            (str(r.get("study_id")), int(r.get("protocol_rev", 1) or 1)): r
            for r in body.get("revisions", ())
            if isinstance(r, Mapping) and r.get("study_id") is not None
        }
        for st_row in body.get("studies", ()):
            if not isinstance(st_row, Mapping) or st_row.get("state") != "OPEN":
                continue
            sid_b = str(st_row["study_id"])
            rev_b = active_revs.get((sid_b, int(st_row.get("protocol_rev", 1) or 1)), {})
            bud_obj = rev_b.get("budget") if isinstance(rev_b.get("budget"), Mapping) else {}
            spent_h = round(sum(
                float(a.get("device_hours_spent") or 0.0)
                for a in body.get("attempts", ())
                if isinstance(a, Mapping) and a.get("study_id") == sid_b
            ), 2)
            study_budgets[sid_b] = {
                "device_hours_spent": spent_h,
                "device_hours_cap": bud_obj.get("device_hours_cap"),
                "usd_cap": bud_obj.get("usd_cap"),
            }
        open_review_obs = [
            str(o["obligation_id"])
            for o in body.get("obligations", ())
            if isinstance(o, Mapping)
            and o.get("kind") == "review_cycle"
            and o.get("state") in {"PENDING", "OPEN", "CLAIMED", "RUNNING", "RETRY_WAIT", "NEEDS_BACKFILL"}
            and o.get("obligation_id")
        ]
        checks.append({
            "check": "study_budget_and_review",
            "ok": not open_review_obs,
            "study_budgets": study_budgets,
            "open_review_obligations": open_review_obs,
        })
        if open_review_obs:
            warnings.append(
                f"{len(open_review_obs)} open review_cycle obligation(s) ({', '.join(open_review_obs[:3])}); "
                "inspect with 'll review status'"
            )

        # Check 3: prefetch_advisory
        open_study_rows = {r["study_id"]: r for r in body.get("studies", ()) if r.get("state") == "OPEN"}
        has_accel = any(
            isinstance(s.get("spec"), Mapping)
            and (s["spec"].get("resources") or {}).get("accelerator_count", 0) > 0
            for s in body.get("stages", ())
        )
        zero_prefetch: list[str] = []
        for rev in body.get("revisions", ()):
            sid = rev.get("study_id")
            if sid in open_study_rows and rev.get("protocol_rev") == open_study_rows[sid].get("protocol_rev"):
                if int(rev.get("prefetch_depth", 0) or 0) == 0 and has_accel:
                    zero_prefetch.append(str(sid))
        checks.append({"check": "prefetch_advisory", "ok": not zero_prefetch, "studies": zero_prefetch})
        for sid in zero_prefetch:
            warnings.append(
                f"Active accelerator study {sid!r} has prefetch_depth=0; "
                "consider 'll amend' or '--preset heavy-gpu-ddp' to avoid inter-run idle gaps"
            )

        # Check 3b: remote_workers health & disk pressure
        worker_rows: list[Mapping[str, Any]] = []
        if getattr(probe_client, "_service", None) is not None:
            list_fn = getattr(probe_client._service.compute, "list_workers", None)
            if callable(list_fn):
                with suppress(Exception):
                    worker_rows = [w for w in list_fn(refresh=True) if isinstance(w, Mapping)]
        elif probe_client.http is not None:
            with suppress(Exception):
                w_resp = probe_client.http.request("GET", "/api/workers?refresh=true")
                if w_resp.status < 400 and isinstance(w_resp.body, Mapping):
                    worker_rows = [w for w in (w_resp.body.get("workers") or ()) if isinstance(w, Mapping)]
        if worker_rows:
            offline_hosts: list[str] = []
            pressured_hosts: list[str] = []
            for w_row in worker_rows:
                wh = str(w_row.get("host_id") or "?")
                wst = str(w_row.get("status") or "unknown")
                wpress = w_row.get("pressure") if isinstance(w_row.get("pressure"), Mapping) else {}
                if wst != "online":
                    offline_hosts.append(wh)
                    warnings.append(
                        f"Remote worker {wh!r} ({w_row.get('url')}) is {wst}: {w_row.get('error') or 'unreachable'}"
                    )
                elif (
                    wpress.get("disk_pressure")
                    or wpress.get("admitting") is False
                    or wpress.get("root_low")
                    or wpress.get("shm_low")
                ):
                    pressured_hosts.append(wh)
                    warnings.append(
                        f"Remote worker {wh!r} reports disk pressure {dict(wpress)} (disks={w_row.get('disks')})"
                    )
            checks.append({
                "check": "remote_workers",
                "ok": not offline_hosts and not pressured_hosts,
                "count": len(worker_rows),
                "online": len(worker_rows) - len(offline_hosts),
                "offline": offline_hosts,
                "disk_pressure": pressured_hosts,
            })
    elif is_auth_refusal:
        checks.append({
            "check": "control_plane",
            "ok": False,
            "reachable": True,
            "authenticated": False,
            "http_status": status_reply.status,
            "error_code": str(err_detail.get("code") or "UNAUTHENTICATED"),
        })
        warnings.append(
            f"Control plane is reachable (HTTP {status_reply.status}) but authentication was refused; "
            "export LOOPLAB_OWNER_TOKEN (or LOOPLAB_WORKER_TOKEN) or connect via '--socket <state_dir>/control.sock'."
        )
    else:
        checks.append({"check": "control_plane", "ok": False, "reachable": False, "authenticated": False})
        warnings.append("Control plane is not reachable (start with 'll serve' or set LOOPLAB_STATE_DIR / LOOPLAB_URL)")

    effective_doc_ws: Path | None = None
    if workspace is not None:
        effective_doc_ws = Path(workspace).resolve()
    elif auto_resolve_workspace:
        effective_doc_ws = _resolve_effective_workspace(None, probe_client, require_safe_root=False)
    elif isinstance(health_info, Mapping) and isinstance(health_info.get("workspace"), str):
        cand_h_ws = Path(str(health_info["workspace"]).strip())
        if (cand_h_ws / ".looplab").is_dir():
            effective_doc_ws = cand_h_ws.resolve()

    cfg = None
    if effective_doc_ws is not None:
        ws = effective_doc_ws
        try:
            cfg = discover_project_config(ws)
            checks.append({
                "check": "project_config",
                "ok": True,
                "config_dir": str(cfg.config_dir) if cfg.config_dir else None,
                "contracts": [c.eval_contract_id for c in cfg.contracts],
                "templates": sorted(cfg.templates),
                "gates": sorted(cfg.gates),
                "snapshot_include": list(cfg.snapshot.get("snapshot_include", ())),
            })
            norm_warns = [w for w in cfg.warnings if "normalized to EXPLORATORY" in w]
            other_warns = [w for w in cfg.warnings if "normalized to EXPLORATORY" not in w]
            warnings.extend(other_warns)
            if len(norm_warns) > 2:
                warnings.append(
                    f"Normalized {len(norm_warns)} evaluators without protected_release_digest to EXPLORATORY "
                    "(produces VALID_OBSERVED). Hint: set inferential_tier: EXPLORATORY in .looplab/evaluators.yaml."
                )
            else:
                warnings.extend(norm_warns)
        except Exception as exc:  # noqa: BLE001 — doctor surfaces config/closure tampering cleanly
            checks.append({"check": "project_config", "ok": False, "error": str(exc)})
            errors.append(f"Project .looplab/ configuration failed verification: {exc}")

        if cfg is not None:
            # Check 1: evaluators_sync against active OPEN study ProtocolRevisions
            if status_body is not None and cfg.contracts:
                local_sha = {c.eval_contract_id: c.closure_sha256 for c in cfg.contracts}
                open_map = {r["study_id"]: r for r in status_body.get("studies", ()) if r.get("state") == "OPEN"}
                drifts: list[dict[str, str]] = []
                for rev in status_body.get("revisions", ()):
                    sid = rev.get("study_id")
                    if sid not in open_map or rev.get("protocol_rev") != open_map[sid].get("protocol_rev"):
                        continue
                    for c_row in rev.get("eval_contracts", ()):
                        cid = str(c_row.get("eval_contract_id") or "")
                        rev_sha = str(c_row.get("closure_sha256") or "")
                        if cid in local_sha and local_sha[cid] != rev_sha:
                            drifts.append({
                                "study_id": str(sid),
                                "protocol_rev": str(rev.get("protocol_rev")),
                                "eval_contract_id": cid,
                                "revision_sha256": rev_sha,
                                "workspace_sha256": local_sha[cid],
                            })
                            warnings.append(
                                f"Evaluator {cid!r} drift on OPEN study {sid!r} rev {rev.get('protocol_rev')}: "
                                f"revision uses frozen {rev_sha[:12]} vs workspace {local_sha[cid][:12]} "
                                f"(run 'll amend {sid} --add-contract {cid}' to update future runs)"
                            )
                checks.append({"check": "evaluators_sync", "ok": not drifts, "drifts": drifts})

            # Check 4: publisher_wiring
            if cfg.reporting:
                pub_ok = bool(health_info.get("publisher_configured")) if health_info is not None else False
                checks.append({"check": "publisher_wiring", "ok": pub_ok, "publisher_configured": pub_ok})
                if health_info is not None and not pub_ok:
                    warnings.append(
                        "publisher_unconfigured: .looplab/reporting.yaml is present but the live control plane "
                        "has no publisher wired (check LOOPLAB_PUBLISHER or CONFLUENCE_URL/CONFLUENCE_TOKEN)"
                    )

            # Declarative .looplab/doctor.yaml checks (subprocess disk_paths & probe_paths)
            doctor_cfg = cfg.doctor if isinstance(cfg.doctor, Mapping) else {}
            for d_entry in doctor_cfg.get("disk_paths", ()) or ():
                if not isinstance(d_entry, Mapping) or not d_entry.get("path"):
                    continue
                d_path = str(d_entry["path"])
                req_gib = float(d_entry.get("min_free_gib", 1.0))
                d_timeout = float(d_entry.get("timeout_s", 2.0))
                sev = str(d_entry.get("severity", "warning")).lower()
                disk_res = _probe_disk_usage_subprocess(d_path, req_gib, timeout_s=d_timeout)
                disk_res["severity"] = sev
                checks.append(disk_res)
                if not disk_res["ok"]:
                    if "free_gib" in disk_res:
                        msg = f"Low disk space at {d_path}: {disk_res['free_gib']} GiB free (< {req_gib} GiB)"
                    else:
                        msg = f"Disk check failed for {d_path}: {disk_res.get('error')}"
                    (errors if sev == "error" else warnings).append(msg)

            for p_entry in doctor_cfg.get("probe_paths", ()) or ():
                if not isinstance(p_entry, Mapping) or not p_entry.get("path"):
                    continue
                p_path = str(p_entry["path"])
                p_timeout = float(p_entry.get("timeout_s", 2.0))
                sev = str(p_entry.get("severity", "warning")).lower()
                probe_res = _probe_path_subprocess(p_path, p_timeout)
                probe_res["severity"] = sev
                checks.append(probe_res)
                if not probe_res["ok"]:
                    msg = f"Path probe failed for {p_path}: {probe_res.get('error')}"
                    (errors if sev == "error" else warnings).append(msg)

        prov = git_provenance(ws)
        checks.append({"check": "git_workspace", "ok": True, **prov})
        if prov.get("git_dirty"):
            warnings.append("Workspace has uncommitted Git changes (managed snapshots still capture frozen files)")

    if status_body is not None:
        from looplab.core.policy import compute_reporting_debt

        doc_rep_cfg: dict[str, object] = {}
        if getattr(probe_client, "_service", None) is not None:
            doc_rep_cfg.update(getattr(probe_client._service, "_reporting_config", {}) or {})
        ws_cfg_reporting = (
            cfg.reporting if cfg is not None and cfg.reporting else {}
        )
        doc_rep_cfg.update(ws_cfg_reporting)
        server_debt = (
            status_body.get("reporting_debt")
            if isinstance(status_body.get("reporting_debt"), Mapping) else None
        )
        if server_debt is not None and not ws_cfg_reporting:
            rep_debt = dict(server_debt)
        else:
            doc_ext_pubs: tuple[Mapping[str, object], ...] = ()
            doc_now = None
            if getattr(probe_client, "_service", None) is not None:
                svc = probe_client._service
                ns_id = (
                    getattr(getattr(probe_client, "_access", None), "namespace_id", None)
                    or str(status_body.get("namespace_id") or "local")
                )
                doc_ext_pubs = svc._external_publications(ns_id, None)
                doc_now = svc._authority_now()
            rep_debt = compute_reporting_debt(
                status_body,
                reporting_config=doc_rep_cfg or None,
                now_utc=doc_now,
                external_publications=doc_ext_pubs,
            )
        rep_stale = bool(rep_debt.get("report_stale"))
        rep_has_debt = bool(rep_debt.get("has_debt"))
        rep_by_target = rep_debt.get("by_target") if isinstance(rep_debt.get("by_target"), Mapping) else {}
        rep_active_targets = list(rep_debt.get("active_targets") or list(rep_by_target.keys()))
        rep_stale_targets = list(rep_debt.get("stale_targets") or [
            str(k) for k, v in rep_by_target.items() if isinstance(v, Mapping) and v.get("report_stale")
        ])
        checks.append({
            "check": "reporting_freshness",
            "ok": not rep_has_debt and not rep_stale,
            "status": str(rep_debt.get("status") or "FRESH"),
            "report_stale": rep_stale,
            "pending_obligations": int(rep_debt.get("pending_obligations_count") or 0),
            "pending_admitted": int(rep_debt.get("pending_admitted_count") or 0),
            "pending_settled": int(rep_debt.get("pending_settled_count") or 0),
            "report_age_hours": rep_debt.get("report_age_hours"),
            "max_silence_hours": rep_debt.get("max_silence_hours"),
            "last_published_at_utc": rep_debt.get("last_published_at_utc"),
            "target_ref": rep_debt.get("target_ref"),
            "active_targets": rep_active_targets,
            "stale_targets": rep_stale_targets,
            "by_target": dict(rep_by_target),
            "hint": rep_debt.get("hint"),
        })
        default_rep_hint = "ll report record --study <STUDY_ID> --version <VER> --validation-report <JSON>"
        if rep_stale:
            stale_target_entries = [
                (str(tref), tinfo)
                for tref, tinfo in rep_by_target.items()
                if isinstance(tinfo, Mapping) and tinfo.get("report_stale")
            ]
            if stale_target_entries:
                for tref, tinfo in stale_target_entries:
                    t_age = tinfo.get("report_age_hours")
                    t_max = tinfo.get("max_silence_hours")
                    t_sev = str(tinfo.get("stale_severity") or rep_debt.get("stale_severity") or "warning")
                    msg = (
                        f"REPORT_STALE [{tref}]: report age {t_age}h >= max_silence_hours {t_max}h "
                        f"(pending: {tinfo.get('pending_admitted_count', 0)} admitted, "
                        f"{tinfo.get('pending_settled_count', 0)} settled). "
                        f"Hint: {tinfo.get('hint') or rep_debt.get('hint') or default_rep_hint}"
                    )
                    (errors if t_sev == "error" else warnings).append(msg)
            else:
                age_h = rep_debt.get("report_age_hours")
                max_h = rep_debt.get("max_silence_hours")
                msg = (
                    f"REPORT_STALE: report age {age_h}h >= max_silence_hours {max_h}h "
                    f"(pending: {rep_debt.get('pending_admitted_count', 0)} admitted, "
                    f"{rep_debt.get('pending_settled_count', 0)} settled). "
                    f"Hint: {rep_debt.get('hint') or default_rep_hint}"
                )
                (errors if rep_debt.get("stale_severity") == "error" else warnings).append(msg)
        elif rep_has_debt:
            indebted_targets = [
                str(tref)
                for tref, tinfo in rep_by_target.items()
                if isinstance(tinfo, Mapping) and tinfo.get("has_debt")
            ]
            targets_suffix = f" [targets: {', '.join(indebted_targets)}]" if indebted_targets else ""
            warnings.append(
                f"reporting_debt{targets_suffix}: {rep_debt.get('pending_obligations_count', 0)} open "
                f"report_publication obligation(s) ({rep_debt.get('pending_admitted_count', 0)} admitted, "
                f"{rep_debt.get('pending_settled_count', 0)} settled attempt(s) unpublished). "
                f"Hint: {rep_debt.get('hint') or default_rep_hint}"
            )

    ok = not errors
    hint = (
        "All critical LoopLab checks passed."
        if ok
        else "Resolve the errors listed above before launching long-running GPU studies."
    )
    return Reply(200 if ok else 422, {
        "ok": ok,
        "state_dir": str(resolved_state),
        "checks": checks,
        "warnings": warnings,
        "errors": errors,
        "hint": hint,
    })


def _strip_leading_global_flags(args: list[str]) -> list[str]:
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in {"--json", "--table", "--human"}:
            idx += 1
        elif tok in {"--socket", "--url", "--state-dir"}:
            idx += 2
        elif tok.startswith(("--socket=", "--url=", "--state-dir=")):
            idx += 1
        else:
            break
    return args[idx:]


def main(
    argv: Sequence[str] | None = None, *, client: LoopLabClient | None = None,
    stdin: TextIO | None = None, stdout: TextIO | None = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    local = _strip_leading_global_flags(args)
    if local[:1] == ["stage"] and len(local) >= 2 and local[1] in {"run", "begin", "checkpoint", "done"}:
        from looplab.runtime.bash_reconcile import runtime_cli

        return runtime_cli(local)
    if local[:1] == ["port-test"]:
        from looplab.port_test.runner import main as port_test

        return port_test(local[1:])
    source, target = stdin or sys.stdin, stdout or sys.stdout
    try:
        options = _parser().parse_args(args)
    except ProtocolError as error:
        as_json = "--json" in args
        inferred_verb = local[0] if local else ""
        return _print_reply(inferred_verb, Reply.refusal(error), as_json=as_json, out=target)
    verb = options.verb
    as_table = bool(getattr(options, "as_table", False))
    env_overrides: dict[str, str | None] = {}
    prior_state_env = os.environ.get("LOOPLAB_STATE_DIR")
    prev_default_state = _state_dir()
    eff_socket = getattr(options, "socket", None) or getattr(options, "global_socket", None)
    if getattr(options, "global_socket", None):
        env_overrides["LOOPLAB_SOCKET"] = os.environ.get("LOOPLAB_SOCKET")
        os.environ["LOOPLAB_SOCKET"] = str(options.global_socket)
    if hasattr(options, "socket") and options.socket is None and eff_socket is not None:
        options.socket = str(eff_socket)
    if getattr(options, "global_url", None):
        env_overrides["LOOPLAB_URL"] = os.environ.get("LOOPLAB_URL")
        os.environ["LOOPLAB_URL"] = str(options.global_url)
    explicit_state_dir = getattr(options, "state_dir", None)
    global_state_dir = getattr(options, "global_state_dir", None)
    had_explicit_state_dir = bool(
        explicit_state_dir is not None or global_state_dir is not None or prior_state_env
    )
    if explicit_state_dir is not None and global_state_dir is None:
        global_state_dir = explicit_state_dir
    if global_state_dir is not None:
        env_overrides["LOOPLAB_STATE_DIR"] = prior_state_env
        os.environ["LOOPLAB_STATE_DIR"] = str(global_state_dir)
        if hasattr(options, "state_dir") and (options.state_dir is None or options.state_dir == prev_default_state):
            options.state_dir = Path(global_state_dir)
    elif hasattr(options, "state_dir") and options.state_dir is None:
        options.state_dir = prev_default_state
    try:
        if verb == "guide":
            dial = options.guidance or os.getenv("LOOPLAB_GUIDANCE") or AgentGuidanceDial.FREEHAND
            dial = AgentGuidanceDial(dial)
            if getattr(options, "compact", False):
                url = os.getenv("LOOPLAB_URL")
                sock = os.getenv("LOOPLAB_SOCKET") or (None if url else str(_state_dir() / "control.sock"))
                probe_client = client or LoopLabClient(
                    url=url or "http://127.0.0.1:8765",
                    unix_socket=sock,
                    owner_token=os.getenv("LOOPLAB_OWNER_TOKEN"),
                    worker_token=os.getenv("LOOPLAB_WORKER_TOKEN"),
                    retries=0,
                )
                probe_reply = probe_client.invoke("status", {"detail": "full"})
                health_meta = _probe_health_api(probe_client) or {}
                live_state = Path(str(health_meta["state_dir"])) if health_meta.get("state_dir") else _state_dir().resolve()
                live_ver = str(health_meta.get("version") or _LOOPLAB_VERSION)
                active_studies = [
                    r["study_id"] for r in probe_reply.body.get("studies", ()) if r.get("state") == "OPEN"
                ] if probe_reply.status < 400 else []
                compact_ws = _resolve_effective_workspace(
                    options.workspace, probe_client, require_safe_root=False,
                )
                compact_text = guide.render_compact(
                    state_dir=live_state,
                    endpoint=sock or url or "http://127.0.0.1:8765",
                    reachable=probe_reply.status < 500,
                    workspace=compact_ws,
                    active_studies=active_studies,
                    version=live_ver,
                )
                if options.as_json:
                    payload_bytes = canonical_json({"compact": compact_text, "bytes": len(compact_text.encode())})
                    target.write(payload_bytes.decode())
                else:
                    target.write(compact_text)
                return 0
            if (
                options.workspace is not None or options.role
                or options.skill is not None or getattr(options, "skills", False)
            ):
                if options.hook or options.generate or options.out or options.format:
                    raise ValueError("Choose workspace skill discovery or guide generation")
                if options.skill is not None and not options.skill.strip():
                    raise ValueError("Skill topic must be nonempty")
                skill_ws = _resolve_effective_workspace(options.workspace, client, require_safe_root=False)
                skills = guide.discover_skills(skill_ws, role=options.role, guidance=dial)
                if options.skill is not None:
                    selected_key = options.skill
                    if selected_key not in skills and f"builtin/{selected_key}" in skills:
                        selected_key = f"builtin/{selected_key}"
                    elif selected_key not in skills and f"project/{selected_key}" in skills:
                        selected_key = f"project/{selected_key}"
                    elif selected_key not in skills and f"pack/{selected_key}" in skills:
                        selected_key = f"pack/{selected_key}"
                    if selected_key not in skills:
                        raise ValueError("Unknown skill or skill unavailable for this role")
                    row = skills[selected_key]
                    target.write(canonical_json(row).decode() if options.as_json else row["content"])
                else:
                    rows = [{k: v for k, v in item.items() if k != "content"} for item in skills.values()]
                    if options.as_json:
                        target.write(canonical_json({"skills": rows}).decode())
                    else:
                        for row in rows:
                            print(row["id"], row["name"], row["description"],
                                  ",".join(row["roles"]), row["path"], row["sha256"], sep="  ", file=target)
                return 0
            if (options.hook or options.generate) and (options.format or options.out):
                raise ValueError("Choose guide output, --generate, or --hook")
            if options.hook and options.generate:
                raise ValueError("Choose either --generate or --hook")
            if options.hook:
                guide.run_hook(options.hook, source, target, guidance=dial)
            elif options.generate:
                print("\n".join(map(str, guide.generate(_outside_git(options.generate), guidance=dial))), file=target)
            elif options.as_json and not options.format and not options.out:
                url = os.getenv("LOOPLAB_URL")
                sock = os.getenv("LOOPLAB_SOCKET") or (None if url else str(_state_dir() / "control.sock"))
                probe_client = client or LoopLabClient(
                    url=url or "http://127.0.0.1:8765",
                    unix_socket=sock,
                    owner_token=os.getenv("LOOPLAB_OWNER_TOKEN"),
                    worker_token=os.getenv("LOOPLAB_WORKER_TOKEN"),
                    retries=0,
                )
                probe_reply = probe_client.invoke("status", {})
                payload = guide.guide_payload(
                    state_dir=_state_dir().resolve(),
                    endpoint=sock or url or "http://127.0.0.1:8765",
                    transport="in_process" if client is not None else ("unix_socket" if sock else "http"),
                    reachable=probe_reply.status < 500,
                    guidance=dial,
                )
                target.write(canonical_json(payload).decode())
            else:
                content = guide.render(options.format or "text", dial)
                if options.out:
                    guide.write(_outside_git(options.out), content)
                else:
                    target.write(content)
            return 0
        if verb == "verify-state":
            return _print_reply(
                verb, _verify_state(options.state_dir), as_json=options.as_json, out=target, as_table=as_table,
            )
        if verb == "doctor":
            reply = run_doctor(
                state_dir=options.state_dir,
                workspace=options.workspace,
                client=client,
                min_free_gib=options.min_free_gib,
                explicit_state_dir=had_explicit_state_dir,
                socket_path=eff_socket,
                auto_resolve_workspace=True,
            )
            return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
        if verb == "study" and getattr(options, "study_action", None) == "compact":
            reply = _study_compact(options)
            return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
        if verb in {"wrap", "adopt"}:
            return _observe_bash(options, client, target)
        if verb == "worker" and getattr(options, "worker_action", "serve") == "serve":
            from looplab.adapters.compute.remote_worker import serve_worker

            w_kwargs: dict[str, Any] = {
                "host": options.host,
                "port": options.port,
                "host_id": options.host_id,
                "token": options.token,
                "token_file": options.token_file,
                "term_grace_s": float(getattr(options, "term_grace_s", 3.0)),
                "disk_watch_paths": tuple(getattr(options, "disk_watch_paths", ()) or ()),
                "min_root_free_gib": float(getattr(options, "min_root_free_gib", 15.0)),
                "min_shm_free_gib": float(getattr(options, "min_shm_free_gib", 5.0)),
                "min_state_free_gib": float(getattr(options, "min_state_free_gib", 2.0)),
                "min_free_disk_gib": getattr(options, "min_free_disk_gib", None),
                "scratch_dir": getattr(options, "scratch_dir", None),
            }
            if had_explicit_state_dir and options.state_dir is not None:
                w_kwargs["state_dir"] = options.state_dir
            prior_scratch = os.environ.get("LOOPLAB_SCRATCH_DIR")
            eff_w_scratch = resolve_scratch_dir(
                scratch_dir=getattr(options, "scratch_dir", None),
                state_dir=w_kwargs.get("state_dir"),
            )
            os.environ["LOOPLAB_SCRATCH_DIR"] = str(eff_w_scratch)
            try:
                serve_worker(**w_kwargs)
            finally:
                if prior_scratch is None:
                    os.environ.pop("LOOPLAB_SCRATCH_DIR", None)
                else:
                    os.environ["LOOPLAB_SCRATCH_DIR"] = prior_scratch
            return 0
        if verb in {"serve", "ui", "recover-local"}:
            from looplab.clients.http_server import _socket_lock

            root = options.state_dir.resolve()
            with _socket_lock(root / ".runtime"):
                prior = os.environ.get("LOOPLAB_STATE_DIR")
                prior_scratch = os.environ.get("LOOPLAB_SCRATCH_DIR")
                os.environ["LOOPLAB_STATE_DIR"] = str(root)
                eff_scratch = resolve_scratch_dir(
                    scratch_dir=getattr(options, "scratch_dir", None),
                    state_dir=root,
                )
                os.environ["LOOPLAB_SCRATCH_DIR"] = str(eff_scratch)
                try:
                    if verb == "recover-local":
                        return _print_reply(
                            verb, _recover_local(options), as_json=options.as_json, out=target, as_table=as_table,
                        )
                    return _serve(options)
                finally:
                    if prior is None:
                        os.environ.pop("LOOPLAB_STATE_DIR", None)
                    else:
                        os.environ["LOOPLAB_STATE_DIR"] = prior
                    if prior_scratch is None:
                        os.environ.pop("LOOPLAB_SCRATCH_DIR", None)
                    else:
                        os.environ["LOOPLAB_SCRATCH_DIR"] = prior_scratch
        if verb in {"backup", "restore"}:
            from looplab.adapters.authority.state_backup import backup_state_bundle, restore_state_bundle

            params = {"timeout_s": options.timeout_s, "volatile_demo": options.volatile_demo}
            if verb == "backup":
                archive = backup_state_bundle(options.state_dir, options.to, keep_last=options.keep_last, **params)
                result = {"archive": str(archive)}
            else:
                restored = restore_state_bundle(options.snapshot, options.to, **params)
                result = {"health": restored.health(), "next": "Call reconcile_restore with vault and execution proofs"}
            return _print_reply(verb, Reply(200, result), as_json=options.as_json, out=target, as_table=as_table)
        active = client or client_from_environment()
        if verb == "mcp":
            from looplab.clients.stdlib_mcp import MCPServer

            MCPServer(active, include_helpers=bool(getattr(options, "with_helpers", False))).serve(source, target)
            return 0
        if verb == "worker":
            reply = _worker_remote_cmd(options, active)
            return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
        if verb in {"runs", "ps"}:
            eff_study = getattr(options, "study_id", None) or getattr(options, "study_pos", None)
            reply = runs_cmd(
                active,
                study_id=eff_study,
                active_only=bool(getattr(options, "active", False)),
                failed_only=bool(getattr(options, "failed", False)),
                show_all=bool(getattr(options, "show_all", False)),
                limit=int(getattr(options, "limit", 25)),
                include_stages=bool(getattr(options, "stages", False)),
                as_json=bool(options.as_json),
            )
            return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
        if verb == "leaderboard":
            eff_lb_study = getattr(options, "study_id", None) or getattr(options, "study_pos", None)
            reply = leaderboard_cmd(
                active,
                study_id=eff_lb_study,
                anchor_ref=getattr(options, "anchor_ref", None),
                sort_by=getattr(options, "sort_by", None),
                direction=getattr(options, "direction", None),
                gate_ref=getattr(options, "gate", None),
                include_partial_valid=bool(getattr(options, "include_partial_valid", False)),
                limit=int(getattr(options, "limit", 30)),
                workspace=getattr(options, "workspace", None),
                as_markdown=bool(getattr(options, "markdown", False)),
                out_path=getattr(options, "out", None),
                as_json=bool(options.as_json),
            )
            return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
        if verb == "logs" or (verb == "stage" and getattr(options, "stage_action", None) == "logs"):
            pos_aid = getattr(options, "attempt_id", None)
            flag_aid = getattr(options, "attempt_flag", None)
            if pos_aid and flag_aid and pos_aid != flag_aid:
                raise ValueError("Specify either positional <attempt_id> or --attempt, not conflicting values")
            resolved_log_aid = flag_aid or pos_aid
            if not resolved_log_aid:
                raise ValueError("Provide an attempt ID (positional <attempt_id> or --attempt <attempt_id>)")
            sdir_opt = Path(options.state_dir) if had_explicit_state_dir and getattr(options, "state_dir", None) else None
            if getattr(options, "follow", False) and not options.as_json:
                reply = logs_cmd(
                    active,
                    attempt_ref=resolved_log_aid,
                    stage_id=options.stage_id,
                    study_id=options.study_id,
                    offset=options.offset,
                    tail_bytes=options.tail_bytes,
                    tail_lines=options.tail_lines,
                    follow=True,
                    poll_s=options.poll_s,
                    state_dir=sdir_opt,
                    as_json=False,
                    out=target,
                )
                if reply.status < 400:
                    return 0
            else:
                reply = logs_cmd(
                    active,
                    attempt_ref=resolved_log_aid,
                    stage_id=options.stage_id,
                    study_id=options.study_id,
                    offset=options.offset,
                    tail_bytes=options.tail_bytes,
                    tail_lines=options.tail_lines,
                    follow=bool(getattr(options, "follow", False)),
                    poll_s=options.poll_s,
                    state_dir=sdir_opt,
                    as_json=bool(options.as_json),
                )
        elif verb == "stage" and getattr(options, "stage_action", None) == "extend-timeout":
            reply = stage_extend_timeout_cmd(options, active)
        elif verb == "amend":
            reply = _amend_protocol(options, active)
        elif verb == "cancel":
            reply = _cancel(options, active)
        elif verb == "lineage":
            reply = _lineage(options, active)
        elif verb == "verdict":
            reply = _verdict(options, active)
        elif verb == "compare":
            metric_list = (
                [tok.strip() for tok in str(options.metrics).split(",") if tok.strip()]
                if options.metrics else None
            )
            eff_fmt = options.out_format or ("table" if as_table and not options.as_json else None)
            reply = compare_cmd(
                active,
                target_refs=tuple(options.targets or ()),
                study_id=options.study_id,
                vs=options.vs_anchor,
                metrics=metric_list,
                gate_ref=options.gate,
                workspace=options.workspace,
                out_format=eff_fmt,
                out_path=getattr(options, "out", None),
                all_metrics=bool(getattr(options, "all_metrics", False)),
                max_cols=int(getattr(options, "max_cols", 12)),
                valid_only=bool(getattr(options, "valid_only", False)),
            )
        elif verb == "knowledge":
            reply = _knowledge_cmd(options, active)
        elif verb == "report":
            reply = _report_cmd(options, active)
        elif verb == "eval":
            reply = _eval_cmd(options, active)
        elif verb == "review":
            reply = _review_cmd(options, active)
        elif verb == "retry-stage" or (verb == "stage" and getattr(options, "stage_action", None) == "retry"):
            reply = _stage_retry(options, active)
        elif verb == "stage" and getattr(options, "stage_action", None) == "cleanup":
            reply = _stage_cleanup(options, active)
        elif verb == "study" and getattr(options, "study_action", None) == "amend-pipeline":
            reply = _study_amend_pipeline(options, active)
        elif verb == "queue":
            reply = _queue_cmd(options, active)
        elif verb == "pipeline":
            reply = _pipeline(options, active, source)
            if options.operation == "run" and reply.status < 400:
                _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
                deliveries = reply.body.get("deliveries", ())
                return int(not deliveries or any(row["state"] != "SATISFIED" for row in deliveries))
        elif verb == "run":
            if options.detached and _branch_options(options):
                raise ValueError("Branch links require managed execution")
            if options.detached and (options.no_wait or options.wait_timeout_s):
                raise ValueError("Wait options require managed execution")
            reply = _run_stages(options, active) if options.detached else _run_managed(options, active)
            if reply.status < 400:
                _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)
                return int(any(row["state"] not in {StageState.SUCCEEDED, StageState.REUSED}
                               for row in reply.body["stages"].values()))
        elif verb == "submit" and getattr(options, "recipe", None) is not None:
            reply = _submit_recipe(options, active)
        else:
            arguments = _command_arguments(verb, options, source, active)
            if verb == "status" and as_table and not options.as_json and "detail" not in arguments:
                arguments["detail"] = "full"
            if verb == "submit":
                if options.forbid_dirty_git and not (options.stages or options.stage or options.cmd is not None):
                    raise ValueError("The dirty Git guard requires a local source snapshot")
                reply = _submit_with_branch(active, arguments, options)
            else:
                reply = active.invoke(verb, arguments)
            if verb == "status" and arguments.get("detail") == "full":
                reply = _enrich_status_failed_logs(active, reply)
                reply = _enrich_status_gate_summary(
                    active, reply, workspace=getattr(options, "workspace", None),
                )
            if verb == "status" and options.telemetry:
                reply = _status_telemetry(active, reply)
            if verb == "start" and reply.status < 400:
                reg_cids = getattr(options, "_registered_contracts", None)
                skip_cids = getattr(options, "_skipped_project_contracts", None)
                if isinstance(reply.body, dict):
                    if reg_cids is not None:
                        reply.body["registered_contracts"] = list(reg_cids)
                    if skip_cids is not None:
                        reply.body["skipped_project_contracts"] = list(skip_cids)
                cfg_warnings = getattr(options, "_config_warnings", ())
                if cfg_warnings:
                    if isinstance(reply.body, dict):
                        reply.body["warnings"] = list(cfg_warnings)
                    for w in cfg_warnings:
                        print(f"WARNING: {w}", file=sys.stderr)
                if (
                    arguments.get("create_spec")
                    and arguments.get("mode", "interactive") == "interactive"
                    and not (arguments.get("protocol") or {}).get("eval_contracts")
                ):
                    print("Study has no eval_contracts. Add one with ll submit --kind amend before run/wrap/adopt.",
                          file=sys.stderr)
    except ProtocolError as error:
        reply = Reply.refusal(error)
        if verb == "run" and error.code == ErrorCode.ISOLATION_UNENFORCEABLE:
            reply.body["http_status"] = reply.status
    except (OSError, ValueError, ImportError, AttributeError) as error:
        reply = Reply.refusal(ProtocolError(ErrorCode.INVALID_REQUEST, str(error)))
    finally:
        for env_key, prior_val in env_overrides.items():
            if prior_val is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = prior_val
    return _print_reply(verb, reply, as_json=options.as_json, out=target, as_table=as_table)


if __name__ == "__main__":
    raise SystemExit(main())
