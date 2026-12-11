from __future__ import annotations

import hashlib
import html
import json
import re
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

from .errors import StandardsForgeError, require
from .pdf_protocol import DEFAULT_LIMITS


QUICK_SEARCH_URL = "https://quicksearch.dla.mil/qsSearch.aspx"
DETAIL_URL = "https://quicksearch.dla.mil/qsDocDetails.aspx?ident_number={ident_number}"
IMAGE_URL = "https://quicksearch.dla.mil/ImageRedirector.aspx?token={token}"
# Requests and redirects may only reach the official publisher host over HTTPS.
OFFICIAL_SOURCE_HOSTS = frozenset({"quicksearch.dla.mil"})
# A downloaded PDF can never exceed what the isolated parser accepts.
MAX_SOURCE_DOWNLOAD_BYTES = DEFAULT_LIMITS.source_bytes
# DLA answers a document it cannot locate with a small generated PDF saying so, not an HTTP error.
DLA_UNAVAILABLE_MARKER = b"Unable to provide document"
DLA_PLACEHOLDER_MAX_BYTES = 64 * 1024
MAX_SOURCE_PAGE_BYTES = 32 * 1024 * 1024
_USER_AGENT = "Mozilla/5.0 (compatible; StandardsForge/0.1; official-public-document-acquisition)"
_TOKEN = re.compile(r"ImageRedirector\.aspx\?token=(\d+\.\d+)", re.IGNORECASE)
_IDENT = re.compile(r"ident_number=(\d+)", re.IGNORECASE)
_SPACE = re.compile(r"\s+")
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")
_REVISION_LETTER = re.compile(r"^\s*revision\s+([a-z]{1,2})\b", re.IGNORECASE)
_SUPPLEMENT_IN_ID = re.compile(r"\bSUP\s*([0-9]+[A-Z]?)\b", re.IGNORECASE)
_NOTICE_IN_ID = re.compile(r"\bNOT\s*([0-9]+)\b", re.IGNORECASE)
_NOTICE_NUMBER = re.compile(r"\bnotice\s+([0-9]+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class DlaDocumentClass:
    """One DLA ASSIST document class acquired as its own catalog.

    The MIL-STD values are the identity of every published library so far; package digests and the
    real-document suites pin them, so they never change. Specification classes (MIL-DTL, MIL-PRF)
    select their current set differently: see ``_select_specification_components``.
    """

    key: str
    search_prefix: str
    catalog_id: str
    scope: str
    selection: str

    @property
    def slug(self) -> str:
        return self.key.lower()

    @property
    def corpus_id(self) -> str:
        return f"{self.catalog_id}-page-text"

    @property
    def corpus_scope(self) -> str:
        return f"one_dla_active_{self.slug.replace('-', '_')}_record_ordered_current_component_set"


def document_class_for_corpus(corpus_id: Any) -> "DlaDocumentClass | None":
    return next((item for item in DOCUMENT_CLASSES.values() if item.corpus_id == corpus_id), None)


MIL_STD = DlaDocumentClass(
    key="MIL-STD",
    search_prefix="MIL-STD-",
    catalog_id="dla-active-mil-std-current",
    scope="Active MIL-STD records; current public components are leading notices plus the first substantive revision or incorporated change.",
    selection="leading_notices_then_first_substantive",
)
_SPECIFICATION_SCOPE = (
    "Active {key} records; current public components are leading notices, the newest substantive revision or "
    "incorporated amendment, every page-change amendment of that revision down to its base revision, and the "
    "supplement the current identifier names."
)
MIL_DTL = DlaDocumentClass("MIL-DTL", "MIL-DTL-", "dla-active-mil-dtl-current", _SPECIFICATION_SCOPE.format(key="MIL-DTL"), "specification_current_set")
MIL_PRF = DlaDocumentClass("MIL-PRF", "MIL-PRF-", "dla-active-mil-prf-current", _SPECIFICATION_SCOPE.format(key="MIL-PRF"), "specification_current_set")
DOCUMENT_CLASSES: dict[str, DlaDocumentClass] = {item.key: item for item in (MIL_STD, MIL_DTL, MIL_PRF)}
_CLASSES_BY_CATALOG = {item.catalog_id: item for item in DOCUMENT_CLASSES.values()}


def resolve_document_class(key: str) -> DlaDocumentClass:
    found = DOCUMENT_CLASSES.get(str(key).strip().upper())
    require(found is not None, "unsupported_document_class", "Choose a supported DLA document class.", supported=sorted(DOCUMENT_CLASSES))
    return found


def document_class_for_catalog(catalog_id: Any) -> DlaDocumentClass | None:
    return _CLASSES_BY_CATALOG.get(catalog_id) if isinstance(catalog_id, str) else None


def _clean_text(value: str) -> str:
    return _SPACE.sub(" ", html.unescape(value)).strip()


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        values = {key.lower(): value or "" for key, value in attrs}
        name = values.get("name", "")
        input_type = values.get("type", "text").lower()
        if name and input_type not in {"submit", "reset", "button", "image", "checkbox", "radio", "file"}:
            self.fields[name] = values.get("value", "")


class _TableParser(HTMLParser):
    def __init__(self, table_id: str) -> None:
        super().__init__(convert_charrefs=True)
        self.table_id = table_id
        self.rows: list[dict[str, Any]] = []
        self._table_depth = 0
        self._target_depth: int | None = None
        self._row: dict[str, Any] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        values = {key.lower(): value or "" for key, value in attrs}
        if name == "table":
            self._table_depth += 1
            if values.get("id") == self.table_id:
                self._target_depth = self._table_depth
            return
        if self._target_depth is None:
            return
        if name == "tr" and self._row is None:
            self._row = {"cells": [], "links": []}
        elif name in {"td", "th"} and self._row is not None:
            self._cell = []
        elif name == "a" and self._row is not None:
            href = values.get("href")
            if href:
                self._row["links"].append(href)

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self._target_depth is not None and name in {"td", "th"} and self._cell is not None:
            assert self._row is not None
            self._row["cells"].append(_clean_text("".join(self._cell)))
            self._cell = None
        elif self._target_depth is not None and name == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
            self._cell = None
        if name == "table":
            if self._target_depth == self._table_depth:
                self._target_depth = None
            self._table_depth -= 1


def _form_fields(document: str) -> dict[str, str]:
    parser = _FormParser()
    parser.feed(document)
    return parser.fields


def _table_rows(document: str, table_id: str) -> list[dict[str, Any]]:
    parser = _TableParser(table_id)
    parser.feed(document)
    return parser.rows


def _iso_date(value: str) -> str | None:
    for pattern in ("%d-%b-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(value.title(), pattern).date().isoformat()
        except ValueError:
            continue
    return None


def _declared_bytes(value: str) -> int | None:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(KB|MB|GB|B)", value.strip(), re.IGNORECASE)
    if not match:
        return None
    multiplier = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}[match.group(2).upper()]
    return round(float(match.group(1)) * multiplier)


def _safe_name(value: str, *, maximum: int = 72) -> str:
    cleaned = _UNSAFE_FILENAME.sub("_", value).strip("._-")
    return (cleaned or "document")[:maximum]


def _official_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in OFFICIAL_SOURCE_HOSTS
        and port in {None, 443}
        and parts.username is None
        and parts.password is None
    )


