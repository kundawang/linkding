from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from bookmarks.services.wacz import WaczImportError, import_wacz_file


class Command(BaseCommand):
    help = "Import a WACZ (Web Archive Collection Zipped) archive as bookmarks"

    def add_arguments(self, parser):
        parser.add_argument("file", type=str, help="Path to the .wacz file")
        parser.add_argument(
            "user", type=str, help="Name of the user for which to import"
        )

    def handle(self, *args, **kwargs):
        filepath = kwargs["file"]
        username = kwargs["user"]

        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            self.stderr.write(self.style.ERROR(f"User '{username}' does not exist."))
            raise SystemExit(1) from None

        try:
            result = import_wacz_file(filepath, user)
        except WaczImportError as error:
            self.stderr.write(self.style.ERROR(f"WACZ import failed: {error}"))
            raise SystemExit(1) from None

        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {result.total} seed pages from '{result.archive_filename}': "
                f"{result.created} bookmarks created, {result.matched} matched; "
                f"{result.assets_created} archive attachments created, "
                f"{result.assets_reused} reused."
            )
        )
