"""Run an adapter contract and format its result for the `ll port-test` command."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from importlib import import_module, metadata
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from looplab_v2.protocol.errors import ProtocolError

from . import builtin_fixtures as builtins
from .builtin_fixtures import AdapterFixture
from .contracts import CONTRACTS, CaseContext, Component, ContractFixtures


BUILTIN_ADAPTER_FACTORIES = {
    ("authority", "sqlite"): builtins.BuiltinFactory("AuthorityStore", builtins.sqlite_authority),
    ("authority", "postgres"): builtins.BuiltinFactory("AuthorityStore", builtins.postgres_authority),
    ("knowledge", "sqlite"): builtins.BuiltinFactory("KnowledgeStore", builtins.sqlite_knowledge),
    ("knowledge_sync", "markdown"): builtins.BuiltinFactory("KnowledgeSync", builtins.markdown_sync),
    ("artifacts", "local-cas"): builtins.BuiltinFactory("ArtifactStore", builtins.local_cas),
    ("compute", "local"): builtins.BuiltinFactory("ComputeBackend", builtins.local_compute),
    ("allocator", "gang"): builtins.BuiltinFactory("ResourceAllocator", builtins.gang_allocator),
    ("isolation", "profiles"): builtins.BuiltinFactory("IsolationProvider", builtins.profile_isolation),
    ("agents", "exec"): builtins.BuiltinFactory("AgentBackend", builtins.exec_agents),
    ("waves", "pool"): builtins.BuiltinFactory("WaveExecutor", builtins.wave_pool),
    ("delivery", "mlflow"): builtins.BuiltinFactory("EventSink", builtins.mlflow_sink),
    ("delivery", "outbox"): builtins.BuiltinFactory("Publisher", builtins.outbox_publisher),
    ("blades", "sqlite"): builtins.BuiltinFactory("BladeRegistry", builtins.sqlite_blades),
}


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
    environment: str = ""

    @property
    def passed(self) -> bool:
        return self.verdict == "PASS"

    @property
    def verdict(self) -> str:
        if any(case.status == "fail" for case in self.cases):
            return "FAIL"
        if not self.cases or any(case.status == "skip" for case in self.cases):
            return "INCOMPLETE"
        return "PASS"

    @property
    def summary(self) -> str:
        counts = ", ".join(f"{sum(case.status == status for case in self.cases)} {status}"
                           for status in ("pass", "fail", "skip"))
        lines = [f"{self.port}: {self.verdict} ({counts})"]
        if self.environment:
            lines.append(f"  Fixture environment — {self.environment}")
        lines.extend(f"  {case.status.upper()} {case.component} / {case.name} — {case.detail}"
                     for case in self.cases if case.detail)
        return "\n".join(lines)


def _normalized(name: str) -> str:
    return name.strip().lower().replace("-", "").replace("_", "")


def _select(name: str) -> tuple[str, tuple[Component, ...]]:
    aliases = {"artifacts": "artifact", "resources": "compute", "agents": "agent", "blade": "blades",
               "allocator": "resourceallocator", "waves": "waveexecutor"}
    key = _normalized(name)
    family = aliases.get(key, key)
    if family in CONTRACTS:
        return family, CONTRACTS[family]
    for components in CONTRACTS.values():
        for component in components:
            if family == _normalized(component.protocol.__name__):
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
    environment = ""
    if isinstance(adapter_instance, AdapterFixture):
        fixtures = fixtures or adapter_instance.fixtures
        environment = adapter_instance.environment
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
    return PortTestReport(port, tuple(results), environment)


def _plugin_group(name: str) -> str:
    return "looplab_v2." + re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _load_adapter(port_name: str, spec: str) -> tuple[str, object]:
    """Load only the factory explicitly requested by the operator."""
    port, components = _select(port_name)
    if ":" in spec:
        module, factory = spec.split(":", 1)
        if not module or not factory or not factory.isidentifier():
            raise ValueError("Adapter factory must use module:factory syntax")
        build = getattr(import_module(module), factory)
    else:
        groups = {_plugin_group(port): port}
        groups.update((_plugin_group(component.protocol.__name__), component.protocol.__name__)
                      for component in components)
        if port_name.islower():
            groups.setdefault(_plugin_group(port_name.replace("-", "_")), port)

        group = _plugin_group(port)
        primary = metadata.entry_points(group=group, name=spec)
        matches = [(port, entry) for entry in primary] or [
            (interface, entry)
            for alternate, interface in groups.items() if alternate != group
            for entry in metadata.entry_points(group=alternate, name=spec)
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one entry point named {spec!r} in {', '.join(groups)}. "
                             "A built-in name or explicit module:factory is also accepted.")
        port, entry = matches[0]
        build = entry.load()
    if not callable(build):
        raise TypeError("Adapter entry point must be a zero-argument factory")
    return port, build()


def run_adapter_tests(port_name: str, spec: str, *, namespace: str | None = None) -> PortTestReport:
    """Resolve a built-in name, entry point or explicit factory and run its contract."""
    port, components = _select(port_name)
    interfaces = {component.protocol.__name__ for component in components}
    for (_, name), factory in BUILTIN_ADAPTER_FACTORIES.items():
        if name != spec or factory.port not in interfaces:
            continue
        # A family alias may select either component of a paired port, such as
        # 'compute gang'. A specific interface only selects its own adapter.
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory(prefix="looplab-adapter-")))
            work = builtins.FixtureWorkspace(root, namespace or f"port-test-{uuid4().hex}", cleanup)
            report = run_port_tests(factory.port, factory.build(work), namespace=work.namespace)
            return report
    test_port, adapter = _load_adapter(port_name, spec)
    return run_port_tests(test_port, adapter, namespace=namespace)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Return 0 for conformance, 1 for failures, and 2 for usage errors."""
    parser = argparse.ArgumentParser(
        prog="ll port-test",
        description="Check an adapter contract. Use a disposable fixture deployment.",
        epilog="Built-ins: " + ", ".join(f"{port} {name}" for port, name in BUILTIN_ADAPTER_FACTORIES)
               + ". Set LOOPLAB_PORT_TEST_POSTGRES_DSN for live PostgreSQL in a temporary schema.",
    )
    parser.add_argument("port", help="Port family or Protocol name")
    parser.add_argument("adapter", help="Built-in adapter, installed entry point or explicit module:factory")
    parser.add_argument("--namespace", help="Pre-provisioned test namespace")
    parser.add_argument("--live", action="store_true", help="Require a live adapter instead of an offline model")
    args = parser.parse_args(argv)
    try:
        report = run_adapter_tests(args.port, args.adapter, namespace=args.namespace)
    except ProtocolError as error:
        print(PortTestReport(args.port, (CaseResult(args.port, "deployment", "skip", str(error)),)).summary)
        return 1
    except (AttributeError, ImportError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    if args.live and "offline" in report.environment.lower():
        report = replace(report, cases=(*report.cases, CaseResult(report.port, "live deployment", "skip",
                                                                  "An offline model cannot establish live parity")))
    print(report.summary)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
