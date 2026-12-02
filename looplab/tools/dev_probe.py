"""The Developer's PROBE: run a short program against the REAL environment, inside a boundary that
cannot change anything.

WHY THIS EXISTS (F2, docs/29-operator-backlog-2026-08-11.md)
------------------------------------------------------------
The repo Developer writes files and declares eval stages. It has never had a way to RUN anything, so
when it hits a question the read-only inspectors cannot answer it improvises around the question
instead of answering it. The shape the operator saw, verbatim:

    "Since I have no shell/install ability, the cleanest repair is a small loguru shim module"

— i.e. it wrote a fake library rather than checking whether the real one was importable. That check
is one line of Python. `tools/env_inspect.py` covers *static* questions (a version, a signature, an
Enum's members, a grep of installed source); it cannot answer "does this actually import in THIS
interpreter", "is this CSV parseable", "what does this config resolve to".

WHAT THIS IS NOT: A SHELL
-------------------------
The ask was "simple bash commands". This is not bash, and the reason is the one thing that must not
be got wrong here. `runtime/read_fence.py` makes it impossible for a node's process to read the
operator's editable SOURCE tree — the fence that exists because `rubertlite-dr-unified-v6` node 4
trained a good model and then scored a HUMAN's checkpoint an absolute path named, and RECORDED that
number. **The fence is a CPython audit hook**: it covers `open` inside a Python interpreter and it
covers nothing else. A tool that could run `cat`, `cp`, `find` or `bash` would be an execution
surface the fence does not reach — one `cp <source>/final/model.safetensors ./ckpt` away from
laundering somebody else's result into a node's own workspace, which is the v6 defect performed on
purpose. So:

    The probe surface is the INTERPRETER, because the interpreter is what the fence can cover.

That is a BOUNDARY, not an allow-list of commands (docs/36-agent-driven-decisions-2026-08-13.md: a
list of examples rots and the operator has rejected that shape). There is no table of permitted
programs to maintain and no table to fall behind; there is one rule, and it is the same rule that
decides whether the read fence applies at all.

THE FOUR RULES — the whole boundary
-----------------------------------
Each is universal (no path list, no command list), and each closes a recorded incident:

1. **It cannot read the operator's source tree.** The probe carries a fence rendered from
   `read_fence.render` on `read_fence.fence_inputs(repo_spec)` — the SAME derivation the engine
   installs beside the run, not a second policy that could drift from it. Always `deny`, and
   deliberately NOT gated on `Settings.read_fence`: that setting trades the eval tier's fence off
   against cost/compatibility on a training process, and a probe has no training to do. `off` there
   must not silently open a second door here.
2. **It cannot write. Anywhere.** Not site-packages, not the run directory, not the event log, not
   even its own scratch. THREE mechanisms, and what each is for is stated exactly — measured by
   mutating each one out of a throwaway tree and watching which tests survive:
     * the audit hook refuses `open` for write and the filesystem-mutating `os.*`/`shutil.*` events
       — the `os.*` half SPLICED from `read_fence.MUTATION_EVENTS` rather than listed again, so the
       one table `tests/test_read_fence.py` re-derives from the interpreter covers both surfaces.
       This is the rung that produces an ACTIONABLE message, in the one exception type
       `except OSError:` does not swallow. It sees only what CPython AUDITS, which is much less than
       "the ways a file can come into existence" — see the residual below. It is ALSO the only rung
       covering METADATA: Landlock has no ownership or mode right at any ABI, so
       `chmod`/`chown`/`utime` go through the kernel rung and are refused here (driven, with the
       victim file unchanged). TRUNCATION is covered by both rungs on a kernel with Landlock ABI >= 3
       (`FS_TRUNCATE`, handled there since review 2026-09-22 RTA-07 — `truncate(2)` opens nothing,
       so the `FS_WRITE_FILE` open right never saw a native caller) and by this hook alone below it,
       where a native `truncate(2)` through `ctypes` is the stated residual.
     * a Landlock ruleset that HANDLES every filesystem-mutating access right and GRANTS NOTHING
       (`runtime/landlock.py::NO_MUTATION_HANDLED`, applied by the generated launcher before the
       program runs). This is the rung that covers a file's EXISTENCE for EVERY caller — a native
       extension, a `ctypes` call into libc, a syscall CPython does not audit and one it has not
       been taught to audit yet — because the check is the kernel's own path walk. It is the inverse
       of the eval tier's read allow-list and therefore has none of its risk: no read bit is
       handled, so it cannot refuse a read, and it grants nothing, so there is no list to enumerate
       and no rule that can go missing. It is also the only one of the three that can be
       UNAVAILABLE (a kernel without Landlock), and it says so on stderr rather than silently
       reducing the guarantee.
     * `RLIMIT_FSIZE = 0` makes the KERNEL refuse file CONTENT. Its limit is on bytes, NOT on
       existence — with the hook removed, a raw `open` still creates an EMPTY file and still
       truncates an existing one to zero — which is the measurement that says it never was a
       superset of the hook and is why the hole above existed at all.
       **Be honest about what it adds NOW.** With the Landlock rung applied, no route was found by
       which this surface could put bytes in a file that the ruleset would have permitted: every
       byte-write needs a writable descriptor, every writable descriptor needs a path open, and
       `FS_WRITE_FILE` is handled and ungranted. So its independent contribution under an APPLIED
       ruleset is unmeasured rather than demonstrated, and the honest reason it stays is the one
       case that IS demonstrable — it is what holds the CONTENT half on a kernel where Landlock is
       unavailable, i.e. exactly where the third rung is missing. It costs one `setrlimit`.
   Together they close the 2026-08-11 cautionary case, where a mid-run `pip install` corrupted a
   RUNNING node's site-packages (`AttributeError: partially initialized module 'pandas'`) and cost a
   whole repair generation because it read as a code defect. Note WHAT closes it: not a check for
   the word "pip", but the fact that no process on this surface can put bytes in a file — and, one
   rung earlier, that it cannot start pip at all (rule 3).

   **WHY THE KERNEL RUNG IS HERE AT ALL, and why a list of function names was not the fix.**
   Until 2026-08-15 rule 2 was the first and third bullets only, and it was OVERCLAIMED: measured on
   this interpreter (CPython 3.12.11) by re-deriving the audited-event table from a recording audit
   hook — the method `read_fence.MUTATION_EVENTS` is built by, for its reason —
   **`os.mknod` and `os.mkfifo` raise no audit event at all**, and `RLIMIT_FSIZE 0` bounds bytes and
   not existence, so both went straight through a real probe and left a file on disk outside the
   replica. `os.mknod` yields a REGULAR ZERO-BYTE FILE, which satisfies a `needs`/`expect` PRESENCE
   check and, dropped into an editable root as an empty `.py`, shadows a real module for every later
   node in the run — and because rules 2-4 are exactly the reason a probe emits no domain event, a
   write through that hole is invisible to the record.
   Those two are not the class, they are the two spellings inside `os`. The same sweep found the
   hole is wider and its wide part cannot be named: **`pyarrow.parquet.write_table` raises ZERO
   audit events** and `h5py.File(path, "w")` raises no `open`, both creating the file natively; a
   `sqlite3.connect` raises an event nothing was checking; a `socket.bind` on an `AF_UNIX` path
   creates a socket file. Each leaves a 0-byte entry at an attacker-chosen path, i.e. the identical
   consequence with a different name on the front. So binding `os.mknod`/`os.mkfifo` at the
   `sitecustomize` seam and stopping is the shape this module's own docstring rejects one paragraph
   up: a denylist that rots, and one already known to be incomplete on the day it ships. The
   boundary has to be where the syscall is, which is the kernel — the recommendation
   `read_fence.py`'s residual list has carried since 2026-08-13, applied to the WRITE half.
   The seam binding is kept anyway, and only for the MESSAGE (see `_UNAUDITED_MUTATORS` in the
   launcher): the kernel's refusal is an `EACCES` -> `PermissionError` -> an `OSError`, the silent-
   skip shape this surface's refusal type deliberately is not, so where a Python-level name exists
   the probe still answers with `LoopLabProbeRefused`. That is the same division of labour the hook
   already had with `RLIMIT_FSIZE`, and it is not the guarantee — remove the kernel rung and the
   guarantee is gone whatever the seam says.
3. **It cannot start another program.** `subprocess`/`os.exec*`/`os.system`/`posix_spawn` are
   refused. A fork is NOT — a forked child inherits the audit hook, an exec REPLACES it. The rule is
   "no new program", and it is what makes rule 1 total: without it, the fence stops at the first
   `subprocess.run(["cat", ...])`.
4. **It cannot see a GPU.** `CUDA_VISIBLE_DEVICES=""`. The host GPU-pool lease is one file per OS
   user and a run's evals hold real devices for hours; a probe that allocated on one would corrupt a
   sibling node's training rather than its own. `gpu_info` (env_inspect) is how you ask what GPUs
   exist.

WHY IT IS A SPAN AND NOT A DOMAIN EVENT
---------------------------------------
Engine invariant #3 gates every SIDE EFFECT on a domain event so resume-by-replay is idempotent.
Rules 2-4 above are exactly the statement that a probe HAS no side effect: the process cannot write,
cannot spawn, cannot take a device, and its scratch directory is deleted when it returns. There is
nothing for invariant #3 to gate. So the probe is recorded the way every other Developer tool call
is recorded — as a `tool` span in `spans.jsonl` (`agents/tool_loop.py::_run_tool_call`), visible in
the node's trace and conversation views, and NOT folded.

The two decisions are one decision. If the probe could mutate its own workspace it would have to be
a folded event, because the node's files would then have a source the log does not contain and
`node_created.files` would stop being the whole record of what the Developer built. Keeping it
read-only is what buys the cheap answer. It is also `docs/36`'s second corollary applied literally —
*a wider action space must not widen the trusted set*: authoring already has a recorded channel
(`write_file`/`edit_file`, which carry the absolute-path advisory the fence's own docstring quotes),
and a second, unrecorded authoring channel would route around it.

WHAT IT CAN SEE
---------------
The real interpreter and its real site-packages (that is the entire point) — MINUS the packages the
task fences as its GRADER (`EvalSpec.protect_packages`, arriving as `protect_roots`; a read inside
one is refused naming the package, as `env_inspect` refuses it) — the declared `data:` /
`references:` mount sources (the fence allow-lists them), and a DISPOSABLE REPLICA of the files this
node has staged so far — `write.files`, materialized read-only into the probe's cwd. The replica
flows one way only: authoring -> probe, never back. It is the node's own staged content and not the
seeded repo tree, because at build time the node's workdir does not exist yet (RepoWriteTools
COLLECTS writes; `engine/workspace.py::materialize` puts them on disk later, at eval time).

RESIDUALS, stated rather than papered over
------------------------------------------
* `ctypes.dlopen` reaches libc, and libc reaches `execve`. Nothing in an audit hook can stop that;
  the same honesty applies to the read fence's own symlink residual. A probe that does it is not
  improvising around a missing tool, it is defeating a stated boundary. Note the WRITE half of that
  residual is closed as of 2026-08-15 and rule 3's half is not: driven, `libc.open(path, O_CREAT)`
  now returns -1 and creates nothing, because the kernel rung does not care which language asked;
  `execve` is not a filesystem mutation and Landlock ABI 2 does not mediate it.
* **RULE 2 IS A KERNEL GUARANTEE, so it is exactly as available as the kernel.** On a box without
  Landlock (Linux < 5.13, or `CONFIG_SECURITY_LANDLOCK=n`) the third bullet of rule 2 does not
  apply and its EXISTENCE half falls back to what CPython audits — which is not the whole set, and
  `os.mknod`/`os.mkfifo` are then refused by the seam binding while a native writer
  (`pyarrow`, `h5py`) is not. The launcher prints ONE line naming that when it happens, rather than
  running under a quieter version of the same sentence. Verified present here: Landlock ABI 2,
  kernel 6.1.0-22.
* Landlock does not mediate `chmod`/`chown`/`utime` at any ABI — there are no access bits for
  ownership or mode — and mediates `truncate`/`ftruncate` only from ABI 3 (`FS_TRUNCATE`, which the
  kernel rung handles wherever the kernel has it; an `ftruncate` on a descriptor opened BEFORE the
  rung was applied is never mediated, because Landlock decides a file's rights at open). All four
  raise their own audit event and are refused by the hook with the actionable message; the point is
  only that the two rungs are complementary in BOTH directions, and neither is a superset.
* WHICH READS ARE POLICED DEPENDS ON WHICH RUNG IS IN FORCE, and the two answers are opposite.
  Under the shipped default (`developer_probe_confine=true`) rule 1's KERNEL half is an ALLOW-LIST
  and a read IS policed: the probe reaches its own replica, the interpreter's tiers and the task's
  declared mounts, and every other path on the box — the harness beside the run, a sibling node's
  workdir, the run directory — is refused by the kernel. That refusal is `EACCES`, i.e. a
  `PermissionError`, i.e. an `OSError`, so a library's own `except OSError:` fallback swallows it
  into something that reads like a missing file; the hook's non-`OSError` message is what covers
  that for the paths the hook can see. With the knob OFF the probe is the pre-2026-08-21 fence and
  the old sentence holds literally: the hook refuses a read under an editable root (and under a
  `protect_packages` grader), and no other read is policed at all — which is the trade that switch
  exists to take. The hook is never the allow-list: one boundary per mechanism (`_install_fence`).
* Network is not cut. An eval stage on the trusted tier has network today, so cutting it here would
  be a rule the surface it mirrors does not honour; the untrusted tiers get `--network none` from the
  Docker wrap as they always did.
* The run directory is NOT in the confined grant list, so under the default a probe cannot read
  `events.jsonl` at all: nothing hands the probe the run dir, and the tier it usually sits under is
  dropped from the grants on purpose (`_confined_allow`, the machine temp tiers). With the knob off
  it IS readable — it is not under an editable root, and the engine's own fence allow-lists it so a
  run `--out`-ed inside the repo works — and a Developer that reads `events.jsonl` then learns the
  run's ledger. That is a context concern, not a record concern: rule 2 means nothing it reads can
  reach the record except through `edit_file`, which is recorded.
* A probe BLOCKS the thread its tool loop is on for up to its timeout — exactly as the loop's own
  synchronous LLM calls already do, and for a fraction as long, which is why it is bounded by a
  wall clock rather than made async for a surface whose every other step is blocking anyway.
"""
from __future__ import annotations

