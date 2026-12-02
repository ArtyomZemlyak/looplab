"""Offline coverage for projected prose and evidence-bound external summaries."""
from __future__ import annotations

import json

import pytest

from looplab.core.display_prose import normalize_prose
from looplab.events.eventstore import EventStore
from looplab.events.replay import fold
from looplab.harness.campaign_report import report_path
from tests.factories import command_terminal, http_run_generation, post_command
from tests.test_report_history_figures import AGENT, OWNER, _client


@pytest.mark.parametrize(("raw", "expected"), [
    ("Проверили`metric_name`на `node_12`.Дальше повторим.",
     "Проверили `metric_name` на `node_12`. Дальше повторим."),
    ("Сошлось.Затем сверили`node_12`и базу.", "Сошлось. Затем сверили `node_12` и базу."),
    ("It worked.Next, review `x=1.2e-05`.", "It worked. Next, review `x=1.2e-05`."),
    ("Run ``code `node_12` and 0.125``again.", "Run ``code `node_12` and 0.125`` again."),
    ("Use`node_12`config.yaml at v1.2.3.", "Use `node_12`config.yaml at v1.2.3."),
    (r"See C:\models\Train.py src/Train.py metric_name node_12 deadbeef 0.123 pkg.Parser.",
     r"See C:\models\Train.py src/Train.py metric_name node_12 deadbeef 0.123 pkg.Parser."),
    ("https://host/Сошлось.Дальше [ссылка](https://host/Путь.Файл) `a.b`",
     "https://host/Сошлось.Дальше [ссылка](https://host/Путь.Файл) `a.b`"),
    ("  ~~~python\nСошлось.Затем`node_12`\n  ~~~\nСошлось.Затем работаем.",
     "  ~~~python\nСошлось.Затем`node_12`\n  ~~~\nСошлось. Затем работаем."),
    ("> ```\n> Сошлось.Затем`node_12`\n> ```", "> ```\n> Сошлось.Затем`node_12`\n> ```"),
    ("    Сошлось.Затем`node_12`", "    Сошлось.Затем`node_12`"),
    ("Broken`code.Сохраняем", "Broken`code.Сохраняем"),
    ("Код`первая строка\nСошлось.Затем`сверим.", "Код `первая строка\nСошлось.Затем` сверим."),
])
def test_whitespace_projection_is_conservative_and_idempotent(raw, expected):
    assert normalize_prose(raw) == expected
    assert normalize_prose(expected) == expected
    assert "".join(raw.split()) == "".join(expected.split())


