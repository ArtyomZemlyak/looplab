"""Non-secret external-harness receipts, separate from LoopLab's own LLM billing ledger.

Provider observations are client-adapter observations of a provider response, NOT server
attestation of the bill. An agent summary never acquires that provenance by naming a provider.
All records are delta segments; cumulative summaries are refused to prevent silent double counting.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from pathlib import Path

from looplab.core.atomicio import file_identity
from looplab.core.jsonutil import canonical_json_digest
from looplab.core.node_evidence import open_untrusted_regular
from looplab.core.redact import redact_persisted_text

_HASH = re.compile(r"[0-9a-f]{64}")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+@=-]{0,127}")
REVISION_FIELDS = frozenset({"provider", "model", "cli_version", "endpoint_sha256",
    "generation_parameters_sha256", "prompt_sha256", "skills_sha256", "tools_sha256",
    "authority_scopes_sha256", "resource_budget_sha256", "language"})
AUTHOR_FIELDS = frozenset({"receipt_id", "node_id", "attempt", "revision", "usage", "wall_seconds"})
SERVER_FIELDS = frozenset({"version", "run_uid", "run_generation", "revision_id"})
USAGE_FIELDS = frozenset({"source", "source_id", "coverage", "input_tokens", "output_tokens",
                         "total_tokens", "cost", "currency"})


def _identifier(value):
    if not isinstance(value, str) or _IDENT.fullmatch(value) is None or "://" in value:
        raise ValueError("invalid_external_telemetry_identifier")
    if redact_persisted_text(value, max_chars=128, entropy=False, single_line=True) != value:
        raise ValueError("secret_like_external_identifier")
    return value


def _number(value, *, integer=False):
    if value is None:
        return None
    if type(value) not in ((int,) if integer else (int, float)) or not 0 <= value <= 10**15 or not math.isfinite(value):
        raise ValueError("invalid_external_telemetry_number")
    return value


def normalize_revision(value):
    if not isinstance(value, dict) or set(value) != REVISION_FIELDS:
        raise ValueError("invalid_harness_revision_fields")
    result = {}
    for key, item in value.items():
        if key.endswith("_sha256"):
            if item is not None and (not isinstance(item, str) or _HASH.fullmatch(item) is None):
                raise ValueError("invalid_harness_fingerprint")
            result[key] = item
        else:
            result[key] = None if item is None else _identifier(item)
    return result


def normalize_authored(value):
    if not isinstance(value, dict) or set(value) != AUTHOR_FIELDS:
        raise ValueError("invalid_external_telemetry_fields")
    revision = normalize_revision(value["revision"])
    for key in ("node_id", "attempt"):
        if type(value[key]) is not int or not 0 <= value[key] <= 10**9:
            raise ValueError("invalid_external_telemetry_target")
    usage = value["usage"]
    if not isinstance(usage, dict) or set(usage) != USAGE_FIELDS:
        raise ValueError("invalid_external_usage_fields")
    if usage["source"] not in ("agent_summary", "provider_response") or usage["coverage"] != "delta":
        raise ValueError("external_usage_requires_delta_source")
    normalized = {"source": usage["source"], "source_id": _identifier(usage["source_id"]), "coverage": "delta"}
    for key in ("input_tokens", "output_tokens", "total_tokens", "cost"):
        normalized[key] = _number(usage[key], integer=key.endswith("tokens"))
    a, b, total = (normalized[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
    if all(x is not None for x in (a, b, total)) and a + b != total:
        raise ValueError("inconsistent_provider_token_counts")
    currency = usage["currency"]
    if (currency is None) != (normalized["cost"] is None) or (currency is not None and
            (not isinstance(currency, str) or re.fullmatch(r"[A-Z]{3}", currency) is None)):
        raise ValueError("external_cost_requires_currency")
    normalized["currency"] = currency
    if usage["source"] == "provider_response" and (revision["provider"] is None or revision["model"] is None):
        raise ValueError("provider_observation_requires_identity")
    out = {"receipt_id": _identifier(value["receipt_id"]), "node_id": value["node_id"],
           "attempt": value["attempt"], "revision": revision, "usage": normalized,
           "wall_seconds": _number(value["wall_seconds"])}
    if len(json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > 4096:
        raise ValueError("external_telemetry_exceeds_budget")
    return out


def revision_id(revision):
    return canonical_json_digest(normalize_revision(revision))


def observation_key(record):
    """One provider request / agent delta segment cannot be counted again under a new receipt ID."""
    revision, usage = record["revision"], record["usage"]
    return canonical_json_digest({"provider": revision["provider"], "model": revision["model"],
        "endpoint_sha256": revision["endpoint_sha256"], "source": usage["source"], "source_id": usage["source_id"]})


def provider_observation(response, *, revision, receipt_id, node_id, attempt, wall_seconds=None):
    """Extract ONLY usage/id/model from a provider response. Never visit choices/output/reasoning.

    Call this at the provider client boundary, retain the returned sanitized receipt, then submit
    it through agent_checkpointed. No endpoint, prompt, provider body or output is persisted.
    Pricing helpers/estimates and SDK hidden fields are deliberately not read.
    """
    def get(obj, key):
        return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)
    model = get(response, "model")
    if model != revision["model"]:
        raise ValueError("provider_model_differs_from_revision")
    raw = get(response, "usage")
    if raw is None:
        raise ValueError("provider_usage_unavailable")
    def count(primary, alternate):
        value = get(raw, primary)
        return get(raw, alternate) if value is None else value
    usage = {"source": "provider_response", "source_id": get(response, "id"), "coverage": "delta",
             "input_tokens": count("input_tokens", "prompt_tokens"),
             "output_tokens": count("output_tokens", "completion_tokens"),
             "total_tokens": get(raw, "total_tokens"), "cost": get(raw, "cost"),
             "currency": get(raw, "currency")}
    return normalize_authored({"receipt_id": receipt_id, "node_id": node_id, "attempt": attempt,
        "revision": revision, "usage": usage, "wall_seconds": wall_seconds})


_CLI_REVISION_FIELDS = REVISION_FIELDS | {"config_sha256"}
_CLI_COUNTS = ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens")
_CLI_USAGE = (*_CLI_COUNTS, "cost", "currency")
_MAX_CLI_RECORD = 8 * 1024 * 1024
_MAX_CLI_FILE = 64 * 1024 * 1024
_MAX_META = 16 * 1024
_ATTESTATION = "not_independently_attested"
_REVISION_SCHEMA = dict.fromkeys(_CLI_REVISION_FIELDS, True)
_USAGE_SCHEMA = dict.fromkeys((*_CLI_USAGE, "cache_read_input_tokens", "coverage"), True)
_MODEL_KEYS = object()
_EVENT_SCHEMA = {
    **_REVISION_SCHEMA, "type": True, "subtype": True, "claude_code_version": True,
    "total_cost_usd": True, "modelUsage": _MODEL_KEYS, "usage": _USAGE_SCHEMA,
    "revision": _REVISION_SCHEMA,
    "external_telemetry": {"revision": _REVISION_SCHEMA, "usage": _USAGE_SCHEMA},
}
_JSON_TOKEN = re.compile(
    rb'[ \t\r\n]*("(?:[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})))*'
    rb'[^"\\\x00-\x1f]*"|[{}\[\]:,]|true|false|null|-?(?:0|[1-9][0-9]*)'
    rb'(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)'
)


class _JsonProjection:
    """Scan JSON structure and decode only explicitly selected scalar values.

    Skipped strings stay byte ranges, including nested messages in otherwise usable records.
    """

    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0

    def _token(self):
        match = _JSON_TOKEN.match(self.data, self.offset)
        if match is None:
            raise ValueError("invalid_cli_telemetry_json")
        self.offset = match.end()
        return match.start(1), match.end(1), self.data[match.start(1)]

    def _expect(self, char):
        if self._token()[2] != ord(char):
            raise ValueError("invalid_cli_telemetry_json")

    def _decode(self, start, end):
        if end - start > 1024:
            raise ValueError("invalid_cli_telemetry_scalar")
        return json.loads(self.data[start:end])

    def _value(self, token, schema, depth):
        if depth > 64:
            raise ValueError("cli_telemetry_json_too_deep")
        start, end, char = token
        if char == ord("{"):
            out = {}
            model_count = 0
            member = self._token()
            if member[2] == ord("}"):
                return out
            while True:
                first, last, kind = member
                if kind != ord('"'):
                    raise ValueError("invalid_cli_telemetry_json")
                key = None
                if isinstance(schema, dict) and last - first <= 256:
                    key = self._decode(first, last)
                elif schema is _MODEL_KEYS:
                    model_count += 1
                    if model_count == 1 and last - first <= 256:
                        key = self._decode(first, last)
                        out["model"] = key
                    else:
                        out.clear()
                self._expect(":")
                child = schema.get(key) if isinstance(schema, dict) else None
                value = self._value(self._token(), child, depth + 1)
                if child is not None:
                    if key in out:
                        raise ValueError("duplicate_cli_telemetry_field")
                    out[key] = value
                sep = self._token()[2]
                if sep == ord("}"):
                    return out
                if sep != ord(","):
                    raise ValueError("invalid_cli_telemetry_json")
                member = self._token()
        if char == ord("["):
            out = []
            item = self._token()
            if item[2] == ord("]"):
                return out
            while True:
                # Only a top-level result array can carry event records.
                value = self._value(item, schema if depth == 0 else None, depth + 1)
                if depth == 0:
                    out.append(value)
                sep = self._token()[2]
                if sep == ord("]"):
                    return out
                if sep != ord(","):
                    raise ValueError("invalid_cli_telemetry_json")
                item = self._token()
        if char in b"}]:,":
            raise ValueError("invalid_cli_telemetry_json")
        return self._decode(start, end) if schema is True else None

    def project(self, schema):
        result = self._value(self._token(), schema, 0)
        if self.data[self.offset:].strip(b" \t\r\n"):
            raise ValueError("invalid_cli_telemetry_json")
        return result


def normalize_cli_revision(values):
    """Project partial CLI revision declarations onto the complete non-secret schema."""
    revision = normalize_revision({key: values.get(key) for key in REVISION_FIELDS})
    config = values.get("config_sha256")
    if config is not None and (not isinstance(config, str) or _HASH.fullmatch(config) is None):
        raise ValueError("invalid_harness_fingerprint")
    return {**revision, "config_sha256": config}


def read_cli_revision(path: Path) -> dict:
    """Read caller-supplied fingerprints and identifiers from bounded JSON metadata."""
    with open_untrusted_regular(path) as stream:
        raw = stream.read(_MAX_META + 1)
    if len(raw) > _MAX_META:
        raise ValueError("cli_revision_exceeds_budget")
    values = _JsonProjection(raw.removeprefix(b"\xef\xbb\xbf")).project(
        {**_REVISION_SCHEMA, "revision": _REVISION_SCHEMA})
    if not isinstance(values, dict) or not isinstance(values.get("revision", values), dict):
        raise ValueError("invalid_cli_revision")
    return normalize_cli_revision(values.get("revision", values))


def cli_agent_family(argv: list[str]) -> str | None:
    executable = Path(argv[0]).stem.lower() if argv else ""
    if executable == "codex" and "exec" in argv[1:] and "--json" in argv[1:]:
        return "codex"
    if executable == "claude":
        args = argv[1:]
        if any(arg in ("--output-format=json", "--output-format=stream-json")
               or (arg == "--output-format" and following in ("json", "stream-json"))
               for arg, following in zip(args, [*args[1:], ""])):
            return "claude"
    return None


def _cli_usage(raw, *, cached_key="cached_input_tokens", usd_cost=None):
    if not isinstance(raw, dict):
        raise ValueError("invalid_cli_telemetry_usage")
    if raw.get("coverage", "delta") != "delta":
        raise ValueError("external_usage_requires_delta_source")
    usage = {key: _number(raw.get(key), integer=True) for key in _CLI_COUNTS}
    usage["cached_input_tokens"] = _number(raw.get(cached_key), integer=True)
    a, b, total = (usage[key] for key in ("input_tokens", "output_tokens", "total_tokens"))
    if all(value is not None for value in (a, b, total)) and a + b != total:
        raise ValueError("inconsistent_provider_token_counts")
    cost = _number(usd_cost if usd_cost is not None else raw.get("cost"))
    currency = "USD" if usd_cost is not None else raw.get("currency")
    if (cost is None) != (currency is None) or (currency is not None and
            (not isinstance(currency, str) or re.fullmatch(r"[A-Z]{3}", currency) is None)):
        raise ValueError("external_cost_requires_currency")
    return {**usage, "cost": cost, "currency": currency}


class CliTelemetryCapture:
    """Extract one completed invocation summary from JSON or newline-delimited JSON."""

    def __init__(self, argv: list[str]):
        family = cli_agent_family(argv)
        self.resumed = (
            family == "codex" and "resume" in argv[argv.index("exec") + 1:]
            or family == "claude" and any(
                arg.split("=", 1)[0] in ("--resume", "--continue", "-r", "-c", "--fork-session")
                for arg in argv[1:])
        )
        self.line = bytearray()
        self.multiline = False
        self.started = False
        self.failed = False
        self.revision = {}
        self.usage = None
        self.usage_is_delta = False

    def _accept(self, record):
        if not isinstance(record, dict):
            raise ValueError("invalid_cli_telemetry_record")
        kind = record.get("type")
        if kind == "system" and record.get("subtype") == "init":
            self.revision.update(model=record.get("model"), cli_version=record.get("claude_code_version"))
            return
        generic = "external_telemetry" in record or (
            kind is None and "revision" in record and "usage" in record)
        if generic:
            receipt = record.get("external_telemetry", record)
            if not isinstance(receipt, dict) or not isinstance(receipt.get("revision", {}), dict):
                raise ValueError("invalid_cli_telemetry_record")
            revision = receipt.get("revision", {})
            raw_usage = receipt.get("usage")
            if not isinstance(raw_usage, dict) or raw_usage.get("coverage") != "delta":
                raise ValueError("external_usage_requires_delta_source")
            usage = _cli_usage(raw_usage)
        elif kind in ("turn.completed", "result"):
            claude = kind == "result"
            usage = _cli_usage(record.get("usage", {}),
                               cached_key="cache_read_input_tokens" if claude else "cached_input_tokens",
                               usd_cost=record.get("total_cost_usd") if claude else None)
            revision = {key: record[key] for key in _CLI_REVISION_FIELDS if key in record}
            revision.setdefault("provider", "anthropic" if claude else "openai")
            if claude and "claude_code_version" in record:
                revision.setdefault("cli_version", record["claude_code_version"])
            models = record.get("modelUsage")
            if claude and "model" not in revision and isinstance(models, dict):
                # Multiple billed models do not identify a single model for the revision.
                revision["model"] = models.get("model")
        else:
            return
        if self.usage is not None:
            raise ValueError("multiple_cli_telemetry_summaries")
        self.revision.update(revision)
        self.usage = usage
        self.usage_is_delta = generic or not self.resumed

    def _record(self, raw):
        raw = raw.strip()
        if not raw:
            return
        parsed = _JsonProjection(raw.removeprefix(b"\xef\xbb\xbf")).project(_EVENT_SCHEMA)
        for record in parsed if isinstance(parsed, list) else [parsed]:
            self._accept(record)

    def feed(self, chunk: bytes) -> None:
        if self.failed:
            return
        for part in chunk.splitlines(keepends=True) if b"\n" in chunk else (chunk,):
            self.line.extend(part)
            if len(self.line) > _MAX_CLI_RECORD:
                self.failed = True
                self.line.clear()
                return
            if not self.multiline and part.endswith(b"\n"):
                raw = bytes(self.line)
                self.line.clear()
                try:
                    self._record(raw)
                except ValueError:
                    if not self.started and raw.lstrip().startswith((b"{", b"[", b"\xef\xbb\xbf")):
                        self.multiline = True
                        self.line.extend(raw)
                    else:
                        self.failed = True
                        return
                self.started |= bool(raw.strip())

    def finish(self, metadata: dict, *, source_id: str) -> dict:
        try:
            if not self.failed:
                self._record(bytes(self.line))
            declared = {key: value for key, value in metadata.items() if value is not None}
            emitted = {key: value for key, value in self.revision.items() if value is not None}
            revision = normalize_cli_revision({
                **declared, **emitted, "provider": declared.get("provider", emitted.get("provider")),
            })
        except ValueError:
            self.failed = True
            revision = normalize_cli_revision(metadata)
        finally:
            self.line.clear()
        usage = self.usage if self.usage_is_delta and not self.failed else None
        return {
            "version": 1,
            "state": "unavailable" if self.failed or (self.resumed and usage is None) else (
                "recorded" if usage is not None else "not_recorded"),
            "revision": revision,
            "revision_id": canonical_json_digest(revision),
            "revision_complete": all(value is not None for value in revision.values()),
            "observation_level": "agent_declared",
            "provider_attestation": _ATTESTATION,
            "usage": {"source": "agent_summary", "source_id": source_id,
                      "coverage": "delta" if usage is not None else None,
                      **(usage if usage is not None else dict.fromkeys(_CLI_USAGE))},
        }

    def read(self, path: Path) -> None:
        """Read a completed file without keeping a copy or opening special files."""
        try:
            with open_untrusted_regular(path) as stream:
                opened = os.fstat(stream.fileno())
                remaining = opened.st_size
                if remaining > _MAX_CLI_FILE:
                    self.failed = True
                    return
                while remaining:
                    chunk = stream.read(min(remaining, 64 * 1024))
                    if not chunk:
                        self.failed = True
                        return
                    remaining -= len(chunk)
                    self.feed(chunk)
                    if self.failed:
                        return
                self.failed = file_identity(opened) != file_identity(os.fstat(stream.fileno()))
        except (OSError, ValueError):
            self.failed = True


def compact_cli_telemetry(record) -> dict:
    """Validate the wrap receipt before projecting its safe, bounded status fields."""
    try:
        revision = normalize_cli_revision(record["revision"])
        if canonical_json_digest(revision) != record["revision_id"]:
            raise ValueError("invalid_cli_revision_id")
        state = record["state"]
        if state not in ("recorded", "not_recorded", "unavailable"):
            raise ValueError("invalid_cli_telemetry_state")
        raw = record["usage"]
        usage = _cli_usage(raw) if state == "recorded" else dict.fromkeys(_CLI_USAGE)
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"state": "unavailable"}
    return {"state": state, "revision_id": record["revision_id"],
            "revision": {key: value for key, value in revision.items() if value is not None},
            "revision_complete": all(value is not None for value in revision.values()),
            "observation_level": "agent_declared", "provider_attestation": _ATTESTATION,
            "usage": {"source": "agent_summary", "coverage": "delta" if state == "recorded" else None,
                      **usage}}