import os
import hashlib
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional

from looplab.runtime import landlock, read_allowlist, read_fence, seccomp
from looplab.tools._base import (RESULT_CAP, CancelSignal, ToolCapability, ToolResult,
                                 clip, fn_spec, stream_tails)

# A probe is a QUESTION, not a job. The hard ceiling is well under a training stage's: anything that
# needs longer is a declared eval stage, which is the surface with a metric contract and a repair
# loop attached. `_DEFAULT_TIMEOUT` is what `Settings.developer_probe_timeout_s` carries.
_DEFAULT_TIMEOUT = 60.0
_MAX_TIMEOUT = 300.0

# A program longer than this is authoring, not probing — and authoring belongs in `write_file`,
# where it is recorded. Refused with that reason rather than silently truncated to something that
# would run and mean something else.
_MAX_CODE_CHARS = 40_000

# Bounds on the disposable replica of the node's staged files. A repo Developer stages tens of small
# source files; these exist so a pathological build cannot make every probe copy megabytes.
_MAX_REPLICA_FILES = 400
_MAX_REPLICA_BYTES = 4_000_000

# The bytes we ask `run_argv` to keep per stream before our own tail projection runs. Same value the
# sandbox tiers use; the model-facing cut is `stream_tails`, below.
_MAX_OUTPUT = 64_000


# THE PROBE'S SCRATCH: one directory inside its disposable root, handed to the child as TMPDIR, which
# is the only place the child may write. Measured 2026-09-23, `import transformers` on a real task
# interpreter died in the probe: its dependency `filelock` creates a temp directory AT IMPORT to test
# symlink behaviour, and a probe that could write nowhere could not import the library the node was
# about to use. The rule the no-write rungs serve -- "nothing a probe does can reach the record" --
# holds for a directory the engine deletes when the probe ends and that is not the node's workdir.
_SCRATCH_BYTES = 64 * 1024 * 1024
# The largest repo a probe copies into its cwd per call (`DevProbeTools._seed_workspace`). A code
# tree is kilobytes to tens of megabytes; one that carries data or checkpoints inside it is not
# re-copied on every question.
_MAX_SEED_BYTES = 64 * 1024 * 1024
# Which arguments of the `shutil.*` events this module adds to `_MUTATE` are the paths it MUTATES --
# the destination for a copy (reading the source is a read), both for a move, the tree for rmtree.
# `os.startfile` has no row on purpose: it opens something with the shell and is never allowed.
_SHUTIL_PATH_ARGS = {
    "shutil.copyfile": ((1, None),), "shutil.copymode": ((1, None),),
    "shutil.copystat": ((1, None),), "shutil.copytree": ((1, None),),
    "shutil.move": ((0, None), (1, None)), "shutil.rmtree": ((0, 1),),
    "shutil.unpack_archive": ((1, None),),
}

def _bytes_left_after(root: Path, budget: int):
    """`budget` minus the bytes of the regular files under `root`, STOPPING as soon as it goes
    negative -- the question is only "does it fit", and a tree that does not fit is not walked to its
    end. Same `IGNORE_NAMES` as the seed itself, so the answer is about what would be copied. None if
    the tree cannot be read."""
    import fnmatch
    from looplab.engine.workspace_seed import IGNORE_NAMES
    stack = [root]
    try:
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if any(fnmatch.fnmatch(entry.name, pat) for pat in IGNORE_NAMES):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        budget -= entry.stat(follow_symlinks=False).st_size
                        if budget < 0:
                            return budget
    except OSError:
        return None
    return budget


# `-P` (PYTHONSAFEPATH) exists from CPython 3.11. The engine's own interpreter always has it; a TASK's
# interpreter may not -- the MiniOneRec env this was built for is 3.10, where `-P` is "Unknown option"
# and the probe would never start. Asked once per interpreter and cached; an interpreter that cannot
# answer gets no flag, and the launcher removes its own directory from `sys.path` itself, which is
# the whole of what the flag does here.
_SAFE_PATH_FLAG_CACHE: dict = {}


def _safe_path_flag(python: str) -> list:
    if python == sys.executable:
        return ["-P"] if sys.version_info >= (3, 11) else []
    if python not in _SAFE_PATH_FLAG_CACHE:
        version = (0, 0)
        try:
            import subprocess
            done = subprocess.run([python, "-c", "import sys; print(*sys.version_info[:2])"],
                                  capture_output=True, text=True, timeout=30, cwd="/")
            if done.returncode == 0:
                version = tuple(int(x) for x in done.stdout.split()[:2])
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        _SAFE_PATH_FLAG_CACHE[python] = ["-P"] if version >= (3, 11) else []
    return list(_SAFE_PATH_FLAG_CACHE[python])

# The refusal text the generated launcher raises. Like the read fence's, it NAMES THE FIX, because
# its reader is a model deciding what to do next — not a human tailing a log.
PROBE_REFUSAL = (
    "refused: a probe cannot {what}. A probe OBSERVES — it reads, imports and computes, and it "
    "changes nothing. If this experiment needs to produce a file, install a package or run a "
    "program, that belongs in the node's own files and its declared eval stages, not here."
)

# The exit status a process gets when the kernel's RLIMIT_FSIZE backstop fires (SIGXFSZ = 25).
# `run_argv` returns a negative return code for a signal, so this is what a write the audit hook
# could not see looks like from the host.
_SIGXFSZ_RC = -25

# The `os` functions that MUTATE the filesystem and raise NO CPython audit event — measured on this
# interpreter (3.12.11) with a recording hook, not remembered, and RE-DERIVED the same way by
# `tests/test_dev_probe.py::test_the_unaudited_mutator_set_is_re_derived_from_the_interpreter`, so a
# release that stops auditing a third call goes red here instead of leaving the launcher one name
# short. Module level rather than buried in the template because a rule nobody can state is a rule
# nobody reviews.
#
# It is the MESSAGE rung and NOT the boundary — the module docstring's rule 2 says which is which,
# and the launcher comment beside its use says it again where the temptation is. `os.mknod` is first
# because it is the sharp one: it yields a regular ZERO-BYTE file.
_UNAUDITED_MUTATORS = ("mknod", "mkfifo")


class ProbeRefusal(Exception):
    """Host-side twin of the generated launcher's own exception class.

    The probe child cannot import looplab (it is a fresh interpreter whose whole point is to be the
    REAL one, which may be a different environment), so the launcher defines its own
    `LoopLabProbeRefused`. This class exists only so host-side code and tests have a NAME for the
    same refusal; the two are matched by message, not by identity — exactly as
    `read_fence.ReadFenceRefusal` is."""


