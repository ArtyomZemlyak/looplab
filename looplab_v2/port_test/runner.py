"""Run an adapter contract and format its result for the `ll port-test` command."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import import_module, metadata
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from .contracts import CONTRACTS, CaseContext, Component, ContractFixtures


@dataclass(frozen=True, slots=True)
class CaseResult:
    component: str
    name: str
    status: Literal["pass", "fail", "skip"]
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PortTestReport:
    port: str
    cases: tuple[CaseResult, ...]

    @property
    def passed(self) -> bool:
        return bool(self.cases) and any(case.status == "pass" for case in self.cases) and all(
            case.status != "fail" for case in self.cases
        )

    @property
    def summary(self) -> str:
        counts = ", ".join(f"{sum(case.status == status for case in self.cases)} {status}"
                           for status in ("pass", "fail", "skip"))
        verdict = "PASS" if self.passed else "FAIL"
        lines = [f"{self.port}: {verdict} ({counts})"]
        lines.extend(f"  {case.status.upper()} {case.component} / {case.name} — {case.detail}"
                     for case in self.cases if case.detail)
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class AdapterFixture:
    """A factory can provide components plus pre-provisioned fixture inputs."""

    adapter: object
    fixtures: ContractFixtures


def _normalized(name: str) -> str:
    return name.strip().lower().replace("-", "").replace("_", "")


def _select(name: str) -> tuple[str, tuple[Component, ...]]:
    aliases = {"artifacts": "artifact", "resources": "compute", "agents": "agent", "blade": "blades"}
    key = _normalized(name)
    family = aliases.get(key, key)
    if family in CONTRACTS:
        return family, CONTRACTS[family]
    for components in CONTRACTS.values():
        for component in components:
            if key == _normalized(component.protocol.__name__):
                return component.protocol.__name__, (component,)
    if "+" in key:
        names = key.split("+")
        for family, components in CONTRACTS.items():
            interfaces = [_normalized(component.protocol.__name__) for component in components]
            if sorted(names) == sorted(interfaces):
                return family, components
    raise ValueError(f"Unknown port {name!r}. Choose from {', '.join(CONTRACTS)} or an interface name.")


def _implementations(adapter: object, components: tuple[Component, ...]) -> tuple[object, ...]:
    if isinstance(adapter, Mapping):
        by_name = {_normalized(name): value for name, value in adapter.items() if isinstance(name, str)}
        return tuple(by_name.get(_normalized(component.protocol.__name__)) for component in components)
    if isinstance(adapter, (list, tuple)):
        if len(adapter) != len(components):
            raise ValueError(f"Expected {len(components)} component instances, received {len(adapter)}")
        return tuple(adapter)
    return (adapter,) * len(components)


def run_port_tests(
    port_name: str, adapter_instance: object, *, fixtures: ContractFixtures | None = None,
    namespace: str | None = None,
) -> PortTestReport:
    """Run one family or Protocol against disposable, already constructed adapters.

    Paired families accept a mapping keyed by Protocol name, a tuple in protocol
    order, or one object implementing both interfaces. The namespace isolates
    successive calls. Supply one explicitly if access has been pre-provisioned.
    """
    port, components = _select(port_name)
    if isinstance(adapter_instance, AdapterFixture):
        fixtures = fixtures or adapter_instance.fixtures
        adapter_instance = adapter_instance.adapter
    adapters = _implementations(adapter_instance, components)
    results = []
    with TemporaryDirectory(prefix="looplab-port-test-") as directory:
        ctx = CaseContext(namespace or f"port-test-{uuid4().hex}", Path(directory), fixtures or ContractFixtures())
        for component, adapter in zip(components, adapters, strict=True):
            name = component.protocol.__name__
            methods = (method for method, function in vars(component.protocol).items()
                       if not method.startswith("_") and callable(function))
            missing = tuple(method for method in methods if not callable(getattr(adapter, method, None)))
            if missing:
                results.append(CaseResult(name, "protocol surface", "fail", f"Missing {', '.join(missing)}"))
                continue
            for case in component.cases:
                if case.fixture and getattr(ctx.fixtures, case.fixture) is None:
                    results.append(CaseResult(name, case.name, "skip", f"Supply {case.fixture} fixture"))
                    continue
                try:
                    case.check(adapter, ctx)
                except Exception as error:  # noqa: BLE001 — isolate adapter failures and report each case
                    detail = f"{type(error).__name__}: {error}"
                    results.append(CaseResult(name, case.name, "fail", detail))
                else:
                    results.append(CaseResult(name, case.name, "pass"))
    return PortTestReport(port, tuple(results))


def _load_adapter(port_name: str, spec: str) -> object:
    """Load only the factory explicitly requested by the operator."""
    port, components = _select(port_name)
    if ":" in spec:
        module, factory = spec.split(":", 1)
        if not module or not factory or not factory.isidentifier():
            raise ValueError("Adapter factory must use module:factory syntax")
        build = getattr(import_module(module), factory)
    else:
        name = re.sub(r"(?<!^)(?=[A-Z])", "_", port).lower()
        group = f"looplab_v2.{name}"
        matches = metadata.entry_points(group=group, name=spec)
        if not matches and len(components) == 1 and port in CONTRACTS:
            interface = components[0].protocol.__name__
            alternate = re.sub(r"(?<!^)(?=[A-Z])", "_", interface).lower()
            matches = metadata.entry_points(group=f"looplab_v2.{alternate}", name=spec)
        if len(matches) != 1:
            raise ValueError(f"Expected one {group} entry point named {spec!r}. "
                             "An explicit module:factory is also accepted.")
        build = next(iter(matches)).load()
    if not callable(build):
        raise TypeError("Adapter entry point must be a zero-argument factory")
    return build()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Return 0 for conformance, 1 for failures, and 2 for usage errors."""
    parser = argparse.ArgumentParser(
        prog="ll port-test",
        description="Check an adapter contract. Use a disposable fixture deployment.",
    )
    parser.add_argument("port", help="Port family or Protocol name")
    parser.add_argument("adapter", help="Installed adapter entry point or explicit module:factory")
    parser.add_argument("--namespace", help="Pre-provisioned test namespace")
    args = parser.parse_args(argv)
    try:
        adapter = _load_adapter(args.port, args.adapter)
        report = run_port_tests(args.port, adapter, namespace=args.namespace)
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    print(report.summary)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
