import json
import os
import sqlite3
import zipfile

import pytest
from django.core.management import call_command

from bookmarks.services import backup


def _make_database(path: str, journal_mode: str = "wal"):
    """Create a SQLite database with one committed row in WAL mode."""
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA journal_mode={journal_mode}")
    connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, label TEXT)")
    connection.execute("INSERT INTO records (label) VALUES (?)", ("main-record",))
    connection.commit()
    return connection


def _make_tasks_database(path: str):
    """
    Create a Huey-style tasks.sqlite3 with one pending task. The schema
    mirrors huey.storage.SqliteStorage.
    """
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=wal")
    connection.execute(
        "create table if not exists kv ("
        "queue text not null, key text not null, value blob not null, "
        "primary key(queue, key))"
    )
    connection.execute(
        "create table if not exists schedule ("
        "id integer not null primary key, queue text not null, "
        "data blob not null, timestamp real not null)"
    )
    connection.execute(
        "create table if not exists task ("
        "id integer not null primary key, queue text not null, "
        "data blob not null, priority real not null default 0.0)"
    )
    connection.execute(
        "create table if not exists counter ("
        "queue text not null, key text not null, "
        "value integer not null default 0, primary key(queue, key))"
    )
    connection.execute(
        "INSERT INTO task (queue, data, priority) VALUES (?, ?, ?)",
        ("huey", b"pending-snapshot-task", 0.0),
    )
    connection.commit()
    return connection


