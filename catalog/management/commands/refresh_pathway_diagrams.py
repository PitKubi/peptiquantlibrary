from django.core.management.base import BaseCommand, CommandError

from catalog.pathway_diagrams import refresh_pathway_diagrams


class Command(BaseCommand):
    help = ('Store the Reactome diagram of every listed pathway that is '
            'missing or from an older release.')

    def handle(self, *args, **options):
        run = refresh_pathway_diagrams(log=self.stdout.write)
        self.stdout.write(
            f'diagrams (release {run.source}): needed={run.rows_seen} '
            f'stored={run.rows_created} already={run.rows_unchanged} '
            f'failed={run.rows_skipped} in {run.duration_seconds}s')
        if run.error:
            raise CommandError(run.error)
