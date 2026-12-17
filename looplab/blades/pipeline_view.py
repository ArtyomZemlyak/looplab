"""Director's shared CLI table and UI payload for blade governance."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from shlex import quote
from typing import Any

from looplab.protocol.dto import BladeSelection, FrozenManifest, OwnerGrant, PolicySnapshot, to_wire

from .registry import SQLiteBladeRegistry, can_block, invalid, require_owner
from .rsi_lifecycle import telemetry_30d

SHELVES = ("Blocking Gates", "Advisory", "Parallel Background & Cron")
_TOGGLE_MODES = ("off", "async", "advisory", "blocking")


def pipeline_view(
    registry: SQLiteBladeRegistry, policy: PolicySnapshot, *, namespace_id: str, now: datetime | None = None,
) -> dict[str, Any]:
    """Group effective activations and their 30-day utility for both clients."""
    now = now or datetime.now(timezone.utc)
    shelves: dict[str, list[dict[str, Any]]] = {name: [] for name in SHELVES}
    warnings: list[str] = []
    for manifest in registry.active(namespace_id, policy, include_off=True):
        selection = BladeSelection(manifest.blade_id, manifest.version)
        summary = telemetry_30d(registry, selection, now)
        has_runner = getattr(registry, "has_runner", None)
        bound = bool(has_runner(selection)) if callable(has_runner) else True
        shelf = SHELVES[0] if manifest.blocks and can_block(manifest.enforcement) else (
            SHELVES[1] if manifest.enforcement == "advisory" else SHELVES[2]
        )
        entry: dict[str, Any] = {
            "id": manifest.blade_id,
            "version": manifest.version,
            "id@version": f"{manifest.blade_id}@{manifest.version}",
            "adapter_bound": bound,
            "on": to_wire(manifest.manifest["on"]),
            "blocks": list(manifest.blocks),
            "enforcement": manifest.enforcement,
            "origin": to_wire(manifest.manifest["origin"]),
            "lifecycle": manifest.manifest["lifecycle"],
            "telemetry_30d": asdict(summary),
            "set_enforcement": {
                "choices": list(_TOGGLE_MODES),
                "command": f"ll pipeline set {quote(manifest.blade_id)}",
            },
        }
        if not bound and manifest.enforcement != "off":
            note = (
                f"Study {policy.revision.study_id} is pinned to {manifest.blade_id}@{manifest.version} "
                f"with no active runner; run ll amend --study {quote(policy.revision.study_id)}"
            )
            entry["warning"] = note
            warnings.append(note)
        shelves[shelf].append(entry)
    result: dict[str, Any] = {
        "study_id": policy.revision.study_id,
        "protocol_rev": policy.revision.protocol_rev,
        "shelves": [{"name": name, "blades": rows} for name, rows in shelves.items()],
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _cell(value: object) -> str:
    return "".join(char if char.isprintable() else " " for char in str(value))


def format_pipeline(payload: dict[str, Any]) -> str:
    """Render the Director view as a plain CLI table."""
    headers = ("BLADE", "ON", "BLOCKS", "ENFORCEMENT", "ORIGIN", "CAUGHT", "FALSE ALARMS", "P95 MS", "USD")
    sections = []
    for shelf in payload["shelves"]:
        rows = [headers]
        for blade in shelf["blades"]:
            on = blade["on"]
            triggers = [*on["events"], *(f"{key}={on[key]}" for key in ("cron", "every_s", "every_nodes")
                                         if on.get(key) is not None)]
            if on["manual"]:
                triggers.append("manual")
            stats = blade["telemetry_30d"]
            rows.append(tuple(map(_cell, (
                blade["id@version"], ", ".join(triggers), ", ".join(blade["blocks"]) or "—", blade["enforcement"],
                blade["origin"]["ref"], stats["caught"], stats["false_alarms"],
                "—" if stats["p95_ms"] is None else f'{stats["p95_ms"]:.1f}', f'{stats["usd"]:.4f}',
            ))))
        widths = tuple(map(max, zip(*(map(len, row) for row in rows), strict=True)))
        lines = [
            "  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip()
            for row in rows
        ]
        if len(rows) == 1:
            lines = ["(empty)"]
        sections.append("\n".join((shelf["name"], *lines)))
    if payload.get("warnings"):
        sections.append("\n".join(("Warnings", *(f"! {item}" for item in payload["warnings"]))))
    return "\n\n".join(sections)


def set_enforcement(
    registry: SQLiteBladeRegistry, policy: PolicySnapshot, blade_id: str, enforcement: str, actor: OwnerGrant,
) -> FrozenManifest:
    """Back the CLI and UI toggle with the same owner-checked activation write."""
    require_owner(actor)
    manifest = next((row for row in registry.active(actor.access.namespace_id, policy, include_off=True)
                     if row.blade_id == blade_id), None)
    if manifest is None:
        raise invalid("Blade is not configured in this study")
    return registry.activate(BladeSelection(blade_id, manifest.version), policy, actor, enforcement=enforcement)
