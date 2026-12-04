from django.core.management.base import BaseCommand

from bookmarks.services import backup


class Command(BaseCommand):
    help = "Creates a verifiable backup of the linkding data folder"

    def add_arguments(self, parser):
        parser.add_argument("backup_file", type=str, help="Backup zip file destination")
        parser.add_argument(
            "--data-folder",
            type=str,
            default="data",
            help="Path to the linkding data folder (default: data)",
        )

    def handle(self, *args, **options):
        backup_file = options["backup_file"]
        data_folder = options["data_folder"]
        backup.create_full_backup(
            backup_file,
            data_folder=data_folder,
            progress=lambda message: self.stdout.write(message),
            warning=lambda message: self.stdout.write(self.style.WARNING(message)),
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Verified backup created at {backup_file}. "
                f"Manifest: {backup.MANIFEST_FILENAME}"
            )
        )
