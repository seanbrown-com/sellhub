import hashlib

from django.core.management.base import BaseCommand, CommandError

from resale.models import Photo


class Command(BaseCommand):
    help = "Check that stored photos match the inventory database after a backup restore."

    def handle(self, *args, **options):
        errors = []
        count = 0
        for photo in Photo.objects.iterator():
            count += 1
            try:
                with photo.image.open("rb") as file:
                    valid = hashlib.file_digest(file, "sha256").hexdigest() == photo.digest
            except OSError:
                valid = False
            if not valid:
                errors.append(str(photo.pk))
        if errors:
            raise CommandError("Missing or incorrect photo IDs: " + ", ".join(errors))
        self.stdout.write(f"Verified {count} stored photos.")