# --------------------------------------------------------------------------- the generated launcher
#
# Kept as ONE self-contained template, for the same reason `read_fence._TEMPLATE` is: the child may
# be a different interpreter in a different virtualenv and can import nothing of ours. It is passed
# as a FILE rather than `-c` so a traceback has real line numbers, and it is executed as argv[1]
# rather than via PYTHONSTARTUP/sitecustomize because that slot is the READ FENCE's — a second
# module named `sitecustomize` on the path would shadow the fence instead of composing with it.
#
# `%` is escaped as `%%` throughout (the template is `%`-formatted, like the fence's).
_LAUNCHER = '''\
"""LoopLab developer PROBE launcher — GENERATED, do not edit.

Installs the probe boundary (no write, no new program), then runs the probe program. See
`looplab/tools/dev_probe.py` for why each rule is here and what it costs to remove one.
"""
import os
import runpy
import sys

# What `-P` does on 3.11+, done by hand for the interpreters that predate it. The engine passes `-P`
# only where it exists (`_safe_path_flag`); a task's own interpreter may be older, and there CPython
# prepends this script's directory -- the probe's scratch, holding `probe.py` and this file -- ahead
# of every real module. Idempotent: under `-P` the entry is not there to remove. Run as `-c` there is
# no `__file__` and no script directory on the path either, so there is nothing to remove.
_LAUNCHER_FILE = globals().get("__file__")
if _LAUNCHER_FILE and sys.path and os.path.realpath(sys.path[0] or os.curdir) == os.path.dirname(
        os.path.realpath(_LAUNCHER_FILE)):
    del sys.path[0]

_REFUSAL = %(refusal)r
_PROGRAM = %(program)r


class LoopLabProbeRefused(Exception):
    """The probe tried to change something. NOT an OSError subclass, for the read fence's reason:
    `try: ... except OSError: <fall back>` is THE shape around a file operation, and being caught by
    it would turn a refusal into a silent skip."""


# Filesystem mutation that does not go through `open` (a rename, an unlink, a tree copy). Refusing
# these is what makes the message ACTIONABLE; the RLIMIT_FSIZE backstop below is what makes the
# boundary hold for anything not on this list.
#
# The `os.*` half is SPLICED from `read_fence.MUTATION_EVENTS`, the registry that already answers
# "which audited events change a file", not copied out of it. This launcher templates
# `read_fence.fence_inputs`/`render` and `landlock.no_mutation_source()` in the same way, so the
# splice is the module's existing shape; what it buys is that
# `tests/test_read_fence.py::test_mutation_arg_shapes_match_the_interpreter` RE-DERIVES that table
# from a recording audit hook, so an interpreter that renames or drops an event goes red ONCE for
# both surfaces. A hand-kept second copy inherits none of that — it just stops covering the event,
# silently, which is the exact failure mode `_UNAUDITED_MUTATORS` below is re-derived to prevent.
_MUTATE = frozenset(%(mutations)r) | frozenset((
    # This surface's own additions, which the read fence deliberately does NOT carry — and the
    # reason it does not is a fact about IT, not about them. That fence refuses paths under a ROOT,
    # where every one of these lowers to an `os.*` event or an `open` on the SAME path, so a row
    # would be a second name for a refusal that already happened. Here the rule is "no write
    # ANYWHERE": there is no path test to defer to, and refusing at the name the program actually
    # called leaves the raising frame at that `shutil.move` instead of several frames inside the
    # stdlib, which is what the model reads. `os.startfile` is Windows-only and mutates nothing —
    # it is here because it OPENS something with the shell, i.e. rule 3's act under a filesystem
    # spelling.
    "os.startfile",
    "shutil.copyfile", "shutil.copymode", "shutil.copystat", "shutil.copytree", "shutil.move",
    "shutil.rmtree", "shutil.unpack_archive",
))
# Starting another PROGRAM. A fork is deliberately absent: a forked child inherits this hook, an
# exec replaces it. Without this rule the read fence stops at the first subprocess.run(["cat", ...]),
# which is the whole hole this surface exists not to open.
_EXEC = frozenset(("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                   "pty.spawn", "winreg.CreateKey"))

_WRITE_FLAGS = (getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2) | getattr(os, "O_CREAT", 64)
                | getattr(os, "O_TRUNC", 512) | getattr(os, "O_APPEND", 1024))


# ONE directory this probe may write under, or None: its own TMPDIR, inside the probe's disposable
# root, deleted with it. Every rung still refuses a write ANYWHERE ELSE. See `dev_probe.py::_SCRATCH_*`.
_SCRATCH = %(scratch)r
# `{event: ((path_index, dir_fd_index), ...)}` -- WHICH arguments of a mutation event are paths, so a
# mutation can be allowed when every path it touches is under `_SCRATCH`. The `os.*` rows are spliced
# from `read_fence.MUTATION_EVENTS`; the `shutil.*` rows are this module's (`_SHUTIL_PATH_ARGS`).
_PATH_ARGS = %(path_args)r


def _under_scratch(path, dir_fd=None):
    if _SCRATCH is None or path is None or isinstance(path, int):
        return False
    try:
        path = os.fsdecode(os.fspath(path))
        # `shutil.rmtree` walks by descriptor (`dir_fd=` on every unlink), which is exactly how a
        # `TemporaryDirectory` cleans up. The kernel names that descriptor's directory in /proc.
        if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(path):
            path = os.path.join(os.readlink("/proc/self/fd/%%d" %% dir_fd), path)
        full = os.path.realpath(path)
    except Exception:      # noqa: BLE001 -- anything unresolvable is not provably inside
        return False
    return full == _SCRATCH or full.startswith(_SCRATCH + os.sep)


def _is_ldconfig_query(args):
    argv = args[1] if len(args) > 1 else None
    if isinstance(argv, (str, bytes)) or not argv:
        return False
    argv = [os.fsdecode(a) if isinstance(a, bytes) else str(a) for a in argv]
    return (len(argv) == 2 and argv[1] == "-p"
            and argv[0] in ("ldconfig", "/sbin/ldconfig", "/usr/sbin/ldconfig"))


def _names_something_existing(args):
    path = args[0] if args else None
    dir_fd = args[2] if len(args) > 2 else None
    if path is None or isinstance(path, int):
        return False
    try:
        path = os.fsdecode(os.fspath(path))
        if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(path):
            path = os.path.join(os.readlink("/proc/self/fd/%%d" %% dir_fd), path)
        return os.path.lexists(path)
    except Exception:      # noqa: BLE001 -- unresolvable is not provably existing
        return False


def _all_under_scratch(event, args):
    shapes = _PATH_ARGS.get(event)
    if not shapes:
        return False
    for path_i, fd_i in shapes:
        path = args[path_i] if path_i < len(args) else None
        dir_fd = args[fd_i] if (fd_i is not None and fd_i < len(args)) else None
        if not _under_scratch(path, dir_fd):
            return False
    return True


def _refuse(what):
    raise LoopLabProbeRefused(_REFUSAL.replace("{what}", what))


def _hook(event, args):
    # Hot path first: `open` is the frequent audited event, and a READ open must cost one string
    # scan and return. (Unlike the read fence this hook is not on a training loop's critical path —
    # a probe is a question, bounded by its own timeout — so clarity wins over the last nanosecond.)
    if event == "open":
        mode = args[1] if len(args) > 1 else None
        if mode is None:
            flags = args[2] if len(args) > 2 else 0
            if (isinstance(flags, int) and (flags & _WRITE_FLAGS) and not _under_scratch(args[0])
                    and args[0] != os.devnull):
                _refuse("write files")
            return
        # `os.devnull` too: writing into it changes nothing, and `subprocess` opens it read-write
        # for every child's unused stream.
        if (isinstance(mode, str) and ("w" in mode or "a" in mode or "x" in mode or "+" in mode)
                and not _under_scratch(args[0]) and args[0] != os.devnull):
            _refuse("write files")
        return
    if event in _MUTATE:
        if _all_under_scratch(event, args):
            return
        # `os.makedirs(cache_dir, exist_ok=True)` at IMPORT, for a directory that is already there,
        # is how most libraries start (`flashinfer` measured 2026-09-23, on the task's own
        # interpreter): the kernel answers EEXIST, `exist_ok` swallows it, and nothing changes. Refused
        # here it was an ImportError the Developer could not explain. An EXISTING name only -- a
        # mkdir that would create something still reaches the refusal, and the Landlock rung would
        # refuse it even if this line were wrong.
        if event == "os.mkdir" and _names_something_existing(args):
            return
        _refuse("create, move or delete files")
    if event in _EXEC:
        # ONE program, with ONE argument list: the stdlib's own `ctypes.util.find_library` runs
        # `ldconfig -p` on Linux, and ML libraries call it at IMPORT (measured 2026-09-23 importing
        # `flashinfer` on a task interpreter). It prints the dynamic linker's cache and nothing else,
        # and the child inherits every kernel rung this process holds -- the no-mutation ruleset, the
        # read allow-list when confined, RLIMIT_FSIZE -- so it can neither write nor read beyond the
        # probe. Any other program, or `ldconfig` with any other argument, is still refused.
        if event == "subprocess.Popen" and _is_ldconfig_query(args):
            return
        _refuse("start another program")
    # Forward compatibility, not a second list: a spelling CPython adds later for the same act
    # ("os.execve2", some future "os.posix_spawnp") must inherit the rule rather than escape it.
    if event[:3] == "os." and ("exec" in event or "spawn" in event):
        _refuse("start another program")


sys.addaudithook(_hook)
# The two filesystem-mutating calls in `os` that CPython 3.12 does NOT audit — re-derived from a
# recording hook on this interpreter, not remembered; `tests/test_dev_probe.py` re-derives the whole
# set the same way, so a third one CPython leaves unaudited goes red rather than quietly through.
# `os.mknod` creates a REGULAR ZERO-BYTE FILE, which passes a `needs`/`expect` presence check and
# shadows a real module as an empty `.py`.
#
# THIS IS THE MESSAGE, NOT THE BOUNDARY, and the distinction is load-bearing. The boundary is the
# Landlock rung below, which refuses these — and `pyarrow`/`h5py`/`sqlite3`/`libc`, which have no
# Python-level name to rebind and are the reason a list of names could never be the boundary. What
# rebinding buys is the refusal TYPE: the kernel answers `PermissionError`, an `OSError`, i.e. the
# shape `except OSError: <fall back>` swallows into a silent skip, and where a Python name exists we
# can still answer with `LoopLabProbeRefused`. Delete the Landlock rung and this list guarantees
# nothing; delete this list and the boundary holds with a worse message.
_UNAUDITED_MUTATORS = %(unaudited)r


def _refuse_unaudited(_name):
    def _blocked(*_a, **_k):
        _refuse("create, move or delete files")
    _blocked.__name__ = _name
    return _blocked


for _fname in _UNAUDITED_MUTATORS:
    if hasattr(os, _fname):
        setattr(os, _fname, _refuse_unaudited(_fname))
%(landlock)s
# The kernel EXISTENCE rung. Handles every filesystem-mutating access right and grants nothing, so
# no path on the box can gain, lose or change a file — checked in the kernel's own path walk, which
# is why it covers a native writer (`pyarrow.parquet.write_table` raises ZERO audit events and
# `h5py` raises no `open`), a `ctypes` call into libc, and any syscall CPython has not been taught to
# audit. Applied AFTER the hook so the hook owns every case it can explain with a non-`OSError`
# message, and it handles no READ bit, so it cannot refuse a read the probe exists to make.
#
# Best-effort with a STATED limit rather than a refusal to run: this is one of three rungs and the
# only one that can be missing, and refusing would break the probe surface on a kernel without
# Landlock instead of narrowing what it claims. One line, on the probe's own stderr, which is where
# both the model and the operator read it.
_LL_REASON = %(landlock_fn)s(_SCRATCH)
if _LL_REASON:
    sys.stderr.write(
        "LOOPLAB probe: the kernel no-write rung could not be applied (%%s). The audit hook and "
        "RLIMIT_FSIZE 0 still hold, so nothing can put BYTES in a file, but a native writer "
        "(pyarrow/h5py/ctypes) can still CREATE an empty one.\\n" %% (_LL_REASON,))
%(seccomp)s
# The kernel SYSCALL rung (runtime/seccomp.py, doc 52 row 28): `mknod`/`mknodat` answer EPERM, so
# the two mutators the audit hook cannot see and RLIMIT_FSIZE cannot bound — a device node and a
# FIFO hold no bytes — have a kernel refusal even on a box without Landlock (this one). Same posture
# as the ruleset above: best-effort with a STATED limit, one line on the probe's own stderr.
_SC_REASON = %(seccomp_fn)s()
if _SC_REASON:
    sys.stderr.write(
        "LOOPLAB probe: the kernel no-mknod rung could not be applied (%%s). A native caller can "
        "still create a device node or a FIFO.\\n" %% (_SC_REASON,))
%(read_rung)s# The probe's cwd is its disposable workspace replica, so a staged module must be importable by the
# name the Developer knows it by. `python <launcher>` puts the LAUNCHER's directory on sys.path, not
# the cwd, and without this `import train` fails for a file the model can see with os.listdir().
sys.path.insert(0, os.getcwd())
# The kernel backstop. RLIMIT_FSIZE 0 means no process on this surface can put BYTES in a file — not
# through a C extension, not through a raw syscall, not through an audit event that did not exist
# when the hook above was written. It bounds content, not existence: on its own it would still let a
# raw open create an empty file or truncate one to zero, which is exactly why the hook above covers
# creation/truncation/unlink and this covers everything the hook cannot see. Set AFTER the hook so
# the hook owns every case it can explain, and inherited by anything the process manages to start.
# stdout/stderr are pipes, which RLIMIT_FSIZE does not govern, so the probe can still answer.
#
# With a scratch granted the cap is `%(scratch_bytes)d` bytes instead of 0 -- but ONLY when the kernel
# rung above applied. RLIMIT_FSIZE is per-process, not per-directory, so it cannot tell scratch from
# anywhere else; what confines the bytes to scratch is Landlock. On a box without it the scratch keeps
# its files EMPTY rather than letting a native writer put bytes anywhere on the filesystem.
try:
    import resource

    _FSIZE = %(scratch_bytes)d if (_SCRATCH is not None and not _LL_REASON) else 0
    resource.setrlimit(resource.RLIMIT_FSIZE, (_FSIZE, _FSIZE))
except Exception:      # noqa: BLE001 — no `resource` module (Windows): the audit hook stands alone
    pass
# No .pyc anywhere: importing a replica module would otherwise try to write __pycache__ and be
# refused by our own hook, turning a legitimate import into a confusing refusal.
sys.dont_write_bytecode = True
# `ctypes.util.find_library` on Linux asks `ldconfig -p` (admitted above, read-only), and when the
# cache does not name the library it falls back to COMPILING a throwaway binary with `gcc` and to
# `ld -t` -- two programs, the first of which writes an output file. ML libraries call it at IMPORT
# (measured 2026-09-23, `import flashinfer` on a task interpreter). Those two fallbacks answer None
# here, which is exactly what they answer on any box without a compiler: every library has to cope
# with it, and the probe's answer about whether something IMPORTS stays the same.
try:
    import ctypes.util as _ll_ctypes_util
    for _ll_fn in ("_findLib_gcc", "_findLib_ld"):
        if hasattr(_ll_ctypes_util, _ll_fn):
            setattr(_ll_ctypes_util, _ll_fn, lambda *_a, **_k: None)
except Exception:      # noqa: BLE001 -- no ctypes (a stripped build): nothing to route around
    pass

try:
    runpy.run_path(_PROGRAM, run_name="__main__")
except SystemExit:
    raise
except BaseException:
    # Print the traceback WITHOUT this launcher's own frames and without `<frozen runpy>`. Those
    # eight lines sit in front of every failure, and they are eight lines of a bounded tool result
    # that the model spends re-reading OUR plumbing instead of its error — and worse, they read as
    # if the probe harness were what broke. The refusal frames go too: the refusal MESSAGE is the
    # actionable part, its call stack inside the audit hook is not.
    import traceback

    _t, _v, _tb = sys.exc_info()
    _frames = [f for f in traceback.extract_tb(_tb)
               if f.filename != __file__ and not f.filename.startswith("<frozen ")]
    sys.stderr.write("Traceback (most recent call last):\\n")
    sys.stderr.write("".join(traceback.format_list(_frames)))
    sys.stderr.write("".join(traceback.format_exception_only(_t, _v)))
    sys.exit(1)
'''


_PUNCHED_IMPORTS = '''\
def _install_punched_import_finders(grants, roots):
    """Let FileFinder discover granted packages without listing their punched parent."""
    from importlib import machinery

    children = {}
    for grant in grants:
        path = grant.rstrip(os.sep)
        parent, name = os.path.split(path)
        prefix = os.path.join(parent, "")
        if name and any(root != prefix and root.startswith(prefix) for root in roots):
            children.setdefault(parent, set()).add(name)
    if not children:
        return

    class PunchedFinder(machinery.FileFinder):
        def _fill_cache(self):
            # FileFinder still verifies the paths and the kernel still checks every file open.
            self._path_cache = children[self.path]

    finder = PunchedFinder.path_hook(
        (machinery.ExtensionFileLoader, machinery.EXTENSION_SUFFIXES),
        (machinery.SourceFileLoader, machinery.SOURCE_SUFFIXES),
        (machinery.SourcelessFileLoader, machinery.BYTECODE_SUFFIXES),
    )

    def path_hook(path):
        resolved = os.path.realpath(path)
        if resolved not in children:
            raise ImportError(path)
        return finder(resolved)

    for path in tuple(sys.path_importer_cache):
        if os.path.realpath(path) in children:
            sys.path_importer_cache.pop(path, None)
    sys.path_hooks.insert(0, path_hook)
'''


