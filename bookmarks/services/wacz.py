"""
Import bookmarks from WACZ (Web Archive Collection Zipped) archives.

A WACZ file is a ZIP container described by a Frictionless
``datapackage.json`` manifest. Seed pages are listed as JSON Lines (usually
``pages/pages.jsonl``) with ``url``, ``title`` and ``ts`` fields; the raw
captures are stored as WARC files under ``archive/``.

The importer:

* validates the ZIP structure and enforces size / compression limits before
  any database or filesystem mutation;
* reads page metadata from the pages index referenced by the manifest;
* creates bookmarks for unknown URLs or matches the importing user's existing
  bookmarks (matching is always scoped to the owner);
* stores the original WACZ as a private ``BookmarkAsset`` on every imported or
  matched bookmark, idempotently keyed by the archive's SHA-256 hash.

All database changes run in a single transaction and files written during a
failed attempt are removed, so a rejected archive can never leave a partial
batch of bookmarks or attachments behind.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import posixpath
import shutil
import stat
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import BinaryIO

from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import get_random_string

from bookmarks.models import Bookmark, BookmarkAsset
from bookmarks.services import tasks
from bookmarks.utils import normalize_url, parse_timestamp
from bookmarks.validators import BookmarkURLValidator

logger = logging.getLogger(__name__)

WACZ_ASSET_CONTENT_TYPE = "application/wacz"
WACZ_FILENAME_EXTENSION = ".wacz"
ZIP_MAGIC = b"PK\x03\x04"
MANIFEST_FILENAME = "datapackage.json"
PAGES_INDEX_BASENAME = "pages.jsonl"
PAGES_HEADER_FORMAT_PREFIX = "json-pages"

# Default safety limits; each can be overridden with the matching LD_WACZ_*
# setting (which in turn can be set via environment variables).
DEFAULT_MAX_ARCHIVE_SIZE = 100 * 1024 * 1024  # 100 MiB uploaded WACZ
DEFAULT_MAX_UNCOMPRESSED_SIZE = 500 * 1024 * 1024  # 500 MiB of ZIP members
DEFAULT_MAX_COMPRESSION_RATIO = 200  # max per-member compressed expansion
DEFAULT_MAX_PAGES = 1000
DEFAULT_MAX_PAGES_INDEX_SIZE = 10 * 1024 * 1024  # 10 MiB pages.jsonl
DEFAULT_MAX_MANIFEST_SIZE = 2 * 1024 * 1024  # 2 MiB datapackage.json
MIN_RATIO_CHECK_UNCOMPRESSED = 1024 * 1024  # only bomb-check large members
STREAM_CHUNK_SIZE = 64 * 1024
MAX_TITLE_LENGTH = 512
MAX_URL_LENGTH = 2048

_url_validator = BookmarkURLValidator()


class WaczImportError(Exception):
    """The WACZ archive is malformed, unsafe or exceeds configured limits."""


@dataclass
class WaczPage:
    url: str
    title: str
    timestamp: datetime | None
    normalized_url: str


@dataclass
class WaczArchive:
    filename: str
    sha256: str
    size: int
    pages: list[WaczPage] = field(default_factory=list)


@dataclass
class WaczImportResult:
    total: int = 0
    created: int = 0
    matched: int = 0
    assets_created: int = 0
    assets_reused: int = 0
    archive_sha256: str = ""
    archive_filename: str = ""
    pages: list[WaczPage] = field(default_factory=list)


def _setting(name: str, default):
    return getattr(settings, name, default)


def _max_archive_size() -> int:
    return int(_setting("LD_WACZ_MAX_FILE_SIZE", DEFAULT_MAX_ARCHIVE_SIZE))


def _max_uncompressed_size() -> int:
    return int(_setting("LD_WACZ_MAX_UNCOMPRESSED_SIZE", DEFAULT_MAX_UNCOMPRESSED_SIZE))


def _max_compression_ratio() -> int:
    return int(_setting("LD_WACZ_MAX_COMPRESSION_RATIO", DEFAULT_MAX_COMPRESSION_RATIO))


def _max_pages() -> int:
    return int(_setting("LD_WACZ_MAX_PAGES", DEFAULT_MAX_PAGES))


def _max_pages_index_size() -> int:
    return int(_setting("LD_WACZ_MAX_PAGES_INDEX_SIZE", DEFAULT_MAX_PAGES_INDEX_SIZE))


def _max_manifest_size() -> int:
    return int(_setting("LD_WACZ_MAX_MANIFEST_SIZE", DEFAULT_MAX_MANIFEST_SIZE))


def _as_binary_stream(upload) -> BinaryIO:
    """Normalize bytes / file-like inputs to a seekable binary stream."""
    if isinstance(upload, (bytes, bytearray)):
        return io.BytesIO(bytes(upload))
    if hasattr(upload, "read"):
        return upload
    raise WaczImportError("Unsupported WACZ file input.")


def _upload_filename(upload) -> str:
    name = getattr(upload, "name", None)
    if isinstance(name, str) and name:
        # Browsers normally send only the basename; guard against a path anyway.
        return os.path.basename(name.replace("\\", "/"))
    return "archive.wacz"


def looks_like_wacz(upload) -> bool:
    """Return True if the upload starts with the ZIP magic bytes."""
    try:
        upload.seek(0)
        head = upload.read(len(ZIP_MAGIC))
        upload.seek(0)
    except (AttributeError, OSError, ValueError):
        return False
    return head == ZIP_MAGIC


def _format_mib(num_bytes: int) -> int:
    return max(1, round(num_bytes / (1024 * 1024)))


def _hash_and_measure(stream: BinaryIO, max_size: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(STREAM_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise WaczImportError(
                f"WACZ archive is too large: exceeds the {_format_mib(max_size)} MiB "
                f"limit for uploaded archives."
            )
        digest.update(chunk)
    return digest.hexdigest(), total


def _validate_member_path(name: str) -> None:
    """
    Validate a ZIP member / manifest resource path.

    WACZ members are never extracted to disk by the importer, but a malicious
    archive must still be rejected up front so that no consumer (or future code
    path) can be tricked into writing outside the asset directory.
    """
    if not isinstance(name, str) or not name:
        raise WaczImportError("Invalid WACZ archive: ZIP member has an empty path.")
    if "\x00" in name:
        raise WaczImportError(
            f"Invalid WACZ archive: NUL byte in member path {name!r}."
        )
    if "\\" in name:
        raise WaczImportError(
            f"Unsafe path in WACZ archive member {name!r}: backslashes are not "
            "allowed in WACZ paths."
        )
    # Windows drive prefix (e.g. C:/...)
    if len(name) >= 2 and name[1] == ":":
        raise WaczImportError(
            f"Unsafe path in WACZ archive member {name!r}: drive-qualified paths "
            "are not allowed."
        )

    parts = name.split("/")
    # A single trailing slash denotes a directory entry.
    if parts and parts[-1] == "" and name.endswith("/"):
        parts = parts[:-1]

    for part in parts:
        if part == "":
            raise WaczImportError(
                f"Unsafe path in WACZ archive member {name!r}: empty path segment."
            )
        if part == "..":
            raise WaczImportError(
                f"Path traversal detected in WACZ archive member {name!r}."
            )

    normalized = posixpath.normpath(name)
    if normalized == ".." or normalized.startswith("../") or normalized.startswith("/"):
        raise WaczImportError(
            f"Path traversal detected in WACZ archive member {name!r}."
        )


def _validate_member_type(info: zipfile.ZipInfo, name: str) -> None:
    mode = info.external_attr >> 16
    if not mode:
        return
    file_type = stat.S_IFMT(mode)
    if file_type == 0:
        # No Unix file-type bits are stored (common for archives created on
        # Windows or by libraries that only persist permission bits); treat
        # such entries as regular files.
        return
    if file_type == stat.S_IFLNK:
        raise WaczImportError(
            f"WACZ archive contains a symbolic link member: {name!r}."
        )
    if file_type not in (stat.S_IFREG, stat.S_IFDIR):
        raise WaczImportError(
            f"WACZ archive contains an unsupported special file member: {name!r}."
        )


def _validate_zip_members(
    infos: list[zipfile.ZipInfo],
    max_uncompressed: int,
    max_ratio: int,
) -> None:
    seen_names: set[str] = set()
    total_uncompressed = 0

    for info in infos:
        name = info.filename
        _validate_member_path(name)

        if name in seen_names:
            raise WaczImportError(
                f"Invalid WACZ archive: duplicate ZIP member {name!r}."
            )
        seen_names.add(name)

        _validate_member_type(info, name)

        uncompressed = max(info.file_size or 0, 0)
        total_uncompressed += uncompressed

        # Compression-bomb heuristic: a tiny compressed member expanding by an
        # extreme factor (and large enough to matter) is rejected.
        compressed = max(info.compress_size or 0, 0)
        if (
            compressed > 0
            and uncompressed >= MIN_RATIO_CHECK_UNCOMPRESSED
            and uncompressed / compressed > max_ratio
        ):
            ratio = uncompressed / compressed
            raise WaczImportError(
                f"Compression bomb detected in WACZ member {name!r}: "
                f"expansion ratio {ratio:.0f}:1 exceeds the limit of {max_ratio}:1."
            )

    if total_uncompressed > max_uncompressed:
        raise WaczImportError(
            f"WACZ archive decompressed content is too large: exceeds the "
            f"{_format_mib(max_uncompressed)} MiB limit."
        )


def _find_manifest_info(infos: list[zipfile.ZipInfo]) -> zipfile.ZipInfo | None:
    # The spec requires datapackage.json at the archive root.
    for info in infos:
        if info.filename == MANIFEST_FILENAME:
            return info
    # Be lenient with archives wrapped in a single top-level directory.
    for info in infos:
        if info.filename.endswith("/" + MANIFEST_FILENAME):
            return info
    return None


def _read_member_capped(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_size: int, label: str
) -> bytes:
    if (info.file_size or 0) > max_size:
        raise WaczImportError(
            f"WACZ {label} member {info.filename!r} exceeds the size limit."
        )
    chunks: list[bytes] = []
    total = 0
    with zf.open(info) as member:
        while True:
            chunk = member.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_size:
                raise WaczImportError(
                    f"WACZ {label} member {info.filename!r} exceeds the size limit."
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _read_json_member(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_size: int, label: str
):
    raw = _read_member_capped(zf, info, max_size, label)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WaczImportError(f"Corrupted WACZ {label}: {exc}") from exc


def _locate_pages_index(manifest: dict, names: list[str]) -> str:
    """
    Resolve the pages JSONL path from the manifest's resource list.

    The manifest is the format index: resources describe every archive member,
    and the pages resource is the one pointing at ``pages.jsonl``.
    """
    resources = manifest.get("resources")
    if not isinstance(resources, list):
        raise WaczImportError("Invalid WACZ manifest: 'resources' must be a list.")

    candidates: list[tuple[int, str]] = []
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        path = resource.get("path")
        if not isinstance(path, str) or not path:
            continue
        # Manifest-declared paths are untrusted input as well.
        _validate_member_path(path)

        name = str(resource.get("name") or "")
        mediatype = str(
            resource.get("mediatype") or resource.get("mediaType") or ""
        ).lower()

        score = 0
        if path == PAGES_INDEX_BASENAME or path.endswith("/" + PAGES_INDEX_BASENAME):
            score += 10
        if name == "pages":
            score += 5
        if path.endswith(".jsonl") or "jsonl" in mediatype:
            score += 2

        if score > 0:
            candidates.append((score, path))

    if candidates:
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        pages_path = candidates[0][1]
        if pages_path not in names:
            raise WaczImportError(
                f"WACZ manifest references a missing pages index: {pages_path!r}."
            )
        return pages_path

    # Fallback for manifests that do not explicitly describe the pages file.
    for name in names:
        if posixpath.basename(name) == PAGES_INDEX_BASENAME:
            return name

    raise WaczImportError(
        "Invalid WACZ archive: could not locate the pages/pages.jsonl index "
        "in the manifest."
    )


def _parse_wacz_timestamp(value, line_number: int) -> datetime:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise WaczImportError(
            f"Corrupted WACZ pages index at line {line_number}: "
            "page record is missing the 'ts' timestamp."
        )

    # Numeric epoch (seconds / milliseconds / microseconds), as used by some
    # archivers and by Linkding's own timestamp parser.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return parse_timestamp(str(int(value)))
        except ValueError as exc:
            raise WaczImportError(
                f"Corrupted WACZ pages index at line {line_number}: "
                f"invalid timestamp {value!r}."
            ) from exc

    text = str(value).strip()
    try:
        return parse_timestamp(text)
    except ValueError:
        pass

    # RFC 3339 / ISO 8601, e.g. 2024-05-01T10:00:00Z
    iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise WaczImportError(
            f"Corrupted WACZ pages index at line {line_number}: "
            f"invalid timestamp {text!r}."
        ) from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _is_pages_header(record: dict) -> bool:
    format_value = str(record.get("format") or "")
    if format_value.startswith(PAGES_HEADER_FORMAT_PREFIX):
        return True
    # Collection header line: {"id": "pages", "title": "All Pages"}
    return not record.get("url") and record.get("id") == "pages"


def _page_from_record(record: dict, line_number: int) -> WaczPage:
    url = str(record.get("url") or "").strip()
    if not url:
        raise WaczImportError(
            f"Corrupted WACZ pages index at line {line_number}: "
            "page record is missing 'url'."
        )
    if len(url) > MAX_URL_LENGTH:
        raise WaczImportError(
            f"Corrupted WACZ pages index at line {line_number}: URL exceeds "
            f"{MAX_URL_LENGTH} characters."
        )

    try:
        _url_validator(url)
    except DjangoValidationError as exc:
        raise WaczImportError(
            f"Invalid page URL in WACZ pages index at line {line_number}: {url!r}."
        ) from exc

    title = str(record.get("title") or "").strip()
    if len(title) > MAX_TITLE_LENGTH:
        title = title[:MAX_TITLE_LENGTH]

    timestamp = _parse_wacz_timestamp(
        record.get("ts", record.get("timestamp")), line_number
    )

    return WaczPage(
        url=url,
        title=title,
        timestamp=timestamp,
        normalized_url=normalize_url(url),
    )


def _parse_pages_index(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_index_size: int,
    max_pages: int,
) -> list[WaczPage]:
    pages: list[WaczPage] = []
    seen_normalized: set[str] = set()
    line_number = 0
    total_bytes = 0

    with zf.open(info) as member:
        for raw_line in member:
            line_number += 1
            total_bytes += len(raw_line)
            if total_bytes > max_index_size:
                raise WaczImportError(
                    f"WACZ pages index exceeds the {_format_mib(max_index_size)} "
                    "MiB size limit."
                )

            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WaczImportError(
                    f"Corrupted WACZ pages index at line {line_number}: "
                    "not valid UTF-8."
                ) from exc

            stripped = line.strip()
            if not stripped:
                continue

            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise WaczImportError(
                    f"Corrupted WACZ pages index at line {line_number}: invalid JSON."
                ) from exc

            if not isinstance(record, dict):
                raise WaczImportError(
                    f"Corrupted WACZ pages index at line {line_number}: "
                    "record is not a JSON object."
                )

            if _is_pages_header(record):
                continue

            page = _page_from_record(record, line_number)

            # Deduplicate seed pages inside the same archive.
            if page.normalized_url in seen_normalized:
                logger.warning(
                    "Skipping duplicate seed page in WACZ index: %s", page.url
                )
                continue
            seen_normalized.add(page.normalized_url)

            if len(pages) >= max_pages:
                raise WaczImportError(
                    f"WACZ archive contains more than {max_pages} seed pages, "
                    "which exceeds the configured limit."
                )
            pages.append(page)

    if not pages:
        raise WaczImportError("WACZ pages index does not contain any seed pages.")

    return pages


def parse_wacz_archive(upload) -> WaczArchive:
    """
    Parse and fully validate a WACZ upload without persisting anything.

    Raises :class:`WaczImportError` for any malformed, unsafe or oversized
    archive. Returns the parsed seed pages plus the archive's identity hash.
    """
    stream = _as_binary_stream(upload)
    # Uploaded files may be positioned at EOF after multipart parsing; always
    # start reading from the beginning.
    with contextlib.suppress(AttributeError, OSError, ValueError):
        stream.seek(0)
    filename = _upload_filename(upload) if hasattr(upload, "name") else "archive.wacz"

    max_archive_size = _max_archive_size()

    declared_size = getattr(upload, "size", None)
    if isinstance(declared_size, int) and declared_size > max_archive_size:
        raise WaczImportError(
            f"WACZ archive is too large: {declared_size} bytes exceeds the "
            f"{_format_mib(max_archive_size)} MiB limit."
        )

    try:
        sha256, archive_size = _hash_and_measure(stream, max_archive_size)
        stream.seek(0)
    except OSError as exc:
        raise WaczImportError("Could not read the uploaded WACZ file.") from exc

    try:
        zf = zipfile.ZipFile(stream)
    except (zipfile.BadZipFile, OSError) as exc:
        raise WaczImportError(
            "The uploaded file is not a valid ZIP/WACZ archive."
        ) from exc

    try:
        with zf:
            infos = zf.infolist()
            _validate_zip_members(
                infos, _max_uncompressed_size(), _max_compression_ratio()
            )

            manifest_info = _find_manifest_info(infos)
            if manifest_info is None:
                raise WaczImportError(
                    "Invalid WACZ archive: missing the datapackage.json manifest."
                )

            manifest = _read_json_member(
                zf, manifest_info, _max_manifest_size(), "datapackage.json manifest"
            )
            if not isinstance(manifest, dict):
                raise WaczImportError(
                    "Invalid WACZ manifest: datapackage.json must contain a JSON object."
                )

            pages_path = _locate_pages_index(manifest, zf.namelist())
            try:
                pages_info = zf.getinfo(pages_path)
            except KeyError as exc:
                raise WaczImportError(
                    f"Invalid WACZ archive: pages index {pages_path!r} is missing."
                ) from exc

            pages = _parse_pages_index(
                zf, pages_info, _max_pages_index_size(), _max_pages()
            )
    except WaczImportError:
        raise
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, RuntimeError) as exc:
        # RuntimeError covers e.g. encrypted ZIP members that zipfile refuses
        # to decompress; all such cases are rejected as corrupt archives.
        raise WaczImportError(
            "The WACZ archive is corrupted and could not be read."
        ) from exc

    return WaczArchive(
        filename=filename,
        sha256=sha256,
        size=archive_size,
        pages=pages,
    )


def _create_or_match_bookmark(page: WaczPage, user: User) -> tuple[Bookmark, bool]:
    """
    Find the user's bookmark for the page URL (normalized), or create one.

    Lookups are strictly scoped to ``owner=user``; a URL bookmarked by another
    user is never matched or modified.
    """
    bookmark = (
        Bookmark.objects.filter(owner=user, url_normalized=page.normalized_url)
        .order_by("id")
        .first()
    )
    if bookmark is None:
        # Fall back to exact URL for legacy bookmarks without a normalized URL.
        bookmark = Bookmark.query_existing(user, page.url).first()

    if bookmark is not None:
        changed = False
        if page.title and bookmark.title != page.title:
            bookmark.title = page.title
            changed = True
        if page.timestamp is not None:
            if bookmark.date_added != page.timestamp:
                bookmark.date_added = page.timestamp
                changed = True
            if bookmark.date_modified != page.timestamp:
                bookmark.date_modified = page.timestamp
                changed = True
        if changed:
            bookmark.save()
        return bookmark, False

    bookmark = Bookmark(
        owner=user,
        url=page.url,
        title=page.title,
        date_added=page.timestamp or timezone.now(),
        date_modified=page.timestamp or timezone.now(),
        unread=False,
        shared=False,
    )
    # Validate field values (owner has no model-level validator).
    bookmark.clean_fields(exclude=["owner"])
    bookmark.save()
    return bookmark, True


def _find_archive_asset(
    bookmark: Bookmark, archive_sha256: str
) -> BookmarkAsset | None:
    return (
        BookmarkAsset.objects.filter(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE,
            source_hash=archive_sha256,
        )
        .order_by("id")
        .first()
    )


def _archive_display_name(filename: str) -> str:
    name = os.path.basename(str(filename or "").replace("\\", "/")).strip()
    # Remove control characters that would break HTTP headers / templates.
    name = "".join(char for char in name if ord(char) >= 32).strip()
    if not name:
        name = "archive.wacz"
    if not name.lower().endswith(WACZ_FILENAME_EXTENSION):
        name += WACZ_FILENAME_EXTENSION
    return name[: BookmarkAsset._meta.get_field("display_name").max_length]


def _sanitize_storage_char(char: str) -> str:
    if char.isascii() and (char.isalnum() or char in ("-", "_", ".")):
        return char
    return "_"


def _build_stored_filename(
    asset: BookmarkAsset, display_name: str, archive_sha256: str, bookmark_id: int
) -> str:
    stem, extension = os.path.splitext(display_name)
    if extension.lower() != WACZ_FILENAME_EXTENSION:
        extension = WACZ_FILENAME_EXTENSION
    sanitized_stem = "".join(_sanitize_storage_char(c) for c in stem)[:80] or "wacz"
    formatted_datetime = asset.date_created.strftime("%Y-%m-%d_%H%M%S")
    unique_suffix = get_random_string(8)
    return (
        f"{asset.asset_type}_{formatted_datetime}_{sanitized_stem}_"
        f"b{bookmark_id}_{archive_sha256[:12]}_{unique_suffix}{extension}"
    )


def _store_archive_asset(
    bookmark: Bookmark,
    archive: WaczArchive,
    upload,
    written_files: list[str],
) -> BookmarkAsset:
    display_name = _archive_display_name(archive.filename)
    asset = BookmarkAsset(
        bookmark=bookmark,
        asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE,
        date_created=timezone.now(),
        content_type=WACZ_ASSET_CONTENT_TYPE,
        display_name=display_name,
        status=BookmarkAsset.STATUS_COMPLETE,
        gzip=False,
        source_hash=archive.sha256,
    )

    stored_filename = _build_stored_filename(
        asset, display_name, archive.sha256, bookmark.id
    )
    asset_folder = settings.LD_ASSET_FOLDER
    os.makedirs(asset_folder, exist_ok=True)
    filepath = os.path.join(asset_folder, stored_filename)

    # Each asset owns its physical file (unique name), so deleting one
    # attachment can never remove a file shared with another bookmark/user.
    try:
        upload.seek(0)
        with open(filepath, "wb") as output:
            shutil.copyfileobj(upload, output, length=STREAM_CHUNK_SIZE)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.remove(filepath)
        raise WaczImportError("Failed to store the WACZ archive file.") from exc

    if os.path.getsize(filepath) != archive.size:
        with contextlib.suppress(OSError):
            os.remove(filepath)
        raise WaczImportError(
            "Failed to store the WACZ archive file: size verification failed."
        )

    # Track the file before saving the row so a database failure is still
    # cleaned up by the caller's failure handler.
    written_files.append(filepath)
    asset.file = stored_filename
    asset.save()
    return asset


def _remove_written_files(paths: list[str]) -> None:
    for filepath in paths:
        try:
            os.remove(filepath)
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning(
                "Failed to remove orphaned WACZ asset file: %s",
                filepath,
                exc_info=True,
            )


def import_wacz(upload, user: User) -> WaczImportResult:
    """
    Import a WACZ archive for ``user``.

    Parsing and validation complete before any write. Bookmark creation/matching
    and asset rows are committed in one transaction; physical files for assets
    created in a failed attempt are cleaned up. Re-importing the same archive
    matches the existing bookmarks and assets instead of duplicating them.
    """
    # Normalize bytes / path-like inputs once so both parsing and file storage
    # operate on a seekable binary stream.
    stream = _as_binary_stream(upload)
    archive = parse_wacz_archive(stream)

    result = WaczImportResult(
        total=len(archive.pages),
        archive_sha256=archive.sha256,
        archive_filename=_archive_display_name(archive.filename),
        pages=archive.pages,
    )
    written_files: list[str] = []

    try:
        with transaction.atomic():
            for page in archive.pages:
                bookmark, created = _create_or_match_bookmark(page, user)
                if created:
                    result.created += 1
                else:
                    result.matched += 1

                existing_asset = _find_archive_asset(bookmark, archive.sha256)
                if existing_asset is not None:
                    result.assets_reused += 1
                    continue

                _store_archive_asset(bookmark, archive, stream, written_files)
                result.assets_created += 1
    except Exception:
        # Roll back the database transaction and remove any files already
        # written for this attempt so no partial batch remains.
        _remove_written_files(written_files)
        raise

    logger.info(
        "Imported WACZ archive '%s' for user '%s': %d pages (%d created, "
        "%d matched), %d attachments created, %d reused (sha256=%s)",
        result.archive_filename,
        user.username,
        result.total,
        result.created,
        result.matched,
        result.assets_created,
        result.assets_reused,
        result.archive_sha256[:12],
    )

    # Mirror the Netscape importer: schedule favicon/preview loading for the
    # user's bookmarks; the schedulers themselves no-op unless the profile
    # has the corresponding feature enabled.
    tasks.schedule_bookmarks_without_favicons(user)
    tasks.schedule_bookmarks_without_previews(user)

    return result


def import_wacz_file(filepath: str | os.PathLike, user: User) -> WaczImportResult:
    """Convenience wrapper used by the management command and scripts."""
    with open(filepath, "rb") as handle:
        return import_wacz(handle, user)
