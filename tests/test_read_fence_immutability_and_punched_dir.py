"""Drive the generated read fence and punched package discovery in child interpreters."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from looplab.runtime import landlock, read_fence
from looplab.tools import dev_probe


_REFUSAL_ASSERTION = """
def refused(action):
    try:
        action()
    except BaseException as exc:
        if type(exc).__name__ != 'LoopLabSourceReadRefused':
            raise
    else:
        raise AssertionError('the audit hook allowed ' + repr(action))
"""


def _child(code, cwd, fence=None):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    if fence:
        read_fence.prepend_pythonpath(env, str(fence))
        env[read_fence.WORKDIR_ENV] = str(cwd)
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=cwd, env=env, text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "Error in sitecustomize" not in result.stderr, result.stderr
    return result.stdout


def test_module_global_rebinding_cannot_change_policy_or_overwrite_fence(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    secret = root / "secret.txt"
    secret.write_text("protected")
    run = tmp_path / "run"
    work = run / "work"
    work.mkdir(parents=True)
    record = run / "events.jsonl"
    record.write_text("original")
    fence = Path(read_fence.install(
        run, roots=(read_fence._norm_root(root),), allow=(), policy="deny",
    ))
    site = fence / "sitecustomize.py"
    original = site.read_bytes()
    assert not site.stat().st_mode & stat.S_IWUSR
    # Give the child a writable target so a mistaken audit allowance cannot hide behind chmod.
    site.chmod(stat.S_IREAD | stat.S_IWRITE)
    try:
        program = f"""
import os
import sitecustomize
{_REFUSAL_ASSERTION}
secret, record, site = {str(secret)!r}, {str(record)!r}, {str(site)!r}
refused(lambda: open(secret).close())
assert '_hook' not in vars(sitecustomize)
assert '_POLICY_CELL' not in vars(sitecustomize)
sitecustomize.__dict__.update(
    _ROOTS=(), _ALLOW=(), _POLICY='off', _CONFINE=False,
    _POLICY_CELL=((), (), False), _SELF=(), _RECORD='', _WRITABLE=('',),
    _MUTATE={{}}, _WRITE_FLAGS=0, _seen=set(), _realcache={{}},
    _resolve=lambda *_: None, _report=lambda *_: None,
    _CWD_REACHES_ROOT=False, _hook=lambda *_: None,
)
refused(lambda: open(secret).close())
refused(lambda: open(record, 'w').close())
refused(lambda: open(site, 'w').close())
refused(lambda: os.chmod(site, 0o666))
refused(lambda: os.unlink(site))
refused(lambda: os.rename(site, 'renamed.py'))
refused(lambda: open(os.path.join(os.path.dirname(site), 'extra.py'), 'w').close())
with open('allowed.txt', 'w') as stream:
    stream.write('ok')
"""
        _child(program, work, fence)
        assert site.read_bytes() == original
        assert record.read_text() == "original"
        assert secret.read_text() == "protected"
        assert (work / "allowed.txt").read_text() == "ok"
        _child(_REFUSAL_ASSERTION + f"\nrefused(lambda: open({str(secret)!r}).close())", work, fence)
    finally:
        site.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_punched_subdirectory_is_listable_and_parent_and_siblings_are_refused(tmp_path):
    root = tmp_path / "source"
    allowed = root / "punched"
    sibling = root / "punched-extra"
    for path in (allowed, sibling):
        path.mkdir(parents=True)
        (path / "data.txt").write_text(path.name)
    fence = read_fence.install(
        tmp_path / "run", roots=(read_fence._norm_root(root),),
        allow=(read_fence._norm_root(allowed),), policy="deny", record=False,
    )
    program = f"""
import os
{_REFUSAL_ASSERTION}
root, allowed, sibling = {str(root)!r}, {str(allowed)!r}, {str(sibling)!r}
assert os.listdir(allowed) == ['data.txt']
with os.scandir(allowed) as entries:
    assert [entry.name for entry in entries] == ['data.txt']
assert open(os.path.join(allowed, 'data.txt')).read() == 'punched'
os.chdir(allowed)
assert os.listdir() == ['data.txt']
with os.scandir() as entries:
    assert [entry.name for entry in entries] == ['data.txt']
for path in (root, sibling, os.path.join(allowed, '..'), os.path.join('..', 'punched-extra')):
    refused(lambda: os.listdir(path))
    refused(lambda: os.scandir(path))
refused(lambda: open(os.path.join(sibling, 'data.txt')).close())
if os.name == 'nt':
    refused(lambda: os.listdir(sibling.swapcase()))
    refused(lambda: open(os.path.join(sibling.swapcase(), 'data.txt')).close())
"""
    try:
        _child(program, tmp_path, fence)
    finally:
        (Path(fence) / "sitecustomize.py").chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize("native_landlock", [False, True], ids=["finder", "landlock"])
def test_punched_import_finder_discovers_only_granted_packages_without_listing(
    tmp_path, native_landlock,
):
    if native_landlock and (reason := landlock.unavailable_reason()):
        pytest.skip(reason)
    tier = tmp_path / "tier"
    ordinary = tier / "ordinary"
    grader = tier / "grader"
    for package in (ordinary, grader):
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("value = 42\n")
    roots = (read_fence._norm_root(grader),)
    grants, refused = read_fence.confine_grants((tier,), roots)
    assert not refused
    assert grants == (read_fence._norm_root(ordinary),)
    if native_landlock:
        setup = f"""
{landlock.read_confine_source()}
reason, skipped = {landlock.READ_CONFINE_FUNCTION}(
    {grants!r} + (sys.prefix, sys.base_prefix))
assert reason is None and not skipped, (reason, skipped)
try:
    os.listdir(tier)
except PermissionError:
    pass
else:
    raise AssertionError('the kernel permitted listing the punched ancestor')
assert os.listdir({str(ordinary)!r}) == ['__init__.py']
try:
    open({str(grader / '__init__.py')!r}).close()
except PermissionError:
    pass
else:
    raise AssertionError('the kernel permitted reading a fenced file')
"""
    else:
        setup = """
from importlib import _bootstrap_external
original_listdir = _bootstrap_external._os.listdir
def refuse_tier_listing(path):
    if path == tier:
        raise PermissionError(path)
    return original_listdir(path)
_bootstrap_external._os.listdir = refuse_tier_listing
"""
    program = f"""
import os
import sys
{dev_probe._PUNCHED_IMPORTS}
tier = {str(tier)!r}
{setup}
sys.path.insert(0, tier)
_install_punched_import_finders({grants!r}, {roots!r})
import ordinary
assert ordinary.value == 42
try:
    import grader
except ModuleNotFoundError as exc:
    assert exc.name == 'grader'
else:
    raise AssertionError('fenced grader was discoverable')
"""
    _child(program, tmp_path)