# The READ rung, spliced ONLY when a caller asks for confinement. Kept out of `_LAUNCHER`
# rather than left inert inside it so that a probe nobody confined renders the byte-identical
# launcher it always did -- the same rule `_system_body` follows for `developer_probe=False`.
_READ_RUNG = '''\
%(landlock_read)s
%(punched_imports)s
# THE READ RUNG. Only when the caller asked for it (`confine_reads`), and then it FAILS CLOSED —
# unlike the write rung above, which degrades with a stated limit. The asymmetry is the point: the
# write rung is one of three, so losing it narrows a guarantee that still partly holds; this is the
# ONLY thing standing between a benchmark contestant and the grader, and a probe that runs without
# it produces a number nobody can defend. A caller that has not asked for confinement is unaffected.
#
# The allow-list is derived HERE, inside the probe's own interpreter, not templated from the parent:
# the parent may be a different interpreter with a different prefix, and an allow-list computed for
# the wrong python denies python itself. Measured while building this: allowing the PARENT's
# `sys.prefix` left numpy/scipy/sklearn at PermissionError, with nothing to say why.
_LL_READ_EXTRA = %(read_allow_extra)r
_LL_READ_DENY = %(read_deny)r
if _LL_READ_EXTRA is not None:
    import site as _ll_site
    import sysconfig as _ll_sysconfig

    # The interpreter, plus the system directories every CPython needs to start and to load a
    # shared library. They are here rather than left to the caller because a forgotten path under an
    # allow-list is a SILENT DENIAL that reads as a broken interpreter: measured while building this,
    # omitting `/opt` made python itself unopenable, and omitting these made `import numpy` an
    # ImportError with nothing to say why. None of them is a secret; the grader is not under them.
    _ll_allow = {os.getcwd(), sys.prefix, sys.base_prefix, os.path.dirname(sys.executable),
                 _ll_sysconfig.get_paths().get("stdlib") or "",
                 _ll_sysconfig.get_paths().get("purelib") or "",
                 "/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/opt", "/dev", "/proc/self"}
    for _fn in (_ll_site.getsitepackages, _ll_site.getusersitepackages):
        try:
            _got = _fn()
        except Exception:                       # noqa: BLE001 — absent in some venvs; prefixes cover it
            continue
        _ll_allow.update([_got] if isinstance(_got, str) else _got)
    # THE DIRECTORIES THE SITE `.pth` FILES ADD to this interpreter's path -- part of what it needs
    # to import, exactly like `site-packages` itself. A venv layered on another environment through a
    # `.pth` (every agent venv on the MiniOneRec box points into `/dev/shm/looplab-env`) used to
    # import only because the whole-`/dev` grant happened to cover `/dev/shm`; with that grant cut
    # (below) its packages were `PermissionError`. Only plain path lines (an `import` line is code,
    # not a path), only existing directories, and never one INSIDE a fenced root: an editable install
    # of the operator's own tree is a `.pth` line too, and the containment rule below only catches
    # an ANCESTOR of a root.
    _ll_pth = set()
    _ll_sites = {_ll_sysconfig.get_paths().get("purelib") or ""}
    for _fn in (_ll_site.getsitepackages, _ll_site.getusersitepackages):
        try:
            _got = _fn()
        except Exception:                       # noqa: BLE001 — absent in some venvs, as above
            continue
        _ll_sites.update([_got] if isinstance(_got, str) else _got)
    for _sp in sorted(_s for _s in _ll_sites if _s):
        try:
            _names = sorted(n for n in os.listdir(_sp) if n.endswith(".pth"))
        except OSError:
            continue
        for _n in _names:
            try:
                with open(os.path.join(_sp, _n), encoding="utf-8", errors="replace") as _fh:
                    _lines = _fh.read(65536).splitlines()
            except OSError:
                continue
            for _line in _lines:
                _line = _line.strip()
                if not _line or _line.startswith(("#", "import ", "import\\t")):
                    continue
                _cand = _line if os.path.isabs(_line) else os.path.join(_sp, _line)
                if os.path.isdir(_cand):
                    _rc = os.path.realpath(_cand)
                    _rc = _rc if _rc.endswith(os.sep) else _rc + os.sep
                    if not any(_rc.startswith(_r) for _r in (_LL_READ_DENY or ())):
                        _ll_pth.add(_cand)
    _ll_allow.update(_ll_pth)
    _ll_allow.update(_LL_READ_EXTRA)
    # `/dev` IS GRANTED WITHOUT ITS SHARED-MEMORY TREES (2026-10-14). The device nodes are what an
    # interpreter needs (`/dev/null`, `/dev/urandom`, `/dev/pts`); `/dev/shm` and `/dev/mqueue` are
    # filesystems, and on a box that keeps run directories in tmpfs `/dev/shm` holds every run's log,
    # node workdirs and the operator's campaign trees -- a whole-`/dev` grant handed the confined
    # probe all of it. A probe cannot write (rule 2), so it has no use for shared memory either. An
    # interpreter or mount UNDER `/dev/shm` still arrives as its own grant above. If `/dev` cannot be
    # listed the historical whole grant stands: a probe without `/dev/null` is a broken interpreter.
    _ll_dev = {_p for _p in _ll_allow if _p and os.path.realpath(_p).rstrip(os.sep) == "/dev"}
    if _ll_dev:
        try:
            _ll_dev_entries = [os.path.join("/dev", _n) for _n in os.listdir("/dev")
                               if _n not in ("shm", "mqueue")]
        except OSError:
            _ll_dev_entries = None
        if _ll_dev_entries is not None:
            _ll_allow = (_ll_allow - _ll_dev) | set(_ll_dev_entries)
    # THE CONTAINMENT RULE, applied where the grant is made. A grant that CONTAINS the operator's
    # source root is not a wide grant, it is the fence removed: Landlock grants a whole subtree and
    # has no way to subtract, so `/opt` granted with an editable tree at `/opt/myrepo` hands the
    # probe the very thing rule 1 exists to hide. The parent already refuses those and sends the
    # subtrees that do not swallow (`read_fence.confine_grants`, in `_LL_READ_EXTRA`); this half of
    # the rule is here because the paths above are derived IN THIS INTERPRETER, where the parent
    # cannot see them, and a `sys.prefix` with the repo inside it is the ordinary shape of that.
    # Loud, not silent: a dropped grant is a denial, and the reader must be able to tell it from a
    # broken interpreter.
    _ll_refused = []
    if _LL_READ_DENY:
        _ll_kept = set()
        for _p in _ll_allow:
            _rp = os.path.realpath(_p)
            _rp = _rp if _rp.endswith(os.sep) else _rp + os.sep
            if any(_r.startswith(_rp) for _r in _LL_READ_DENY):
                _ll_refused.append(_p)
            else:
                _ll_kept.add(_p)
        _ll_allow = _ll_kept
    if _ll_refused:
        sys.stderr.write("LOOPLAB probe: %%d read grant(s) contain the operator's source tree and "
                         "are REFUSED (the fence wins over the grant): %%s\\n"
                         %% (len(_ll_refused), sorted(_ll_refused)))
    _ll_reason, _ll_skipped = %(landlock_read_fn)s(sorted(p for p in _ll_allow if p))
    if _ll_reason:
        # NAMING THE KNOB IS PART OF THE REFUSAL, not decoration: this text is what an operator on a
        # kernel without Landlock reads, `developer_probe_confine` is the only thing that changes
        # the trade, and the field's own comment in `core/config.py` promises that the refusal names
        # it. What taking it COSTS is stated in the same breath, because it is a reduction and an
        # operator who cannot see its size will take it for the wrong reason.
        sys.stderr.write(
            "LOOPLAB probe: read confinement was REQUIRED and could not be applied (%%s). Refusing "
            "to run: without it this surface can read the evaluation harness, and a result produced "
            "beside a readable grader is not a result. Set `developer_probe_confine=false` to take "
            "the older trade instead: the deny-prefix fence over the editable tree and the declared "
            "grader packages, with every other read on this box unpoliced.\\n" %% (_ll_reason,))
        sys.exit(3)
    if _ll_skipped:
        # A skip under an allow-list IS a denial. Naming it is the difference between "the
        # interpreter is broken" and "add this path": upstream measured 211 candidates -> 55 rules,
        # i.e. 156 silent denials, and that is what this line exists to make loud.
        sys.stderr.write("LOOPLAB probe: read allow-list skipped %%d path(s), which the kernel now "
                         "DENIES: %%s\\n" %% (len(_ll_skipped), _ll_skipped))
    _install_punched_import_finders(_LL_READ_EXTRA, _LL_READ_DENY or ())

'''


def _shared_temp_root(path: str) -> bool:
    """Is `path` one of the machine's shared temp roots ITSELF?

    A separate predicate rather than a literal comparison because `tempfile.gettempdir()` is what
    the rest of the runtime honours (`TMPDIR` moves it), and a hard-coded `/tmp` would silently stop
    matching on a box that sets it.

    THE TEST IS EQUALITY, AND IT USED TO BE CONTAINMENT — that was the 2026-08-22 defect. What was
    measured is a statement about granting the temp roots WHOLE: `read_allowlist._DEFAULT_TIERS`
    grants `/tmp` and `/var/tmp` entire, and with them granted a confined probe read everything
    under `/var/tmp/looplab-bench` — this box's AlgoTune checkout, the evaluation bridge and the
    cached reference timings, i.e. exactly what the rung exists to refuse. Dropping every candidate
    that merely LIVES under one is a different and much wider rule, and it takes the interpreter
    with it: on a box whose venv is `/var/tmp/<checkout>/.venv` (this one, under `uv`), `sys.prefix`
    and its `site-packages` were dropped, so a confined probe could not `import numpy` — it died on
    a `ModuleNotFoundError` naming a package that is installed, which is `_too_broad`'s failure
    arriving through the grant list. A candidate under a temp root is granted on its own merits: it
    is the interpreter, a declared mount or the probe's own replica, and granting `<checkout>/.venv`
    grants no part of `<checkout>` that is not the venv.
    """
    import tempfile

    # `/dev/shm` is one of them too (2026-10-14). `read_allowlist._DEFAULT_TIERS` grants it beside
    # `/tmp` for torch DataLoader workers and NCCL, which a probe (no writes, rule 2) never needs.
    # Granted whole it made the probe's read confinement weaker on a box that keeps run
    # directories in tmpfs: there `/dev/shm` holds `looplab-runs/` (every run's log and node
    # workdirs) and the operator's campaign trees, and a confined probe could read all of them.
    # Equality, not containment, exactly as above: an interpreter or a declared mount UNDER
    # `/dev/shm` is still granted on its own merits.
    roots = {"/tmp", "/var/tmp", "/dev/shm", os.path.realpath(tempfile.gettempdir())}
    return os.path.realpath(path) in roots


def render_launcher(program_path: str, read_allow: Optional[tuple] = None,
                    read_deny: tuple = (), scratch: Optional[str] = None) -> str:
    """The generated launcher source for one probe. Split out so the boundary can be read, diffed
    and driven directly by `tests/test_dev_probe.py` rather than only through a subprocess.

    `landlock` is spliced as a VALUE of this one `%`-format, not concatenated afterwards, which is
    what keeps `landlock.no_mutation_source()`'s own `%` spellings out of this template's escaping
    rules — `%`-formatting does not re-scan what it substitutes."""
    return _LAUNCHER % {"refusal": PROBE_REFUSAL, "program": str(program_path),
                        "unaudited": tuple(_UNAUDITED_MUTATORS),
                        # SORTED so two renders of one registry are byte-identical: a dict's
                        # order is its insertion order, and a launcher that changes shape when
                        # someone
                        # reorders a table is a diff nobody can read.
                        "mutations": tuple(sorted(read_fence.MUTATION_EVENTS)),
                        "scratch": (None if scratch is None else os.path.realpath(str(scratch))),
                        "scratch_bytes": _SCRATCH_BYTES,
                        "path_args": dict(sorted({**read_fence.MUTATION_EVENTS,
                                                  **_SHUTIL_PATH_ARGS}.items())),
                        "landlock": landlock.no_mutation_source(),
                        "landlock_fn": landlock.NO_MUTATION_FUNCTION,
                        "seccomp": seccomp.no_mutation_source(),
                        "seccomp_fn": seccomp.NO_MUTATION_FUNCTION,
                        # Spliced only when confinement is asked for, so a launcher that was not
                        # asked for it is byte-identical to what it has always been.
                        "read_rung": ("" if read_allow is None else _READ_RUNG % {
                            "landlock_read": landlock.read_confine_source(),
                            "punched_imports": _PUNCHED_IMPORTS,
                            "landlock_read_fn": landlock.READ_CONFINE_FUNCTION,
                            "read_allow_extra": tuple(read_allow),
                            # The roots the child may not grant itself. See `_read_deny`.
                            "read_deny": tuple(read_deny)})}


# The refusal the probe answers for a read inside a fenced GRADER package. Mirrors
# `env_inspect.EnvInspectTools.DENIED` on purpose — the two are one rule in two channels, and a
# Developer refused by one and then by the other must read the same sentence, with the same fix
# (none: it IS installed, and the fence is the point). A CONSTANT so a test can pin the property.
GRADER_REFUSAL = (
    "refused: {path} is inside `{package}`, the evaluation harness that grades this experiment, so "
    "the probe is fenced from reading it. Reading the checker, the timer or the scorer would make "
    "any result meaningless. It IS installed -- this is a fence, not a missing package."
)


def grader_package_roots(names) -> dict:
    """`{top-level name: (package directory, ...)}` for the packages a task fences as the GRADER.

    `EvalSpec.protect_packages` names DISTRIBUTIONS the Developer may not read, and the env
    inspector applies that by NAME (it answers by importing). A probe reads FILES, so the name has
    to become the directories the interpreter would import it from — which is exactly
    `find_spec(name).submodule_search_locations`, in THIS interpreter, because `_probe` runs the
    child on `sys.executable` for precisely the reason that lets this resolution be trusted: the
    probe's interpreter and the inspector's are one, so what `read_installed` refuses and what this
    denies are the same bytes. An editable install (`pip install -e`, the AlgoTune bench's shape)
    resolves to the CHECKOUT, not to site-packages, and is fenced there.

    Total and quiet in exactly one direction: a name that does not resolve fences nothing and is
    left out, because a fence over a package that is not installed is a fence over nothing and the
    inspector already answers "(not installed)" for it. A name that resolves to a single FILE
    (`spec.origin` with no search locations) is left out too, and that is a STATED residual rather
    than a shortcut: both rungs of the read boundary are DIRECTORY prefixes (`_norm_root` appends
    the separator so `/src` cannot admit `/srcfoo`, and a Landlock rule covers a subtree), so a
    one-file grader would need a file rule neither rung has a spelling for. The graders this was
    measured on are packages. Dotted names are cut to their top level, as `env_inspect._top` does,
    so `AlgoTuner.utils` and `AlgoTuner` are one declaration."""
    import importlib.util

    out: dict = {}
    for raw in (names or ()):
        top = str(raw or "").strip().split(".", 1)[0]
        if not top or top in out:
            continue
        try:
            spec = importlib.util.find_spec(top)
        except Exception:  # noqa: BLE001 - a finder that raises is "not installed" for this purpose
            spec = None
        locations = tuple(str(p) for p in (getattr(spec, "submodule_search_locations", None) or ())
                          if str(p or "").strip())
        if locations:
            out[top] = locations
    return out