def _read(client, path, *, headers=OWNER, **params):
    response = client.get(path, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _evaluated(store, node_id, score, *, extra=None, parents=None):
    store.append("node_created", {"node_id": node_id, "operator": "draft",
                                  "parent_ids": parents or [], "idea": {"operator": "draft"}})
    store.append("node_evaluated", {"node_id": node_id, "metric": score,
                                    "extra_metrics": extra or {}})


def _publish(client, content, key):
    response = post_command(client, "report_generated", {"content": content}, key=key, headers=AGENT)
    assert response.status_code == 200, response.text
    record = command_terminal(client, response.json(), headers=AGENT)
    assert record["status"] == "succeeded", record
    return record["event_seq"]


def test_result_notice_uses_display_prose_and_preserves_receipt_and_journals(tmp_path, monkeypatch):
    client, rd = _client(tmp_path, monkeypatch)
    store = EventStore(rd / "events.jsonl")
    _evaluated(store, 0, 0.0)
    generation = http_run_generation(client, "demo", headers=OWNER)
    path = "/api/runs/demo/result-notices"
    previous = _read(client, path, headers=AGENT, expected_generation=generation)["items"][0]
    raw = "Измерили`metric_name`на `node_12`.Затем сверим."
    body = {"expected_generation": generation, "receipt_id": previous["id"],
            "evidence_token": previous["evidence_token"], "action_id": "readability", "summary": raw}
    before = store.path.read_bytes()
    published = client.post(path, headers=AGENT, json=body)
    assert published.status_code == 200, published.text
    ledger = rd / "result_commentary.jsonl"
    saved = ledger.read_bytes()
    row = _read(client, path, headers=AGENT, expected_generation=generation)["items"][0]
    assert (row["id"], row["evidence_token"], row["score"]) == (
        previous["id"], previous["evidence_token"], 0.0)
    assert row["commentary"] == "Измерили `metric_name` на `node_12`. Затем сверим."
    assert row["raw_text"] == raw and row["display_normalized"] is True
    assert row["commentary_source"] == "external"
    assert json.loads(saved)["summary"] == raw
    again = client.post(path, headers=AGENT, json=body)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert ledger.read_bytes() == saved and store.path.read_bytes() == before


def test_run_cards_pin_values_and_keep_older_overview_visible(tmp_path, monkeypatch):
    client, rd = _client(tmp_path, monkeypatch)
    store = EventStore(rd / "events.jsonl")
    _evaluated(store, 0, 2.0, extra={"metric_name": 1.0, "score_3": 9.0})
    _evaluated(store, 1, 0.0, extra={"metric_name": 3.0, "score_3": 8.0, "score_5": 100.0})
    raw = "Победил`node_12`.Дальше сверим."
    figure = "b" * 64
    seq = _publish(client, {
        "headline": raw,
        "body_markdown": "Сверили`metric_name`и базу.",
        "key_metrics": {"nodes": [0, 1], "baseline_node_id": 0, "metrics": [
            "metric_name", {"key": "objective", "role": "primary"}, "missing", "score_3", "score_5"]},
        "caveats": ["Одна выборка"], "next_directions": ["Сверить устойчивость"],
        "campaign_overview": {"summary": "Проверили`node_12`в кампании",
                              "recommendation_limits": "Один тест",
                              "recommendation": "Проверить второй тест"},
    }, "finish:report")
    # The figure attachment intake requires real uploaded bytes; a sanitized legacy event can
    # already carry an attachment reference, so exercise its historical read in a separate version.
    attached = store.append("report_generated", {
        "trigger": "external", "at_node": 2, "content": {
            "headline": "Stored figure", "figures": [{"figure_id": figure, "mime": "image/png",
                                                      "caption": "Curve"}],
        },
    })
    generation = http_run_generation(client, "demo", headers=OWNER)
    historic = _read(client, "/api/runs/demo/state", seq=seq)["state"]
    before = store.path.read_bytes()
    current = historic["report_summary"]
    assert current["freshness"]["status"] == "current" and current["stale"] is False
    assert current["headline"] == "Победил `node_12`. Дальше сверим."
    assert current["raw_text"]["headline"] == raw
    assert [row["key"] for row in current["metrics"]] == ["objective", "metric_name", "missing", "score_3"]
    objective, metric, absent, _ = current["metrics"]
    assert (objective["value"], objective["baseline_value"], objective["delta"]) == (0.0, 2.0, -2.0)
    assert (metric["node_id"], metric["attempt"], metric["basis"], metric["delta"]) == (1, 0, "declared_baseline", 2)
    assert absent["value"] is None and absent["delta"] is None
    version_path = f"/api/runs/demo/report/versions/{seq}"
    version = _read(client, version_path)
    assert version["content"]["headline"] == raw and version["report_summary"]["stale"]
    assert version["display_content"]["body_markdown"] == "Сверили `metric_name` и базу."
    overview = version["campaign_overview_summary"]
    assert overview["freshness"]["status"] == "current" and overview["limitations"] == ["Один тест"]
    assert overview["next_steps"] == ["Проверить второй тест"]
    map_view = _read(client, "/api/runs/demo/research-map", expected_generation=generation)
    assert map_view["campaign_overview"]["report_summary"] == overview
    latest = _read(client, f"/api/runs/demo/report/versions/{attached.seq}")["report_summary"]
    assert latest["artifacts"][0]["href"] == f"/api/runs/demo/report-figures/{figure}"
    export = _read(client, "/api/runs/demo/research-export", expected_generation=generation, report_seq=seq)
    assert "metric_name = 3" in export["markdown"] and "missing = not measured" in export["markdown"]
    assert "Проверили `node_12` в кампании" in export["markdown"]
    assert export["reports"][0]["content_sha256"] == version["digest"]
    assert store.path.read_bytes() == before
    assert fold(store.read_all()).report["published_seq"] == attached.seq

    store.append("extra_metrics_imported", {"node_id": 1, "extra_metrics": {"missing": 0.1}})
    updated = _read(client, version_path)["report_summary"]
    assert any(reason["code"] == "measurement_changed" for reason in updated["freshness"]["reasons"])
    assert updated["metrics"] == current["metrics"]
    store.append("node_reset", {"node_id": 1})
    store.append("node_evaluated", {"node_id": 1, "generation": 1, "metric": 9})
    store.append("run_finished", {"reason": "external campaign complete"})
    after = _read(client, version_path)["report_summary"]
    assert after["freshness"]["run_status"] == "finished"
    assert {"newer_terminal", "attempt_changed"} <= {row["code"] for row in after["freshness"]["reasons"]}
    assert after["metrics"] == current["metrics"]
    store.append("evidence_invalidated", {"subject": "node:1:0", "reason": "withdrawn"})
    revoked = _read(client, version_path)["report_summary"]
    assert revoked["stale"] and "withdrawn_evidence" in revoked["limitation_codes"]
    assert all(row["value"] is None and row["delta"] is None for row in revoked["metrics"])


def test_campaign_narrative_has_structured_author_fields_and_freshness(tmp_path, monkeypatch):
    client, rd = _client(tmp_path, monkeypatch)
    store = EventStore(rd / "events.jsonl")
    generation = http_run_generation(client, "demo", headers=OWNER)
    supertask = client.post("/api/supertasks", headers=AGENT, json={"name": "CPU campaign"}).json()
    assigned = client.post("/api/runs/demo/supertask", headers=AGENT, json={
        "supertask_id": supertask["id"], "expected_supertask_id": None, "expected_generation": generation,
    })
    assert assigned.status_code == 200, assigned.text
    path = f"/api/supertasks/{supertask['id']}/campaign"
    body = {"action_id": "n1", "expected_revision": 0,
            "title": "Проверили`node_12`в кампании", "body_markdown": "Сверили`metric_name`ещё раз.",
            "limitations": ["Один тест"], "next_steps": ["Повторить на другой выборке"]}
    first = client.post(path + "/narrative", headers=AGENT, json=body)
    assert first.status_code == 200, first.text
    journal = report_path(tmp_path, supertask["id"])
    before = journal.read_bytes()
    report = _read(client, path)
    summary = report["report_summary"]
    assert summary["headline"] == "Проверили `node_12` в кампании"
    assert summary["freshness"]["status"] == "current" and summary["metrics"] == []
    assert summary["limitations"] == body["limitations"] and summary["next_steps"] == body["next_steps"]
    assert summary["raw_text"]["title"] == body["title"]
    assert report["narrative"]["raw_text"]["body_markdown"] == body["body_markdown"]
    assert "Повторить на другой выборке" in report["summary_markdown"]
    replay = client.post(path + "/narrative", headers=AGENT, json=body)
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert journal.read_bytes() == before
    _evaluated(store, 0, 1.0)
    stale = _read(client, path)["report_summary"]
    assert stale["stale"] and stale["freshness"]["reasons"] == [{"code": "newer_campaign_evidence"}]