@pytest.fixture
def data_folder(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    main_db = _make_database(str(folder / "db.sqlite3"))
    tasks_db = _make_tasks_database(str(folder / "tasks.sqlite3"))
    # Keep both connections open, so the services are "running" and hot
    # -wal/-shm files exist while the backup is taken.
    yield folder
    main_db.close()
    tasks_db.close()


@pytest.fixture
def backup_file(tmp_path):
    return tmp_path / "backup.zip"


def _read_manifest(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        return json.loads(archive.read(backup.MANIFEST_FILENAME))


def _extract_database(archive_path, name, target_path):
    with (
        zipfile.ZipFile(archive_path) as archive,
        archive.open(name) as source,
        open(target_path, "wb") as target,
    ):
        target.write(source.read())


class TestCreateFullBackup:
    def test_backs_up_both_databases_with_manifest(self, data_folder, backup_file):
        manifest = backup.create_full_backup(str(backup_file), str(data_folder))

        assert backup_file.exists()
        with zipfile.ZipFile(backup_file) as archive:
            names = archive.namelist()
            assert "db.sqlite3" in names
            assert "tasks.sqlite3" in names
            # The manifest must be the last entry, marking a complete archive.
            assert names[-1] == backup.MANIFEST_FILENAME
            # Hot WAL/SHM files must never be archived as standalone files.
            assert not any(
                name.endswith(("-wal", "-shm", "-journal")) for name in names
            )

        assert manifest["format_version"] == backup.BACKUP_FORMAT_VERSION
        archived = {entry["name"]: entry for entry in manifest["files"]}
        assert set(archived) == {"db.sqlite3", "tasks.sqlite3"}
        for entry in archived.values():
            assert entry["type"] == "database"
            assert entry["size"] > 0
            assert len(entry["sha256"]) == 64

    def test_includes_committed_wal_content_from_live_databases(
        self, data_folder, backup_file, tmp_path
    ):
        # Both databases still have open connections (service running).
        # Write an additional committed row that may sit in the WAL when
        # the backup runs.
        main_connection = sqlite3.connect(str(data_folder / "db.sqlite3"))
        main_connection.execute(
            "INSERT INTO records (label) VALUES (?)", ("wal-record",)
        )
        main_connection.commit()
        main_connection.close()

        tasks_connection = sqlite3.connect(str(data_folder / "tasks.sqlite3"))
        tasks_connection.execute(
            "INSERT INTO task (queue, data, priority) VALUES (?, ?, ?)",
            ("huey", b"second-pending-task", 0.0),
        )
        tasks_connection.commit()
        tasks_connection.close()

        # The hot WAL files should exist alongside the main database files.
        assert os.path.exists(str(data_folder / "db.sqlite3-wal"))

        backup.create_full_backup(str(backup_file), str(data_folder))

        restored_main = tmp_path / "restored-db.sqlite3"
        restored_tasks = tmp_path / "restored-tasks.sqlite3"
        _extract_database(backup_file, "db.sqlite3", restored_main)
        _extract_database(backup_file, "tasks.sqlite3", restored_tasks)

        with sqlite3.connect(restored_main) as connection:
            labels = {row[0] for row in connection.execute("SELECT label FROM records")}
        assert labels == {"main-record", "wal-record"}

        with sqlite3.connect(restored_tasks) as connection:
            task_count = connection.execute("SELECT COUNT(*) FROM task").fetchone()[0]
            pending = {row[0] for row in connection.execute("SELECT data FROM task")}
        assert task_count == 2
        assert pending == {b"pending-snapshot-task", b"second-pending-task"}

    def test_backs_up_asset_folders_with_relative_paths(self, data_folder, backup_file):
        nested = data_folder / "assets" / "nested"
        nested.mkdir(parents=True)
        (nested / "snapshot.html").write_text("<html>snapshot</html>")
        (data_folder / "favicons").mkdir()
        (data_folder / "favicons" / "icon.png").write_bytes(b"png-data")
        # previews folder missing on purpose -> skipped, not an error.

        backup.create_full_backup(str(backup_file), str(data_folder))

        manifest = _read_manifest(backup_file)
        names = {entry["name"] for entry in manifest["files"]}
        assert "assets/nested/snapshot.html" in names
        assert "favicons/icon.png" in names
        assert not any(name.startswith("previews/") for name in names)

    def test_missing_database_fails_without_creating_archive(
        self, data_folder, backup_file
    ):
        (data_folder / "tasks.sqlite3").unlink()

        with pytest.raises(backup.BackupError, match="tasks.sqlite3"):
            backup.create_full_backup(str(backup_file), str(data_folder))

        assert not backup_file.exists()
        # No leftover temp archive either.
        assert not list(backup_file.parent.glob(".backup-*.tmp"))

    def test_copy_failure_aborts_and_leaves_no_archive(self, data_folder, backup_file):
        # An existing archive at the destination must survive the failure.
        backup_file.write_bytes(b"previous-good-backup")

        original = backup.backup_sqlite_database

        def failing_backup(source_path, target_path, progress=None):
            if source_path.endswith("tasks.sqlite3"):
                raise backup.BackupError("simulated copy failure")
            return original(source_path, target_path, progress)

        backup.backup_sqlite_database = failing_backup
        try:
            with pytest.raises(backup.BackupError, match="simulated copy failure"):
                backup.create_full_backup(str(backup_file), str(data_folder))
        finally:
            backup.backup_sqlite_database = original

        # No incomplete archive is published...
        assert backup_file.read_bytes() == b"previous-good-backup"
        # ...and no temp files are left behind.
        assert not list(backup_file.parent.glob(".backup-*.tmp"))

    def test_management_command_creates_backup(self, data_folder, backup_file):
        call_command(
            "full_backup",
            str(backup_file),
            "--data-folder",
            str(data_folder),
        )
        assert backup_file.exists()
        verification = backup.verify_backup_archive(str(backup_file))
        assert verification["legacy"] is False

    def test_verify_backup_command_accepts_valid_archive(
        self, data_folder, backup_file, capsys
    ):
        backup.create_full_backup(str(backup_file), str(data_folder))

        call_command("verify_backup", str(backup_file))

        output = capsys.readouterr().out
        assert "is valid" in output
        assert "2 files verified" in output

    def test_verify_backup_command_reports_legacy_archive(
        self, data_folder, tmp_path, capsys
    ):
        legacy = tmp_path / "legacy.zip"
        with zipfile.ZipFile(legacy, "w") as archive:
            archive.write(str(data_folder / "db.sqlite3"), "db.sqlite3")

        call_command("verify_backup", str(legacy))

        output = capsys.readouterr().out
        assert "legacy backup" in output

    def test_restore_backup_command_roundtrip(self, data_folder, backup_file, tmp_path):
        backup.create_full_backup(str(backup_file), str(data_folder))
        target = tmp_path / "restore-target"

        call_command(
            "restore_backup",
            str(backup_file),
            "--data-folder",
            str(target),
        )

        with sqlite3.connect(target / "tasks.sqlite3") as connection:
            task_count = connection.execute("SELECT COUNT(*) FROM task").fetchone()[0]
        assert task_count == 1


class TestVerifyBackupArchive:
    def test_verifies_checksums_and_database_integrity(self, data_folder, backup_file):
        backup.create_full_backup(str(backup_file), str(data_folder))

        result = backup.verify_backup_archive(str(backup_file))
        assert result["legacy"] is False
        assert result["format_version"] == backup.BACKUP_FORMAT_VERSION
        databases = {
            entry["name"] for entry in result["files"] if entry["type"] == "database"
        }
        assert databases == {"db.sqlite3", "tasks.sqlite3"}

    def test_detects_tampered_database(self, data_folder, backup_file):
        backup.create_full_backup(str(backup_file), str(data_folder))

        # Replace the archived database with different bytes while keeping
        # the original manifest.
        rebuilt = backup_file.with_name("tampered.zip")
        with zipfile.ZipFile(backup_file) as source:
            manifest = json.loads(source.read(backup.MANIFEST_FILENAME))
            with zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_DEFLATED) as target:
                for info in source.infolist():
                    if info.filename == "db.sqlite3":
                        target.writestr("db.sqlite3", b"not the real database")
                    elif info.filename != backup.MANIFEST_FILENAME:
                        target.writestr(info.filename, source.read(info.filename))
                target.writestr(backup.MANIFEST_FILENAME, json.dumps(manifest))

        with pytest.raises(backup.BackupError, match="(Checksum|Size) mismatch"):
            backup.verify_backup_archive(str(rebuilt))

    def test_detects_archive_missing_manifest_entry(self, data_folder, tmp_path):
        backup_file = tmp_path / "backup.zip"
        backup.create_full_backup(str(backup_file), str(data_folder))

        rebuilt = tmp_path / "incomplete.zip"
        with (
            zipfile.ZipFile(backup_file) as source,
            zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_DEFLATED) as target,
        ):
            for info in source.infolist():
                if info.filename == "tasks.sqlite3":
                    continue
                target.writestr(info.filename, source.read(info.filename))

        with pytest.raises(backup.BackupError, match="missing file"):
            backup.verify_backup_archive(str(rebuilt))

    def test_recognizes_legacy_backup(self, data_folder, tmp_path):
        # Simulate a backup produced by an older linkding version: zip with
        # the main database, no manifest and no tasks database.
        legacy = tmp_path / "legacy.zip"
        with zipfile.ZipFile(legacy, "w") as archive:
            archive.write(str(data_folder / "db.sqlite3"), "db.sqlite3")

        result = backup.verify_backup_archive(str(legacy))
        assert result["legacy"] is True
        assert result["format_version"] == backup.LEGACY_BACKUP_FORMAT_VERSION
        assert "db.sqlite3" in result["files"]

    def test_rejects_truncated_archive(self, backup_file):
        backup_file.write_bytes(b"this is not a zip file")
        with pytest.raises(backup.BackupError, match="not a valid zip"):
            backup.verify_backup_archive(str(backup_file))


