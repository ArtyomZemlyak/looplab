"""Confluence Cloud Publisher using its versioned page API and a scoped outbox."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from email.message import Message
from hashlib import sha256
import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from typing import Any, BinaryIO, Protocol

from looplab.adapters.delivery.outbox_publisher import (
    PublicationDraft, PublicationJob, PublicationOutbox, PublicationPhase, PublicationPreview, PublicationStatus,
)
from looplab.protocol.dto import (
    ActionKey, ApprovedPublication, ArtifactRef, AuthorityEvent, PublicationReceipt, PublicationTarget, ReadbackReceipt,
    canonical_json,
)
from looplab.protocol.errors import ErrorCode, ProtocolError


def publication_action_marker(key: ActionKey) -> str:
    """Deterministic causal idempotency stamp attached to remote Confluence writes."""
    return "LoopLab publication " + sha256(key.action_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Page:
    page_id: str
    space: str
    title: str
    version: str
    storage: str | None = None
    parent_id: str | None = None
    action_marker: str | None = None

    @property
    def digest(self) -> str:
        return "" if self.storage is None else sha256(self.storage.encode("utf-8")).hexdigest()


class ConfluencePages(Protocol):
    def get(self, page_id: str) -> Page | None: ...
    def find(self, space: str, title: str) -> Page | None: ...
    def write(self, preview: PublicationPreview, storage: str, base_version: str | None, key: ActionKey) -> Page: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: BinaryIO, code: int, msg: str, headers: Message, newurl: str,
    ) -> None:
        return None


def _next_version(base_version: str | None) -> int:
    """Return one for a new page or increment an existing positive version."""
    if base_version is None:
        return 1
    try:
        version = int(base_version)
        if version < 1:
            raise ValueError("Invalid base version")
    except ValueError:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Confluence versions must be positive integers") from None
    return version + 1


class ConfluenceREST:
    """Confluence Cloud REST v2. PublicationPreview.space is the immutable space ID."""

    def __init__(self, base_url: str, authorization: str, *, timeout_s: float = 15) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("Use a Confluence HTTPS site URL without credentials")
        self.base_url = base_url.rstrip("/").removesuffix("/wiki") + "/wiki/api/v2"
        self.authorization = authorization
        self.timeout_s = timeout_s
        self.opener = build_opener(_NoRedirect())

    def _request(self, method: str, path: str, body: Mapping | None = None) -> dict[str, Any] | None:
        request = Request(self.base_url + path, data=canonical_json(body) if body is not None else None,
                          headers={"Authorization": self.authorization, "Content-Type": "application/json",
                                   "Accept": "application/json"}, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout_s) as response:
                data = json.load(response)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            return data
        except HTTPError as error:
            code = error.code
            error.close()
            if code == 404 and method == "GET":
                return None
            if code in {409, 412}:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "The Confluence page version changed") from None
            if code in {401, 403}:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Confluence denied this page operation") from None
            if code >= 500 or code in {408, 429}:
                raise OSError("Confluence is temporarily unavailable") from None
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Confluence refused the page operation") from None
        except (URLError, ValueError, RecursionError):
            raise OSError("The Confluence response could not be confirmed") from None

    @staticmethod
    def _page(data: object) -> Page:
        try:
            if not isinstance(data, Mapping):
                raise ValueError("Expected a page object")
            page_id, space, title = data["id"], data["spaceId"], data["title"]
            version_obj = data["version"]
            version = version_obj["number"]
            message = version_obj.get("message") if isinstance(version_obj, Mapping) else None
            parent = data.get("parentId")
            storage = data.get("body", {}).get("storage", {}).get("value")
            if (not all(type(value) in {str, int} and value for value in (page_id, space))
                or not isinstance(title, str) or not title or type(version) is not int or version < 1
                or storage is not None and not isinstance(storage, str)
                or message is not None and not isinstance(message, str)
                or parent is not None and (type(parent) not in {str, int} or not parent)):
                raise ValueError("Invalid page data")
            marker = message if isinstance(message, str) and message else None
            return Page(str(page_id), str(space), title, str(version), storage,
                        str(parent) if parent is not None else None, marker)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise OSError("The Confluence page response was incomplete") from None

    def _read_action_property(self, page_id: str) -> str | None:
        query = urlencode({"key": "looplab-publication", "limit": 2})
        data = self._request("GET", f"/pages/{quote(page_id, safe='')}/properties?" + query)
        if data is None:
            return None
        results = data.get("results")
        if not isinstance(results, list) or not results:
            return None
        first = results[0]
        value = first.get("value") if isinstance(first, Mapping) else None
        return value if isinstance(value, str) and value else None

    def get(self, page_id: str) -> Page | None:
        data = self._request("GET", f"/pages/{quote(page_id, safe='')}?body-format=storage")
        if data is None:
            return None
        page = self._page(data)
        if page.action_marker is None:
            prop = self._read_action_property(page.page_id)
            if prop is not None:
                page = replace(page, action_marker=prop)
        return page

    def find(self, space: str, title: str) -> Page | None:
        query = urlencode({"space-id": space, "title": title, "status": "current", "limit": 2})
        data = self._request("GET", "/pages?" + query)
        if data is None or not isinstance(data.get("results"), list) or not isinstance(data.get("_links", {}), Mapping):
            raise OSError("Confluence did not confirm the pages in this space")
        pages = [self._page(row) for row in data["results"]]
        matches = [row for row in pages if (row.space, row.title) == (space, title)]
        if len(matches) > 1 or data.get("_links", {}).get("next"):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Confluence returned an ambiguous page title")
        return matches[0] if matches else None

    def write(self, preview: PublicationPreview, storage: str, base_version: str | None, key: ActionKey) -> Page:
        marker = publication_action_marker(key)
        body: dict[str, object] = {"spaceId": preview.space, "title": preview.title, "status": "current",
                                   "body": {"representation": "storage", "value": storage}}
        if preview.expected_parent_id is not None:
            body["parentId"] = preview.expected_parent_id
        if preview.page_id is None:
            data = self._request("POST", "/pages", body)
            created = self._page(data)
            self._request(
                "POST", f"/pages/{quote(created.page_id, safe='')}/properties",
                {"key": "looplab-publication", "value": marker},
            )
            return replace(created, action_marker=marker)
        if base_version is None:
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, "Updating an existing Confluence page requires its base version",
            )
        body.update(id=preview.page_id, version={
            "number": _next_version(base_version),
            "message": marker,
        })
        data = self._request("PUT", f"/pages/{quote(preview.page_id, safe='')}", body)
        return replace(self._page(data), action_marker=marker)


class ConfluenceDataCenterREST(ConfluenceREST):
    """Data Center REST v1 with version fences and mandatory live readback."""

    def __init__(self, base_url: str, authorization: str, *, timeout_s: float = 15) -> None:
        from math import isfinite

        super().__init__(base_url, authorization, timeout_s=timeout_s)
        parsed = urlsplit(base_url)
        if (parsed.password is not None or not authorization or "\n" in authorization
            or "\r" in authorization or not isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("Invalid Confluence connection settings")
        self.site = base_url.rstrip("/").removesuffix("/rest/api")
        self.base_url = self.site + "/rest/api"

    @staticmethod
    def _dc_page(data: object) -> Page:
        try:
            if not isinstance(data, Mapping):
                raise ValueError
            ancestors = data.get("ancestors", [])
            if not isinstance(ancestors, list):
                raise ValueError
            value = {
                "id": data["id"], "spaceId": data["space"]["key"], "title": data["title"],
                "version": data["version"], "body": data.get("body", {}),
                "parentId": ancestors[-1]["id"] if ancestors else None,
            }
            return ConfluenceREST._page(value)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise OSError("Incomplete Data Center page response") from None

    def _dc_marker(self, page: Page) -> Page:
        if page.action_marker is not None or page.version != "1":
            return page
        path = "/content/" + quote(page.page_id, safe="") + "/property/looplab-publication"
        result = self._request("GET", path)
        if result is None:
            return page
        value = result.get("value")
        if not isinstance(value, str) or not value:
            raise OSError("Invalid publication property readback")
        return replace(page, action_marker=value)

    def get(self, page_id: str) -> Page | None:
        query = urlencode({"expand": "body.storage,version,space,ancestors"})
        row = self._request("GET", "/content/" + quote(page_id, safe="") + "?" + query)
        if row is None:
            return None
        page = self._dc_page(row)
        if page.page_id != page_id:
            raise OSError("Page identity changed during readback")
        return self._dc_marker(page)

    def find(self, space: str, title: str) -> Page | None:
        query = urlencode({
            "spaceKey": space, "title": title, "type": "page", "status": "current",
            "limit": 2, "expand": "body.storage,version,space,ancestors",
        })
        result = self._request("GET", "/content?" + query)
        if not isinstance(result, Mapping) or not isinstance(result.get("results"), list):
            raise OSError("Page lookup was not confirmed")
        rows = [self._dc_page(row) for row in result["results"]]
        links = result.get("_links", {})
        if (not isinstance(links, Mapping) or links.get("next") or len(rows) > 1
            or any((row.space, row.title) != (space, title) for row in rows)):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Ambiguous page lookup")
        return self._dc_marker(rows[0]) if rows else None

    def write(self, preview: PublicationPreview, storage: str,
              base_version: str | None, key: ActionKey) -> Page:
        if (preview.page_id is None) != (base_version is None):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Page ID and base version must agree")
        marker = publication_action_marker(key)
        expected = str(_next_version(base_version))
        digest = sha256(storage.encode("utf-8")).hexdigest()

        def read() -> Page | None:
            return self.get(preview.page_id) if preview.page_id is not None else self.find(
                preview.space, preview.title,
            )

        def matches(page: Page | None) -> bool:
            return (page is not None and page.space == preview.space and page.title == preview.title
                    and (preview.page_id is None or preview.page_id == page.page_id)
                    and (preview.expected_parent_id is None or preview.expected_parent_id == page.parent_id)
                    and page.version == expected and page.digest == digest and page.action_marker == marker)

        current = read()
        if matches(current):
            return current
        if preview.page_id is None:
            if current is not None:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Page title is already occupied")
        elif (current is None or current.version != base_version or current.space != preview.space
              or current.title != preview.title
              or preview.expected_parent_id is not None and current.parent_id != preview.expected_parent_id):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Page differs from the approved base")
        body = {
            "type": "page", "title": preview.title, "space": {"key": preview.space},
            "body": {"storage": {"value": storage, "representation": "storage"}},
            "version": {"number": int(expected), "message": marker},
        }
        if preview.expected_parent_id is not None:
            body["ancestors"] = [{"id": preview.expected_parent_id}]
        path = "/content"
        method = "POST"
        if preview.page_id is not None:
            method = "PUT"
            path += "/" + quote(preview.page_id, safe="")
            body["id"] = preview.page_id
        response = None
        # The write may have committed. A second mutation is never issued here.
        with suppress(OSError, TimeoutError):
            response = self._request(method, path, body)
        if preview.page_id is None and isinstance(response, Mapping) and response.get("id"):
            created_id = str(response["id"])
            page = self.get(created_id)
            if (page is not None and page.action_marker is None and page.page_id == created_id
                    and page.version == "1" and page.space == preview.space and page.title == preview.title
                    and page.digest == digest
                    and (preview.expected_parent_id is None or page.parent_id == preview.expected_parent_id)):
                property_path = "/content/" + quote(created_id, safe="") + "/property"
                with suppress(OSError):
                    self._request("POST", property_path, {"key": "looplab-publication", "value": marker})
                page = self.get(created_id)
        else:
            page = read()
        if not matches(page):
            if page is not None and page.version == expected:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Page readback differs from approved content")
            raise OSError("Publication is unconfirmed. Reconcile before another write")
        return page

    def _attachment(self, page_id: str, filename: str) -> Mapping | None:
        query = urlencode({"filename": filename, "limit": 2, "expand": "version,extensions"})
        path = "/content/" + quote(page_id, safe="") + "/child/attachment?" + query
        response = self._request("GET", path)
        if not isinstance(response, Mapping) or not isinstance(response.get("results"), list):
            raise OSError("Attachment lookup was not confirmed")
        rows = response["results"]
        links = response.get("_links", {})
        if (not isinstance(links, Mapping) or links.get("next") or len(rows) > 1
            or any(not isinstance(row, Mapping) or row.get("title") != filename for row in rows)):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Ambiguous attachment lookup")
        return rows[0] if rows else None

    def _download_url(self, row: Mapping, page_id: str, filename: str) -> str:
        links = row.get("_links")
        raw = links.get("download") if isinstance(links, Mapping) else None
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise ValueError("A validated attachment download URL is required")
        if raw.startswith("//") or "\\" in raw or any(ord(char) < 32 for char in raw):
            raise ValueError("Unsafe attachment download URL")
        site = urlsplit(self.site)
        parsed = urlsplit(raw)
        if parsed.fragment or parsed.username is not None or parsed.password is not None:
            raise ValueError("Invalid attachment URL authority")
        if parsed.scheme or parsed.netloc:
            if (parsed.scheme.lower(), parsed.hostname, parsed.port or 443) != (
                site.scheme.lower(), site.hostname, site.port or 443,
            ):
                raise ValueError("Cross-origin attachment download refused")
            path = parsed.path
        else:
            path = "/" + parsed.path.lstrip("/")
            context = site.path.rstrip("/")
            if context and not path.startswith(context + "/"):
                path = context + path
        context = site.path.rstrip("/")
        decoded = unquote(path, errors="strict")
        if ("\\" in decoded or any(ord(char) < 32 for char in decoded)
                or any(part in {".", ".."} for part in decoded.split("/"))):
            raise ValueError("Unsafe attachment download path")
        expected = context + "/download/attachments/" + page_id + "/" + filename
        if decoded != expected:
            raise ValueError("Attachment URL does not identify the expected page and filename")
        return site._replace(path=path, query=parsed.query, fragment="").geturl()

    def _attachment_digest(
        self, page_id: str, filename: str, expected_size: int, row: Mapping,
    ) -> str | None:
        url = self._download_url(row, page_id, filename)
        request = Request(url, headers={"Authorization": self.authorization}, method="GET")
        digest = sha256()
        size = 0
        try:
            with self.opener.open(request, timeout=self.timeout_s) as stream:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > expected_size:
                        return None
                    digest.update(chunk)
        except (OSError, URLError, HTTPError):
            raise OSError("Attachment download could not be verified") from None
        return digest.hexdigest() if size == expected_size else None

    def _upload(self, path: str, filename: str, data: bytes) -> None:
        from uuid import uuid4

        boundary = "looplab-" + uuid4().hex
        header = (
            "--" + boundary + "\r\n"
            'Content-Disposition: form-data; name="file"; filename="' + filename + '"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        body = header + data + ("\r\n--" + boundary + "--\r\n").encode("ascii")
        request = Request(self.base_url + path, data=body, method="POST", headers={
            "Authorization": self.authorization, "X-Atlassian-Token": "no-check",
            "Content-Type": "multipart/form-data; boundary=" + boundary, "Accept": "application/json",
        })
        try:
            with self.opener.open(request, timeout=self.timeout_s) as stream:
                stream.read(65536)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if code in {401, 403}:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Attachment upload denied") from None
            if code < 500 and code not in {408, 429}:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Attachment upload refused") from None
            raise OSError("Attachment upload unconfirmed") from None
        except (OSError, URLError, ValueError):
            raise OSError("Attachment upload unconfirmed") from None

    def upload_attachment(self, page_id: str, filename: str, data: bytes) -> dict:
        if (not isinstance(data, bytes) or not page_id or not filename or filename in {".", ".."}
            or any(character in filename for character in ('/', '\\', '"', '\r', '\n', '\0'))):
            raise ValueError("Invalid attachment")
        digest = sha256(data).hexdigest()

        def verify(row: Mapping | None) -> dict[str, object] | None:
            if row is None:
                return None
            if not row.get("id"):
                raise OSError("Attachment identity is missing")
            actual = self._attachment_digest(page_id, filename, len(data), row)
            if actual != digest:
                return None
            return {"id": row["id"], "filename": filename, "size_bytes": len(data),
                    "sha256": digest, "verified": True}

        previous = self._attachment(page_id, filename)
        verified = verify(previous)
        if verified is not None:
            return verified
        path = "/content/" + quote(page_id, safe="") + "/child/attachment"
        if previous is not None:
            path += "/" + quote(str(previous["id"]), safe="") + "/data"
        with suppress(OSError):
            self._upload(path, filename, data)
        current = self._attachment(page_id, filename)
        if previous is not None and current is not None and str(previous["id"]) != str(current.get("id")):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Attachment identity changed")
        result = verify(current)
        if result is None:
            raise OSError("Attachment write is unconfirmed. Reconcile before another upload")
        return result

    def verify_attachment(self, page_id: str, filename: str, expected_sha256: str, expected_size: int | None = None) -> bool:
        """Read back an attachment from Confluence Data Center and verify its SHA-256 digest."""
        row = self._attachment(page_id, filename)
        if row is None or not row.get("id"):
            return False
        size = expected_size
        if size is None:
            ext = row.get("extensions") if isinstance(row.get("extensions"), Mapping) else {}
            raw_size = ext.get("fileSize")
            if type(raw_size) is int and raw_size >= 0:
                size = raw_size
            else:
                return False
        actual = self._attachment_digest(page_id, filename, size, row)
        return actual == expected_sha256.lower()


class ConfluenceSchedule:
    """Create approval-only page drafts from an ordered, scoped authority event feed."""

    def __init__(
        self, outbox: PublicationOutbox, *, schedule_id: str, namespace_id: str,
        render: Callable[[PublicationPhase, AuthorityEvent], Sequence[PublicationDraft]],
        every_nodes: int | None = None, connector_id: str = "confluence",
    ) -> None:
        if not schedule_id or not namespace_id or not connector_id:
            raise ValueError("A publication schedule needs an ID, namespace, and connector")
        if every_nodes is not None and (type(every_nodes) is not int or every_nodes < 1):
            raise ValueError("Publication cadence requires a positive node count")
        self.outbox = outbox
        self.schedule_id = schedule_id
        self.namespace_id = namespace_id
        self.render = render
        self.every_nodes = every_nodes
        self.connector_id = connector_id

    def record(self, event: AuthorityEvent) -> tuple[PublicationJob, ...]:
        if event.namespace_id != self.namespace_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication event is outside this connector scope")

        def render(phase: PublicationPhase, source: AuthorityEvent) -> tuple[PublicationDraft, ...]:
            drafts = tuple(self.render(phase, source))
            if any(row.target.connector_id != self.connector_id for row in drafts):
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication draft is outside this connector scope")
            return drafts

        return self.outbox.schedule_event(self.schedule_id, event, every_nodes=self.every_nodes, render=render)


class ConfluencePublisher:
    def __init__(
        self, outbox: PublicationOutbox, remote: ConfluencePages,
        read_blob: Callable[[ArtifactRef, str], bytes], *, connector_id: str = "confluence",
        namespace_id: str,
    ) -> None:
        self.outbox = outbox
        self.remote = remote
        self.read_blob = read_blob
        self.connector_id = connector_id
        self.namespace_id = namespace_id

    def _scope(self, target: PublicationTarget) -> None:
        if (target.connector_id, target.namespace_id) != (self.connector_id, self.namespace_id):
            raise ProtocolError(
                ErrorCode.FORBIDDEN_CAPABILITY, "Publication destination is outside this connector scope",
            )

    @staticmethod
    def _parent_matches(page: Page, preview: PublicationPreview) -> bool:
        return preview.expected_parent_id is None or page.parent_id == preview.expected_parent_id

    def _current(self, preview: PublicationPreview) -> Page | None:
        if preview.page_id:
            return self.remote.get(preview.page_id)
        match = self.remote.find(preview.space, preview.title)
        if match is None:
            return None
        page = self.remote.get(match.page_id)
        if page is None:
            raise OSError("Confluence lookup changed during readback")
        return page

    def reconcile_publication(self, job: PublicationJob) -> PublicationReceipt | None:
        """Resolve a lost write response by comparing the live page and causal action stamp."""
        plan = job.plan()
        self._scope(plan.target)
        preview = job.draft.preview
        page = self._current(preview)
        if page is None:
            return None
        if (page.space, page.title) != (preview.space, preview.title) or not self._parent_matches(page, preview) or (
            preview.page_id is not None and page.page_id != preview.page_id
        ):
            raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "The Confluence page or direct parent differs")
        if page.version == plan.base_version:
            return None
        if (page.version, page.digest) != (str(_next_version(plan.base_version)), plan.content_ref.sha256):
            raise ProtocolError(
                ErrorCode.PROTOCOL_REV_CONFLICT, "Live Confluence page differs from the approved result",
            )
        expected_marker = publication_action_marker(job.key)
        if page.action_marker is not None and page.action_marker != expected_marker:
            raise ProtocolError(
                ErrorCode.PROTOCOL_REV_CONFLICT, "Live Confluence page belongs to a different publication action",
            )
        if not self.outbox.has_write_intent(self.namespace_id, job.key):
            if preview.page_id is None:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "A page already occupies this destination")
            return None
        if page.action_marker != expected_marker:
            return None
        return PublicationReceipt(PublicationTarget(self.connector_id, page.page_id, self.namespace_id),
                                  page.version, page.digest)

    def _prepare_attachments(
        self, attachments: Sequence[Mapping[str, object]], namespace_id: str,
    ) -> list[tuple[str, str, bytes]]:
        prepared: list[tuple[str, str, bytes]] = []
        seen: set[str] = set()
        for item in attachments:
            if not isinstance(item, Mapping):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Each publication attachment must be a mapping")
            filename = item.get("filename")
            if (
                not isinstance(filename, str) or not filename or filename in {".", ".."}
                or any(ch in filename for ch in ("/", "\\", '"', "\r", "\n", "\0"))
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Invalid attachment filename {filename!r}")
            if filename in seen:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Duplicate attachment filename {filename!r}")
            seen.add(filename)
            art_sha = str(item.get("artifact_ref") or item.get("sha256") or "").strip().lower()
            expected_sha = str(item.get("sha256") or art_sha).strip().lower()
            if not art_sha or art_sha != expected_sha:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attachment {filename!r} lacks a valid SHA-256 reference")
            try:
                data = self.read_blob(ArtifactRef(art_sha), namespace_id)
            except (OSError, KeyError, ValueError, ProtocolError) as exc:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Attachment {filename!r} is unavailable") from exc
            if sha256(data).hexdigest() != expected_sha:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, f"Attachment {filename!r} failed SHA-256 verification",
                )
            prepared.append((filename, expected_sha, data))
        return prepared

    def publish(self, plan: ApprovedPublication, key: ActionKey) -> PublicationReceipt:
        self._scope(plan.target)
        if not plan.approval_ref:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication requires human approval")
        try:
            job = self.outbox.get(self.namespace_id, key)
        except ProtocolError:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication approval is unavailable") from None
        if plan != job.plan():
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Publication differs from the human-approved draft")
        if job.receipt is not None:
            return job.receipt
        if job.status != PublicationStatus.WRITING:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "The publication has no active delivery grant")
        preview = job.draft.preview
        if preview.page_id is not None and preview.page_id != plan.target.remote_id:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Page ID differs from the approved target")
        try:
            current = self._current(preview)
            if preview.expected_parent_id is not None:
                parent = self.remote.get(preview.expected_parent_id)
                if parent is None or (parent.page_id, parent.space) != (preview.expected_parent_id, preview.space):
                    raise ProtocolError(
                        ErrorCode.PROTOCOL_REV_CONFLICT, "The approved Confluence parent is unavailable",
                    )
        except OSError:
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Confluence could not confirm the base page") from None
        if preview.page_id is None:
            matches = current is None and plan.base_version is None
        else:
            matches = current is not None and (current.page_id, current.space, current.title, current.version) == (
                preview.page_id, preview.space, preview.title, plan.base_version,
            )
        if not matches or (current is not None and not self._parent_matches(current, preview)):
            raise ProtocolError(
                ErrorCode.PROTOCOL_REV_CONFLICT, "The Confluence destination differs from the approved base",
            )
        try:
            raw = self.read_blob(plan.content_ref, plan.target.namespace_id)
            storage = raw.decode("utf-8")
        except (OSError, UnicodeError, KeyError):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "The approved content is unavailable or invalid") from None
        if sha256(raw).hexdigest() != plan.content_ref.sha256:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Publication content failed SHA-256 verification")
        prepared_attachments = self._prepare_attachments(plan.attachments, plan.target.namespace_id)
        upload_fn = getattr(self.remote, "upload_attachment", None)
        if prepared_attachments and not callable(upload_fn):
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, "Confluence remote adapter does not support uploading attachments",
            )
        self.outbox.record_write_intent(self.namespace_id, key, job.revision)
        # Phase 1: when updating an existing page, upload attachments BEFORE writing the updated body.
        if prepared_attachments and preview.page_id is not None:
            for filename, _, data in prepared_attachments:
                upload_fn(preview.page_id, filename, data)
        expected_version = str(_next_version(plan.base_version))
        page = self.remote.write(preview, storage, plan.base_version, key)
        # Phase 2: when creating a new child page, upload attachments right after page creation and before record_write.
        if prepared_attachments and preview.page_id is None:
            for filename, _, data in prepared_attachments:
                upload_fn(page.page_id, filename, data)
        identity_ok = (page.space, page.title) == (preview.space, preview.title) and (
            preview.page_id is None or page.page_id == preview.page_id
        )
        identity_ok = identity_ok and page.version == expected_version and self._parent_matches(page, preview)
        target = PublicationTarget(self.connector_id, page.page_id, self.namespace_id)
        receipt = PublicationReceipt(target, page.version, plan.content_ref.sha256 if identity_ok else "")
        self.outbox.record_write(job, receipt)
        return receipt

    def readback(self, target: PublicationTarget) -> ReadbackReceipt:
        return self._readback(target, None)

    def readback_approved(
        self, target: PublicationTarget, preview: PublicationPreview, key: ActionKey,
    ) -> ReadbackReceipt:
        job = self.outbox.get(self.namespace_id, key)
        if (job.draft.preview != preview or not job.approval_ref or not job.receipt
                or job.receipt.target != target or not self.outbox.has_write_intent(self.namespace_id, key)):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Missing approved write intent")
        return self._readback(target, preview, job)

    def _verify_remote_attachments(self, page_id: str, job: PublicationJob) -> bool:
        if not job.draft.attachments:
            return True
        verify_fn = getattr(self.remote, "verify_attachment", None)
        get_sha_fn = getattr(self.remote, "get_attachment_sha256", None)
        for item in job.draft.attachments:
            filename = str(item.get("filename") or "")
            expected_sha = str(item.get("sha256") or item.get("artifact_ref") or "").strip().lower()
            if not filename or not expected_sha:
                return False
            if callable(verify_fn):
                if not verify_fn(page_id, filename, expected_sha):
                    return False
            elif callable(get_sha_fn):
                if get_sha_fn(page_id, filename) != expected_sha:
                    return False
            else:
                return False
        return True

    def _readback(
        self, target: PublicationTarget, preview: PublicationPreview | None, job: PublicationJob | None = None,
    ) -> ReadbackReceipt:
        self._scope(target)
        page = self.remote.get(target.remote_id)
        if job is not None:
            if page is None or not page.action_marker:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Confluence action marker is unavailable")
            if page.action_marker != publication_action_marker(job.key):
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Confluence action marker differs")
            if page.version != str(_next_version(job.draft.base_version)):
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Unexpected page revision")
        if page is None:
            return ReadbackReceipt(target, "", "", False)
        matches = page.page_id == target.remote_id and page.storage is not None
        if preview is not None:
            matches = matches and (page.space, page.title) == (preview.space, preview.title) and (
                preview.page_id is None or page.page_id == preview.page_id
            )
            matches = matches and self._parent_matches(page, preview)
        if job is not None and job.draft.attachments:
            matches = matches and self._verify_remote_attachments(target.remote_id, job)
        return ReadbackReceipt(target, page.version, page.digest, matches)