class DevProbeTools:
    """ToolProvider (`specs()`/`execute()`) giving the repo Developer ONE tool: run a short Python
    program against the real environment, inside the boundary this module's docstring states.

    `protect_roots` is the GRADER FENCE arriving at the probe: `{package: (directory, ...)}` as
    `grader_package_roots` resolves it from `EvalSpec.protect_packages` (a bare iterable of
    directories is accepted and named by its last path component). They are folded into the fence's
    ROOT list (`_fence_spec`) beside the editable trees, so both rungs of rule 1 refuse them by the
    machinery they already have — and the refusal names the PACKAGE (`GRADER_REFUSAL`, stamped by
    `_project` over the fence's own path message), exactly as `env_inspect`'s does. Empty fences
    nothing and renders every byte the unfenced probe rendered.

    `repo_spec` is the task's own spec (`adapters/tasks.py::repo_spec`) — the SAME input
    `engine/resources.py::_read_fence_dir` hands the engine's fence, so the probe's fence and the
    eval's fence are derived from one function and cannot drift apart. `staged` is the live
    `RepoWriteTools` whose `files` dict is replicated, read-only, into the probe's cwd."""

    def __init__(self, repo_spec: Optional[dict] = None, *, timeout_s: float = _DEFAULT_TIMEOUT,
                 staged=None, confine_reads: bool = True, max_calls: int = 0, counter=None,
                 protect_roots=(), prompt_truths: bool = False):
        # A COUNT CAP, OFF BY DEFAULT (`max_calls=0`). §189 measured the only process variable that
        # separates the best `edge_expansion` runs from the worst: the bottom decile makes 29
        # `run_probe` calls to the top decile's 20, while evaluating the SAME number of nodes,
        # making the SAME number of `eval_train` calls and spending the same share on every phase.
        # Split at the corpus median of 24, the champion is 221.81 against 177.84 -- +43.97,
        # two-sided p = 0.0077, and +50.03 (p = 0.0097) among the fifty runs that evaluated exactly
        # three nodes, which removes the probes-trade-against-nodes confound.
        #
        # That is a correlation and the cap is how it gets tested: a run that probes twenty-nine
        # times may be probing BECAUSE it is lost. §187's simulator prices the arm at 48 probes for
        # power 0.83. Until that arm runs, the default must leave the loop byte-identical, which is
        # what 0 does.
        self.max_calls = max(0, int(max_calls or 0))
        # THE COUNTER IS SHARED OR THE CAP IS NOT THE CAP. `_scout_tools` builds a fresh provider for
        # EVERY phase, so a per-instance counter resets per phase: measured live on 2026-09-04,
        # `capA1` ran 12 probes in one phase span, was refused on the 13th, and the next phase span
        # started again at zero. §189's measurement is per RUN (median 24), so a per-phase cap of 12
        # across three or four phases caps nothing the arm is about. The owner passes ONE dict and
        # every provider it builds counts into it.
        self._counter = counter if isinstance(counter, dict) else {"n": 0}
        self.repo_spec = repo_spec or {}
        # `Settings.prompt_truths_developer`, handed down by the repo Developer: a result's text is
        # what the model reads next, so the no-interpreter note below is that switch's, OFF at this
        # constructor like every other (doc 69 69.35; critic 2026-09-27).
        self.prompt_truths = bool(prompt_truths)
        self.timeout_s = max(1.0, min(float(timeout_s or _DEFAULT_TIMEOUT), _MAX_TIMEOUT))
        self.staged = staged
        # RULE 1, KERNEL HALF. The audit-hook fence covers `open` in ONE interpreter; this covers
        # `ctypes` into libc, a native reader, an unaudited syscall and a child across `execve`.
        # ON by default, and the default is the whole point: the two tests that demand it
        # (`test_a_probe_cannot_read_outside_its_own_workdir`,
        # `test_a_probe_cannot_read_the_operators_editable_source_tree`) build this provider
        # DIRECTLY, so a default of False would leave them red while `make_roles` looked fixed --
        # exactly the split that let a probe ship unfenced for two days. It FAILS CLOSED: on a
        # kernel without Landlock the probe refuses rather than running with a boundary it does not
        # have, and the refusal names `developer_probe_confine`, which is how an operator who wants
        # the old trade takes it.
        self.confine_reads = bool(confine_reads)
        # `{package: (dir, ...)}`, normalized through the fence's own root rule so the hook, the
        # kernel rung and `_project`'s annotation all compare the same spelling of one directory.
        self.protect_roots: dict = {}
        items = (protect_roots.items() if isinstance(protect_roots, dict)
                 else ((os.path.basename(os.path.normpath(str(p))), (p,)) for p in (protect_roots or ())))
        for package, dirs in items:
            dirs = (dirs,) if isinstance(dirs, (str, os.PathLike)) else tuple(dirs or ())
            norm = tuple(n for n in (read_fence._norm_root(d) for d in dirs) if n)
            if str(package or "").strip() and norm:
                self.protect_roots[str(package)] = norm

    def _fence_spec(self) -> dict:
        """The repo spec the FENCE is derived from: the task's own, plus a `protect:<package>`
        editable per grader directory.

        One list, not a second one: `read_fence.fence_inputs` and `confine_grants` already know how
        to deny a root in the hook, punch a containing tier around it in the kernel allow-list,
        drop one that is too broad and refuse one that a grant swallows — and a grader directory
        needs every one of those treatments for the same reasons an editable tree does. A parallel
        `deny_roots` argument would have been a second policy that could drift from the first,
        which is the drift this module's own history is about."""
        spec = dict(self.repo_spec or {})
        extra = [{"name": f"protect:{package}", "path": d}
                 for package, dirs in sorted(self.protect_roots.items()) for d in dirs]
        if extra:
            spec["editables"] = list(spec.get("editables") or []) + extra
        return spec

    def _fence_inputs(self, *, allow=()) -> tuple:
        """`(roots, allow, swallowed)` for this probe's fence spec — and a REFUSAL for a DROPPED root.

        The one call site of `read_fence.fence_inputs` in this module, because the element every
        caller here used to throw away is the one that decides whether rule 1 exists at all.
        `fence_inputs` DROPS an editable root that `_too_broad` would turn into "python cannot
        start" — `/`, `$HOME`, or any single-component prefix — and REPORTS it, "so an operator
        whose whole fence evaporated can see why". All three probe sites unpacked that report into
        `_dropped` and discarded it. Driven on a box whose editable root IS `sys.prefix` = `/usr`:
        roots=[], a grant list that INCLUDES that prefix, no hook installed and an empty read-deny,
        i.e. a probe silently unfenced for the very tree the task declared — against this module's
        own bar, and with zero diagnostics anywhere.

        WHY A REFUSAL HERE WHEN THE ENGINE ONLY WARNS. `engine/resources.py::_read_fence_dir` logs
        a dropped root and carries on, and that is right for it: there the fence is a net over an
        authoring mistake, the eval is the run's whole purpose, and taking the run down for it
        would be a worse outcome than an unfenced eval (`_too_broad`'s own reasoning). Here the
        probe is one paid tool call whose entire contract IS the boundary, its refusal costs the
        Developer a question and not a run, and this module's rule is the stricter one: a probe may
        fail loudly, it may never run silently unfenced.

        `swallowed` is passed back rather than refused here because its two consumers say different
        things about it — see `_install_fence` (the hook's re-derivation) and `_confined_allow`
        (the shared grant list, where the net is over `confine_grants`' own output)."""
        roots, allowed, dropped, swallowed = read_fence.fence_inputs(
            self._fence_spec(), allow=allow)
        if dropped:
            raise ProbeRefusal(
                "refused to run: the read fence cannot be built for this task — the editable "
                f"root(s) {', '.join(sorted(dropped))} are too broad to fence (a path that wide "
                "would refuse reads the interpreter itself needs), so rule 1 would be ABSENT for "
                "exactly the tree the task named. Declare the source tree as the directory the node "
                "edits rather than the prefix that contains it. Running without the fence is not "
                "the alternative, and `developer_probe_confine` does not help: the hook-only fence "
                "denies by the same roots and drops the same ones.")
        return roots, allowed, swallowed

    def _grader_of(self, path: str) -> Optional[str]:
        """The fenced package a path is inside, or None. Realpath'd like the roots it is compared to."""
        try:
            resolved = os.path.realpath(str(path))
        except (OSError, ValueError, TypeError):
            return None
        for package, dirs in self.protect_roots.items():
            if any(resolved == d.rstrip(os.sep) or resolved.startswith(d) for d in dirs):
                return package
        return None

    def _interpreter(self) -> tuple:
        """`(python, note)`: the TASK's interpreter when it declared one that exists, else the engine's.

        The probe exists to answer "does this work HERE", and here is where the candidate's code
        runs -- `RepoTask.task_python`, carried in the repo spec. Until 2026-09-23 it was always
        `sys.executable`, on the argument that `env_inspect` imports in the engine's interpreter and
        the two should agree; they did agree, and both were wrong for any task with its own env: a
        MiniOneRec node could not have checked `transformers.DynamicCache` in a probe because the
        engine's venv has no transformers, and the eval's conda env has 5.7.0.

        Compared as WRITTEN paths, not realpaths: two venvs over one base interpreter resolve to the
        same binary and have different site-packages, which is the entire difference that matters.
        A declared interpreter that is missing is NOT silently swapped -- the result says so, since
        an answer about the engine's packages read as an answer about the task's is the defect."""
        declared = str((self.repo_spec or {}).get("task_python") or "").strip()
        if not declared:
            # Said, not silent (doc 69 69.35): a task that names no interpreter — a shell-launched
            # pipeline, which declares `eval.python` or gets none — may run its code anywhere, and an
            # answer about the engine's packages read as one about the task's is this method's whole
            # defect. The note is `prompt_truths`'s: off, the historical result byte for byte.
            if not self.prompt_truths:
                return sys.executable, ""
            return sys.executable, (f" [the task declares no interpreter, so this ran on the "
                                    f"ENGINE's {sys.executable} -- its packages may not be your "
                                    "task's]")
        if os.path.normcase(os.path.abspath(declared)) == os.path.normcase(
                os.path.abspath(sys.executable)):
            return sys.executable, ""
        if os.path.isfile(declared) and os.access(declared, os.X_OK):
            return declared, f" [ran on the task's interpreter {declared}]"
        return sys.executable, (f" [the task's interpreter {declared} does not exist, so this ran on "
                                f"the ENGINE's {sys.executable} -- its packages may not be your task's]")

    def _resolve_graders_in(self, python: str) -> str:
        """Re-resolve the fenced GRADER packages in the interpreter the probe will run; "" when fine.

        `grader_package_roots` resolves them in the ENGINE's interpreter, which was sound while the
        probe ran there. On the task's interpreter the grader may be installed somewhere else, and a
        fence over the engine's copy leaves the task's copy readable -- the grader fence removed
        without a word. So the directories are asked of `python` itself and ADDED to the engine's.
        FAILS CLOSED: an interpreter that cannot answer refuses the probe rather than running it
        behind a fence built for another environment."""
        if python == sys.executable or not self.protect_roots:
            return ""
        if getattr(self, "_graders_resolved_for", None) == python:
            return ""
        import json
        import subprocess
        names = sorted(self.protect_roots)
        code = ("import importlib.util, json, sys\n"
                "out = {}\n"
                "for n in json.loads(sys.argv[1]):\n"
                "    try:\n"
                "        s = importlib.util.find_spec(n)\n"
                "    except Exception:\n"
                "        s = None\n"
                "    if s is not None and s.submodule_search_locations:\n"
                "        out[n] = list(s.submodule_search_locations)\n"
                "print(json.dumps(out))\n")
        found = None
        try:
            done = subprocess.run([python, "-c", code, json.dumps(names)], capture_output=True,
                                  text=True, timeout=60, cwd="/")
            if done.returncode == 0 and done.stdout.strip():
                found = json.loads(done.stdout.strip().splitlines()[-1])
        except (OSError, ValueError, subprocess.SubprocessError):
            found = None
        if not isinstance(found, dict):
            return ("(run_probe refused: this task fences its grader package(s) "
                    f"{', '.join(names)}, and the probe runs on the task's interpreter {python}, "
                    "which could not say where they are installed. A fence built for another "
                    "environment is no fence, so the probe does not run. This is not a missing tool: "
                    "ask the operator to check that interpreter starts.)")
        for name, dirs in found.items():
            norm = tuple(n for n in (read_fence._norm_root(d) for d in (dirs or ())) if n)
            if norm and name in self.protect_roots:
                self.protect_roots[name] = tuple(dict.fromkeys(self.protect_roots[name] + norm))
        self._graders_resolved_for = python
        return ""

    def bind_state(self, state=None, parent=None) -> None:
        return None

    def specs(self) -> list[dict]:
        return [
            fn_spec("run_probe",
                    "Run a short PYTHON program to CHECK something you would otherwise have to "
                    "GUESS — whether a package really imports here, whether a data file parses, what "
                    "a config resolves to, whether the code you just staged has the API right. "
                    "Returns exit code + stdout/stderr. USE THIS INSTEAD OF INVENTING A WORKAROUND: "
                    "if you are about to write a shim, a stub or a fallback because you are not sure "
                    "something exists, probe it first — it usually does.\n"
                    "You have NO SHELL, and this is the equivalent; the bash you would have typed "
                    "has a one-line Python spelling: `ls` -> os.listdir('.'), `find` -> "
                    "pathlib.Path('.').rglob('*.py'), `head -5 f` -> open('f').readlines()[:5], "
                    "`wc -l f` -> sum(1 for _ in open('f')), `python -c 'import x'` -> just import "
                    "x. For GPUs use gpu_info, not nvidia-smi.\n"
                    "The probe OBSERVES and changes nothing: it CANNOT write files, install "
                    "packages, run other programs or use a GPU, and it cannot read the operator's "
                    "source tree (you run in a copy of the files you have staged so far — the same "
                    "paths write_file uses)"
                    # Spliced only when a grader is declared, so an unfenced task's spec is
                    # byte-identical (prompt strings are contracts).
                    + (" nor the packages the operator fenced as the evaluation harness — those "
                       "reads are refused and say so" if self.protect_roots else "")
                    + ". Anything that must produce a file belongs in your "
                    "node's files and its declared eval stages. PRINT what you want to see; only "
                    "stdout/stderr come back, each as a tail if long.",
                    {"code": {"type": "string", "description": "the Python program to run; print() "
                              "whatever you need to see"},
                     "timeout": {"type": "number", "description": "seconds before the probe is "
                                 f"killed (default {int(self.timeout_s)}, max {int(_MAX_TIMEOUT)})"}},
                    ["code"]),
        ]

    def capabilities(self) -> list[ToolCapability]:
        schema = self.specs()[0]["function"]["parameters"]
        return [ToolCapability(
            name="run_probe", effect="execute", risk="medium", idempotency="idempotent",
            concurrency_safe=True, cancellable=True, approval="never", input_schema=schema,
            output_schema={"type": "object", "properties": {
                "exit_code": {"type": ["integer", "null"]},
                "timed_out": {"type": "boolean"}, "cancelled": {"type": "boolean"},
                "output": {"type": "string"}}},
            source="looplab.tools.dev_probe")]

    def execute(self, name: str, args: dict) -> str:
        return self.execute_result(name, args).content

    def execute_result(self, name: str, args: dict, *, cancel_check=None) -> ToolResult:
        args = args or {}
        if name != "run_probe":
            return ToolResult(content=f"(unknown tool: {name})", is_error=True, retryable=False,
                              provenance={"source": "developer_probe"})
        if self.max_calls and self._counter.get("n", 0) >= self.max_calls:
            # The refusal NAMES the cheaper instrument rather than only saying no: the card already
            # tells the Developer that "if you have run more than a handful, you have stopped
            # answering questions and started doing the evaluator's job for it", and `eval_train` is
            # the evaluator.
            return ToolResult(
                content=(f"(run_probe refused: this run has already made {self._counter.get('n', 0)} probes, "
                         f"the cap set for this run. Probes answer yes/no questions about the "
                         f"environment; MEASURING the solver is what `run_dev_command(\"eval_train\")` "
                         f"is for, and it reports the graded number. Write the change and measure it.)"),
                is_error=True, retryable=False,
                structured={"exit_code": None, "refused": "probe_cap", "cap": self.max_calls},
                provenance={"source": "developer_probe"})
        self._counter["n"] = self._counter.get("n", 0) + 1
        code = str(args.get("code") or "")
        try:
            text = self._probe(code, args.get("timeout"), cancel_check=cancel_check)
        except Exception as e:  # noqa: BLE001 — a provider returns an error string, never raises
            return ToolResult(content=f"(probe error: {type(e).__name__}: {e})", is_error=True,
                              retryable=False, provenance={"source": "developer_probe"})
        first = text.splitlines()[0] if text else ""
        match = re.match(r"exit=(-?\d+)", first)
        exit_code = int(match.group(1)) if match else None
        timed_out = "TIMEOUT" in first
        cancelled = "CANCEL" in first
        return ToolResult(
            content=text,
            structured={"exit_code": exit_code, "timed_out": timed_out,
                        "cancelled": cancelled, "output": text},
            is_error=(exit_code != 0 or timed_out or cancelled),
            retryable=True if (timed_out or cancelled) else False,
            provenance={"source": "developer_probe"},
            receipt={"code_sha256": hashlib.sha256(
                code.encode("utf-8", errors="replace")).hexdigest()})

    # ------------------------------------------------------------------------------------ the run
    def _probe(self, code: str, timeout, *, cancel_check=None) -> str:
        if not code.strip():
            return "(run_probe: give a `code` string — the Python program to run)"
        if len(code) > _MAX_CODE_CHARS:
            return (f"(run_probe: that program is {len(code)} chars; a probe is a QUESTION, not a "
                    f"job. Keep it under {_MAX_CODE_CHARS} — anything bigger is code your node "
                    "should own, written with write_file.)")
        to = max(1.0, min(float(timeout or self.timeout_s), _MAX_TIMEOUT))
        # `mkdtemp`, and a `finally` that removes it: the probe's whole world is disposable, which is
        # the reason it needs no durable event (see the module docstring). The engine PROCESS creates
        # and destroys it — the probe itself cannot, by rule 2.
        python, python_note = self._interpreter()
        refusal = self._resolve_graders_in(python)
        if refusal:
            return refusal
        root = Path(tempfile.mkdtemp(prefix="looplab-probe-"))
        try:
            work = root / "work"
            work.mkdir()
            fence_dir = root / "fence"
            fence_dir.mkdir()
            # The child's TMPDIR and its only writable place; see `_SCRATCH_BYTES`. Inside `root`, so
            # the `finally` below removes it with everything else, and never the replica `work`.
            scratch = root / "scratch"
            scratch.mkdir()
            replica_note = self._seed_workspace(work) + self._replicate(work) + self._link_mounts(work)
            program = root / "probe.py"
            program.write_text(code, encoding="utf-8")
            launcher = root / "probe_launcher.py"
            read_allow = self._read_allow(work)
            if read_allow is not None:
                read_allow = tuple(read_allow) + (str(scratch),)
            launcher.write_text(
                render_launcher(str(program), read_allow=read_allow,
                                read_deny=self._read_deny(), scratch=str(scratch)),
                encoding="utf-8")
            from looplab.runtime.sandbox import run_argv
            # The operator's declared probe environment FIRST, so every key the probe sets for its
            # own safety below wins over it (`EvalSpec.probe_env`; `{scratch}` = the writable TMPDIR).
            declared_env = {str(k): str(v).replace("{scratch}", str(scratch))
                            for k, v in ((self.repo_spec or {}).get("probe_env") or {}).items()}
            env = {
                **declared_env,
                # Belt to the launcher's braces: no bytecode written anywhere, so an import of a
                # replica module cannot be refused for writing a __pycache__ nobody asked for.
                "PYTHONDONTWRITEBYTECODE": "1",
                # Rule 4. A run's evals hold real devices for hours behind a host-wide pool lease;
                # a probe that allocated on one would break a SIBLING node's training.
                "CUDA_VISIBLE_DEVICES": "",
                # Every spelling `tempfile.gettempdir` consults, so a library asks for the scratch
                # and not for a machine temp dir the child may not write.
                "TMPDIR": str(scratch), "TEMP": str(scratch), "TMP": str(scratch),
            }
            # The fence gets a directory of its OWN, holding exactly `sitecustomize.py`. That
            # directory goes on PYTHONPATH, and `read_fence`'s own docstring states the rule this
            # honours: "the PYTHONPATH entry contains exactly one importable name — every additional
            # module in that directory would shadow a real one for every process in the run". Putting
            # the fence beside `probe.py`/`probe_launcher.py` would have shadowed three.
            if self._install_fence(fence_dir):
                # `run_argv` consumes this marker and prepends the directory to the child's
                # PYTHONPATH, which is what makes CPython import our `sitecustomize` at startup.
                # Set only when there is a fence to carry, so a non-repo task's probe env stays
                # byte-identical to what it would be without this module.
                env[read_fence.FENCE_DIR_ENV] = str(fence_dir)
            # `sys.executable`, deliberately: `env_inspect` answers by IMPORTING in the engine's own
            # interpreter, so a probe on any other one could contradict `pkg_info` about the same
            # package and the Developer would have no way to tell which answer was about its eval.
            #
            # `-P` (PYTHONSAFEPATH) for the same shadowing reason: without it CPython prepends the
            # SCRIPT's directory, which is the probe's scratch, making `probe`/`probe_launcher`
            # importable names ahead of the real ones. It does not touch PYTHONPATH, so the fence is
            # unaffected, and the launcher puts the replica cwd on the path explicitly instead.
            signal = CancelSignal(cancel_check)
            rc, out, err, timed_out = run_argv(
                [python, *_safe_path_flag(python), str(launcher)], str(work), to, env=env,
                max_output_bytes=_MAX_OUTPUT, cancel=signal)
            cancelled = signal.is_set()
            timed_out = bool(timed_out and not cancelled)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        return self._project(rc, out, err, timed_out, to, replica_note + python_note,
                             cancelled=cancelled)

    def _install_fence(self, fence_dir: Path) -> bool:
        """Render THIS run's source-tree read fence into the probe's own fence directory.

        Derived from `read_fence.fence_inputs` / `render` — the same two functions
        `engine/resources.py::_read_fence_dir` uses — so there is one policy with two installation
        sites, not two policies. The site differs because the lifetime does: the engine's fence lives
        beside the run and is shared by every eval, and the probe's directory exists for one call.

        Policy is always `deny` and deliberately NOT `Settings.read_fence` — see rule 1 in the module
        docstring. Returns whether a fence was written: `False` means the rendered fence would be
        INERT, i.e. the task declares no editable source tree and no grader package, so a
        deny-prefix hook has nothing at all to refuse. That guard is not tidiness. The fence
        directory goes first on the child's PYTHONPATH, so installing an inert one puts a
        `sitecustomize` of ours ahead of any real one on the box for every probe — `read_fence`'s
        own `_chain()` hands off to it, but the env a non-repo task's probe runs under is then no
        longer the one it would have had, which is exactly what this returns False to keep true.

        WHAT EACH HALF GETS. The hook is ALWAYS the historical deny-prefix fence, in both modes, and
        the grants (`_confined_allow`) exist for the kernel rung:

          * the KERNEL rung is an allow-list and gets the grants verbatim (`_read_allow`);
          * the HOOK, when the kernel rung is on, runs as the historical DENYLIST over the editable
            roots, and there `fence_inputs` is the projection — it drops every grant that is not
            under a root (a denylist never needed them; `/usr` as an allow prefix only widens the
            hot path) and KEEPS the ones that are, which is the half that matters: those are the
            paths the kernel rung itself `open(O_PATH)`s, and a hook that refused one of them killed
            the probe while it was ADDING the rule. Measured while building the kernel rung;
          * the HOOK when the kernel rung is OFF (`developer_probe_confine=false`) is that SAME
            deny-prefix fence and nothing else — the pre-2026-08-21 probe, which is exactly what
            that field's `LEGACY_CONFIG_SNAPSHOT_DEFAULTS` row promises a resumed pre-field run.
            It was an allow-list over the grants until 2026-09-08, which made the escape hatch
            STRICTER than the fence it claims to restore (driven: a read outside every root, which
            the historical probe answered, was refused) — so a resumed run got a different probe
            than its own first half, the drift that legacy row exists to prevent. No grants are
            derived on this branch at all: `_confined_allow`'s refusal ladder is about a boundary
            this branch does not build.

        `swallowed` must be empty and is checked rather than assumed: `_confined_allow` refuses a
        grant that contains a root, so a non-empty list here means the two derivations have come
        apart, and the only safe answer is to refuse to run. A probe may fail loudly; it may never
        run silently unfenced. A DROPPED root is the same bar and is refused one level down, in
        `_fence_inputs`, where all three derivations share it."""
        # CONFINE, not the engine's denylist. The old shape fenced only the editable source tree and
        # returned False when a task declared none -- installing NO fence at all, on the reasoning
        # that "there is nothing a probe could read that the node does not own". That reasoning holds
        # only if the editable tree is the sole interesting thing on the disk, and it is not:
        # measured 2026-08-19, a Developer spent 150 of its 239 tool calls reading the BENCHMARK
        # HARNESS beside the run -- its `validation_pipeline.py` (how solutions are checked) and
        # `isolated_benchmark.py` (how they are timed). A solver written after reading the checker is
        # not a result, and the reference agent it was being compared against has no filesystem at
        # all, so the asymmetry also broke the comparison it existed to serve.
        #
        # The allow-list is the probe's own disposable replica plus what the interpreter needs to
        # start and import -- nothing else, by construction rather than by enumeration of what to
        # refuse. Cross-run and cross-node knowledge is unaffected: it never travels through the
        # probe's filesystem, it arrives through the run-reading tools, which are unchanged.
        # The same list the kernel rung is given (`_confined_allow`), not a second
        # derivation: see that method for why they cannot be allowed to differ.
        #
        # DERIVED ONLY WHEN THE KERNEL RUNG IS THE READ BOUNDARY. With `developer_probe_confine`
        # off there is no allow-list to project and no grant the hook has to keep out of its own
        # way, and deriving one anyway made the escape hatch refuse runs it exists to let through:
        # the ladder in `_confined_allow` (a grader inside the stdlib tier, a confinement that
        # cannot be punched) refuses on behalf of a rung this branch never installs.
        grants = self._confined_allow(fence_dir.parent / "work") if self.confine_reads else ()
        roots, hook_allow, swallowed = self._fence_inputs(allow=grants)
        if swallowed:
            raise ProbeRefusal(
                "refused to run: a read grant contains the operator's source root "
                f"({', '.join(sorted(swallowed))}), which would disable the fence it is inside. "
                "This is a defect in the probe's own derivation, not in the task.")
        if not roots:
            # Nothing to refuse: a denylist with no roots is an inert `sitecustomize` that would
            # only shadow the box's own. Under the default the probe is still confined -- by the
            # kernel rung, which is what `confine_reads` turned on; with the knob off this is the
            # pre-2026-08-21 probe, which installed no fence for a task that declared no tree, and
            # restoring that shape is the whole content of the legacy row.
            return False
        (fence_dir / "sitecustomize.py").write_text(
            # NEVER `confine=True`. With the kernel rung on, the hook -- already live when the
            # launcher runs -- refuses the rung's own `O_PATH` opens and the probe dies while
            # ADDING a rule. One boundary per mechanism: the kernel owns reads when
            # it is available (it also covers ctypes, native readers and a child across execve, which
            # the hook cannot), and the hook keeps its original deny-prefix job over the editable
            # tree plus every write refusal, where its non-OSError message is what makes the failure
            # actionable.
            #
            # With the kernel rung OFF the same shape is what the operator asked for: an allow-list
            # hook is a DIFFERENT and stricter boundary than the one `developer_probe_confine=false`
            # names, and a knob whose "off" is stricter than its documented off is a knob nobody can
            # reason about -- including `LEGACY_CONFIG_SNAPSHOT_DEFAULTS`, which pins it off for
            # every pre-field run precisely so a resume keeps the bytes its first half ran under.
            read_fence.render(roots, hook_allow, policy="deny", log="",
                              run="developer-probe", confine=False),
            encoding="utf-8")
        return True

    def _confined_allow(self, work_root) -> tuple:
        """The ONE grant list both halves of rule 1 are projected from: the hook and the kernel rung.

        Computed once because they are two enforcement points for a single rule, and the day their
        lists differ the weaker one is the boundary. It is not a theoretical worry: while building
        the kernel rung, the hook — already live in the launcher's interpreter — refused the rung's
        own `O_PATH` opens for paths it had not been given, and the probe died on a rule it was
        trying to ADD.

        "Both halves" is the CONFINED mode, which is the only mode that has grants: the kernel rung
        takes this list verbatim (`_read_allow`) and the hook takes the subset of it that lies under
        a root (`_install_fence`), which is exactly what keeps the hook from refusing the opens the
        rung makes. With `developer_probe_confine` off there is no kernel rung and no grant list at
        all — the hook is the deny-prefix fence derived from the roots alone — and this method is
        not called on that branch, so its refusals never speak for a boundary nobody asked to build.

        Every entry is derived and then PROJECTED through `read_fence.confine_grants`, which is what
        makes this a fence and not a list. Appending the machine tiers after `fence_inputs` returned
        was the 2026-08-21 defect: the tiers skipped `_norm_root` (so `/opt` also admitted
        `/optfoo`) and skipped the swallowing refusal (so `/opt` granted, with an editable tree at
        `/opt/myrepo`, made `_fenced` return None for every path under it — an unfenced probe, in
        BOTH halves, for any run whose repo sits under `/opt`, `/usr`, `/etc`, a conda prefix or
        `~/.cache`). `confine_grants` refuses a swallowing tier and grants the subtrees of it that
        do not swallow, so this box's `/opt/conda` interpreter survives a root at `/opt/myrepo`.
        A grant it cannot make safe is a REFUSAL to run, raised here — never a quiet widening.

        The machine temp tiers THEMSELVES are dropped here, and that line decides whether the rung
        works at all. `read_allowlist._DEFAULT_TIERS` grants `/tmp` and `/var/tmp` whole, because an
        eval legitimately writes scratch there. Measured 2026-08-21: with them granted, a confined
        probe still read everything under `/var/tmp/looplab-bench` — this box's AlgoTune checkout,
        the evaluation bridge and the cached reference timings. The allow-list would have granted
        exactly what the rung exists to refuse. Nothing is lost: rule 2 means the probe cannot write,
        so it has no scratch to read back, its own replica is granted below by absolute path, and a
        task that genuinely needs a temp path DECLARES it as a mount, which arrives in `allow`.

        The tier and a path INSIDE it are not the same statement, and conflating them cost the
        interpreter — see `_shared_temp_root`. A venv under `/var/tmp` is granted; the `/var/tmp`
        that contains it is not.
        """
        # `_fence_inputs`, never `read_fence.fence_inputs` directly: a root that derivation DROPS as
        # too broad is a refusal, and this is one of the three sites that used to swallow the report
        # (see `_fence_inputs`). It matters most here of all three -- this list is what BOTH halves
        # of rule 1 project from, so a silently dropped root hands the kernel allow-list a
        # derivation that has forgotten the tree was ever meant to be fenced.
        roots, allow, _swallowed = self._fence_inputs()
        # A GRADER INSIDE THE STDLIB TIER IS A REFUSAL, NOT A PUNCH. `confine_grants` replaces a
        # tier that contains a root by its subdirectories, and a punched tier loses the loose
        # FILES sitting directly in it (`_grant_expansion`'s stated residual). Under a venv the
        # grader lives in `<venv>/lib/pythonX.Y/site-packages/` and the loose files that go are
        # single-file third-party modules — a bounded, visible cost (a `PermissionError` naming
        # `six.py`). Under a conda or system interpreter `site-packages` sits INSIDE the stdlib
        # directory, and punching that loses `os.py`, `functools.py` and every other loose stdlib
        # module: not a fence, a broken interpreter — `_too_broad`'s failure arriving through the
        # grant list. Say so, and name the shape that works, rather than run a probe that dies on
        # its first import with nothing to say why.
        # The launcher discovers ordinary packages from the granted child names.
        stdlib = read_fence._norm_root(__import__("sysconfig").get_paths().get("stdlib") or "")
        if stdlib:
            inside = sorted(f"{package} ({d})" for package, dirs in self.protect_roots.items()
                            for d in dirs if d.startswith(stdlib))
            if inside:
                raise ProbeRefusal(
                    "refused to run: a package fenced by `protect_packages` is installed INSIDE the "
                    f"interpreter's own stdlib tier ({', '.join(inside)} under {stdlib}), and a "
                    "read allow-list cannot exclude it without losing the stdlib's own modules. "
                    "Install the grader as an editable checkout or into a virtualenv, or drop it "
                    "from `protect_packages`. Running without the fence is not the alternative; "
                    "`developer_probe_confine=false` is the smaller one, and it still refuses this "
                    "read — the hook denies the grader by PREFIX and needs no tier to punch, at the "
                    "price of leaving every read outside the fenced roots unpoliced.")
        # `/dev` is not granted from HERE either: the child grants it itself (`_READ_RUNG`), entry by
        # entry and without `/dev/shm`/`/dev/mqueue`, because its device nodes are FILE rules this
        # prefix list cannot spell (`_norm_root` makes every grant a directory prefix). A whole `/dev`
        # here would hand the kernel rung every run directory a tmpfs box keeps under `/dev/shm`.
        tiers = tuple(path for path in self._interpreter_allow()
                      if not _shared_temp_root(path)
                      and os.path.realpath(path).rstrip(os.sep) != "/dev")
        # THE TASK'S DECLARED MOUNTS, from the one enumeration of them, and NOT through `allow`.
        # `fence_inputs` drops every allow entry that lies under no editable root -- right for the
        # HOOK, a deny-prefix fence that never looks outside the roots, and exactly wrong for THIS
        # list, which the kernel rung takes as the whole of what may be read. So a `data:` mount
        # beside the source tree rather than inside it never reached the kernel, and the docstring
        # above ("a task that genuinely needs a temp path DECLARES it as a mount, which arrives in
        # `allow`") described a path that did not exist. Measured 2026-09-23 on a MiniOneRec run:
        # the checkpoint, the catalog and the warmup file were `data: {assets: ...}` under
        # /var/tmp, readable by every eval of the run and `PermissionError` to every probe. Projected
        # through `confine_grants` with everything else, so a mount that CONTAINS a root is still
        # refused -- the containment rule does not care which list a grant arrived from.
        mounts = tuple(src for src, _mode in read_allowlist.mount_sources(self._fence_spec()))
        # The probe's own disposable replica, added AFTER the temp filter and never through it: it
        # lives under `mkdtemp`, i.e. under exactly the tier that filter exists to drop.
        grants, refused = read_fence.confine_grants(
            tuple(allow) + mounts + tiers + (str(work_root), str(Path(work_root).parent)), roots)
        if refused:
            raise ProbeRefusal(
                "refused to run: read confinement cannot be built for this task — "
                + "; ".join(f"{p} ({why})" for p, why in refused)
                + ". Move the editable tree out from under that path, or declare it as a mount. "
                "Running without the fence is not the alternative: a probe that can read the "
                "operator's tree is the incident this surface exists to prevent. "
                "`developer_probe_confine=false` is the documented smaller trade — the deny-prefix "
                "hook over the editable tree and the declared grader packages, with every other "
                "read on this box unpoliced — and that fence needs no grant list to build.")
        # THE SWALLOWED NET, AT THE DERIVATION -- not only at `_install_fence`. `confine_grants`
        # already refuses a grant that CONTAINS a root, so in correct code this never fires. It is
        # here because BOTH halves of rule 1 project from THIS list, and only ONE of them re-derives
        # `fence_inputs` and re-checks `swallowed`: the HOOK, through `_install_fence`. The KERNEL
        # rung reads this list through `_read_allow`, which does NOT pass through `_install_fence` --
        # so a `confine_grants` regression that returned a grant containing a root WITHOUT flagging
        # it in `refused` (the drift this whole slice's history is about: "the derivation and the
        # enforcement came apart") reached the kernel allow-list unchecked, and an allow-list holding
        # the root's own ANCESTOR is rule 1 switched off in the kernel half -- caught today only by
        # `_install_fence` happening to run afterward. Assert it where the single shared list is
        # BUILT, so neither projection can be handed a swallower and the guarantee no longer depends
        # on call ordering. `r.startswith(g)` flags a grant that is an ancestor of (or equal to) a
        # root; a sanctioned carve-out UNDER a root is `g.startswith(r)` and is untouched. Refuse the
        # RUN -- a probe may fail loudly, never run silently unfenced.
        swallowers = sorted(g for g in grants if any(r.startswith(g) for r in roots))
        if swallowers:
            raise ProbeRefusal(
                "refused to run: the read-confinement derivation produced a grant that contains "
                f"the operator's source root ({', '.join(swallowers)}) -- an allow-list holding the "
                "root's own ancestor is rule 1 disabled in the kernel half. This is a defect in the "
                "probe's grant derivation, not in the task.")
        return grants

    @staticmethod
    def _interpreter_allow() -> tuple:
        """The paths a confined probe must still reach: the interpreter, and the machine tiers.

        Granting site-packages WHOLE used to hand the probe exactly the grader sources
        `EvalSpec.protect_packages` keeps out of `env_inspect`, in the same composed toolset: one
        `run_probe(code="import inspect, <grader mod> as m; print(inspect.getsource(m))")` returned
        what `read_installed` refuses, under full default confinement (2026-08-30 review). Since
        2026-09-06 that declaration reaches this provider as `protect_roots` — the grader packages'
        `find_spec(...).submodule_search_locations`, resolved by `grader_package_roots` — and
        `_fence_spec` folds them into the SAME root list the editable trees are in, so
        `read_fence.confine_grants` punches every one of these tiers around them (the kernel rung)
        and the hook denies them by prefix (the message rung). Nothing here changed for it: this
        list is still the interpreter's own paths, and the punch is applied where the grants are
        derived (`_confined_allow`).

        Denying the interpreter does not fence a probe, it stops python from starting -- which is the
        failure `read_fence._too_broad` exists to prevent one layer down. Everything here is derived
        from the running interpreter rather than listed, so a venv, a conda env and a system python
        all work without a per-machine path table.

        It is `_confined_allow`'s only derivation of the machine's own paths — it was written to be
        that, went unwired when the kernel rung landed, and the version that replaced it inline is
        the one that skipped the normalization below. `read_allowlist.machine_read_tiers`'s docstring
        names this function as the probe-side derivation, and it is true again."""
        import site
        import sysconfig
        paths = {sys.prefix, sys.base_prefix,
                 sysconfig.get_paths().get("stdlib") or "", sysconfig.get_paths().get("purelib") or ""}
        try:
            paths.update(site.getsitepackages())
        except Exception:  # noqa: BLE001 - absent inside some venvs; the prefixes above still cover it
            pass
        try:
            paths.add(site.getusersitepackages())
        except Exception:  # noqa: BLE001 - same as the call above: absent under some venvs and
            pass                       # under `-s`, and the prefixes already added cover it
        # The MODEL CACHE and the temp dir, from the same derivation the eval launcher uses rather
        # than a second hand-written list. `read_allowlist` exists because "a base-model download is
        # a read every repo task makes"; without those tiers a confined probe doing
        # `AutoModel.from_pretrained(...)` is refused `~/.cache/huggingface/...` and dies on a
        # non-OSError that library `except OSError` fallbacks cannot catch -- i.e. the probe is
        # broken for the most ordinary thing a Developer would check.
        try:
            paths.update(path for path, _mode in read_allowlist.machine_read_tiers())
        except Exception:  # noqa: BLE001 - the interpreter tiers above still let python start
            pass
        # NORMALIZED through the fence's own rule. Without the trailing separator an allow entry
        # `/opt/venv` also admits `/opt/venv-secrets`, which is exactly the `/srcfoo` vs `/src` bug
        # `_norm_root`'s docstring says it exists to prevent; without the realpath a symlinked venv
        # fails its own compare and the probe is refused its stdlib. `confine_grants` normalizes
        # again on the way through — this stays because the temp filter and the dedupe above read
        # these paths first, and a set of two spellings of one directory is not a set.
        normalized = []
        for raw in paths:
            if not raw:
                continue
            norm = read_fence._norm_root(raw)
            if norm:
                normalized.append(norm)
        return tuple(sorted(set(normalized)))

    def _read_allow(self, work) -> Optional[tuple]:
        """What the KERNEL rung grants, or None when confinement is off."""
        return self._confined_allow(work) if self.confine_reads else None

    def _read_deny(self) -> tuple:
        """The roots the kernel rung may not grant, whatever it derives in the child.

        The grants are computed here and the child derives some of its own (`sys.prefix` and the
        system tiers, in the probe's real interpreter — see `_READ_RUNG`). A derivation the parent
        cannot see is a derivation the parent cannot fence, so the roots travel with the grants and
        the containment rule is applied again where the grant is actually made. The grader roots
        travel too (`_fence_spec`): the child's own `purelib` grant is exactly the one that contains
        a pip-installed grader, and the parent's punched expansion of it is in the grant list."""
        roots, _allow, _swallowed = self._fence_inputs()
        return tuple(roots)

    def _replicate(self, work: Path) -> str:
        """Materialize the node's staged files into the probe's cwd, bounded.

        One-way by construction: the probe cannot write (rule 2), so nothing here can flow back into
        the build. Bounded because this runs per probe — an over-cap build gets a stated note, never
        a silently partial workspace (the failure that would produce is an ImportError the model
        cannot explain)."""
        files = dict(getattr(self.staged, "files", None) or {})
        if not files:
            return ""
        written, used, skipped = 0, 0, 0
        for rel in sorted(files):
            body = str(files[rel] or "")
            if written >= _MAX_REPLICA_FILES or used + len(body) > _MAX_REPLICA_BYTES:
                skipped += 1
                continue
            dest = (work / rel).resolve()
            # Containment: the staged keys come from RepoWriteTools, which path-validates them, but
            # this is the site that turns a key into a real filesystem write in the ENGINE process.
            # A key that escaped would write outside the disposable directory, where nothing else
            # here can undo it.
            if not str(dest).startswith(str(work.resolve()) + os.sep):
                skipped += 1
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
            written += 1
            used += len(body)
        given, gskipped = self._replicate_given(work, set(files), used, written)
        note = f"\n(workspace: {written} staged file(s) replicated here"
        if given:
            note += f"; {given} operator-given file(s) too, importable by name"
        if skipped or gskipped:
            note += (f"; {skipped + gskipped} omitted to stay under the replica cap — "
                     "read them with read_file")
        return note + ")"

    def _seed_workspace(self, work: Path) -> str:
        """The node's repo, seeded into the probe's cwd exactly as its EVAL workspace is seeded.

        Measured 2026-09-23 on a MiniOneRec plan: two of thirty probes died on `No module named
        'service'` -- the Developer wanted to run the repo's OWN code on CPU against its change, and the
        replica held only what the node had staged. Rule 1 is about the ORIGINAL tree read by absolute
        path (a human's checkpoint named by path and scored as a node's own); the eval itself runs on
        a COPY of that tree, and `tools/dev_commands.py` already hands its commands the same copy
        through the same `engine/workspace_seed.py::seed_candidate_workspace`. So the probe now sees
        what the evaluation sees and no more -- the staged overlay is written over it next, and the
        original stays fenced. BOUNDED: a tree over `_MAX_SEED_BYTES` is not copied per probe, and
        the result says so rather than reading as a repo with no code in it."""
        spec = self.repo_spec or {}
        editables = [e for e in (spec.get("editables") or []) if isinstance(e, dict) and e.get("path")]
        if not editables:
            return ""
        # The fence FIRST. A root too broad to fence (`/`, `$HOME`) is a refusal to run, and asking it
        # after sizing meant walking that whole root before refusing -- measured: 952 s for
        # `test_a_root_too_broad_to_fence_refuses_the_probe_rather_than_running_unfenced`, against
        # 8 s for the whole file without the seed. Raises `ProbeRefusal`, as the grant derivation
        # below would have a moment later.
        self._fence_inputs()
        from looplab.engine import workspace_seed
        budget = _MAX_SEED_BYTES
        for ed in editables:
            budget = _bytes_left_after(Path(str(ed["path"])), budget)
            if budget is None:
                return "\n(the repo could not be sized, so it was NOT seeded here -- only your staged files)"
            if budget < 0:
                return (f"\n(the repo is over the {_MAX_SEED_BYTES // (1024 * 1024)} MiB a probe "
                        "copies, so it was NOT seeded here -- only your staged files)")
        try:
            rows = workspace_seed.seed_candidate_workspace(spec, work, seed_mode="auto")
        except (OSError, workspace_seed.MountCollision) as exc:
            return f"\n(the repo could not be seeded here: {exc})"
        for rel in sorted(getattr(self.staged, "deleted", None) or []):
            target = (work / str(rel)).resolve()
            if str(target).startswith(str(work.resolve()) + os.sep) and target.is_file():
                target.unlink()
        n = sum(1 for r in rows if r.get("kind") == "editable")
        return f"\n(the node's repo seeded here as its evaluation sees it: {n} tree(s))"

    def _link_mounts(self, work: Path) -> str:
        """The task's `data:` mounts, linked into the probe's cwd under the names the eval uses.

        The eval workdir has them (`./assets` -> the checkpoint, the catalog); the probe's did not,
        so a Developer told "read ./assets" got FileNotFoundError and no hint of the absolute path --
        measured 2026-09-23, the first probe of a MiniOneRec plan. Reads through the link are what
        the kernel rung already grants (the mount SOURCE is in `_confined_allow`); the link itself is
        made here, by the engine, in the disposable replica. A name the node staged a file under
        keeps the node's file."""
        linked = []
        root = work.resolve()
        for name, ds in sorted(((self.repo_spec or {}).get("data") or {}).items()):
            src = ds.get("path") if isinstance(ds, dict) else ds
            if not src or not str(name).strip():
                continue
            dest = (work / str(name).strip().strip("/")).resolve()
            if not str(dest).startswith(str(root) + os.sep) or os.path.lexists(dest):
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(str(src), str(dest))
                linked.append(str(name).strip().strip("/"))
            except OSError:
                continue
        return (f"\n(data mounts linked here, read-only: {', '.join(linked)})" if linked else "")

    def _replicate_given(self, work: Path, staged_names: set, used: int, written: int):
        """Also replicate what the task GAVE the model, not only what the model wrote.

        MEASURED over the 46-probe corpus, 2026-09-02. `run_probe` fails 399 times; the largest
        single class is `ModuleNotFoundError`, 100 of them, and **94 name the reference module** --
        `reference_edge_expansion` 43x in 21 probes, `reference_pde_heat1d` 40x in 11,
        `reference_discrete_log` 11x in 7. Thirty-nine of the forty-six probes hit it.

        The cause is this function's scope. It replicated `staged.files`, which is what the model
        HAS WRITTEN; `reference_*.py` is operator-planted and deliberately NOT part of any
        submission (`repo_spec["protected_names"]`, and `campaign.sh` passes the same list to the
        scorer as `--protect`). So the one file the card tells the model to consult was the one file
        its scratch tool could not import -- and `sys.path.insert(0, os.getcwd())` in the launcher
        cannot help a file that is not in the cwd.

        That matters beyond the wasted turns: reference use is a MEASURED quantity in this campaign
        (§69.1's 4.9-8.3 %, and the nine-probe control arm of §94), and a harness that refuses the
        import suppresses the very number the arm was built to move.

        STAGED WINS ON A NAME COLLISION. If the model has written a file of the same name, its own
        version is the truth for its own build; the given copy must never shadow it. Same caps as
        the staged loop, and the probe still cannot write, so this stays one-way.
        """
        names = [str(n) for n in (self.repo_spec.get("protected_names") or [])]
        root = str(self.repo_spec.get("editable_path") or "")
        if not names or not root:
            return 0, 0
        base = Path(root)
        copied, skipped = 0, 0
        for rel in sorted(names):
            if rel in staged_names or rel.endswith("/") or "*" in rel:
                continue
            src = (base / rel)
            try:
                if not src.is_file():
                    continue
                body = src.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if written + copied >= _MAX_REPLICA_FILES or used + len(body) > _MAX_REPLICA_BYTES:
                skipped += 1
                continue
            dest = (work / rel).resolve()
            if not str(dest).startswith(str(work.resolve()) + os.sep):
                skipped += 1
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
            copied += 1
            used += len(body)
        return copied, skipped

    # The two refusal shapes a fenced read produces, each carrying the path: the hook's own
    # sentence — `read_fence.REFUSAL_MESSAGE` itself, spliced around its `{path}` slot so a reworded
    # fence message goes red in `tests/test_dev_probe.py` rather than silently un-annotated — and
    # the kernel's `PermissionError` for a reader the hook cannot see (`ctypes`, a native loader).
    # Anchored on the sentence/exception, never on the bare path, so a program that merely PRINTS a
    # grader path is not annotated.
    # ONE slot, asserted rather than assumed. The join emits a NAMED group per `{path}`, so the day
    # `read_fence.REFUSAL_MESSAGE` — a prompt string this repo edits freely — grows a second slot,
    # `re.compile` raises `re.error: redefinition of group name 'hook'` AT CLASS-BODY EVALUATION:
    # `import looplab.tools.dev_probe` fails and takes the Developer down, at run time, not in a
    # test. `partition` makes the single slot a precondition with a sentence instead, and the
    # annotation degrades to "not named" rather than the process degrading to an ImportError.
    _FENCE_HEAD, _FENCE_SLOT, _FENCE_TAIL = read_fence.REFUSAL_MESSAGE.partition("{path}")
    # `[^\r\n]+?` and not `\S+`: a grader directory containing a space silently lost the annotation
    # and the Developer read the false, unactionable "is under the operator's SOURCE tree" about a
    # site-packages path.
    _FENCE_REFUSAL_RE = re.compile(
        ("(" + re.escape(_FENCE_HEAD) + r"(?P<hook>[^\r\n]+?)" + re.escape(_FENCE_TAIL) + ")"
         if _FENCE_SLOT and "{path}" not in _FENCE_TAIL else "(?!x)x")
        + r"|(PermissionError: \[Errno 13\] Permission denied: '(?P<kernel>[^']+)')")

    def _name_the_grader(self, rc, err: str) -> str:
        """Rewrite a fenced-read refusal that landed inside a grader package so it NAMES THE PACKAGE.

        The fence is one mechanism with two kinds of root, and its own message knows only the
        first: a read under a grader directory is refused with "is under the operator's SOURCE
        tree", which is false (it is site-packages) and unactionable (there is no workdir-relative
        spelling of the checker). The refusal a Developer must read is `env_inspect`'s, so the
        hook's sentence is REPLACED by `GRADER_REFUSAL` for the path it names, and a kernel-rung
        `PermissionError` on such a path gets the same sentence appended — a `PermissionError` is an
        `OSError`, the silent-skip shape, and the one thing this surface can add after the fact is
        the reason. Host-side and deterministic: the map from directory to package is this
        provider's own, so no text the child wrote decides anything. A probe with no grader
        declared returns `err` byte for byte."""
        if not self.protect_roots or rc == 0 or not err:
            return err

        def _sub(m):
            path = m.group("hook") or m.group("kernel") or ""
            package = self._grader_of(path)
            if package is None:
                return m.group(0)
            sentence = GRADER_REFUSAL.format(path=path, package=package)
            if m.group("hook"):
                return sentence
            return m.group(0) + "\nLOOPLAB probe: " + sentence
        return self._FENCE_REFUSAL_RE.sub(_sub, err)

    def _project(self, rc, out, err, timed_out, to: float, note: str, *, cancelled=False) -> str:
        """The bounded output projection: exit status, then each stream as a TAIL.

        Tails, not heads, for the reason `clip(keep="tail")` exists — the end of a command's output
        is where the exception and the final printed line are. The per-stream split is the SHARED
        `_base.stream_tails`, so this surface and the assistant's `run_command` cannot come to
        disagree about which half of a failure survives the agent loop's `RESULT_CAP`."""
        head = f"exit={rc}"
        if timed_out:
            head += f" (TIMEOUT after {int(to)}s — a probe is a question; a long job is an eval stage)"
        elif cancelled:
            head += " (CANCELLED by the user)"
        elif rc == _SIGXFSZ_RC:
            # The kernel backstop fired, i.e. something wrote through a path the audit hook cannot
            # see. Say what happened, in the hook's own words — an unexplained "exit=-25" reads as a
            # crash in the thing being probed, which is exactly the misdiagnosis this note prevents.
            head += " — " + PROBE_REFUSAL.replace("{what}", "write files")
        parts = [head + note]
        err = self._name_the_grader(rc, err or "")
        out_take, err_take = stream_tails(out or "", err or "")
        if out and out.strip():
            parts.append("stdout:\n" + clip(out, out_take, keep="tail", note="…(truncated)…\n"))
        if err and err.strip():
            parts.append("stderr:\n" + clip(err, err_take, keep="tail", note="…(truncated)…\n"))
        # On kernels without Landlock the launcher contributes one honest reduced-guarantee line
        # to stderr. That is harness telemetry, not an answer from a program that printed nothing;
        # retain the actionable empty-answer hint instead of letting the warning mask it.
        err_text = (err or "").strip()
        reduced_warning_only = (
            err_text.startswith(
                "LOOPLAB probe: the kernel no-write rung could not be applied")
            and "\n" not in err_text
        )
        if not (out or "").strip() and (not err_text or reduced_warning_only):
            parts.append("(no output — a probe only returns what it PRINTS)")
        return clip("\n".join(parts), RESULT_CAP, keep="head", reserve=80,
                    note="\n(probe result clipped)")