class TestRestoreBackupArchive:
    def test_restore_roundtrip_recovers_data_and_task_count(
        self, data_folder, backup_file, tmp_path
    ):
        backup.create_full_backup(str(backup_file), str(data_folder))

        restored_folder = tmp_path / "restored-data"
        result = backup.restore_backup_archive(str(backup_file), str(restored_folder))
        assert result["legacy"] is False

        with sqlite3.connect(restored_folder / "db.sqlite3") as connection:
            record_count = connection.execute(
                "SELECT COUNT(*) FROM records"
            ).fetchone()[0]
            labels = {row[0] for row in connection.execute("SELECT label FROM records")}
        assert record_count == 1
        assert labels == {"main-record"}

        with sqlite3.connect(restored_folder / "tasks.sqlite3") as connection:
            task_count = connection.execute("SELECT COUNT(*) FROM task").fetchone()[0]
            pending = {row[0] for row in connection.execute("SELECT data FROM task")}
        assert task_count == 1
        assert pending == {b"pending-snapshot-task"}

    def test_refuses_to_overwrite_existing_data_without_flag(
        self, data_folder, backup_file, tmp_path
    ):
        backup.create_full_backup(str(backup_file), str(data_folder))
        target = tmp_path / "restore-target"
        target.mkdir()
        (target / "db.sqlite3").write_bytes(b"existing database")

        with pytest.raises(backup.BackupError, match="overwrite existing files"):
            backup.restore_backup_archive(str(backup_file), str(target))

        assert (target / "db.sqlite3").read_bytes() == b"existing database"

    def test_overwrite_flag_replaces_existing_data(
        self, data_folder, backup_file, tmp_path
    ):
        backup.create_full_backup(str(backup_file), str(data_folder))
        target = tmp_path / "restore-target"
        target.mkdir()
        (target / "db.sqlite3").write_bytes(b"existing database")

        backup.restore_backup_archive(str(backup_file), str(target), overwrite=True)

        with sqlite3.connect(target / "db.sqlite3") as connection:
            count = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        assert count == 1

    def test_restores_legacy_backup_with_warning_result(self, data_folder, tmp_path):
        legacy = tmp_path / "legacy.zip"
        with zipfile.ZipFile(legacy, "w") as archive:
            archive.write(str(data_folder / "db.sqlite3"), "db.sqlite3")

        target = tmp_path / "restored-data"
        result = backup.restore_backup_archive(str(legacy), str(target))

        assert result["legacy"] is True
        assert (target / "db.sqlite3").exists()

    def test_rejects_path_traversal_entry(self, data_folder, backup_file, tmp_path):
        backup.create_full_backup(str(backup_file), str(data_folder))

        # Build a manifest-consistent archive that additionally contains a
        # path traversal entry, so verification passes and the safety check
        # during restore has to reject it.
        malicious = tmp_path / "malicious.zip"
        with zipfile.ZipFile(backup_file) as source:
            manifest = json.loads(source.read(backup.MANIFEST_FILENAME))
            with zipfile.ZipFile(malicious, "w") as target:
                for info in source.infolist():
                    if info.filename == backup.MANIFEST_FILENAME:
                        continue
                    target.writestr(info.filename, source.read(info.filename))
                target.writestr("../escape.txt", b"evil")
                target.writestr(backup.MANIFEST_FILENAME, json.dumps(manifest))

        with pytest.raises(backup.BackupError, match="Unsafe path"):
            backup.restore_backup_archive(
                str(malicious), str(tmp_path / "restore-target")
            )
