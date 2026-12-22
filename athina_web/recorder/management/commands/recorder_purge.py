from django.core.management.base import BaseCommand

from athina_web.recorder.services import purge


class Command(BaseCommand):
    help = "Delete coding-process recordings whose retention period is over (holds are kept)."

    def handle(self, *args, **options):
        self.stdout.write("Deleted %d recording(s)." % purge())
