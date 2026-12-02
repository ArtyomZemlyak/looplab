"""Shared path/secret safety guards for every tool provider that touches the filesystem.

Factored out of `reposcout.py` so the READ scout, the WRITE/edit provider, the shell provider and the
git provider all enforce the SAME rules — a path that a read refuses to reveal must not be writable or
runnable either, and there is one place to audit. `reposcout` re-exports these for back-compat.

Rules (defense in depth, because tool RESULTS are fed to a possibly-REMOTE model):
  - `resolve_within(roots, path)`: resolve() canonicalizes `..` and follows symlinks, so a traversal
    or symlink escape lands outside the allowed roots and is refused (returns None).
  - `looks_secret(path)`: credential files (.env, keys, ~/.ssh, ~/.aws, …, anything containing
    secret/credential/password/api_key/private/id_rsa) are refused for read AND write AND hidden from
    listings — so a secret (incl. the server's LLM API key) can't reach the model or be clobbered.
  - `readable(path)`: an ALLOWLIST of known source/doc/config extensions, safe names and explicit
    dotenv templates — used by the read scout so an unrecognized dotfile can't be slurped.
"""
from __future__ import annotations

import os
from pathlib import Path

# read-file ALLOWLIST: extensions whose contents we'll return, ...
TEXT_EXT = {".py", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini", ".sh",
            ".csv", ".tsv", ".rst", ".lock", ".bat", ".ps1", ".r", ".jl", ".sql", ".html", ".css",
            ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".cpp", ".cc", ".c", ".h", ".hpp",
            ".xml", ".properties", ".gradle", ".tf",
            # Logs + line-delimited data: reading a run's own trace/event logs and a node's
            # training/eval output is a first-class need (the assistant reads what it produced).
            ".log", ".jsonl", ".ndjson", ".out", ".err"}
# ... plus a few KNOWN-safe files that have no usable suffix (Path.suffix wouldn't match them).
SAFE_NAMES = {"makefile", "dockerfile", "readme", "license", "licence", "changelog", "notice",
              "authors", "requirements", "pipfile", "procfile", "manifest.in", "containerfile",
              ".gitignore", ".dockerignore"}
DOTENV_TEMPLATES = (".example", ".sample", ".template")

# Credential files — never read/written, and hidden from listings. Defense in depth ON TOP of the allowlist.
SECRET_NAMES = {"secrets.json", "credentials", ".netrc", ".pgpass", ".npmrc", ".pypirc",
                ".git-credentials", ".dockercfg", ".boto", ".s3cfg", ".pg_service.conf"}
SECRET_SUFFIX = {".pem", ".key", ".pfx", ".p12", ".keystore", ".jks", ".ovpn", ".kdbx", ".asc"}
SECRET_DIRS = {".ssh", ".aws", ".gnupg", ".gpg", ".kube", ".docker", "gcloud", ".azure", ".config"}
# Substrings that strongly imply a credential. Deliberately NOT bare "token"/"secret" alone (would
# false-block ML files like tokenizer.py); these are specific enough to avoid that.
SECRET_SUBSTR = ("credential", "password", "passwd", "_secret", "secret_", ".secret", "secrets.",
                 "apikey", "api_key", "private_key", "privatekey", "id_rsa", "id_ed25519", "id_ecdsa")


def looks_secret(p: Path) -> bool:
    name = p.name.lower()
    if name in SECRET_NAMES:
        return True
    if ((name.startswith(".env") or name.endswith(".env") or ".env." in name)
            and not _dotenv_template(name)):
        return True
    if p.suffix.lower() in SECRET_SUFFIX:
        return True
    if any(tok in name for tok in SECRET_SUBSTR):                # secrets.yaml, client_secret.json, id_rsa
        return True
    parts = {part.lower() for part in p.parts}                   # any ancestor dir is a known secret dir
    return bool(parts & SECRET_DIRS)


def _dotenv_template(name: str) -> bool:
    # Recognize the dotenv component and an explicit template suffix, e.g. .env.dev.example.
    return ".env." in name and name.endswith(DOTENV_TEMPLATES)


def carrier_withheld(p: Path) -> bool:
    """Whether a parameter carrier must be withheld whole rather than parsed with per-row masking.

    Dotenv dotfiles (`.env`, `.env.local`) and any path matching credential names/suffixes/dirs are
    withheld whole; named `<stem>.env` knob carriers (`experiment.env`, `cfg/arm.env`) are parsed
    and masked per key by `runtime_params` / `effective_config`.
    """
    name = p.name.lower()
    if name in SECRET_NAMES:
        return True
    if (name.startswith(".env") or ".env." in name) and not _dotenv_template(name):
        return True
    if p.suffix.lower() in SECRET_SUFFIX:
        return True
    if any(tok in name for tok in SECRET_SUBSTR):
        return True
    parts = {part.lower() for part in p.parts}
    return bool(parts & SECRET_DIRS)


def readable(p: Path) -> bool:
    """Allow known text extensions, safe names and explicit dotenv templates after secret checks."""
    if looks_secret(p):
        return False
    name = p.name.lower()
    return name in SAFE_NAMES or _dotenv_template(name) or p.suffix.lower() in TEXT_EXT


def resolve_roots(roots) -> list[Path]:
    out = []
    for r in roots:
        if not r:
            continue
        try:
            out.append(Path(os.path.expanduser(str(r))).resolve())
        except OSError:
            pass
    return out


def resolve_within(roots, path: str):
    """Resolve a user/model-supplied path and confirm it's inside an allowed root (else None).
    `roots` may be raw strings or resolved Paths. resolve() canonicalizes `..` and follows symlinks,
    so an escape lands outside the roots and is refused."""
    if not path:
        return None
    # Guard the raw-string root resolve like the `path` resolve below (and resolve_roots): resolve()
    # can raise OSError (e.g. ELOOP), and this helper's docstring accepts raw-string roots — a
    # pathological root must be SKIPPED, not propagate out of the safety gate. (Fail-closed: a skipped
    # root simply can't match, it never grants access.)
    rroots = []
    for r in roots:
        if isinstance(r, Path):
            rroots.append(r)
            continue
        try:
            rroots.append(Path(os.path.expanduser(str(r))).resolve())
        except OSError:
            continue
    try:
        p = Path(os.path.expanduser(str(path))).resolve()
    except OSError:
        return None
    for r in rroots:
        if p == r or r in p.parents:
            return p
    return None
