import hashlib

import pytest

from looplab.harness.report_delivery import Page, PublicationOutbox, Readback


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Adapter:
    def __init__(self):
        self.pages = {str(i): Readback(1, b"old") for i in range(4)}
        self.puts = []
        self.uploads = []
        self.fail_page = None
        self.lost_reply = None
        self.unknown_size = True
        self.files = {}

    def read_page(self, destination_id):
        if self.fail_page == destination_id:
            raise TimeoutError("read interrupted")
        return self.pages[destination_id]

    def put_page(self, destination_id, base_version, body):
        assert self.pages[destination_id].version == base_version
        self.puts.append(destination_id)
        self.pages[destination_id] = Readback(base_version + 1, body)
        if self.lost_reply == destination_id:
            raise TimeoutError("PUT committed but reply lost")

    def read_attachment(self, destination_id, name):
        raw = self.files.get((destination_id, name))
        return None if raw is None else (None if self.unknown_size else len(raw), sha(raw))

    def put_attachment(self, destination_id, name, body, *, idempotency_key):
        self.uploads.append(idempotency_key)
        self.files[destination_id, name] = body


def test_resume_lost_response_foreign_edit_and_unverified_attachment(tmp_path):
    adapter = Adapter()
    clock = [1000]
    pages = [Page(f"slot{i}", str(i), 1, f"desired{i}".encode(),
                  {"figure": b"binary"} if i == 3 else {}) for i in range(4)]
    args = dict(fact_manifest_sha256="a" * 64, gate_ready_at=1000, adapter=adapter)

    def resume(**kwargs):
        return PublicationOutbox(tmp_path, clock=lambda: clock[0]).deliver(pages, **args, **kwargs)

    adapter.fail_page = "1"
    partial = resume()
    assert partial["status"] == "PARTIAL_RECOVERY_REQUIRED"
    assert adapter.puts == ["0"]
    assert partial["pages"][0]["published_version"] == 2

    adapter.fail_page = None
    adapter.lost_reply = "1"
    assert resume()["status"] == "PARTIAL_RECOVERY_REQUIRED"
    assert adapter.puts == ["0", "1"]

    adapter.pages["2"] = Readback(2, b"foreign edit")
    partial = resume()
    assert partial["pages"][1]["status"] == "VERIFIED"
    assert partial["pages"][2]["error"] == "page_version_conflict"
    assert adapter.puts == ["0", "1"]
    assert adapter.pages["2"].body == b"foreign edit"

    clock[0] = 1900
    partial = resume(rebases={"slot2": (2, sha(b"foreign edit"))})
    assert not partial["sla_breached"]
    assert partial["pages"][3]["error"] == "attachment_readback_unverified"
    assert adapter.puts == ["0", "1", "2", "3"]
    assert len(adapter.uploads) == 1

    clock[0] = 1901
    adapter.unknown_size = False
    complete = resume()
    assert complete["status"] == "VERIFIED"
    assert complete["sla_breached"]
    assert complete["pages"][2]["base_version"] == 2
    assert complete["pages"][2]["published_version"] == 3
    assert complete["pages"][3]["attachments"]["figure"] == {"size": 6, "sha256": sha(b"binary")}
    assert resume() == complete
    assert adapter.puts == ["0", "1", "2", "3"]
    assert len(adapter.uploads) == 1


def test_changed_intent_for_same_key_is_refused(tmp_path):
    adapter = Adapter()
    outbox = PublicationOutbox(tmp_path, clock=lambda: 10)
    args = dict(fact_manifest_sha256="a" * 64, gate_ready_at=10, adapter=adapter)
    page = Page("slot", "0", 1, b"desired")
    assert outbox.deliver([page], **args)["status"] == "VERIFIED"
    with pytest.raises(ValueError, match="intent changed"):
        outbox.deliver([Page("slot", "0", 1, b"changed")], **args)
    assert adapter.puts == ["0"]


def test_editor_conflict_after_page_readback_can_be_rebased(tmp_path):
    adapter = Adapter()
    clock = [10]
    outbox = PublicationOutbox(tmp_path, clock=lambda: clock[0])
    args = dict(fact_manifest_sha256="a" * 64, gate_ready_at=10, adapter=adapter)
    page = Page("slot", "0", 1, b"desired", {"chart": b"data"})
    partial = outbox.deliver([page], **args)
    assert partial["pages"][0]["published_version"] == 2

    adapter.pages["0"] = Readback(3, b"editor")
    adapter.unknown_size = False
    assert outbox.deliver([page], **args)["pages"][0]["error"] == "page_version_conflict"
    assert adapter.puts == ["0"]
    result = outbox.deliver([page], **args, rebases={"slot": (3, sha(b"editor"))})
    assert result["status"] == "VERIFIED"
    assert result["pages"][0]["published_version"] == 4
    assert len(adapter.uploads) == 1


def test_foreign_edit_during_attachment_upload_fails_final_page_readback(tmp_path):
    class RacingAdapter(Adapter):
        def put_attachment(self, destination_id, name, body, *, idempotency_key):
            super().put_attachment(destination_id, name, body,
                                   idempotency_key=idempotency_key)
            current = self.pages[destination_id]
            self.pages[destination_id] = Readback(current.version + 1, b"foreign edit")

    adapter = RacingAdapter()
    adapter.unknown_size = False
    outbox = PublicationOutbox(tmp_path, clock=lambda: 10)
    page = Page("slot", "0", 1, b"desired", {"chart": b"data"})
    args = dict(fact_manifest_sha256="a" * 64, gate_ready_at=10, adapter=adapter)
    result = outbox.deliver([page], **args)
    assert result["status"] == "PARTIAL_RECOVERY_REQUIRED"
    assert result["pages"][0]["error"] == "page_readback_mismatch"
    assert result["pages"][0]["status"] == "PARTIAL_RECOVERY_REQUIRED"
    assert adapter.pages["0"].body == b"foreign edit"
    assert adapter.puts == ["0"]
