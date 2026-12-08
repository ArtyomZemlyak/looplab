"""The ll command line, generated from the canonical command schema."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from importlib import import_module
import os
from pathlib import Path
import sys
from typing import TextIO
from urllib.parse import quote, urlencode
from uuid import uuid4

from looplab_v2.clients import guide
from looplab_v2.clients.sdk import LoopLabClient, Reply, json_object
from looplab_v2.protocol.commands import COMMANDS, verb_spec
from looplab_v2.protocol.dto import AccessContext, canonical_json
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.protocol.schema_gen import command_schema


def client_from_environment() -> LoopLabClient:
    return LoopLabClient(url=os.getenv("LOOPLAB_URL", "http://127.0.0.1:8765"),
                         unix_socket=os.getenv("LOOPLAB_SOCKET"), owner_token=os.getenv("LOOPLAB_OWNER_TOKEN"),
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
            command.add_argument("--stages", type=Path, help="Stage manifest for the experiment or evaluation payload")
    onboarding = verbs.add_parser("guide", help="Read the FreeHand guide or generate onboarding files")
    onboarding.add_argument("--generate", type=Path, metavar="DIRECTORY")
    onboarding.add_argument("--hook", choices=["PreToolUse", "Stop"])
    pipeline = verbs.add_parser("pipeline", help="View or configure the Director shelves")
    pipeline.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS)
    pipeline.add_argument("--study-id")
    pipeline.add_argument("operation", choices=["show", "set"], default="show", nargs="?")
    pipeline.add_argument("blade_id", nargs="?")
    pipeline.add_argument("enforcement", choices=["off", "async", "advisory", "blocking"], nargs="?")
    for verb in ("wrap", "adopt", "stage", "port-test"):
        verbs.add_parser(verb, help={
            "wrap": "Run a locally wrapped bash command", "adopt": "Observe an unmanaged directory or process",
            "stage": "Register managed stage starts, checkpoints, and outputs", "port-test": "Verify an adapter contract",
        }[verb])
    for verb in ("serve", "ui"):
        serve = verbs.add_parser(verb, help=f"Start the local {'web UI' if verb == 'ui' else 'control plane'}")
        serve.add_argument("--factory", default=os.getenv("LOOPLAB_SERVICE_FACTORY"), metavar="MODULE:CALLABLE")
        serve.add_argument("--state-dir", type=Path, default=Path(os.getenv("LOOPLAB_STATE_DIR", ".looplab")))
        serve.add_argument("--socket", default=os.getenv("LOOPLAB_SOCKET"))
        serve.add_argument("--host", default="127.0.0.1")
        serve.add_argument("--port", type=int, default=8765)
        serve.add_argument("--cert")
        serve.add_argument("--key")
        serve.add_argument("--namespace", default=os.getenv("LOOPLAB_NAMESPACE", "local"))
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


def _stage_specs(path: Path) -> list:
    from looplab_v2.runtime.stage_dag import StageDAG

    dag = StageDAG.from_yaml(path)
    return list(dag.stages)


def _command_arguments(verb: str, options: argparse.Namespace, source: TextIO) -> dict:
    flags = vars(options).copy()
    for internal in ("verb", "as_json", "request", "subject", "stages"):
        flags.pop(internal, None)
    arguments = {**_read_request(options.request, source), **flags}
    subject = getattr(options, "subject", None)
    if subject:
        field = "targets" if verb == "wait" else "study_id"
        if field in arguments and arguments[field] != subject:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Conflicting values for {field}")
        arguments[field] = subject
    manifest = getattr(options, "stages", None)
    if manifest:
        if not arguments.get("payload"):
            arguments = _staged_arguments(arguments)
        if arguments.get("kind") not in {"experiment", "eval"} or not isinstance(arguments.get("payload"), Mapping):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "--stages needs an experiment or eval payload")
        arguments["payload"] = {**arguments["payload"], "stages": _stage_specs(manifest)}
    return arguments


def _staged_arguments(arguments: dict) -> dict:
    study = arguments.get("study_id") or os.getenv("LOOPLAB_STUDY_ID")
    fields = {
        "eval_contract_id": os.getenv("LOOPLAB_EVAL_CONTRACT_ID"),
        "source_digest": os.getenv("LOOPLAB_SOURCE_DIGEST"),
        "applied_config_digest": os.getenv("LOOPLAB_APPLIED_CONFIG_DIGEST"),
    }
    if not study or not all(fields.values()) or arguments.get("kind", "experiment") != "experiment":
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST,
            "Supply a study and experiment payload, or configure the study, evaluation, source, and config environment",
        )
    attempt = arguments.get("idempotency_key") or uuid4().hex
    experiment = os.getenv("LOOPLAB_EXPERIMENT_ID") or attempt
    return {**arguments, "study_id": study, "kind": "experiment", "payload": {
        **fields, "experiment_id": experiment, "attempt_id": attempt,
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


def _serve(options: argparse.Namespace) -> int:
    from fastapi import FastAPI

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
        runtime = build_local_runtime(options.state_dir, namespace_id=options.namespace)
        service = runtime.service
    try:
        if isinstance(service, FastAPI):
            app = service
        else:
            owners, workers = {}, {}
            if owner := os.getenv("LOOPLAB_OWNER_TOKEN"):
                owners[owner] = AccessContext("local-owner", options.namespace, "local-owner", "owner")
            if worker := os.getenv("LOOPLAB_WORKER_TOKEN"):
                workers[worker] = AccessContext("local-worker", options.namespace, "local-worker",
                                               capabilities=("read", "claim", "ack", "read_events"))
            if not (owners or workers):
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, "Configure an owner or worker token before serving")
            auth = HeaderAuth(owners=owners, workers=workers)
            if options.verb == "ui":
                app = create_web_app(
                    service, auth=auth, publications=runtime.publications if runtime is not None else None,
                )
            else:
                app = create_app(service, auth=auth)
        serve(app, host=options.host, port=options.port, unix_socket=options.socket,
              certificate=options.cert, private_key=options.key)
        return 0
    finally:
        if runtime is not None:
            runtime.close()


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
    # Local runtime payload arguments, including shell vectors after --, stay intact.
    local = args[1:] if args[:1] == ["--json"] else args
    if local and local[0] in {"wrap", "adopt", "stage"}:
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
            if options.hook:
                guide.run_hook(options.hook, source, target)
            elif options.generate:
                print("\n".join(map(str, guide.generate(options.generate))), file=target)
            else:
                print(guide.GUIDE, end="", file=target)
            return 0
        if verb in {"serve", "ui"}:
            return _serve(options)
        active = client or client_from_environment()
        if verb == "mcp":
            from looplab_v2.clients.stdlib_mcp import MCPServer

            MCPServer(active).serve(source, target)
            return 0
        if verb == "pipeline":
            reply = _pipeline(options, active)
        else:
            reply = active.invoke(verb, _command_arguments(verb, options, source))
    except ProtocolError as error:
        reply = Reply.refusal(error)
    except (OSError, ValueError, ImportError, AttributeError) as error:
        reply = Reply.refusal(ProtocolError(ErrorCode.INVALID_REQUEST, str(error)))
    return _print_reply(verb, reply, as_json=options.as_json, out=target)


if __name__ == "__main__":
    raise SystemExit(main())