def _require_official_url(url: str, code: str = "source_redirect_rejected") -> None:
    require(_official_url(url), code, "Acquisition may only reach the official HTTPS source host.", host=urlsplit(url).hostname)


class _OfficialRedirectHandler(HTTPRedirectHandler):
    """Follow redirects only to the same HTTPS scheme on an allowlisted official host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _require_official_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_bounded(response: Any, limit: int) -> bytes:
    declared = response.headers.get("Content-Length") if getattr(response, "headers", None) is not None else None
    if declared is not None and declared.strip().isdigit():
        require(int(declared) <= limit, "source_limit_exceeded", "The official source response exceeds its byte limit.")
    chunks: list[bytes] = []
    total = 0
    while chunk := response.read(min(1024 * 1024, limit + 1 - total)):
        total += len(chunk)
        require(total <= limit, "source_limit_exceeded", "The official source response exceeds its byte limit.")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass
class _HttpClient:
    delay_seconds: float
    retries: int = 4

    def __post_init__(self) -> None:
        self._opener = build_opener(HTTPCookieProcessor(CookieJar()), _OfficialRedirectHandler())
        self._last_request = 0.0

    def _throttle(self) -> None:
        remaining = self.delay_seconds - (time.monotonic() - self._last_request)
        if remaining > 0:
            time.sleep(remaining)

    def open(self, url: str, *, data: bytes | None = None, referer: str | None = None):
        _require_official_url(url, "source_url_rejected")
        headers = {"User-Agent": _USER_AGENT, "Accept": "text/html,application/pdf;q=0.9,*/*;q=0.8"}
        if referer:
            headers["Referer"] = referer
        for attempt in range(self.retries):
            self._throttle()
            try:
                response = self._opener.open(Request(url, data=data, headers=headers), timeout=90)
                self._last_request = time.monotonic()
                if not _official_url(response.geturl()):
                    response.close()
                    _require_official_url(response.geturl())
                return response
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                self._last_request = time.monotonic()
                if attempt + 1 == self.retries:
                    raise StandardsForgeError(
                        "source_request_failed",
                        "The official DLA source did not complete a request after bounded retries.",
                        {"url": url, "reason": type(exc).__name__},
                    ) from exc
                time.sleep(min(2**attempt, 8))
        raise AssertionError("unreachable")

    def text(self, url: str, *, fields: dict[str, str] | None = None, referer: str | None = None) -> str:
        data = urlencode(fields).encode("ascii") if fields is not None else None
        with self.open(url, data=data, referer=referer) as response:
            payload = _read_bounded(response, MAX_SOURCE_PAGE_BYTES)
            charset = response.headers.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")


def _parse_search_rows(document: str, prefix: str = MIL_STD.search_prefix) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in _table_rows(document, "GV"):
        cells = row["cells"]
        if len(cells) != 6:
            continue
        ident_number = None
        for href in row["links"]:
            match = _IDENT.search(href)
            if match:
                ident_number = match.group(1)
                break
        if not ident_number or not cells[1].upper().startswith(prefix):
            continue
        records.append(
            {
                "ident_number": ident_number,
                "document_id": cells[1],
                "status": cells[2],
                "fsc_area": cells[3],
                "document_date": _iso_date(cells[4]),
                "title": cells[5],
                "detail_url": DETAIL_URL.format(ident_number=ident_number),
            }
        )
    return records


def _discover_records(client: _HttpClient, document_class: DlaDocumentClass = MIL_STD) -> tuple[list[dict[str, Any]], str | None]:
    prefix = document_class.search_prefix
    initial = client.text(QUICK_SEARCH_URL)
    updated_match = re.search(r"Data updated:\s*([^<.]+)", initial, re.IGNORECASE)
    data_updated = _iso_date(_clean_text(updated_match.group(1))) if updated_match else None
    fields = _form_fields(initial)
    fields.update(
        {
            "DocumentIDTextBox": prefix,
            "IDNumberTextBox": "",
            "DropDownListStatus": "1",
            "DocumentTitleKeyWords": "",
            "DropDownListContains": "AND",
            "DropDownListTitleOrKeywords": "TOS",
            "GetFilteredButton": "Search",
        }
    )
    page = client.text(QUICK_SEARCH_URL, fields=fields, referer=QUICK_SEARCH_URL)
    total_match = re.search(r"Total records:\s*([0-9,]+)", page, re.IGNORECASE)
    require(total_match is not None, "source_index_changed", "DLA Quick Search did not return a recognizable result count.")
    expected = int(total_match.group(1).replace(",", ""))
    records = _parse_search_rows(page, prefix)
    while len(records) < expected:
        fields = _form_fields(page)
        fields.update(
            {
                "DocumentIDTextBox": prefix,
                "DropDownListStatus": "1",
                "DropDownListContains": "AND",
                "DropDownListTitleOrKeywords": "TOS",
                "btnNextEx.x": "5",
                "btnNextEx.y": "5",
            }
        )
        next_page = client.text(QUICK_SEARCH_URL, fields=fields, referer=QUICK_SEARCH_URL)
        next_records = _parse_search_rows(next_page, prefix)
        require(next_records, "source_index_changed", "DLA Quick Search paging returned no document records.")
        require(
            next_records[0]["ident_number"] != records[-len(next_records)]["ident_number"] if len(records) >= len(next_records) else True,
            "source_index_changed",
            "DLA Quick Search paging did not advance.",
        )
        records.extend(next_records)
        page = next_page
    require(
        len(records) == expected and len({item["ident_number"] for item in records}) == expected,
        "source_index_changed",
        "DLA Quick Search result closure did not match the declared active-record count.",
        expected=expected,
        actual=len(records),
    )
    return records, data_updated


def _parse_current_components(
    document: str,
    ident_number: str,
    document_class: DlaDocumentClass = MIL_STD,
    document_id: str = "",
) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for row in _table_rows(document, "GVRevisionHistory"):
        cells = row["cells"]
        if len(cells) != 6:
            continue
        if cells[1].casefold() == "document part description" or cells[2].casefold() == "dist stmt":
            continue
        token = None
        for href in row["links"]:
            match = _TOKEN.search(href)
            if match:
                token = match.group(1)
                break
        description = cells[1]
        component = {
            "description": description,
            "distribution_statement": cells[2],
            "document_date": _iso_date(cells[3]),
            "page_count": int(cells[4]) if cells[4].isdigit() else None,
            "declared_size": cells[5],
            "declared_bytes": _declared_bytes(cells[5]),
            "token": token,
            "source_url": IMAGE_URL.format(token=token) if token else None,
        }
        history.append(component)
    if not history:
        return []

    if document_class.selection == "specification_current_set":
        current = _select_specification_components(history, document_id)
    else:
        current = []
        for component in history:
            current.append(component)
            if "notice" not in component["description"].casefold():
                break
    for component in current:
        token_prefix = (component["token"] or "no-token").split(".", 1)[0]
        filename = "__".join(
            (
                _safe_name(component["description"], maximum=64),
                component["document_date"] or "unknown-date",
                token_prefix,
            )
        ) + ".pdf"
        component["local_path"] = f"{ident_number}/{filename}"
        if component["distribution_statement"] != "A":
            component["acquisition_status"] = "restricted_distribution"
        elif not component["token"]:
            component["acquisition_status"] = "not_publicly_exposed"
        else:
            component["acquisition_status"] = "pending"
        component["sha256"] = None
        component["byte_length"] = None
        component["error"] = None
    return current


def _revision_letter(description: str) -> str:
    """The revision a history row belongs to; "" is the base document (no revision letter yet)."""
    match = _REVISION_LETTER.match(description)
    return match.group(1).upper() if match else ""


def _select_specification_components(history: list[dict[str, Any]], document_id: str) -> list[dict[str, Any]]:
    """The current public set of a MIL-DTL or MIL-PRF record, from its newest-first revision history.

    DLA lists an amendment either as a full reprint ("Amendment 2 (all previous amendments incorporated)")
    or as changed pages only ("Amendment 1"). A reprint is complete by itself, as a MIL-STD change is. Changed
    pages need every amendment of that revision down to its base revision. A supplement is a separate short
    document: it is kept only when the current identifier names it (``MIL-PRF-22E(3) SUP 1A``), and it never
    stands in for the specification itself. Validation and administrative notices above the current
    document are kept, as for MIL-STD, and so are the notices of the current revision that the identifier
    names (``NOT 2``) when a later amendment sits above them.
    """
    selected: set[int] = set()
    index = 0
    while index < len(history) and "notice" in history[index]["description"].casefold():
        selected.add(index)
        index += 1
    anchor: int | None = None
    for position in range(index, len(history)):
        description = history[position]["description"].casefold()
        if "notice" in description or "supplement" in description:
            continue
        anchor = position
        break
    if anchor is None and history:
        # DLA publishes only notices for some records (an administrative notice, say, with no document row).
        # The notices of the newest revision are then the whole public record; older revisions' notices are
        # superseded and would put stale text under the current identifier.
        newest = _revision_letter(history[0]["description"])
        selected = {position for position in selected if _revision_letter(history[position]["description"]) == newest}
    if anchor is not None:
        selected.add(anchor)
        description = history[anchor]["description"].casefold()
        letter = _revision_letter(history[anchor]["description"])
        if "amendment" in description and "incorporated" not in description:
            for position in range(anchor + 1, len(history)):
                row = history[position]["description"]
                lowered = row.casefold()
                if _revision_letter(row) != letter:
                    break
                if "notice" in lowered or "supplement" in lowered:
                    continue
                selected.add(position)
                if "amendment" not in lowered or "incorporated" in lowered:
                    break
    notice = _NOTICE_IN_ID.search(document_id or "")
    if notice and anchor is not None:
        # The identifier names the current notices ("... NOT 2"). A notice issued before a later amendment
        # sits below that amendment in the history but is still part of the current document.
        letter = _revision_letter(history[anchor]["description"])
        named = int(notice.group(1))
        for position, row in enumerate(history):
            number = _NOTICE_NUMBER.search(row["description"])
            if number and int(number.group(1)) <= named and _revision_letter(row["description"]) == letter:
                selected.add(position)
    supplement = _SUPPLEMENT_IN_ID.search(document_id or "")
    if supplement:
        wanted = f"supplement {supplement.group(1).casefold()}"
        letter = _revision_letter(history[anchor]["description"]) if anchor is not None else None
        for position, row in enumerate(history):
            lowered = row["description"].casefold()
            if lowered.rstrip().endswith(wanted) and (letter is None or _revision_letter(row["description"]) == letter):
                selected.add(position)
                break
    return [history[position] for position in sorted(selected)]


def _load_prior_components(manifest_path: Path) -> dict[str, dict[str, Any]]:
    if not manifest_path.is_file():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    prior: dict[str, dict[str, Any]] = {}
    for record in manifest.get("records", []):
        for component in record.get("current_components", []):
            token = component.get("token")
            if isinstance(token, str):
                prior[token] = component
    return prior


def _load_reusable_inventory(manifest_path: Path, catalog_id: str = MIL_STD.catalog_id) -> dict[str, Any] | None:
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    records = manifest.get("records")
    if (
        manifest.get("catalog_id") != catalog_id
        or not isinstance(records, list)
        or not records
        or any(record.get("discovery_error") for record in records)
    ):
        return None
    return manifest


def _checkpoint(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _is_dla_unavailable_placeholder(path: Path) -> bool:
    """True for DLA's generated "Unable to provide document" PDF, which passes a %PDF- signature check."""
    if path.stat().st_size > DLA_PLACEHOLDER_MAX_BYTES:
        return False
    data = path.read_bytes()
    if DLA_UNAVAILABLE_MARKER in data:
        return True
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        try:
            text = zlib.decompressobj().decompress(match.group(1), DLA_PLACEHOLDER_MAX_BYTES)
        except zlib.error:
            continue
        if DLA_UNAVAILABLE_MARKER in text:
            return True
    return False


