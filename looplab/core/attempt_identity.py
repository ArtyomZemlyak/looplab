"""Public launch identity, independent of process-emitted configuration reports."""
from pathlib import Path

from looplab.core.artifact_manifest import verify_file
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


def resolved_launch(*, argv: list[str], cwd: Path, env: dict, config_files: list[dict],
                    data_slice: dict) -> dict:
    """Bind checked file bytes, exact public argument positions and explicitly resolved inputs."""
    cwd = cwd.resolve(strict=True)
    for row in config_files:
        verify_file(cwd, row)
    public = {"version": 1, "argv": redact_argv(argv, env),
              "cwd": redact_output_tail(str(cwd), entropy=True, env=env),
              "env": {key: redact_output_tail(value, entropy=True, env=env)
                      for key, value in sorted(env.items()) if not is_secret_env(key, value)},
              "config_files": [{"path": redact_output_tail(row["path"], entropy=True, env=env),
                                "sha256": row["sha256"]} for row in config_files],
              "data_slice": bounded_redacted_tree(data_slice, [65536], [4096], env=env)}
    return {**public, "launch_sha256": canonical_digest(public)}
