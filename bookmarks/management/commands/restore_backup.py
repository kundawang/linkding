from django.core.management.base import BaseCommand

from bookmarks.services import backup


class Command(BaseCommand):
    help = "Verifies and restores a backup zip file into the linkding data folder"

    def add_arguments(self, parser):
        parser.add_argument("backup_file", type=str, help="Backup zip file to restore")
        parser.add_argument(
            "--data-folder",
            type=str,
            default="data",
            help="Path to the linkding data folder to restore into (default: data)",
        )
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Overwrite files that already exist in the data folder",
        )

    def handle(self, *args, **options):
        backup_file = options["backup_file"]
        data_folder = options["data_folder"]
        overwrite = options["overwrite"]

        verification = backup.restore_backup_archive(
            backup_file,
            data_folder,
            overwrite=overwrite,
            progress=lambda message: self.stdout.write(message),
        )

        if verification.get("legacy"):
            self.stdout.write(
                self.style.WARNING(
                    "Restored a legacy backup without a manifest. "
                    "Checksums could not be verified. New backups created with "
                    "full_backup include a verifiable manifest."
                )
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Backup verified and restored into {data_folder}")
            )
