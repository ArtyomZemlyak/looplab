"""Guard the complete import surface, including function-local imports."""

import ast
import importlib.util
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looplab_v2"
CORE = tuple(sorted((PACKAGE / "core").rglob("*.py")))
PROTOCOL = tuple(sorted((PACKAGE / "protocol").rglob("*.py")))


def _forbidden_imports(source: str, package: str) -> list[tuple[int, str]]:
    blocked = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                base = importlib.util.resolve_name("." * node.level + base, package)
            modules = [f"{base}.{item.name}" if base == "looplab_v2" else base for item in node.names]
        else:
            continue
        for module in modules:
            if (
                module.split(".")[0] not in sys.stdlib_module_names
                and module != "looplab_v2.protocol"
                and not module.startswith("looplab_v2.protocol.")
            ):
                blocked.append((node.lineno, module))
    return blocked


def test_all_kernel_imports_use_only_stdlib_or_protocol() -> None:
    assert CORE and PROTOCOL
    failures = {}
    for path in (*CORE, *PROTOCOL):
        package = ".".join(path.parent.relative_to(ROOT).parts)
        found = _forbidden_imports(path.read_text(encoding="utf-8"), package)
        if found:
            failures[str(path.relative_to(ROOT))] = found
    assert not failures


def test_import_check_sees_local_and_relative_adapter_imports() -> None:
    code = "def broken():\n    import openai\n    from .. import adapters\n    from ..protocol import dto\n"
    assert _forbidden_imports(code, "looplab_v2.core") == [
        (2, "openai"), (3, "looplab_v2.adapters"),
    ]


def test_kernel_uses_portable_resources_and_public_revision_names() -> None:
    for path in (*CORE, *PROTOCOL):
        assert "CUDA_VISIBLE_DEVICES" not in path.read_text(encoding="utf-8"), path
    for path in (*PROTOCOL, PACKAGE / "core" / "meter.py"):
        assert "epoch" not in path.read_text(encoding="utf-8").lower(), path


def test_kernel_imports_without_site_packages() -> None:
    modules = ["looplab_v2"] + [
        ".".join(path.relative_to(ROOT).with_suffix("").parts)
        for path in (*CORE, *PROTOCOL) if path.name != "__init__.py"
    ]
    script = f"import sys; sys.path.insert(0, {str(ROOT)!r}); " + "; ".join(f"import {name}" for name in modules)
    subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True)
