from django.core.management.base import BaseCommand, CommandError

from catalog.pathway_refresh import refresh_pathways


class Command(BaseCommand):
    help = ('Mirror the current Reactome release (pathways, hierarchy, '
            'protein memberships) for the public species. Does nothing when '
            'the mirrored release is already the current one.')

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true',
                            help='Reload even when the release is unchanged')

    def handle(self, *args, **options):
        run, changed = refresh_pathways(force=options['force'])
        if run.error:
            raise CommandError(run.error)
        state = (f'loaded {run.rows_created} pathways, {run.rows_seen} '
                 f'memberships' if changed else 'already current')
        self.stdout.write(f'Reactome release {run.source}: {state} '
                          f'in {run.duration_seconds}s')
