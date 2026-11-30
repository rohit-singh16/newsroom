"""Validated runtime view of the workbook-maintained RSS source directory.

The JSON file is the application runtime representation. Workbook parsing is
kept here only for validation and the explicit export script; application
startup never reads the workbook or polls a feed.
"""

from __future__ import annotations

import json
import posixpath
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from india_global_news_api.core.config import get_settings
from india_global_news_api.taxonomy import PROVISIONAL_SECTORS

EXPECTED_SECTOR_COUNT = 60
EXPECTED_SELECTED_ASSIGNMENT_COUNT = 853
_repo_directory_root = Path(__file__).resolve().parents[3] / "docs" / "source-directory"
_configured_directory_root = get_settings().source_directory_root
DIRECTORY_ROOT = Path(_configured_directory_root) if _configured_directory_root else _repo_directory_root
DEFAULT_JSON_PATH = DIRECTORY_ROOT / "IGEN_RSS_Source_Directory.json"
DEFAULT_WORKBOOK_PATH = DIRECTORY_ROOT / "IGEN_RSS_Source_Directory.xlsx"
_SLUG_OVERRIDES = {"IGS-08": "finance-banking"}
_FORBIDDEN_SELECTED_STATUS = {"blocked", "rejected", "reserve", "backup", "google news"}


class SourceDirectoryError(ValueError):
    """The canonical source directory is missing or invalid."""


@dataclass(frozen=True, slots=True)
class RSSFeedAssignment:
    workbook_sector_code: str
    sector_slug: str
    rank: int
    publisher: str
    feed_url: str
    scope: str
    sector_name: str = ""
    status: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class DirectorySector:
    code: str
    name: str
    slug: str
    az_no: int
    city_no: int
    ministry: str
    city: str
    feeds: tuple[RSSFeedAssignment, ...]
    google_news_backup: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class SourceDirectory:
    generated: str
    sectors: tuple[DirectorySector, ...]

    @property
    def assignments(self) -> tuple[RSSFeedAssignment, ...]:
        return tuple(feed for sector in self.sectors for feed in sector.feeds)

    @property
    def sectors_by_slug(self) -> Mapping[str, DirectorySector]:
        return MappingProxyType({sector.slug: sector for sector in self.sectors})


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _deep_freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    return value


def directory_sector_slug(code: str, name: str) -> str:
    """Return a stable directory key, reusing exact existing taxonomy matches."""

    if code in _SLUG_OVERRIDES:
        return _SLUG_OVERRIDES[code]
    normalized_name = " ".join(name.casefold().split())
    for sector in PROVISIONAL_SECTORS:
        if " ".join(sector.display_name.casefold().split()) == normalized_name:
            return sector.slug
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        raise SourceDirectoryError(f"Sector {code!r} has no usable slug.")
    return slug


