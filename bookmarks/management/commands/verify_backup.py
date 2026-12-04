from django.core.management.base import BaseCommand

from bookmarks.services import backup


class Command(BaseCommand):
    help = "Verifies the integrity and checksums of a backup zip file"

    def add_arguments(self, parser):
        parser.add_argument("backup_file", type=str, help="Backup zip file to verify")

    def handle(self, *args, **options):
        backup_file = options["backup_file"]
        result = backup.verify_backup_archive(backup_file)

        if result.get("legacy"):
            self.stdout.write(
                self.style.WARNING(
                    f"{backup_file} is a legacy backup without a manifest. "
                    "The archive structure and db.sqlite3 were checked, but "
                    "checksums could not be verified."
                )
            )
            return

        file_count = len(result.get("files", []))
        self.stdout.write(
            self.style.SUCCESS(
                f"{backup_file} is valid: {file_count} files verified against "
                f"the manifest (format version {result['format_version']})."
            )
        )
