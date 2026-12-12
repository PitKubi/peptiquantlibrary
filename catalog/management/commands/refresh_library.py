import fcntl
import os

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

# Each step is a command of its own and runs whatever happened to the others:
# a Reactome outage must not stop the lot sync, nor the reverse.
REFRESH_STEPS = [
    ('sync_catalog', {'from_db': True}),
    ('refresh_pathways', {}),
    ('refresh_pathway_diagrams', {}),
    ('refresh_tissues', {}),
]


class Command(BaseCommand):
    help = ('The scheduled library update: every refresh step in turn. '
            'Exits non-zero when any step failed.')

    def handle(self, *args, **options):
        # The schedule and the admin API can both start an update; two at
        # once would write the same mirror tables and diagram files.
        lock_path = os.path.join(settings.BASE_DIR, 'refresh_library.lock')
        with open(lock_path, 'w') as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CommandError('a library update is already running')
            self._run_every_step()

    def _run_every_step(self):
        failures = []
        for name, step_options in REFRESH_STEPS:
            try:
                call_command(name, stdout=self.stdout, stderr=self.stderr,
                             **step_options)
            except Exception as exc:
                failures.append(f'{name}: {exc}')
                self.stderr.write(f'{name} FAILED: {exc}')
        if failures:
            raise CommandError('; '.join(failures))
