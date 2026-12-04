import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime

# Filename of the manifest that lists and checksums every file in a backup.
# It is the last entry written to an archive, so an archive that contains it
# is a complete backup.
MANIFEST_FILENAME = "backup_manifest.json"
BACKUP_FORMAT_VERSION = 2
# Legacy backups created before the manifest was introduced are still
# recognized and restorable, just without checksum verification.
LEGACY_BACKUP_FORMAT_VERSION = 1

# SQLite databases that must be present in a complete backup.
# Huey's SqliteHuey stores pending tasks (e.g. snapshot tasks) in
# tasks.sqlite3, so leaving it out loses the task queue on restore.
DATABASE_FILES = ("db.sqlite3", "tasks.sqlite3")

# Data sub-folders that are included when they exist. Missing folders are
# skipped with a warning, missing databases are fatal.
BACKUP_FOLDERS = ("assets", "favicons", "previews")

_CHUNK_SIZE = 1024 * 1024


class BackupError(Exception):
    """Raised when a backup cannot be created or verified completely."""


def _hash_and_write(zip_file: zipfile.ZipFile, source_path: str, arcname: str):
    """Stream a file into the archive while computing its SHA-256 checksum."""
    digest = hashlib.sha256()
    with open(source_path, "rb") as handle, zip_file.open(arcname, "w") as target:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
            target.write(chunk)
    return digest.hexdigest(), os.path.getsize(source_path)


def backup_sqlite_database(source_path: str, target_path: str, progress=None):
    """
    Create a consistent snapshot of a live SQLite database via the online
    backup API. This includes all committed WAL content and works while the
    service (or the Huey consumer) is still running.

    Hot -wal/-shm files must never be copied directly: they are not usable
    standalone and can contain uncommitted data. The backup API folds the
    WAL into a single, self-contained database file.
    """
    if not os.path.exists(source_path):
        raise BackupError(f"SQLite database not found: {source_path}")

    source_db = sqlite3.connect(source_path)
    backup_db = sqlite3.connect(target_path)
    try:
        # Run the copy inside a transaction so the target is only ever
        # exposed as a complete database.
        with backup_db:
            source_db.backup(backup_db, pages=50, progress=progress)
        # The snapshot must be a valid, self-contained database.
        result = backup_db.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise BackupError(
                f"Integrity check failed for backup of {source_path}: {result}"
            )
    except sqlite3.Error as error:
        raise BackupError(
            f"Failed to back up database {source_path}: {error}"
        ) from error
    finally:
        backup_db.close()
        source_db.close()


def _iter_folder_files(folder_path: str):
    for root, _, files in os.walk(folder_path):
        for filename in files:
            yield os.path.join(root, filename)


def create_full_backup(
    backup_file: str,
    data_folder: str = "data",
    progress: Callable[[str], None] | None = None,
    warning: Callable[[str], None] | None = None,
) -> dict:
    """
    Create a complete, verifiable backup of the data folder.

    Both SQLite databases are copied through the online backup API, so the
    service can keep running. Every archived file is recorded in a manifest
    with its size and SHA-256 checksum; the manifest is the last entry in
    the archive.

    The archive is built in a temporary file and only moved into place after
    it has been fully written and verified. On any failure the temporary
    file is removed and an existing backup at the destination is left
    untouched, so a failed run never leaves an archive that could be
    mistaken for a complete backup.
    """
    log = progress or (lambda message: None)
    warn = warning or (lambda message: None)

    # Fail fast if a required database is missing, before anything is written.
    for database in DATABASE_FILES:
        source_path = os.path.join(data_folder, database)
        if not os.path.exists(source_path):
            raise BackupError(
                f"Required SQLite database not found: {source_path}. "
                "Refusing to create an incomplete backup."
            )

    backup_directory = os.path.dirname(os.path.abspath(backup_file))
    os.makedirs(backup_directory, exist_ok=True)

    # Build the archive in a sibling temp file so the final rename is atomic.
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=backup_directory,
        prefix=".backup-",
        suffix=".zip.tmp",
        delete=False,
    ) as temp_archive:
        temp_archive_path = temp_archive.name

    manifest_entries = []
    try:
        with zipfile.ZipFile(temp_archive_path, "w", zipfile.ZIP_DEFLATED) as zip_file:
            with tempfile.TemporaryDirectory() as temp_dir:
                for database in DATABASE_FILES:
                    log(f"Create database backup for {database}...")
                    source_path = os.path.join(data_folder, database)
                    snapshot_path = os.path.join(temp_dir, database)
                    backup_sqlite_database(source_path, snapshot_path)
                    checksum, size = _hash_and_write(zip_file, snapshot_path, database)
                    manifest_entries.append(
                        {
                            "name": database,
                            "type": "database",
                            "size": size,
                            "sha256": checksum,
                        }
                    )

            for folder in BACKUP_FOLDERS:
                folder_path = os.path.join(data_folder, folder)
                if not os.path.exists(folder_path):
                    warn(f"No {folder} folder found. Skipping...")
                    continue
                log(f"Backup {folder}...")
                for file_path in _iter_folder_files(folder_path):
                    # Preserve the relative folder structure inside the
                    # archive instead of flattening all files together.
                    arcname = os.path.join(
                        folder, os.path.relpath(file_path, folder_path)
                    )
                    checksum, size = _hash_and_write(zip_file, file_path, arcname)
                    manifest_entries.append(
                        {
                            "name": arcname,
                            "type": "file",
                            "size": size,
                            "sha256": checksum,
                        }
                    )

            manifest = {
                "format_version": BACKUP_FORMAT_VERSION,
                "created_at": datetime.now(UTC).isoformat(),
                "data_folder": os.path.basename(os.path.normpath(data_folder)),
                "files": manifest_entries,
            }
            # The manifest is written last: its presence marks a complete
            # archive that finished every step above.
            zip_file.writestr(
                MANIFEST_FILENAME,
                json.dumps(manifest, indent=2, sort_keys=True),
            )

        # Verify the finished archive end-to-end before it is published.
        verify_backup_archive(temp_archive_path)

        os.replace(temp_archive_path, backup_file)
        return manifest
    except Exception:
        if os.path.exists(temp_archive_path):
            os.remove(temp_archive_path)
        raise


