"""Public launch identity, independent of process-emitted configuration reports."""
import os
import re
from pathlib import Path

from looplab.core.artifact_manifest import file_sha256, verify_file
from looplab.core.effective_config import local_launch_config_paths
from looplab.core.envsafe import is_secret_env
from looplab.core.gate_contract import canonical_digest
from looplab.core.redact import bounded_redacted_tree, is_secret_key_name, redact_output_tail


def _is_secret_arg_assignment(name: str, value: str) -> bool:
    normalized = name.replace("-", "_").replace(".", "_")
    if is_secret_key_name(normalized) or is_secret_env("", value):
        return True
    alpha = [ch for ch in normalized if ch.isalpha()]
    return bool(alpha) and all(ch.isupper() for ch in alpha) and is_secret_env(normalized, value)


def redact_argv(argv: list[str], env) -> list[str]:
    public = []
    secret_next = False
    for arg in argv:
        flag, separator, rhs = arg.partition("=")
        secret_flag = flag.startswith("-") and is_secret_env(
            flag.lstrip("-").replace("-", "_"), rhs if separator else "")
        if secret_next:
            public.append("***")
        elif separator and (secret_flag or _is_secret_arg_assignment(flag, rhs)):
            public.append(f"{flag}=***")
        else:
            public.append(redact_output_tail(arg, entropy=True, env=env))
        secret_next = secret_flag and not separator and not secret_next
    return public


_CACHE_DIRS = {".git", "__pycache__", ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
_SCIENTIFIC_ENV = ("SEED", "ARM", "LCAP")


def _source_files(cwd, argv, source_roots, evaluator_files):
    def fail(exc):
        raise exc

    paths = set()
    for arg in argv[:2]:
        path = cwd / arg
        if not arg.startswith("-") and path.is_file() and path.resolve().is_relative_to(cwd):
            paths.add(path)
    for name in evaluator_files:
        path = cwd / name
        if not path.is_file():
            raise ValueError("declared evaluator file is missing")
        paths.add(path)
    for name in source_roots:
        root = cwd / name
        if (root.is_symlink() or not root.resolve().is_relative_to(cwd)
                or not root.is_dir()):
            raise ValueError("declared source root must be a directory beneath cwd")
        for directory, dirs, files in os.walk(root, onerror=fail):
            dirs[:] = [name for name in dirs if name not in _CACHE_DIRS]
            if any((Path(directory) / name).is_symlink() for name in dirs):
                raise ValueError("source closure contains a directory symlink")
            for name in files:
                if Path(name).suffix not in {".pyc", ".pyo"} and name not in _CACHE_DIRS:
                    paths.add(Path(directory) / name)
    return sorted(paths)


def resolved_launch(*, argv: list[str], cwd: Path, env: dict, config_files: list[dict],
                    data_slice: dict, source_roots=(), evaluator_files=(),
                    resolved_config: dict | None = None,
                    env_allowlist=_SCIENTIFIC_ENV, withhold_argv: bool = False) -> dict:
    """Bind checked file bytes, exact public argument positions and explicitly resolved inputs."""
    cwd = cwd.resolve(strict=True)
    configs = {}
    for row in config_files:
        path = verify_file(cwd, row)
        name = path.relative_to(cwd).as_posix()
        if name in configs and configs[name] != row["sha256"]:
            raise ValueError("conflicting digests for a launch config file")
        configs[name] = row["sha256"]
    for path in local_launch_config_paths(argv, cwd):
        target = path.resolve(strict=True)
        name = target.relative_to(cwd).as_posix()
        if name not in configs:
            configs[name] = file_sha256(target)
    redaction_env = {**os.environ, **env}
    safe_env = {key: env.get(key, os.environ.get(key)) for key in env_allowlist
                if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key)}

    files = []
    for path in _source_files(cwd, argv, source_roots, evaluator_files):
        target = path.resolve(strict=True)
        if not target.is_relative_to(cwd) or not target.is_file():
            raise ValueError("launch source must be a regular file beneath cwd")
        files.append({"path": redact_output_tail(path.relative_to(cwd).as_posix(), entropy=True,
                                                 env=redaction_env),
                      "sha256": file_sha256(target)})
    canonical_digest(data_slice)  # Reject non-JSON values before projection can disguise them.
    truncated_slice = [False]
    public = {"version": 1,
              "argv": ["<withheld>"] if withhold_argv else redact_argv(argv, redaction_env),
              "cwd": redact_output_tail(str(cwd), entropy=True, env=redaction_env),
              "env": {key: redact_output_tail(value, entropy=True, env=redaction_env)
                      for key, value in sorted(safe_env.items())
                      if isinstance(value, str) and not is_secret_env(key, value)},
              "config_files": [{"path": redact_output_tail(name, entropy=True, env=redaction_env),
                                "sha256": digest} for name, digest in sorted(configs.items())],
              "data_slice": bounded_redacted_tree(data_slice, [65536], [4096], env=redaction_env,
                                                  truncated=truncated_slice)}
    if truncated_slice[0]:
        raise ValueError("data slice exceeds the launch identity bounds")
    if withhold_argv:
        public["argv_sha256"] = canonical_digest(argv)
    if files:
        public["source_files"] = files
    if resolved_config is not None:
        canonical_digest(resolved_config)
        truncated = [False]
        public["resolved_config"] = bounded_redacted_tree(
            resolved_config, [65536], [4096], max_items=4096, max_depth=32,
            truncated=truncated, env=redaction_env)
        if truncated[0]:
            raise ValueError("resolved config exceeds the launch identity bounds")
    return {**public, "launch_sha256": canonical_digest(public)}