def _valid_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value or value != value.strip() or any(ch.isspace() for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
        return (
            parsed.scheme.casefold() in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and (port is None or 1 <= port <= 65535)
        )
    except ValueError:
        return False


def _validate_url(value: Any, *, location: str) -> str:
    if not _valid_http_url(value):
        raise SourceDirectoryError(f"{location} must be a valid absolute HTTP(S) URL without credentials or whitespace.")
    return value


def _required_text(record: Mapping[str, Any], key: str, location: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SourceDirectoryError(f"{location}.{key} must be a non-empty string.")
    if value != value.strip():
        raise SourceDirectoryError(f"{location}.{key} must not contain surrounding whitespace.")
    return value


def load_source_directory(
    path: str | Path = DEFAULT_JSON_PATH,
    *,
    expected_sector_count: int = EXPECTED_SECTOR_COUNT,
    expected_assignment_count: int = EXPECTED_SELECTED_ASSIGNMENT_COUNT,
) -> SourceDirectory:
    """Read and validate only the selected ``sectors[*].feeds`` assignments."""

    source_path = Path(path)
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SourceDirectoryError(f"Cannot read source directory JSON at {source_path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("sectors"), list):
        raise SourceDirectoryError("Source directory JSON must contain a sectors array.")
    generated = payload.get("generated")
    if not isinstance(generated, str) or not generated.strip():
        raise SourceDirectoryError("Source directory generated metadata is missing.")
    raw_sectors = payload["sectors"]
    if len(raw_sectors) != expected_sector_count:
        raise SourceDirectoryError(
            f"Expected {expected_sector_count} sectors, found {len(raw_sectors)}."
        )

    sectors: list[DirectorySector] = []
    seen_codes: set[str] = set()
    seen_names: set[str] = set()
    seen_slugs: set[str] = set()
    seen_assignments: set[tuple[str, str]] = set()
    total_assignments = 0
    for sector_index, raw_sector in enumerate(raw_sectors, start=1):
        location = f"sectors[{sector_index - 1}]"
        if not isinstance(raw_sector, dict):
            raise SourceDirectoryError(f"{location} must be an object.")
        code = _required_text(raw_sector, "code", location)
        name = _required_text(raw_sector, "name", location)
        ministry = _required_text(raw_sector, "ministry", location)
        city = _required_text(raw_sector, "city", location)
        if re.fullmatch(r"IGS-\d{2}", code) is None:
            raise SourceDirectoryError(f"{location}.code has malformed value {code!r}.")
        slug = raw_sector.get("slug")
        expected_slug = directory_sector_slug(code, name)
        if slug != expected_slug:
            raise SourceDirectoryError(
                f"{location}.slug must equal the stable slug {expected_slug!r} for {code}."
            )
        if code in seen_codes or name.casefold() in seen_names or slug in seen_slugs:
            raise SourceDirectoryError(f"Duplicate sector code, name, or slug at {location}.")
        seen_codes.add(code)
        seen_names.add(name.casefold())
        seen_slugs.add(slug)
        az_no, city_no = raw_sector.get("az_no"), raw_sector.get("city_no")
        if not isinstance(az_no, int) or isinstance(az_no, bool) or not isinstance(city_no, int) or isinstance(city_no, bool):
            raise SourceDirectoryError(f"{location} must contain integer az_no and city_no values.")
        raw_feeds = raw_sector.get("feeds")
        if not isinstance(raw_feeds, list) or not raw_feeds:
            raise SourceDirectoryError(f"{location}.feeds must be a non-empty selected-feed array.")
        feeds: list[RSSFeedAssignment] = []
        seen_urls: set[str] = set()
        for feed_index, raw_feed in enumerate(raw_feeds, start=1):
            feed_location = f"{location}.feeds[{feed_index - 1}]"
            if not isinstance(raw_feed, dict):
                raise SourceDirectoryError(f"{feed_location} must be an object.")
            rank = raw_feed.get("rank")
            if not isinstance(rank, int) or isinstance(rank, bool) or rank != feed_index:
                raise SourceDirectoryError(f"{feed_location}.rank must be the unique sequential rank {feed_index}.")
            publisher = _required_text(raw_feed, "source", feed_location)
            feed_url = _validate_url(raw_feed.get("feed_url"), location=f"{feed_location}.feed_url")
            scope = _required_text(raw_feed, "scope", feed_location)
            status = _required_text(raw_feed, "status", feed_location)
            if status.casefold() not in {"active", "slow"} or any(
                token in status.casefold() for token in _FORBIDDEN_SELECTED_STATUS
            ):
                raise SourceDirectoryError(
                    f"{feed_location} has invalid or non-selected status {status!r}; only active/slow selected feeds are allowed."
                )
            if feed_url in seen_urls:
                raise SourceDirectoryError(f"Duplicate feed URL in sector {code}: {feed_url}")
            seen_urls.add(feed_url)
            pair = (code, feed_url)
            if pair in seen_assignments:
                raise SourceDirectoryError(f"Duplicate sector/feed assignment: {code} {feed_url}")
            seen_assignments.add(pair)
            total_assignments += 1
            feeds.append(
                RSSFeedAssignment(
                    workbook_sector_code=code,
                    sector_slug=slug,
                    rank=rank,
                    publisher=publisher,
                    feed_url=feed_url,
                    scope=scope,
                    sector_name=name,
                    status=status,
                    metadata=_deep_freeze({key: value for key, value in raw_feed.items() if key not in {"rank", "source", "feed_url", "scope", "status"}}),
                )
            )
        raw_backups = raw_sector.get("google_news_backup", [])
        if not isinstance(raw_backups, list):
            raise SourceDirectoryError(f"{location}.google_news_backup must be a separate array.")
        backups: list[Mapping[str, Any]] = []
        for backup_index, backup in enumerate(raw_backups):
            if not isinstance(backup, dict):
                raise SourceDirectoryError(f"{location}.google_news_backup[{backup_index}] must be an object.")
            if "feed_url" in backup:
                _validate_url(backup["feed_url"], location=f"{location}.google_news_backup[{backup_index}].feed_url")
            backups.append(_deep_freeze(dict(backup)))
        sectors.append(
            DirectorySector(
                code=code,
                name=name,
                slug=slug,
                az_no=az_no,
                city_no=city_no,
                ministry=ministry,
                city=city,
                feeds=tuple(feeds),
                google_news_backup=tuple(backups),
            )
        )
    if total_assignments != expected_assignment_count:
        raise SourceDirectoryError(
            f"Expected {expected_assignment_count} selected sector/feed assignments, found {total_assignments}."
        )
    return SourceDirectory(generated=generated, sectors=tuple(sectors))


def get_sector_rss_feed_assignments(sector_slug: str) -> tuple[RSSFeedAssignment, ...]:
    """Return selected feeds from the validated workbook JSON snapshot."""

    return _ASSIGNMENTS_BY_SLUG.get(sector_slug, ())


def _cell_column(cell_reference: str) -> int:
    column = 0
    for char in re.match(r"[A-Z]+", cell_reference).group(0):
        column = column * 26 + ord(char) - 64
    return column - 1


def _read_xlsx_sheets(path: str | Path, required_names: set[str]) -> dict[str, list[list[Any]]]:
    """Read small tabular sheets from OOXML without adding an XLSX dependency."""

    ns = {
        "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "rel": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "pkg": "http://schemas.openxmlformats.org/package/2006/relationships",
    }
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise SourceDirectoryError(f"Cannot open workbook {path}: {exc}") from exc
    with archive:
        try:
            workbook_root = ET.fromstring(archive.read("xl/workbook.xml"))
            relationships_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        except (KeyError, ET.ParseError) as exc:
            raise SourceDirectoryError(f"Workbook is missing valid workbook metadata: {exc}") from exc
        targets = {
            relation.attrib["Id"]: relation.attrib["Target"]
            for relation in relationships_root.findall("pkg:Relationship", ns)
        }
        sheet_paths: dict[str, str] = {}
        for sheet in workbook_root.findall("main:sheets/main:sheet", ns):
            name = sheet.attrib.get("name", "")
            relation_id = sheet.attrib.get(f"{{{ns['rel']}}}id")
            if name in required_names and relation_id in targets:
                target = targets[relation_id].lstrip("/")
                sheet_paths[name] = target if target.startswith("xl/") else posixpath.normpath(posixpath.join("xl", target))
        missing = required_names - set(sheet_paths)
        if missing:
            raise SourceDirectoryError(f"Workbook is missing required sheets: {', '.join(sorted(missing))}.")
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            try:
                strings_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            except ET.ParseError as exc:
                raise SourceDirectoryError(f"Workbook shared strings are invalid: {exc}") from exc
            for item in strings_root.findall("main:si", ns):
                shared_strings.append("".join(text.text or "" for text in item.findall(".//main:t", ns)))
        output: dict[str, list[list[Any]]] = {}
        for sheet_name, sheet_path in sheet_paths.items():
            try:
                root = ET.fromstring(archive.read(sheet_path))
            except (KeyError, ET.ParseError) as exc:
                raise SourceDirectoryError(f"Workbook sheet {sheet_name!r} is invalid: {exc}") from exc
            rows: list[list[Any]] = []
            for row in root.findall("main:sheetData/main:row", ns):
                cells: dict[int, Any] = {}
                for cell in row.findall("main:c", ns):
                    reference = cell.attrib.get("r", "")
                    if not reference:
                        continue
                    column = _cell_column(reference)
                    cell_type = cell.attrib.get("t")
                    if cell_type == "inlineStr":
                        value: Any = "".join(text.text or "" for text in cell.findall(".//main:t", ns))
                    else:
                        raw_value = cell.findtext("main:v", default=None, namespaces=ns)
                        if raw_value is None:
                            value = None
                        elif cell_type == "s":
                            try:
                                value = shared_strings[int(raw_value)]
                            except (ValueError, IndexError) as exc:
                                raise SourceDirectoryError(f"Invalid shared string index in {sheet_name}!{reference}.") from exc
                        elif cell_type == "b":
                            value = raw_value == "1"
                        else:
                            value = raw_value
                    cells[column] = value
                if cells:
                    values = [None] * (max(cells) + 1)
                    for column, value in cells.items():
                        values[column] = value
                    rows.append(values)
            output[sheet_name] = rows
        return output


def _workbook_value(value: Any, header: str) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value).strip()
    if not text:
        return None
    if header in {"Rank", "A-Z No", "City No", "Posts last 7 days", "Items in feed", "Avg summary words", "Quality score (0-100)", "Posts last 7d", "Broad feeds (count)"}:
        try:
            number = float(text)
            return int(number) if number.is_integer() else number
        except ValueError:
            return text
    return text


def _exact_workbook_text(value: Any, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SourceDirectoryError(f"Workbook {location} must be a non-empty text value.")
    if value != value.strip():
        raise SourceDirectoryError(f"Workbook {location} must not contain surrounding whitespace.")
    return value


def _sheet_records(rows: list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    headers = [str(value).strip() if value is not None else "" for value in rows[0]]
    records: list[dict[str, Any]] = []
    for row in rows[1:]:
        record = {
            header: _workbook_value(row[index] if index < len(row) else None, header)
            for index, header in enumerate(headers)
            if header
        }
        if any(value is not None for value in record.values()):
            records.append(record)
    return records


def build_source_directory_export(workbook_path: str | Path = DEFAULT_WORKBOOK_PATH) -> dict[str, Any]:
    """Build the runtime JSON structure from the workbook's selected sheets."""

    required_sheets = {"Read Me", "Master Index", "All Selected Feeds", "Google News Backups", "Industry Coverage"}
    sheets = _read_xlsx_sheets(workbook_path, required_sheets)
    readme = _sheet_records(sheets["Read Me"])
    generated = next(
        (str(row.get("Details", "")).split(".", 1)[0].strip() for row in readme if row.get("Topic") == "Generated / tested"),
        "",
    )
    if not generated:
        raise SourceDirectoryError("Workbook Read Me is missing its generated/tested date.")
    master_rows = _sheet_records(sheets["Master Index"])
    selected_rows = _sheet_records(sheets["All Selected Feeds"])
    backup_rows = _sheet_records(sheets["Google News Backups"])
    industry_rows = _sheet_records(sheets["Industry Coverage"])
    sectors_by_code: dict[str, dict[str, Any]] = {}
    for record in master_rows:
        code = _exact_workbook_text(record.get("Code"), "Master Index Code")
        name = _exact_workbook_text(record.get("Sector"), f"Master Index sector {code}")
        if not code or not name:
            raise SourceDirectoryError("Master Index contains a row without a sector code or name.")
        sectors_by_code[code] = {
            "code": code,
            "az_no": int(record["A-Z No"]),
            "city_no": int(record["City No"]),
            "name": name,
            "slug": directory_sector_slug(code, name),
            "ministry": _exact_workbook_text(record.get("Linked ministry"), f"Master Index ministry for {code}"),
            "city": _exact_workbook_text(record.get("City group"), f"Master Index city group for {code}"),
            "feeds": [],
            "google_news_backup": [],
            "industries": [],
        }
    for record in selected_rows:
        code = _exact_workbook_text(record.get("Code"), "All Selected Feeds Code")
        sector = sectors_by_code.get(code)
        row_sector = _exact_workbook_text(record.get("Sector"), f"All Selected Feeds sector for {code}")
        if sector is None or row_sector != sector["name"]:
            raise SourceDirectoryError(f"Selected feed row has missing or mismatched sector assignment for {code!r}.")
        industries = [value.strip() for value in str(record.get("Industries covered") or "").split(";") if value.strip()]
        sector["feeds"].append(
            {
                "rank": int(record["Rank"]),
                "source": _exact_workbook_text(record.get("Source"), f"selected source name for {code}"),
                "feed_url": _exact_workbook_text(record.get("Feed URL"), f"selected feed URL for {code}"),
                "site": str(record.get("Website") or "").strip(),
                "region": str(record.get("Region") or "").strip(),
                "kind": str(record.get("Type") or "").strip(),
                "scope": _exact_workbook_text(record.get("Scope"), f"selected scope for {code}"),
                "industries": industries,
                "paywall": str(record.get("Paywall") or "").strip(),
                "notes": str(record.get("Notes") or "").strip(),
                "score": int(record["Quality score (0-100)"]),
                "status": _exact_workbook_text(record.get("Status (tested)"), f"selected status for {code}"),
                "posts_last_7d": int(record["Posts last 7 days"]),
                "last_post": str(record.get("Last post") or "").strip(),
            }
        )
    for record in backup_rows:
        code = str(record.get("Code") or "").strip()
        sector = sectors_by_code.get(code)
        if sector is None or str(record.get("Sector") or "").strip() != sector["name"]:
            raise SourceDirectoryError(f"Google News backup row has missing or mismatched sector assignment for {code!r}.")
        sector["google_news_backup"].append(
            {"region": str(record.get("Region") or "").strip(), "feed_url": str(record.get("Feed URL") or "").strip()}
        )
    for record in industry_rows:
        code = str(record.get("Code") or "").strip()
        sector = sectors_by_code.get(code)
        if sector is None or str(record.get("Sector") or "").strip() != sector["name"]:
            raise SourceDirectoryError(f"Industry row has missing or mismatched sector assignment for {code!r}.")
        dedicated = [value.strip() for value in str(record.get("Dedicated feeds") or "").split(";") if value.strip()]
        sector["industries"].append(
            {
                "name": str(record.get("Industry") or "").strip(),
                "coverage": str(record.get("Coverage") or "").strip(),
                "feeds": dedicated,
                "gn_india": record.get("Google News backup - India"),
                "gn_global": record.get("Google News backup - Global"),
            }
        )
    return {"generated": generated, "sectors": list(sectors_by_code.values())}


def validate_workbook_json_parity(
    workbook_path: str | Path = DEFAULT_WORKBOOK_PATH,
    json_path: str | Path = DEFAULT_JSON_PATH,
) -> None:
    """Raise when workbook sector identities, selected URLs, ranks, or status differ."""

    workbook_payload = build_source_directory_export(workbook_path)
    workbook = _payload_assignment_signature(workbook_payload)
    workbook_sectors = _payload_sector_signature(workbook_payload)
    load_source_directory(json_path)
    try:
        json_payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SourceDirectoryError(f"Cannot read JSON for workbook parity: {exc}") from exc
    runtime = _payload_assignment_signature(json_payload)
    runtime_sectors = _payload_sector_signature(json_payload)
    if workbook != runtime or workbook_sectors != runtime_sectors:
        missing = Counter(workbook) - Counter(runtime)
        extra = Counter(runtime) - Counter(workbook)
        raise SourceDirectoryError(
            "Workbook/JSON parity failed for sector identities or selected assignments "
            f"({sum(missing.values())} assignments missing, {sum(extra.values())} extra)."
        )


def _payload_sector_signature(payload: Any) -> tuple[tuple[str, str, str], ...]:
    if not isinstance(payload, dict) or not isinstance(payload.get("sectors"), list):
        raise SourceDirectoryError("Cannot compare workbook parity: sectors array is missing.")
    return tuple(
        (str(sector.get("code", "")), str(sector.get("name", "")), str(sector.get("slug", "")))
        for sector in payload["sectors"]
        if isinstance(sector, dict)
    )


def _payload_assignment_signature(payload: Any) -> tuple[tuple[str, str, str, str, int, str, str], ...]:
    if not isinstance(payload, dict) or not isinstance(payload.get("sectors"), list):
        raise SourceDirectoryError("Cannot compare workbook parity: sectors array is missing.")
    signature: list[tuple[str, str, str, str, int, str, str]] = []
    for sector in payload["sectors"]:
        if not isinstance(sector, dict):
            raise SourceDirectoryError("Cannot compare workbook parity: malformed sector row.")
        code, name, slug = str(sector.get("code", "")), str(sector.get("name", "")), str(sector.get("slug", ""))
        for feed in sector.get("feeds", []):
            if not isinstance(feed, dict):
                raise SourceDirectoryError("Cannot compare workbook parity: malformed selected feed row.")
            signature.append(
                (
                    code,
                    name,
                    slug,
                    str(feed.get("source", "")),
                    int(feed.get("rank", -1)),
                    str(feed.get("feed_url", "")),
                    str(feed.get("status", "")),
                )
            )
    return tuple(sorted(signature))


SOURCE_DIRECTORY = load_source_directory()
SECTOR_RSS_FEED_ASSIGNMENTS: Mapping[str, tuple[RSSFeedAssignment, ...]] = MappingProxyType(
    {sector.slug: sector.feeds for sector in SOURCE_DIRECTORY.sectors}
)
_ASSIGNMENTS_BY_SLUG = SECTOR_RSS_FEED_ASSIGNMENTS
