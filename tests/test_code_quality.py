"""Repository-wide engineering checks for LoopLab v2."""

import ast
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
import re
import subprocess
import sys

import pytest


_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = _ROOT / "looplab"
_TESTS = _ROOT / "tests"
_RUFF_TARGETS = ("looplab", "tests")
_SOURCE_SUFFIXES = (".py", ".yaml")

# Match company names as words, including when separated by underscores in identifiers.
# Split the prohibited spellings here so this file can be scanned with the rest of the tree.
_INTERNAL_COMPANY_NAMES = (
    "Avi" + "to", "Ecom" + ".tech", "Ku" + "per", "O" + "zon", "Sam" + "okat", "S" + "ber", "S" + "berMarket",
    "sm" + "kt", "Tink" + "off", "Wild" + "berries", "X" + "5", "Yan" + "dex",
)
_COMPANY_PATTERN = re.compile(
    r"(?<![^\W_])(?:" + "|".join(map(re.escape, _INTERNAL_COMPANY_NAMES)) + r")(?![^\W_])",
    re.IGNORECASE,
)
_FORBIDDEN_TEXT = {
    "local user path": re.compile(re.escape("/" + "Users/")),
    "local file URI": re.compile(re.escape("file:" + "//"), re.IGNORECASE),
    "internal company name": _COMPANY_PATTERN,
    "open item marker": re.compile(re.escape("OPEN" + "[")),
    "claim marker": re.compile(re.escape("CLAIM" + "[")),
    "declined marker": re.compile(re.escape("DECLINED" + "[")),
}
_DYNAMIC_BUILTINS = frozenset({"eval", "exec"})
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _source_files(directory: Path, suffixes: tuple[str, ...] | None = None) -> tuple[Path, ...]:
    """Find source and manifest files recursively in a reproducible order."""
    return tuple(sorted(
        path for path in directory.rglob("*")
        if "__pycache__" not in path.relative_to(directory).parts
        and (suffixes is None or path.suffix in suffixes) and path.is_file()
    ))


def _raw_dynamic_builtin(call: ast.Call) -> str | None:
    """Identify direct calls to the dynamic evaluation builtins."""
    target = call.func
    if isinstance(target, ast.Name) and target.id in _DYNAMIC_BUILTINS:
        return target.id
    if (isinstance(target, ast.Attribute) and target.attr in _DYNAMIC_BUILTINS
            and isinstance(target.value, ast.Name) and target.value.id in {"builtins", "__builtins__"}):
        return target.attr
    return None


def _source_hygiene_violations(path: Path) -> list[str]:
    """Check text in both formats and actual call nodes in Python source."""
    name = path.relative_to(_ROOT).as_posix()
    source = path.read_text(encoding="utf-8")
    violations = [
        f"{name}:{number}: {label}"
        for number, line in enumerate(source.splitlines(), start=1)
        for label, pattern in _FORBIDDEN_TEXT.items()
        if pattern.search(line) and (
            label != "internal company name" or ("packs/sam" + "okat_ut1/") not in name
            and name != ("tests/test_sam" + "okat_ut1_pack.py")
        )
    ]
    if path.suffix == ".py":
        # A quoted example or fixture payload has no call node and needs no file exemption.
        for node in ast.walk(ast.parse(source, filename=name)):
            if isinstance(node, ast.Call) and (builtin := _raw_dynamic_builtin(node)) is not None:
                violations.append(f"{name}:{node.lineno}:{node.col_offset + 1}: raw {builtin} call")
    return violations


def _public_module_names() -> tuple[str, ...]:
    """Include public packages and modules, including those under namespace packages."""
    names = set()
    for path in _source_files(_PACKAGE, (".py",)):
        parts = path.relative_to(_ROOT).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if all(not part.startswith("_") for part in parts):
            names.add(".".join(parts))
    return tuple(sorted(names))


def test_ruff_quality_gate() -> None:
    if find_spec("ruff") is None:
        pytest.skip("Ruff is absent from the active Python environment")
    result = subprocess.run(
        (sys.executable, "-m", "ruff", "check", "--select", "F,E,W,B,C4,BLE,SIM", "--line-length", "120",
         *_RUFF_TARGETS),
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"Ruff exited with status {result.returncode}\n{result.stdout}{result.stderr}"


def test_repository_hygiene() -> None:
    violations = [
        violation
        for directory in (_PACKAGE, _TESTS)
        for path in _source_files(directory, _SOURCE_SUFFIXES)
        for violation in _source_hygiene_violations(path)
    ]
    assert not violations, "\n".join(violations)


def test_kernel_does_not_pin_visible_cuda_devices() -> None:
    violations = [
        f"{path.relative_to(_ROOT).as_posix()}:{number}"
        for directory in (_PACKAGE / "core", _PACKAGE / "protocol")
        for path in _source_files(directory)
        for number, line in enumerate(path.read_bytes().splitlines(), start=1)
        if b"CUDA_VISIBLE_DEVICES" in line
    ]
    assert not violations, "Forbidden CUDA device environment setting at:\n" + "\n".join(violations)


def test_public_exports_exist() -> None:
    missing = []
    for name in _public_module_names():
        module = import_module(name)
        for symbol in getattr(module, "__all__", ()):
            if not isinstance(symbol, str) or not hasattr(module, symbol):
                missing.append(f"{name}: {symbol!r}")
    assert not missing, "Invalid __all__ entries:\n" + "\n".join(missing)


def test_public_functions_have_return_annotations() -> None:
    missing = []
    for path in _source_files(_PACKAGE, (".py",)):
        name = path.relative_to(_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, _FUNCTION_NODES) and not node.name.startswith("_") and node.returns is None:
                missing.append(f"{name}:{node.lineno}: {node.name}")
    assert not missing, "Missing public return annotations:\n" + "\n".join(missing)