def _download_component(
    client: _HttpClient,
    component: dict[str, Any],
    output_root: Path,
    detail_url: str,
) -> None:
    relative = Path(component["local_path"])
    target = output_root / relative
    require(
        target.resolve().is_relative_to(output_root.resolve()),
        "invalid_source_path",
        "A resolved acquisition path escaped the configured output root.",
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    digest = hashlib.sha256()
    length = 0
    try:
        redirector_url = component["source_url"]
        public_token = component["token"].split(".", 1)[0]
        download_url = f"https://quicksearch.dla.mil/WMX/Default.aspx?token={public_token}"
        response = client.open(download_url, referer=redirector_url)
        try:
            declared = response.headers.get("Content-Length") if getattr(response, "headers", None) is not None else None
            if declared is not None and declared.strip().isdigit():
                require(int(declared) <= MAX_SOURCE_DOWNLOAD_BYTES, "source_limit_exceeded", "The official PDF exceeds the source byte limit.")
            with temporary.open("wb") as stream:
                while chunk := response.read(1024 * 1024):
                    length += len(chunk)
                    require(length <= MAX_SOURCE_DOWNLOAD_BYTES, "source_limit_exceeded", "The official PDF exceeds the source byte limit.")
                    stream.write(chunk)
                    digest.update(chunk)
        finally:
            response.close()
        with temporary.open("rb") as stream:
            signature = stream.read(5)
        require(signature == b"%PDF-", "source_not_public_pdf", "The DLA image endpoint did not return a public PDF.")
        require(
            not _is_dla_unavailable_placeholder(temporary),
            "source_unavailable",
            "DLA returned its 'Unable to provide document' placeholder instead of the official PDF.",
        )
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    component["sha256"] = digest.hexdigest()
    component["byte_length"] = length
    component["acquisition_status"] = "downloaded"


def _restore_download(component: dict[str, Any], prior: dict[str, Any] | None, output_root: Path) -> bool:
    if not prior or prior.get("acquisition_status") != "downloaded":
        return False
    path = output_root / component["local_path"]
    if not path.is_file() or not isinstance(prior.get("byte_length"), int) or path.stat().st_size != prior["byte_length"]:
        return False
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if _is_dla_unavailable_placeholder(path):
        # Stored by a run before placeholders were recognised; it is not the document.
        path.unlink()
        return False
    if digest != prior.get("sha256"):
        return False
    component["sha256"] = digest
    component["byte_length"] = prior["byte_length"]
    component["acquisition_status"] = "downloaded"
    return True


def _summarize(manifest: dict[str, Any]) -> dict[str, Any]:
    components = [component for record in manifest["records"] for component in record["current_components"]]
    downloaded = [item for item in components if item["acquisition_status"] == "downloaded"]
    failed = [item for item in components if item["acquisition_status"] == "failed"]
    restricted = [item for item in components if item["acquisition_status"] == "restricted_distribution"]
    unavailable = [item for item in components if item["acquisition_status"] == "not_publicly_exposed"]
    source_unavailable = [item for item in components if item["acquisition_status"] == "source_unavailable"]
    return {
        "record_count": len(manifest["records"]),
        "current_component_count": len(components),
        "estimated_public_bytes": sum(item["declared_bytes"] or 0 for item in components if item["distribution_statement"] == "A"),
        "downloaded_count": len(downloaded),
        "downloaded_bytes": sum(item["byte_length"] or 0 for item in downloaded),
        "failed_count": len(failed),
        "restricted_count": len(restricted),
        "not_publicly_exposed_count": len(unavailable),
        "source_unavailable_count": len(source_unavailable),
    }


def acquire_active_mil_stds(
    output_root: str | Path,
    *,
    manifest_path: str | Path | None = None,
    inventory_only: bool = False,
    reuse_inventory: bool = False,
    delay_seconds: float = 0.2,
    progress: Callable[[str], None] | None = None,
    document_class: DlaDocumentClass | str = MIL_STD,
) -> dict[str, Any]:
    """Inventory one active DLA document class and download its current Distribution A components."""
    require(delay_seconds >= 0, "invalid_acquisition_option", "delay_seconds cannot be negative.")
    selected = document_class if isinstance(document_class, DlaDocumentClass) else resolve_document_class(document_class)
    root = Path(output_root)
    manifest_file = Path(manifest_path) if manifest_path is not None else root / "manifest.json"
    prior = _load_prior_components(manifest_file)
    client = _HttpClient(delay_seconds=delay_seconds)
    emit = progress or (lambda _: None)

    reusable = _load_reusable_inventory(manifest_file, selected.catalog_id) if reuse_inventory else None
    if reusable is None:
        emit(f"Discovering active {selected.key} records from DLA Quick Search...")
        records, data_updated = _discover_records(client, selected)
    else:
        emit("Reusing the completed DLA inventory checkpoint...")
        records = reusable["records"]
        data_updated = reusable.get("source_data_updated")
        if data_updated is None:
            index_document = client.text(QUICK_SEARCH_URL)
            updated_match = re.search(r"Data updated:\s*([^<.]+)", index_document, re.IGNORECASE)
            data_updated = _iso_date(_clean_text(updated_match.group(1))) if updated_match else None
    manifest: dict[str, Any] = {
        "schema_version": "0.1.0",
        "catalog_id": selected.catalog_id,
        "scope": selected.scope,
        "source": QUICK_SEARCH_URL,
        "source_origin": "official_dla_assist_quick_search",
        "source_data_updated": data_updated,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "inventory_only": inventory_only,
        "records": [],
        "summary": {},
    }
    root.mkdir(parents=True, exist_ok=True)
    _checkpoint(manifest_file, manifest)

    if reusable is None:
        for index, record in enumerate(records, start=1):
            try:
                detail = client.text(record["detail_url"], referer=QUICK_SEARCH_URL)
                record["current_components"] = _parse_current_components(
                    detail, record["ident_number"], selected, record.get("document_id", "")
                )
                record["discovery_error"] = None
            except StandardsForgeError as exc:
                record["current_components"] = []
                record["discovery_error"] = exc.code
            manifest["records"].append(record)
            if index % 25 == 0 or index == len(records):
                emit(f"Inventoried {index}/{len(records)} active {selected.key} records")
                manifest["summary"] = _summarize(manifest)
                _checkpoint(manifest_file, manifest)
    else:
        for record in records:
            for component in record["current_components"]:
                component["error"] = None
                if component["distribution_statement"] != "A":
                    component["acquisition_status"] = "restricted_distribution"
                elif not component["token"]:
                    component["acquisition_status"] = "not_publicly_exposed"
                else:
                    component["acquisition_status"] = "pending"
            manifest["records"].append(record)
        manifest["summary"] = _summarize(manifest)
        _checkpoint(manifest_file, manifest)

    if not inventory_only:
        components = [
            (record, component)
            for record in manifest["records"]
            for component in record["current_components"]
            if component["acquisition_status"] == "pending"
        ]
        for index, (record, component) in enumerate(components, start=1):
            restored = _restore_download(component, prior.get(component["token"]), root)
            if not restored:
                try:
                    _download_component(client, component, root, record["detail_url"])
                except StandardsForgeError as exc:
                    # DLA saying it cannot locate a document is a final answer, like a restricted one;
                    # any other failure stays "failed" and keeps the collection from verifying.
                    component["acquisition_status"] = "source_unavailable" if exc.code == "source_unavailable" else "failed"
                    stored = root / component["local_path"]
                    if (
                        exc.code == "source_unavailable"
                        and stored.resolve().is_relative_to(root.resolve())
                        and stored.is_file()
                        and _is_dla_unavailable_placeholder(stored)
                    ):
                        # A placeholder kept by an earlier run is not the document; remove it so the folder closes.
                        stored.unlink()
                    component["error"] = exc.code
                    component["sha256"] = None
                    component["byte_length"] = None
            if index % 10 == 0 or index == len(components):
                emit(f"Acquired {index}/{len(components)} public current components")
            if not restored or index % 10 == 0 or index == len(components):
                manifest["summary"] = _summarize(manifest)
                _checkpoint(manifest_file, manifest)

    manifest["summary"] = _summarize(manifest)
    manifest["completed_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _checkpoint(manifest_file, manifest)
    return {**manifest["summary"], "manifest": str(manifest_file), "output_root": str(root)}


def verify_mil_std_acquisition(manifest_path: str | Path, output_root: str | Path) -> dict[str, Any]:
    manifest_file = Path(manifest_path)
    root = Path(output_root)
    require(manifest_file.is_file(), "acquisition_manifest_not_found", "The acquisition manifest does not exist.")
    require(root.is_dir(), "source_root_not_found", "The acquisition output root does not exist.")
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StandardsForgeError("invalid_acquisition_manifest", "The acquisition manifest is not valid UTF-8 JSON.") from exc
    selected = document_class_for_catalog(manifest.get("catalog_id"))
    require(
        selected is not None and isinstance(manifest.get("records"), list),
        "invalid_acquisition_manifest",
        "The acquisition manifest has an unsupported identity or shape.",
    )

    verified = 0
    verified_bytes = 0
    restricted = 0
    source_unavailable = 0
    errors: list[dict[str, Any]] = []
    expected_paths: set[str] = set()
    resolved_root = root.resolve()
    for record in manifest["records"]:
        for component in record.get("current_components", []):
            status = component.get("acquisition_status")
            distribution_statement = component.get("distribution_statement")
            if status == "restricted_distribution":
                if distribution_statement == "A":
                    errors.append(
                        {
                            "token": component.get("token"),
                            "error": "public_component_marked_restricted",
                        }
                    )
                restricted += 1
                continue
            if status == "source_unavailable" and distribution_statement == "A":
                source_unavailable += 1
                continue
            if status != "downloaded":
                errors.append({"token": component.get("token"), "error": f"unexpected_status:{status}"})
                continue
            if distribution_statement != "A":
                errors.append(
                    {
                        "token": component.get("token"),
                        "error": "downloaded_non_public_distribution",
                    }
                )
                continue
            relative = component.get("local_path")
            if not isinstance(relative, str):
                errors.append({"token": component.get("token"), "error": "missing_local_path"})
                continue
            path = root / relative
            expected_paths.add(Path(relative).as_posix())
            try:
                require(path.resolve().is_relative_to(resolved_root), "invalid_source_path", "A manifest path escaped the output root.")
                require(path.is_file() and not path.is_symlink(), "source_file_missing", "A downloaded component is missing or not a regular file.")
                require(path.stat().st_size == component.get("byte_length"), "source_size_mismatch", "A downloaded component byte count does not match.")
                hasher = hashlib.sha256()
                with path.open("rb") as stream:
                    require(stream.read(5) == b"%PDF-", "invalid_source_format", "A downloaded component is not a PDF.")
                    stream.seek(0)
                    while chunk := stream.read(1024 * 1024):
                        hasher.update(chunk)
                require(hasher.hexdigest() == component.get("sha256"), "source_hash_mismatch", "A downloaded component digest does not match.")
            except StandardsForgeError as exc:
                errors.append({"token": component.get("token"), "path": relative, "error": exc.code})
                continue
            verified += 1
            verified_bytes += path.stat().st_size

    actual_paths = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.pdf")
        if path.is_file() and not path.is_symlink()
    }
    unexpected = sorted(actual_paths - expected_paths)
    require(
        not errors and not unexpected,
        "acquisition_verification_failed",
        f"The acquired {selected.key} collection did not close against its manifest.",
        errors=errors[:25],
        unexpected=unexpected[:25],
    )
    return {
        "record_count": len(manifest["records"]),
        "verified_pdf_count": verified,
        "verified_bytes": verified_bytes,
        "restricted_component_count": restricted,
        "source_unavailable_component_count": source_unavailable,
        "unexpected_pdf_count": 0,
        "verified_dimensions": ["path_containment", "regular_file", "pdf_signature", "byte_length", "sha256", "directory_closure"],
    }


# Class-neutral names; the MIL-STD names stay for existing callers and scripts.
acquire_active_dla_class = acquire_active_mil_stds
verify_dla_acquisition = verify_mil_std_acquisition
