import hashlib
import io
import json
import os
import zipfile
from datetime import UTC, datetime

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from bookmarks.models import Bookmark, BookmarkAsset
from bookmarks.services import wacz
from bookmarks.services.wacz import WaczImportError
from bookmarks.tests.helpers import BookmarkFactoryMixin, disable_logging

PAGE_ONE = {
    "id": "page-one",
    "url": "https://example.com/page-one",
    "title": "Example Page One",
    "ts": "2024-05-01T10:00:00Z",
}
PAGE_TWO = {
    "id": "page-two",
    "url": "https://example.org/page-two",
    "title": "Example Page Two",
    "ts": "2024-05-02T11:30:00Z",
}


def _warc_record(page: dict) -> bytes:
    body = f"<html><head><title>{page['title']}</title></head><body>content</body></html>".encode()
    http_payload = (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    headers = (
        b"WARC/1.1\r\n"
        b"WARC-Type: response\r\n"
        b"WARC-Record-ID: <urn:uuid:11111111-1111-4111-8111-111111111111>\r\n"
        b"WARC-Date: " + page["ts"].encode() + b"\r\n"
        b"WARC-Target-URI: " + page["url"].encode() + b"\r\n"
        b"Content-Type: application/http; msgtype=response\r\n"
        b"Content-Length: " + str(len(http_payload)).encode() + b"\r\n"
        b"\r\n"
    )
    return headers + http_payload + b"\r\n\r\n"


def build_wacz_bytes(
    pages=None,
    *,
    extra_members=(),
    manifest=None,
    manifest_raw=None,
    pages_jsonl=None,
    include_manifest=True,
    include_warc=True,
):
    """Build a WACZ archive in memory.

    ``extra_members`` is an iterable of ``(arcname, data[, compress_type])``
    used to craft malicious / bomb members.
    """
    if pages is None:
        pages = [PAGE_ONE, PAGE_TWO]

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_warc:
            warc = b"".join(_warc_record(page) for page in pages)
            # Already compressed capture data is stored without recompression.
            zf.writestr("archive/data.warc", warc, compress_type=zipfile.ZIP_STORED)

        cdxj = "".join(
            f"{page['url']} {page['ts']} follow\n" for page in pages
        ).encode()
        zf.writestr("indexes/pages.cdxj", cdxj)

        if pages_jsonl is not None:
            zf.writestr("pages/pages.jsonl", pages_jsonl)
        else:
            lines = [
                json.dumps(
                    {"format": "json-pages-1.0", "id": "pages", "title": "All Pages"}
                )
            ]
            for index, page in enumerate(pages):
                record = {
                    "id": page.get("id", f"page-{index + 1}"),
                    "url": page["url"],
                    "title": page.get("title", ""),
                    "ts": page["ts"],
                }
                lines.append(json.dumps(record))
            zf.writestr("pages/pages.jsonl", ("\n".join(lines) + "\n").encode())

        if manifest_raw is not None:
            zf.writestr("datapackage.json", manifest_raw)
        elif include_manifest:
            resources = [
                {
                    "name": "pages",
                    "path": "pages/pages.jsonl",
                    "mediatype": "application/x-ndjson",
                },
                {
                    "name": "data.warc",
                    "path": "archive/data.warc",
                    "mediatype": "application/warc",
                },
                {
                    "name": "pages.cdxj",
                    "path": "indexes/pages.cdxj",
                    "mediatype": "application/x-cdxj",
                },
            ]
            document = {
                "profile": "data-package",
                "wacz_version": "1.1.1",
                "title": "Test WACZ archive",
                "resources": resources,
            }
            if manifest is not None:
                document.update(manifest)
            zf.writestr("datapackage.json", json.dumps(document).encode())

        for member in extra_members:
            arcname, data = member[0], member[1]
            compress_type = member[2] if len(member) > 2 else zipfile.ZIP_DEFLATED
            zf.writestr(arcname, data, compress_type=compress_type)

    return buffer.getvalue()


def make_upload(data: bytes, name: str = "two-pages.wacz"):
    return SimpleUploadedFile(name, data, content_type="application/zip")


class WaczImportServiceTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self) -> None:
        self.setup_temp_assets_dir()
        self.user = self.get_or_create_test_user()
        self.wacz_data = build_wacz_bytes()
        self.wacz_sha256 = hashlib.sha256(self.wacz_data).hexdigest()

    def import_archive(self, data=None, user=None):
        data = self.wacz_data if data is None else data
        user = self.user if user is None else user
        return wacz.import_wacz(make_upload(data), user)

    def test_valid_two_page_archive_creates_two_bookmarks_and_two_attachments(self):
        result = self.import_archive()

        self.assertEqual(result.total, 2)
        self.assertEqual(result.created, 2)
        self.assertEqual(result.matched, 0)
        self.assertEqual(result.assets_created, 2)
        self.assertEqual(result.assets_reused, 0)
        self.assertEqual(result.archive_sha256, self.wacz_sha256)
        self.assertEqual(result.archive_filename, "two-pages.wacz")

        bookmarks = Bookmark.objects.filter(owner=self.user).order_by("url")
        self.assertEqual(bookmarks.count(), 2)

        bookmark_one = Bookmark.objects.get(owner=self.user, url=PAGE_ONE["url"])
        self.assertEqual(bookmark_one.title, PAGE_ONE["title"])
        expected_ts_one = datetime(2024, 5, 1, 10, 0, 0, tzinfo=UTC)
        self.assertEqual(bookmark_one.date_added, expected_ts_one)
        self.assertEqual(bookmark_one.date_modified, expected_ts_one)
        self.assertFalse(bookmark_one.shared)
        self.assertFalse(bookmark_one.unread)
        self.assertEqual(bookmark_one.url_normalized, PAGE_ONE["url"])

        bookmark_two = Bookmark.objects.get(owner=self.user, url=PAGE_TWO["url"])
        self.assertEqual(bookmark_two.title, PAGE_TWO["title"])
        self.assertEqual(
            bookmark_two.date_added,
            datetime(2024, 5, 2, 11, 30, 0, tzinfo=UTC),
        )

        assets = BookmarkAsset.objects.filter(bookmark__owner=self.user)
        self.assertEqual(assets.count(), 2)

        for bookmark in (bookmark_one, bookmark_two):
            asset = BookmarkAsset.objects.get(
                bookmark=bookmark, asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE
            )
            self.assertEqual(asset.source_hash, self.wacz_sha256)
            self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
            self.assertFalse(asset.gzip)
            self.assertEqual(asset.content_type, "application/wacz")
            self.assertEqual(asset.display_name, "two-pages.wacz")
            self.assertEqual(asset.download_name, "two-pages.wacz")
            filepath = os.path.join(self.assets_dir, asset.file)
            self.assertTrue(os.path.isfile(filepath))
            with open(filepath, "rb") as handle:
                self.assertEqual(handle.read(), self.wacz_data)

    def test_import_accepts_raw_bytes(self):
        result = wacz.import_wacz(self.wacz_data, self.user)
        self.assertEqual(result.total, 2)
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)

    def test_repeated_import_does_not_duplicate_bookmarks_or_attachments(self):
        first = self.import_archive()
        self.assertEqual(first.assets_created, 2)

        wacz_files = [
            name
            for name in os.listdir(self.assets_dir)
            if name.startswith(BookmarkAsset.TYPE_WACZ_ARCHIVE + "_")
        ]
        self.assertEqual(len(wacz_files), 2)
        files_after_first = sorted(os.listdir(self.assets_dir))

        second = self.import_archive()

        self.assertEqual(second.total, 2)
        self.assertEqual(second.created, 0)
        self.assertEqual(second.matched, 2)
        self.assertEqual(second.assets_created, 0)
        self.assertEqual(second.assets_reused, 2)

        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=self.user).count(), 2
        )
        # No additional physical files were written on the repeat import.
        self.assertEqual(sorted(os.listdir(self.assets_dir)), files_after_first)

    def test_existing_bookmark_with_same_url_is_matched_and_attachment_added(self):
        existing = self.setup_bookmark(
            user=self.user,
            url="https://example.com/page-one/",  # trailing slash normalizes away
            title="Manually edited title",
        )

        result = self.import_archive()

        self.assertEqual(result.created, 1)
        self.assertEqual(result.matched, 1)
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)

        existing.refresh_from_db()
        self.assertEqual(existing.title, PAGE_ONE["title"])
        asset = BookmarkAsset.objects.get(
            bookmark=existing, asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE
        )
        self.assertEqual(asset.source_hash, self.wacz_sha256)
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=self.user).count(), 2
        )

    @disable_logging
    def test_malicious_member_path_is_rejected_without_half_batch(self):
        malicious = build_wacz_bytes(
            extra_members=[("../../../tmp/wacz-evil-member.txt", b"pwned")]
        )

        with self.assertRaises(WaczImportError) as context:
            self.import_archive(malicious)
        self.assertIn("Path traversal", str(context.exception))

        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 0)
        self.assertEqual(BookmarkAsset.objects.count(), 0)
        self.assertEqual(os.listdir(self.assets_dir), [])

    @disable_logging
    def test_unsafe_member_paths_are_all_rejected(self):
        unsafe_names = [
            "/tmp/wacz-evil-absolute.txt",
            "..\\..\\wacz-evil-backslash.txt",
            "foo/../../wacz-evil-nested.txt",
            "C:/Windows/Temp/wacz-evil-drive.txt",
            "pages/../../etc/passwd",
        ]
        for evil_name in unsafe_names:
            with self.subTest(evil_name=evil_name):
                data = build_wacz_bytes(extra_members=[(evil_name, b"pwned")])
                with self.assertRaises(WaczImportError):
                    wacz.import_wacz(make_upload(data), self.user)
                self.assertEqual(Bookmark.objects.count(), 0)
                self.assertEqual(BookmarkAsset.objects.count(), 0)

    @disable_logging
    def test_symlink_member_is_rejected(self):
        # Craft a ZIP entry whose Unix mode marks it as a symbolic link.
        data = build_wacz_bytes()
        buffer = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(data), "r") as source,
            zipfile.ZipFile(buffer, "w") as target,
        ):
            for info in source.infolist():
                target.writestr(info, source.read(info.filename))
            symlink_info = zipfile.ZipInfo("evil-link")
            symlink_info.external_attr = (0o120777 & 0xFFFF) << 16
            target.writestr(symlink_info, b"../../../etc/passwd")
        with self.assertRaises(WaczImportError) as context:
            wacz.import_wacz(make_upload(buffer.getvalue()), self.user)
        self.assertIn("symbolic link", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @override_settings(LD_WACZ_MAX_COMPRESSION_RATIO=10)
    @disable_logging
    def test_compression_bomb_ratio_is_rejected(self):
        bomb = build_wacz_bytes(extra_members=[("bomb.bin", b"0" * (2 * 1024 * 1024))])
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(bomb)
        self.assertIn("Compression bomb", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertEqual(BookmarkAsset.objects.count(), 0)

    @override_settings(LD_WACZ_MAX_UNCOMPRESSED_SIZE=512)
    @disable_logging
    def test_total_uncompressed_size_limit_is_enforced(self):
        with self.assertRaises(WaczImportError) as context:
            self.import_archive()
        self.assertIn("decompressed content is too large", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @override_settings(LD_WACZ_MAX_FILE_SIZE=1024)
    @disable_logging
    def test_upload_size_limit_is_enforced(self):
        with self.assertRaises(WaczImportError) as context:
            self.import_archive()
        self.assertIn("too large", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_corrupt_manifest_json_is_rejected(self):
        data = build_wacz_bytes(manifest_raw=b"{this is not valid json")
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("manifest", str(context.exception).lower())
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertEqual(BookmarkAsset.objects.count(), 0)

    @disable_logging
    def test_missing_manifest_is_rejected(self):
        data = build_wacz_bytes(include_manifest=False)
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("datapackage.json", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_manifest_pointing_at_missing_pages_index_is_rejected(self):
        data = build_wacz_bytes(
            manifest={
                "resources": [{"name": "pages", "path": "pages/does-not-exist.jsonl"}]
            }
        )
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("missing pages index", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_corrupt_pages_jsonl_line_is_rejected(self):
        corrupt_index = (
            json.dumps(
                {"format": "json-pages-1.0", "id": "pages", "title": "All Pages"}
            )
            + "\n"
            + json.dumps(PAGE_ONE)
            + "\n"
            + "{broken json line\n"
        ).encode()
        data = build_wacz_bytes(pages_jsonl=corrupt_index)
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("pages index", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertEqual(BookmarkAsset.objects.count(), 0)

    @disable_logging
    def test_page_with_invalid_timestamp_is_rejected(self):
        bad_page = dict(PAGE_ONE, ts="not-a-timestamp")
        data = build_wacz_bytes(pages=[bad_page])
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("timestamp", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_page_without_url_is_rejected(self):
        index = (
            json.dumps({"format": "json-pages-1.0", "id": "pages"})
            + "\n"
            + json.dumps({"title": "No URL page", "ts": "2024-01-01T00:00:00Z"})
            + "\n"
        ).encode()
        data = build_wacz_bytes(pages_jsonl=index)
        with self.assertRaises(WaczImportError):
            self.import_archive(data)
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_archive_without_pages_is_rejected(self):
        data = build_wacz_bytes(pages=[])
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(data)
        self.assertIn("seed pages", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    @disable_logging
    def test_non_zip_file_is_rejected(self):
        with self.assertRaises(WaczImportError) as context:
            self.import_archive(b"this is plain text, not a zip archive")
        self.assertIn("not a valid ZIP/WACZ", str(context.exception))
        self.assertEqual(Bookmark.objects.count(), 0)

    def test_cross_user_same_url_is_isolated(self):
        other_user = self.setup_user(name="wacz-other-user")

        self.import_archive(user=self.user)
        self.import_archive(user=other_user)

        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(Bookmark.objects.filter(owner=other_user).count(), 2)
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=self.user).count(), 2
        )
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=other_user).count(), 2
        )

        own_asset = BookmarkAsset.objects.filter(
            bookmark__owner=self.user, asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE
        ).first()
        other_asset = BookmarkAsset.objects.filter(
            bookmark__owner=other_user, asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE
        ).first()
        self.assertNotEqual(own_asset.file, other_asset.file)
        self.assertTrue(os.path.isfile(os.path.join(self.assets_dir, own_asset.file)))
        self.assertTrue(os.path.isfile(os.path.join(self.assets_dir, other_asset.file)))
        # Both users store the same archive content under their own attachment.
        with open(os.path.join(self.assets_dir, own_asset.file), "rb") as handle:
            self.assertEqual(handle.read(), self.wacz_data)
        with open(os.path.join(self.assets_dir, other_asset.file), "rb") as handle:
            self.assertEqual(handle.read(), self.wacz_data)


class WaczImportViewTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self) -> None:
        self.setup_temp_assets_dir()
        self.user = self.get_or_create_test_user()
        self.client.force_login(self.user)
        self.wacz_data = build_wacz_bytes()

    def test_settings_page_renders_wacz_import_form(self):
        response = self.client.get(reverse("linkding:settings.general"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Import WACZ archive")
        self.assertContains(response, reverse("linkding:settings.import_wacz"))
        expected_mb = settings.LD_WACZ_MAX_FILE_SIZE // (1024 * 1024)
        self.assertContains(response, f"Maximum archive size: {expected_mb} MB")

    def test_wacz_import_view_imports_two_pages(self):
        response = self.client.post(
            reverse("linkding:settings.import_wacz"),
            {"wacz_file": make_upload(self.wacz_data)},
            follow=True,
        )

        self.assertRedirects(response, reverse("linkding:settings.general"))
        self.assertContains(response, "2 bookmarks were successfully imported.")
        self.assertContains(response, "WACZ archive")
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=self.user).count(), 2
        )

    def test_wacz_import_view_accepts_generic_file_field(self):
        response = self.client.post(
            reverse("linkding:settings.import_wacz"),
            {"import_file": make_upload(self.wacz_data)},
            follow=True,
        )
        self.assertContains(response, "2 bookmarks were successfully imported.")
        self.assertEqual(Bookmark.objects.count(), 2)

    def test_legacy_import_endpoint_auto_detects_wacz(self):
        response = self.client.post(
            reverse("linkding:settings.import"),
            {"import_file": make_upload(self.wacz_data, name="browser-export.wacz")},
            follow=True,
        )

        self.assertRedirects(response, reverse("linkding:settings.general"))
        self.assertContains(response, "2 bookmarks were successfully imported.")
        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(
            BookmarkAsset.objects.filter(bookmark__owner=self.user).count(), 2
        )

    @disable_logging
    def test_wacz_view_reports_malicious_archive_and_leaves_no_data(self):
        malicious = build_wacz_bytes(
            extra_members=[("../../evil-member.txt", b"pwned")]
        )
        response = self.client.post(
            reverse("linkding:settings.import_wacz"),
            {"wacz_file": make_upload(malicious)},
            follow=True,
        )

        self.assertRedirects(response, reverse("linkding:settings.general"))
        self.assertContains(response, "WACZ import failed:")
        self.assertContains(response, "Path traversal")
        self.assertEqual(Bookmark.objects.count(), 0)
        self.assertEqual(BookmarkAsset.objects.count(), 0)
        self.assertEqual(os.listdir(self.assets_dir), [])

    def test_wacz_view_requires_file(self):
        response = self.client.post(
            reverse("linkding:settings.import_wacz"), follow=True
        )
        self.assertRedirects(response, reverse("linkding:settings.general"))
        self.assertContains(response, "Please select a WACZ archive file to import.")
        self.assertEqual(Bookmark.objects.count(), 0)

    def test_wacz_view_requires_authentication(self):
        self.client.logout()
        response = self.client.post(
            reverse("linkding:settings.import_wacz"),
            {"wacz_file": make_upload(self.wacz_data)},
            follow=True,
        )
        self.assertRedirects(
            response,
            reverse("login") + "?next=" + reverse("linkding:settings.import_wacz"),
        )

    def test_wacz_asset_download_is_owner_only_and_streams_original_bytes(self):
        wacz.import_wacz(make_upload(self.wacz_data), self.user)
        asset = (
            BookmarkAsset.objects.filter(
                bookmark__owner=self.user,
                asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE,
            )
            .order_by("id")
            .first()
        )
        self.assertIsNotNone(asset)

        response = self.client.get(reverse("linkding:assets.view", args=[asset.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertEqual(b"".join(response.streaming_content), self.wacz_data)
        self.assertEqual(response["Content-Type"], "application/wacz")
        self.assertIn(
            'attachment; filename="two-pages.wacz"',
            response["Content-Disposition"],
        )

        # Another authenticated user cannot download the private archive.
        other_user = self.setup_user(name="wacz-intruder")
        self.client.force_login(other_user)
        response = self.client.get(reverse("linkding:assets.view", args=[asset.id]))
        self.assertEqual(response.status_code, 404)

        # The owner can still download after the cross-user attempt.
        self.client.force_login(self.user)
        response = self.client.get(reverse("linkding:assets.view", args=[asset.id]))
        self.assertEqual(response.status_code, 200)


class ImportWaczCommandTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self) -> None:
        self.setup_temp_assets_dir()
        self.user = self.get_or_create_test_user()

    def test_command_imports_wacz_file(self):
        data = build_wacz_bytes()
        archive_path = os.path.join(self.assets_dir, "command-archive.wacz")
        with open(archive_path, "wb") as handle:
            handle.write(data)

        call_command("import_wacz", archive_path, self.user.username)

        self.assertEqual(Bookmark.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(
            BookmarkAsset.objects.filter(
                bookmark__owner=self.user,
                asset_type=BookmarkAsset.TYPE_WACZ_ARCHIVE,
            ).count(),
            2,
        )
