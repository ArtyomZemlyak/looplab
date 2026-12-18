"""Repository-wide engineering, universality, and context-budget checks for LoopLab v2.1."""

import ast
from importlib import import_module
from importlib.util import find_spec
import io
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from looplab.clients import cli, guide
from looplab.protocol.dto import AgentGuidanceDial


_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = _ROOT / "looplab"
_TESTS = _ROOT / "tests"
_DOCS = _ROOT / "docs"
_SKILLS = _ROOT / "skills"
_EXAMPLES = _ROOT / "examples"
_RUFF_TARGETS = ("looplab", "tests", "examples")
_HYGIENE_SUFFIXES = (".py", ".yaml", ".yml", ".md", ".json", ".toml")

# Match company and internal project names as words, including underscore-separated identifiers.
# Split prohibited spellings here so this file can be scanned alongside the rest of the tree.
_INTERNAL_COMPANY_NAMES = (
    "Avi" + "to", "Ecom" + ".tech", "Ku" + "per", "O" + "zon", "Sam" + "okat", "S" + "ber", "S" + "berMarket",
    "sm" + "kt", "Tink" + "off", "Wild" + "berries", "X" + "5", "Yan" + "dex",
)
_COMPANY_PATTERN = re.compile(
    r"(?<![^\W_])(?:" + "|".join(map(re.escape, _INTERNAL_COMPANY_NAMES)) + r")(?![^\W_])",
    re.IGNORECASE,
)
_INTERNAL_CONFLUENCE_IDS = (
    "45765" + "92951",
    "45885" + "15774",
    "45758" + "02152",
    "45758" + "02846",
    "45762" + "13065",
    "45761" + "86901",
    "45501" + "11060",
)
_FORBIDDEN_TEXT = {
    "local user path": re.compile(re.escape("/" + "Users/")),
    "internal notebook home": re.compile(re.escape("/home/" + "jovyan"), re.IGNORECASE),
    "local file URI": re.compile(re.escape("file:" + "//"), re.IGNORECASE),
    "internal company name": _COMPANY_PATTERN,
    "internal project code": re.compile(r"(?<![^\W_])" + "ut" + "1" + r"(?![^\W_])", re.IGNORECASE),
    "internal project repo": re.compile(
        r"(?:" + re.escape("minione" + "rec") + r"|" + re.escape("llm_rnd_" + "recsys") + r")",
        re.IGNORECASE,
    ),
    "internal confluence page id": re.compile("|".join(_INTERNAL_CONFLUENCE_IDS)),
    "open item marker": re.compile(re.escape("OPEN" + "[")),
    "claim marker": re.compile(re.escape("CLAIM" + "[")),
    "declined marker": re.compile(re.escape("DECLINED" + "[")),
}
_DYNAMIC_BUILTINS = frozenset({"eval", "exec"})
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)
_API_DOC_BUDGETS = {
    "docs/api/INDEX.md": 2000,
    "docs/api/cli.md": 4000,
    "docs/api/python-sdk.md": 4000,
    "docs/api/http-and-mcp.md": 3500,
    "docs/api/ports-and-packs.md": 3500,
}


def _source_files(directory: Path, suffixes: tuple[str, ...] | None = None) -> tuple[Path, ...]:
    """Find source and manifest files recursively in a reproducible order."""
    if not directory.exists():
        return ()
    return tuple(sorted(
        path for path in directory.rglob("*")
        if "__pycache__" not in path.relative_to(directory).parts
        and (suffixes is None or path.suffix in suffixes) and path.is_file()
    ))


def _all_hygiene_files() -> tuple[Path, ...]:
    files: set[Path] = set()
    for directory in (_PACKAGE, _TESTS, _DOCS, _SKILLS, _EXAMPLES):
        files.update(_source_files(directory, _HYGIENE_SUFFIXES))
    for root_file in (_ROOT / "AGENTS.md", _ROOT / "README.md", _ROOT / "pyproject.toml"):
        if root_file.is_file():
            files.add(root_file)
    return tuple(sorted(files))


def _raw_dynamic_builtin(call: ast.Call) -> str | None:
    """Identify direct calls to the dynamic evaluation builtins."""
    target = call.func
    if isinstance(target, ast.Name) and target.id in _DYNAMIC_BUILTINS:
        return target.id
    if (isinstance(target, ast.Attribute) and target.attr in _DYNAMIC_BUILTINS
            and isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name) and target.value.id in {"builtins", "__builtins__"}):
        return target.attr
    return None


