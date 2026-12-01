import hashlib
import json

from looplab.core.attempt_identity import resolved_launch


def test_resolved_launch_digest_excludes_secrets_and_separates_log_self_report(tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}")
    files = [{"path": config.name, "sha256": hashlib.sha256(config.read_bytes()).hexdigest()}]

    def resolve(secret, cutoff):
        return resolved_launch(argv=["python", "--token", secret], cwd=tmp_path,
                               env={"API_TOKEN": secret, "MODE": "fit"}, config_files=files,
                               data_slice={"cutoff": cutoff})

    row = resolve("secret-one", 10)
    assert "secret-one" not in json.dumps(row)
    assert row == resolve("secret-two", 10)
    assert row["launch_sha256"] != resolve("secret-one", 11)["launch_sha256"]
    assert row["config_files"] == files and "log_self_report" not in row


def test_redact_argv_masks_inline_secret_assignments_without_clobbering_benign_keys(tmp_path):
    row = resolved_launch(
        argv=["python", "train.py", "MY_WEBHOOK=https://hooks.internal/abc",
              "db.password=plainpass", "ENDPOINT=https://user:pw@example.com/v1",
              "sort_key=item_id"],
        cwd=tmp_path, env={}, config_files=[], data_slice={},
    )
    assert row["argv"] == [
        "python", "train.py", "MY_WEBHOOK=***", "db.password=***",
        "ENDPOINT=***", "sort_key=item_id",
    ]
