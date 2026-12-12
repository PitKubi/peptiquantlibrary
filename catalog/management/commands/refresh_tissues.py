from django.core.management.base import BaseCommand, CommandError

from catalog.tissues import refresh_tissues


class Command(BaseCommand):
    help = ('Mirror, for every published peptide, the mouse tissues and cell '
            'lines in which SysQuan measured it as a doublet.')

    def handle(self, *args, **options):
        run = refresh_tissues()
        if run.error:
            raise CommandError(run.error)
        self.stdout.write(f'tissues: {run.rows_created} peptide-tissue pairs '
                          f'for {run.rows_seen} peptides '
                          f'in {run.duration_seconds}s')