def _source_hygiene_violations(path: Path) -> list[str]:
    """Check text across all repository files and actual call nodes in Python source (zero exemptions)."""
    name = path.relative_to(_ROOT).as_posix()
    source = path.read_text(encoding="utf-8")
    violations = [
        f"{name}:{number}: {label}"
        for number, line in enumerate(source.splitlines(), start=1)
        for label, pattern in _FORBIDDEN_TEXT.items()
        if pattern.search(line)
    ]
    if path.suffix == ".py":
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
        for path in _all_hygiene_files()
        for violation in _source_hygiene_violations(path)
    ]
    assert not violations, "\n".join(violations)


def test_zero_assert_in_looplab_package() -> None:
    """Ensure `python -O` cannot strip runtime invariants inside `looplab/`."""
    offenders = []
    for path in _source_files(_PACKAGE, (".py",)):
        name = path.relative_to(_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                offenders.append(f"{name}:{node.lineno}")
    assert not offenders, "Runtime `assert` statements forbidden in looplab/:\n" + "\n".join(offenders)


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


def test_agentic_knowledge_library_budgets_and_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enforce Tier-0, Tier-1, and Tier-2 byte budgets, file parity, and progressive CLI disclosure."""
    # Tier 0: <= 2 KB (2000 B)
    agents_md = (_ROOT / "AGENTS.md").read_bytes()
    assert 500 <= len(agents_md) <= 2000, f"AGENTS.md size {len(agents_md)} exceeds 2000 B budget"

    repo_index = (_SKILLS / "INDEX.md").read_bytes()
    pkg_index = (_PACKAGE / "skills" / "INDEX.md").read_bytes()
    assert repo_index == pkg_index, "skills/INDEX.md and looplab/skills/INDEX.md must match byte-for-byte"
    assert 500 <= len(repo_index) <= 2000, f"skills/INDEX.md size {len(repo_index)} exceeds 2000 B budget"

    for dial in AgentGuidanceDial:
        rendered = guide.render("text", dial).encode("utf-8")
        assert len(rendered) <= 2000, f"guide.render('text', {dial}) size {len(rendered)} exceeds 2000 B budget"

    # Tier 1: 7 universal skills, 2000..4500 B each, packaged + top-level parity
    assert len(guide.BUILTIN_SKILL_TOPICS) == 7
    for topic in guide.BUILTIN_SKILL_TOPICS:
        repo_skill = (_SKILLS / topic / "SKILL.md").read_bytes()
        pkg_skill = (_PACKAGE / "skills" / topic / "SKILL.md").read_bytes()
        assert repo_skill == pkg_skill, f"Mismatch between skills/{topic}/SKILL.md and looplab/skills/{topic}/SKILL.md"
        assert 2000 <= len(repo_skill) <= 4500, f"{topic}/SKILL.md size {len(repo_skill)} out of [2000, 4500] B budget"
        meta = guide._frontmatter(repo_skill.decode("utf-8"))
        assert meta.get("name") == topic
        assert isinstance(meta.get("description"), str) and len(str(meta["description"])) >= 20
        assert isinstance(meta.get("roles"), list) and len(meta["roles"]) >= 1

    # Tier 2: docs/api/* strict byte budgets
    assert tuple(_API_DOC_BUDGETS) == guide.API_MAP
    for rel_path, budget in _API_DOC_BUDGETS.items():
        doc_bytes = (_ROOT / rel_path).read_bytes()
        assert 500 <= len(doc_bytes) <= budget, f"{rel_path} size {len(doc_bytes)} exceeds {budget} B budget"

    # Progressive CLI disclosure: `ll guide --json` carries metadata index WITHOUT full markdown bodies
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(tmp_path / "state"))
    buf = io.StringIO()
    rc = cli.main(["guide", "--json"], stdout=buf)
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["api_map"] == list(guide.API_MAP)
    assert isinstance(payload["packs"], list)
    indexed_ids = [item["id"] for item in payload["skills_index"]]
    for topic in guide.BUILTIN_SKILL_TOPICS:
        assert f"builtin/{topic}" in indexed_ids
    assert all("content" not in item for item in payload["skills_index"])

    # `ll guide --skills --json` lists all 7 builtin topics without bodies
    skills_buf = io.StringIO()
    assert cli.main(["guide", "--skills", "--json", "--workspace", str(tmp_path)], stdout=skills_buf) == 0
    skills_list = json.loads(skills_buf.getvalue())["skills"]
    assert {row["id"] for row in skills_list} >= {f"builtin/{t}" for t in guide.BUILTIN_SKILL_TOPICS}
    assert all("content" not in row for row in skills_list)

    # `ll guide --skill <topic>` loads full markdown on demand
    topic_buf = io.StringIO()
    assert cli.main(["guide", "--skill", "compute-topologies", "--workspace", str(tmp_path)], stdout=topic_buf) == 0
    assert topic_buf.getvalue() == (_SKILLS / "compute-topologies" / "SKILL.md").read_text(encoding="utf-8")
