"""The ll command line, generated from the canonical command schema."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import import_module
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Protocol, TextIO
from urllib.parse import quote, urlencode
from uuid import uuid4

from looplab_v2.clients import guide
from looplab_v2.clients.sdk import LoopLabClient, Reply, json_object
from looplab_v2.protocol.commands import COMMANDS, verb_spec
from looplab_v2.protocol.dto import (
    AccessContext, ArtifactRef, ActionKey, AgentGuidanceDial, BlobPut, BoundaryPlan, BoundaryReceipt, ExecutionFence,
    IsolationContour, IsolationRequest, StageSpec, StageState, canonical_json, content_digest,
)
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.protocol.schema_gen import command_schema

if TYPE_CHECKING:
    from looplab_v2.core.ports import ArtifactStore, IsolationProvider
    from looplab_v2.runtime.bash_reconcile import BashObservation
    from looplab_v2.runtime.stage_dag import StageDAG


def _state_dir() -> Path:
    return Path(os.getenv("LOOPLAB_STATE_DIR", ".looplab"))


def _stage_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cmd", help="Run this Bash command as the train stage")
    parser.add_argument("--stage", action="append", metavar="ID=COMMAND",
                        help="Chain a Bash stage (prep, train, eval, post, or a custom ID)")
    parser.add_argument("--stages-file", "--stages", dest="stages", type=Path,
                        help="Read a looplab.stages/v1 YAML manifest")


def client_from_environment() -> LoopLabClient:
    url = os.getenv("LOOPLAB_URL")
    unix_socket = os.getenv("LOOPLAB_SOCKET") or (None if url else str(_state_dir() / "control.sock"))
    return LoopLabClient(url=url or "http://127.0.0.1:8765",
                         unix_socket=unix_socket, owner_token=os.getenv("LOOPLAB_OWNER_TOKEN"),
                         worker_token=os.getenv("LOOPLAB_WORKER_TOKEN"))


def _properties(schema: dict) -> dict:
    properties = dict(schema.get("properties", {}))
    if not properties:
        for branch in schema.get("oneOf", []):
            properties.update(_properties(branch))
    return properties


def _flag(parser: argparse.ArgumentParser, name: str, schema: dict) -> None:
    if "anyOf" in schema:
        schema = next(option for option in schema["anyOf"] if option.get("type") != "null")
    option = "--" + name.replace("_", "-")
    options = {"default": argparse.SUPPRESS, "dest": name}
    if schema.get("type") == "boolean":
        parser.add_argument(option, action=argparse.BooleanOptionalAction, **options)
    elif schema.get("type") == "array":
        item = schema["items"]
        parser.add_argument(option, action="append", type=str if item.get("type") == "string" else json_object,
                            **options)
    else:
        convert = {"number": float, "integer": int, "object": json_object}.get(schema.get("type"), str)
        parser.add_argument(option, type=convert, choices=schema.get("enum"), **options)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ll", description="LoopLab study and experiment controls")
    parser.add_argument("--json", action="store_true", dest="as_json")
    verbs = parser.add_subparsers(dest="verb", required=True)
    for name in (*COMMANDS, "wait"):
        command = verbs.add_parser(name, help=verb_spec(name).description)
        command.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
        command.add_argument("--request", metavar="JSON|@FILE|-", help="Canonical request or JSON input file")
        for field, schema in _properties(command_schema(name)).items():
            _flag(command, field, schema)
        if name in {"start", "status", "submit", "finish", "next"}:
            command.add_argument("subject", nargs="?", help="Study ID")
        if name == "wait":
            command.add_argument("subject", nargs="*", help="Targets to wait for")
        if name == "submit":
            _stage_flags(command)
            command.add_argument("--eval-contract-id", help="Select a contract when the study has several")
    onboarding = verbs.add_parser("guide", help="Read the FreeHand guide or generate onboarding files")
    onboarding.add_argument("--generate", type=Path, metavar="DIRECTORY")
    onboarding.add_argument("--hook", choices=["PreToolUse", "Stop"])
    onboarding.add_argument("--format", choices=["text", "skill", "agents-md", "hooks"])
    onboarding.add_argument("--out", type=Path, metavar="FILE")
    onboarding.add_argument("--guidance", choices=[dial.value for dial in AgentGuidanceDial])
    pipeline = verbs.add_parser("pipeline", help="View or configure the Director shelves")
    pipeline.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    pipeline.add_argument("--study-id")
    pipeline.add_argument("operation", choices=["show", "set"], default="show", nargs="?")
    pipeline.add_argument("blade_id", nargs="?")
    pipeline.add_argument("enforcement", choices=["off", "async", "advisory", "blocking"], nargs="?")
    run = verbs.add_parser("run", help="Submit and wait for an authority-managed Stage DAG")
    _stage_flags(run)
    run.add_argument("--study-id", required=True)
    run.add_argument("--detached", action="store_true", help="Run a local DAG outside the study ledger")
    run.add_argument("--idempotency-key")
    run.add_argument("--eval-contract-id")
    run.add_argument("--isolated", action="store_true", help="Require a physically enforced boundary")
    run.add_argument("--profile", choices=[profile.value for profile in IsolationContour])
    run.add_argument("--workspace", type=Path, default=Path.cwd())
    run.add_argument("--run-dir", type=Path)
    run.add_argument("--cache-dir", type=Path)
    run.add_argument("--resume-of", metavar="ATTEMPT_ID")
    run.add_argument("--resume-from", metavar="STAGE")
    run.add_argument("--resume-from-checkpoint", type=Path, metavar="FILE")
    wrap = verbs.add_parser("wrap", help="Run and observe a local shell command")
    wrap.add_argument("--study-id")
    wrap.add_argument("--eval-contract-id")
    wrap.add_argument("--run-dir", type=Path)
    wrap.add_argument("--cwd", type=Path)
    wrap.add_argument("argv", nargs=argparse.REMAINDER)
    adopt = verbs.add_parser("adopt", help="Observe an unmanaged directory or live PID")
    adopt.add_argument("target")
    adopt.add_argument("--study-id")
    adopt.add_argument("--eval-contract-id")
    adopt.add_argument("--store", type=Path)
    migrate = verbs.add_parser("migrate-v1", help="Project a legacy run without modifying its archive")
    migrate.add_argument("v1_dir", type=Path)
    migrate.add_argument("--shadow-compare", action="store_true", help="Compare paired Gate 0 evidence")
    migrate.add_argument("--shadow-evidence", type=Path, metavar="JSON",
                         help="Paired evidence file (default: gate0-observations.json in the archive)")
    verbs.add_parser("stage", help="Register stage starts, checkpoints, and outputs")
    verbs.add_parser("port-test", help="Verify an adapter contract")
    for command in (run, wrap, adopt, migrate):
        command.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    for verb in ("serve", "ui"):
        serve = verbs.add_parser(verb, help=f"Start the local {'web UI' if verb == 'ui' else 'control plane'}")
        serve.add_argument("--factory", default=os.getenv("LOOPLAB_SERVICE_FACTORY"), metavar="MODULE:CALLABLE")
        serve.add_argument("--state-dir", type=Path, default=_state_dir())
        serve.add_argument("--agent-registry", type=Path, action="append", default=[],
                           help="Owner-managed YAML descriptions of trusted agent launchers")
        serve.add_argument("--volatile-demo", action="store_true", help="Use ephemeral local state for a CPU demo")
        serve.add_argument("--socket", default=os.getenv("LOOPLAB_SOCKET"))
        serve.add_argument("--host", default="127.0.0.1")
        serve.add_argument("--port", type=int, default=8765)
        serve.add_argument("--cert")
        serve.add_argument("--key")
        serve.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
    recover = verbs.add_parser("recover-local", help="Reconcile an exact local invocation with the listener stopped")
    recover.add_argument("invocation")
    recover.add_argument("--cancel", action="store_true", help="Request cancellation before reconciliation")
    recover.add_argument("--state-dir", type=Path, default=_state_dir())
    recover.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
    recover.add_argument("--socket", default=os.getenv("LOOPLAB_SOCKET"))
    recover.add_argument("--volatile-demo", action="store_true")
    verbs.add_parser("mcp", help="Start a stdlib MCP server on stdin and stdout")
    return parser


def _read_request(raw: str | None, stdin: TextIO) -> dict:
    if raw is None:
        return {}
    if raw == "-":
        return json_object(stdin.read())
    if raw.startswith("@"):
        return json_object(Path(raw[1:]).read_bytes())
    return json_object(raw)


def _stage_dag(options: argparse.Namespace, *, cache_dir: Path) -> StageDAG:
    from looplab_v2.runtime.stage_dag import StageDAG

    if options.stages:
        if options.cmd is not None or options.stage:
            raise ValueError("Choose a stage manifest or inline Bash commands")
        return StageDAG.from_yaml(options.stages, cache_dir=cache_dir)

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
        stages.append(StageSpec(name, roles.get(name, "fit"), ("bash", "-c", command),
                                needs=(stages[-1].stage_id,) if stages else (), cache="declared"))
    return StageDAG(stages, cache_dir=cache_dir)


def _command_arguments(verb: str, options: argparse.Namespace, source: TextIO, client: LoopLabClient) -> dict:
    flags = vars(options).copy()
    for internal in ("verb", "as_json", "request", "subject", "stages", "cmd", "stage", "eval_contract_id"):
        flags.pop(internal, None)
    arguments = {**_read_request(options.request, source), **flags}
    subject = getattr(options, "subject", None)
    if subject:
        field = "targets" if verb == "wait" else "study_id"
        if field in arguments and arguments[field] != subject:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Conflicting values for {field}")
        arguments[field] = subject
    if verb == "submit" and (options.stages or options.stage or options.cmd is not None):
        stages = _stage_dag(options, cache_dir=_state_dir() / "stage-cache").stages
        if not arguments.get("payload"):
            arguments = _staged_arguments(arguments, options, stages, client)
        if arguments.get("kind") not in {"experiment", "eval"} or not isinstance(arguments.get("payload"), Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Stage options need an experiment or eval payload")
        payload = arguments["payload"]
        if options.eval_contract_id and payload.get("eval_contract_id") != options.eval_contract_id:
            raise ValueError("--eval-contract-id conflicts with the explicit payload")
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


def _contract_id(revision: Mapping, selected: str | None) -> str:
    selected = selected or os.getenv("LOOPLAB_EVAL_CONTRACT_ID")
    contracts = [row["eval_contract_id"] for row in revision["eval_contracts"]]
    if selected in contracts:
        return selected
    if selected is None and len(contracts) == 1:
        return contracts[0]
    raise ValueError("Select an active evaluation contract with --eval-contract-id")


def _fences(study: Mapping) -> dict:
    return {name: study[name] for name in ("protocol_rev", "driver_term")}


def _source_reference(workspace: Path, namespace: str) -> ArtifactRef:
    from looplab_v2.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab_v2.runtime.managed_stage import capture_source

    store = LocalCASArtifactStore(_outside_git(_state_dir() / "artifacts"))
    access = AccessContext("local-runtime", namespace, role="owner")
    return capture_source(workspace, store, access, excluded={workspace / ".venv", _state_dir().resolve()})


def _staged_arguments(arguments: dict, options: argparse.Namespace, stages: tuple[StageSpec, ...],
                      client: LoopLabClient) -> dict:
    study_id = arguments.get("study_id") or os.getenv("LOOPLAB_STUDY_ID")
    if not study_id or arguments.get("kind", "experiment") != "experiment":
        raise ValueError("Provide a study ID or an explicit experiment or eval payload")
    snapshot, study, revision = _study_context(client, study_id)
    contract = _contract_id(revision, options.eval_contract_id)
    attempt = arguments.get("idempotency_key") or uuid4().hex
    experiment = os.getenv("LOOPLAB_EXPERIMENT_ID") or attempt
    source = _source_reference(getattr(options, "workspace", Path.cwd()).resolve(), snapshot["namespace_id"])
    return {**_fences(study), **arguments, "study_id": study_id, "kind": "experiment",
            "idempotency_key": attempt, "payload": {
        "eval_contract_id": contract,
        "source_digest": source.sha256, "source_ref": source,
        "applied_config_digest": content_digest(stages), "stages": stages,
        "experiment_id": experiment, "attempt_id": attempt,
        "arm_name": os.getenv("LOOPLAB_ARM_NAME") or experiment,
    }}


def _print_reply(verb: str, reply: Reply, *, as_json: bool, out: TextIO) -> int:
    result = reply.body
    if as_json:
        out.write(canonical_json(result).decode())
    elif verb == "status" or reply.status >= 400:
        raw = canonical_json(result)
        print(raw.decode(), end="" if len(raw) == 2048 else "\n", file=out)
    elif verb == "pipeline" and "shelves" in result:
        from looplab_v2.blades.pipeline_view import format_pipeline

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
    from looplab_v2.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab_v2.runtime.bash_reconcile import adopt_run, wrap_command

    wraps = options.verb == "wrap"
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
        if study["state"] != "OPEN":
            raise ValueError("The study is closed to new observations")
        contract = _contract_id(revision, options.eval_contract_id)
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

    if wraps:
        env = dict.fromkeys(("LOOPLAB_OWNER_TOKEN", "LOOPLAB_WORKER_TOKEN", "LOOPLAB_SOCKET"), "")
        observation = wrap_command(argv, run_dir, cwd=options.cwd, env=env, store=store, access=access)
        exit_code = observation.exit_code
        result = 1 if exit_code is None else 128 - exit_code if exit_code < 0 else exit_code
    else:
        observation = adopt_run(options.target, store=store, access=access)
        result = int(observation.run_dir is None or not observation.run_dir.is_dir())

    body = observation.wire()
    observed = observation.exit_code is not None if wraps else not result or observation.pid is not None
    if active is not None and observed:
        try:
            receipt = _submit_observation(active, study, contract, store, access, observation)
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
                        access: AccessContext, observation: BashObservation) -> Reply:
    # Keep process evidence self-reported. The observation manifest preserves
    # the runtime's actual provenance even on authorities with adoption-only receipts.
    manifest = {
        "provenance_level": observation.provenance_level,
        "measurement_validity": observation.measurement_validity,
        "exit_code": observation.exit_code,
        "observe_only": observation.observe_only,
        "metrics": observation.metrics,
        "artifacts": observation.artifacts,
    }
    recorded = store.put(BlobPut(media_type="application/json"), [canonical_json(manifest)], access)
    if not recorded.verified:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The observation manifest could not be verified")
    source = content_digest((str(observation.run_dir), observation.pid, observation.process_start_time,
                             observation.argv, manifest))
    identity = content_digest((study["study_id"], study["protocol_rev"], contract, source))
    return client.invoke("submit", {
        "study_id": study["study_id"], "kind": "adopt", "idempotency_key": "observe-" + identity,
        **_fences(study),
        "payload": {
            "experiment_id": "observed-exp-" + identity, "attempt_id": "observed-" + identity,
            "arm_name": observation.run_dir.name if observation.run_dir else f"PID {observation.pid}",
            "eval_contract_id": contract,
            "source_digest": source, "applied_config_digest": content_digest(observation.argv),
            "artifacts": (*observation.artifacts.values(), recorded.ref),
            "self_reported_metrics": observation.metrics,
            "observed_exit_code": observation.exit_code,
            "wrapped": observation.provenance_level == "wrapped_observed",
            "observe_only": observation.observe_only and observation.pid is not None,
        },
    })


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
    from looplab_v2.adapters.isolation.profiles import ProfileIsolationProvider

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
    from looplab_v2.adapters.isolation.profiles import PROFILE_REQUIREMENTS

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
        from looplab_v2.runtime.bash_reconcile import run_command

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
    from looplab_v2.runtime.workspace import snapshot_tree

    requested, provider, launch_bound, resolve_evaluator = _load_stage_isolation(options)
    snapshot, study, revision = _study_context(client, options.study_id)
    contour, required = _stage_profile(options, requested, study, revision, launch_bound)
    isolated = contour != IsolationContour.L0
    attempt = uuid4().hex
    workspace = options.workspace.resolve(strict=True)
    run_dir = _outside_git(options.run_dir or _state_dir() / "runs" / attempt)
    scope = content_digest((snapshot["namespace_id"], options.study_id))
    cache_dir = _outside_git(options.cache_dir or _state_dir() / "stage-cache" / scope)
    dag = _stage_dag(options, cache_dir=cache_dir)
    requests = _stage_requests(dag, provider, contour, required)
    execution = _StageExecution(provider, launch_bound, contour, required, requests, attempt, scope)

    excluded = {workspace / ".venv", _state_dir().resolve()}
    if isolated:
        excluded.update(workspace / name for name in ("eval", "Lockbox", "lockbox"))
    source_exclusions = frozenset(path for path in excluded if path != workspace and path.is_relative_to(workspace))
    with TemporaryDirectory(prefix="looplab-run-source-") as directory:
        source = workspace
        if any(path.exists() or path.is_symlink() for path in source_exclusions):
            source = Path(directory) / "source"
            snapshot_tree(workspace, source, excluded=source_exclusions | {cache_dir, run_dir})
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


def _run_managed(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    if options.isolated or options.profile not in (None, "L0"):
        raise _isolated_refusal("Use a service configured with an isolated compute backend")
    if any((options.run_dir, options.cache_dir, options.resume_of, options.resume_from,
            options.resume_from_checkpoint)):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Local cache and resume options require --detached")
    dag = _stage_dag(options, cache_dir=_state_dir() / "stage-cache")
    arguments = _staged_arguments(
        {"study_id": options.study_id, "idempotency_key": options.idempotency_key}, options, dag.stages, client,
    )
    submitted = client.invoke("submit", arguments)
    if submitted.status >= 400:
        return submitted
    attempt = submitted.body["response"]["attempt"]["attempt_id"]
    wait = client.invoke("wait", {"targets": [attempt]})
    if wait.status >= 400:
        return wait
    if wait.body["timed_out"]:
        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, f"Attempt {attempt} is still pending", retryable=True)
    snapshot, _, _ = _study_context(client, options.study_id)
    rows = {row["stage_id"]: row for row in snapshot["stages"] if row["attempt_id"] == attempt}
    return Reply(200, {"study_id": options.study_id, "attempt_id": attempt, "stages": rows})


def _shadow_compare(path: Path) -> dict:
    from looplab_v2.compat_v1.shadow_compare import (
        ArmObservation, ComputeRecord, Gate0Case, PairedObservation, compare_gate0,
    )
    from looplab_v2.runtime.bash_reconcile import read_json

    def array(row: Mapping[str, Any], field: str, *, optional: bool = False) -> list[Any]:
        value = row.get(field, []) if optional else row[field]
        if not isinstance(value, list):
            raise ValueError(f"{field} must be an array")
        return value

    def arm(row: Mapping[str, Any]) -> ArmObservation:
        return ArmObservation(row["wall_seconds"], tuple(array(row, "claimed_improvements")),
                              tuple(ComputeRecord(**record) for record in array(row, "compute")))

    try:
        evidence = read_json(path)
        pairs = []
        for row in array(evidence, "observations"):
            case = row["case"]
            pairs.append(PairedObservation(
                Gate0Case(case["case_id"], frozenset(array(case, "verified_claims")), case.get("fault"),
                          frozenset(array(case, "required_work", optional=True))),
                arm(row["raw_bash"]), arm(row["looplab_v2"]),
            ))
        report = compare_gate0(pairs)
    except FileNotFoundError:
        raise ValueError("Gate 0 requires paired evidence in gate0-observations.json or --shadow-evidence") from None
    except (AttributeError, KeyError, TypeError, RecursionError, OverflowError) as error:
        raise ValueError("Malformed Gate 0 paired evidence") from error
    return {"report": report, "passed": report.passed, "healthy_overhead_ok": report.healthy_overhead_ok}


def _migrate(options: argparse.Namespace, out: TextIO) -> int:
    from looplab_v2.compat_v1.upcaster import upcast_run

    if options.shadow_evidence and not options.shadow_compare:
        raise ValueError("--shadow-evidence requires --shadow-compare")
    project = upcast_run(options.v1_dir)
    body = {"legacy_run": project, "recorded_outcome": project.recorded_outcome,
            "historical_annotation": project.historical_annotation}
    if options.shadow_compare:
        path = options.shadow_evidence or options.v1_dir / "gate0-observations.json"
        body["shadow_compare"] = _shadow_compare(path)
    print(canonical_json(body).decode(), file=out)
    return int(options.shadow_compare and not body["shadow_compare"]["passed"])


def _serve(options: argparse.Namespace) -> int:
    from fastapi import FastAPI

    from looplab_v2.adapters.agents.exec_backend import BackendRegistry
    from looplab_v2.bootstrap import LocalRuntime, build_local_runtime
    from looplab_v2.clients.http_server import HeaderAuth, create_app, serve
    from looplab_v2.web.app import create_app as create_web_app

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
        runtime = build_local_runtime(
            options.state_dir, namespace_id=options.namespace, volatile_demo=options.volatile_demo,
            agent_registry=registry,
        )
        service = runtime.service
    try:
        unix_socket = options.socket or (str(options.state_dir / "control.sock") if not options.cert else None)
        if isinstance(service, FastAPI):
            app = service
        else:
            owners, workers, unix_owners = {}, {}, {}
            if owner := os.getenv("LOOPLAB_OWNER_TOKEN"):
                owners[owner] = AccessContext("local-owner", options.namespace, "local-owner", "owner")
            if worker := os.getenv("LOOPLAB_WORKER_TOKEN"):
                workers[worker] = AccessContext("local-worker", options.namespace, "local-worker",
                                               capabilities=("read", "claim", "ack", "read_events"))
            if unix_socket:
                uid = os.getuid()
                unix_owners[uid] = AccessContext("local-owner", options.namespace, f"unix:{uid}", "owner")
            if not (owners or workers or unix_owners):
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, "Configure an owner or worker token before serving")
            auth = HeaderAuth(owners=owners, workers=workers, unix_owners=unix_owners)
            if options.verb == "ui":
                app = create_web_app(
                    service, auth=auth, publications=runtime.publications if runtime is not None else None,
                )
            else:
                app = create_app(service, auth=auth)
        if runtime is not None:
            runtime.supervisor.start()
        serve(app, host=options.host, port=options.port, unix_socket=unix_socket,
              certificate=options.cert, private_key=options.key)
        return 0
    finally:
        if runtime is not None:
            runtime.close()


def _recover_local(options: argparse.Namespace) -> Reply:
    from looplab_v2.bootstrap import build_local_runtime
    from looplab_v2.clients.http_server import _socket_lock

    address = Path(options.socket) if options.socket else options.state_dir / "control.sock"
    with (
        _socket_lock(address),
        build_local_runtime(options.state_dir, namespace_id=options.namespace,
                            volatile_demo=options.volatile_demo) as runtime,
    ):
        stage = runtime.supervisor.recover_local_execution(options.invocation, cancel=options.cancel)
        return Reply(200, {"stage": json_object(canonical_json(stage))})


def _pipeline(options: argparse.Namespace, client: LoopLabClient) -> Reply:
    if client.http is None:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Pipeline controls require a UI control plane")
    study = "?" + urlencode({"study_id": options.study_id}) if options.study_id else ""
    if options.operation == "show":
        return client.http.request("GET", "/api/pipeline" + study)
    if not options.blade_id or not options.enforcement:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Provide the blade ID and enforcement")
    return client.http.request("PUT", "/api/pipeline/" + quote(options.blade_id, safe="") + study,
                               {"enforcement": options.enforcement})


def main(
    argv: Sequence[str] | None = None, *, client: LoopLabClient | None = None,
    stdin: TextIO | None = None, stdout: TextIO | None = None,
) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    local = args[1:] if args[:1] == ["--json"] else args
    if local[:1] == ["stage"]:
        from looplab_v2.runtime.bash_reconcile import runtime_cli

        return runtime_cli(local)
    if local[:1] == ["port-test"]:
        from looplab_v2.port_test.runner import main as port_test

        return port_test(local[1:])
    options = _parser().parse_args(args)
    source, target = stdin or sys.stdin, stdout or sys.stdout
    verb = options.verb
    try:
        if verb == "guide":
            dial = options.guidance or os.getenv("LOOPLAB_GUIDANCE") or AgentGuidanceDial.FREEHAND
            dial = AgentGuidanceDial(dial)
            if (options.hook or options.generate) and (options.format or options.out):
                raise ValueError("Choose guide output, --generate, or --hook")
            if options.hook and options.generate:
                raise ValueError("Choose either --generate or --hook")
            if options.hook:
                guide.run_hook(options.hook, source, target, guidance=dial)
            elif options.generate:
                print("\n".join(map(str, guide.generate(_outside_git(options.generate), guidance=dial))), file=target)
            else:
                content = guide.render(options.format or "text", dial)
                if options.out:
                    guide.write(_outside_git(options.out), content)
                else:
                    target.write(content)
            return 0
        if verb in {"wrap", "adopt"}:
            return _observe_bash(options, client, target)
        if verb == "migrate-v1":
            return _migrate(options, target)
        if verb in {"serve", "ui"}:
            return _serve(options)
        if verb == "recover-local":
            return _print_reply(verb, _recover_local(options), as_json=options.as_json, out=target)
        active = client or client_from_environment()
        if verb == "mcp":
            from looplab_v2.clients.stdlib_mcp import MCPServer

            MCPServer(active).serve(source, target)
            return 0
        if verb == "pipeline":
            reply = _pipeline(options, active)
        elif verb == "run":
            reply = _run_stages(options, active) if options.detached else _run_managed(options, active)
            if reply.status < 400:
                _print_reply(verb, reply, as_json=options.as_json, out=target)
                return int(any(row["state"] not in {StageState.SUCCEEDED, StageState.REUSED}
                               for row in reply.body["stages"].values()))
        else:
            reply = active.invoke(verb, _command_arguments(verb, options, source, active))
    except ProtocolError as error:
        reply = Reply.refusal(error)
        if verb == "run" and error.code == ErrorCode.ISOLATION_UNENFORCEABLE:
            reply.body["http_status"] = reply.status
    except (OSError, ValueError, ImportError, AttributeError) as error:
        reply = Reply.refusal(ProtocolError(ErrorCode.INVALID_REQUEST, str(error)))
    return _print_reply(verb, reply, as_json=options.as_json, out=target)


if __name__ == "__main__":
    raise SystemExit(main())