def _read_manifest(zip_file: zipfile.ZipFile) -> dict | None:
    try:
        with zip_file.open(MANIFEST_FILENAME) as handle:
            return json.loads(handle.read().decode("utf-8"))
    except KeyError:
        return None


def verify_backup_archive(backup_file: str) -> dict:
    """
    Verify a backup archive and return a result descriptor.

    For current backups every manifest entry must exist in the archive and
    match its recorded size and SHA-256 checksum, both required databases
    must be present, and the archived databases must pass an SQLite
    integrity check. Any mismatch raises BackupError.

    Archives without a manifest (backups created by older linkding versions)
    are recognized as legacy backups. They are checked for structural
    validity and the presence of db.sqlite3, but cannot be checksum
    verified.
    """
    if not os.path.exists(backup_file):
        raise BackupError(f"Backup file not found: {backup_file}")

    try:
        with zipfile.ZipFile(backup_file, "r") as zip_file:
            bad_file = zip_file.testzip()
            if bad_file is not None:
                raise BackupError(f"Corrupt entry in backup archive: {bad_file}")

            infos = {info.filename: info for info in zip_file.infolist()}
            manifest = _read_manifest(zip_file)

            if manifest is None:
                if "db.sqlite3" not in infos:
                    raise BackupError(
                        "Legacy backup is missing the db.sqlite3 database"
                    )
                return {
                    "legacy": True,
                    "format_version": LEGACY_BACKUP_FORMAT_VERSION,
                    "files": [name for name in infos if name != MANIFEST_FILENAME],
                }

            entries = manifest.get("files", [])
            archived_names = set(infos)
            for entry in entries:
                name = entry["name"]
                if name not in archived_names:
                    raise BackupError(
                        f"Backup is missing file recorded in manifest: {name}"
                    )
                info = infos[name]
                if info.file_size != entry["size"]:
                    raise BackupError(
                        f"Size mismatch for {name}: "
                        f"archive has {info.file_size}, manifest records "
                        f"{entry['size']}"
                    )
                with zip_file.open(name) as handle:
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
                        digest.update(chunk)
                if digest.hexdigest() != entry["sha256"]:
                    raise BackupError(f"Checksum mismatch for {name}")

            archived_databases = {
                entry["name"] for entry in entries if entry.get("type") == "database"
            }
            for database in DATABASE_FILES:
                if database not in archived_databases:
                    raise BackupError(
                        f"Manifest does not contain required database: {database}"
                    )

            # Extract the databases to temp files and run an integrity check,
            # so verification does not depend on the SQLite implementation
            # being able to read directly from the zip.
            with tempfile.TemporaryDirectory() as temp_dir:
                for database in DATABASE_FILES:
                    database_path = os.path.join(temp_dir, database)
                    with (
                        zip_file.open(database) as source,
                        open(database_path, "wb") as target,
                    ):
                        shutil.copyfileobj(source, target)
                    connection = sqlite3.connect(database_path)
                    try:
                        result = connection.execute("PRAGMA quick_check").fetchone()
                        if not result or result[0] != "ok":
                            raise BackupError(
                                f"Integrity check failed for archived "
                                f"database {database}: {result}"
                            )
                    finally:
                        connection.close()

            return {"legacy": False, **manifest}
    except zipfile.BadZipFile as error:
        raise BackupError(f"Backup file is not a valid zip archive: {error}") from error


def restore_backup_archive(
    backup_file: str,
    data_folder: str,
    overwrite: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """
    Restore a verified backup into the given data folder.

    Current backups are verified against their manifest before anything is
    written; legacy backups are recognized and restored without checksum
    verification. Existing files are only overwritten when explicitly
    requested, so a restore can never silently clobber a live data folder.
    """
    log = progress or (lambda message: None)
    verification = verify_backup_archive(backup_file)

    os.makedirs(data_folder, exist_ok=True)

    with zipfile.ZipFile(backup_file, "r") as zip_file:
        infos = [
            info for info in zip_file.infolist() if info.filename != MANIFEST_FILENAME
        ]

        if not overwrite:
            conflicts = [
                info.filename
                for info in infos
                if os.path.exists(os.path.join(data_folder, info.filename))
            ]
            if conflicts:
                raise BackupError(
                    "Restore would overwrite existing files: "
                    f"{', '.join(sorted(conflicts))}. "
                    "Re-run with overwrite enabled to replace them."
                )

        for info in infos:
            # Reject absolute paths and path traversal entries.
            target_path = os.path.join(data_folder, info.filename)
            normalized_target = os.path.abspath(target_path)
            normalized_root = os.path.abspath(data_folder)
            if (
                os.path.isabs(info.filename)
                or os.path.commonpath([normalized_root, normalized_target])
                != normalized_root
            ):
                raise BackupError(f"Unsafe path in backup archive: {info.filename}")

        for info in infos:
            log(f"Restoring {info.filename}...")
            target_path = os.path.join(data_folder, info.filename)
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zip_file.open(info) as source, open(target_path, "wb") as target:
                shutil.copyfileobj(source, target)

    return verification
