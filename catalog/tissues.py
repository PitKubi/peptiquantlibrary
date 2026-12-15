"""The Tissues column: where SysQuan measured a catalog peptide as a
doublet. SysQuan decides what counts (its feed applies the doublet rule and
keeps only mouse tissue and cell lines); this side only mirrors the answer
for the published sequences."""
import json
import time
import urllib.request
from collections import defaultdict

from django.conf import settings
from django.db import transaction
from django.db.models import Count

from .models import PeptideTissue, PublicPeptide, SyncRun

REQUEST_TIMEOUT_SECONDS = 120


def fetch_peptide_tissues(sequences):
    """[(peptide, tissue, species), ...] from SysQuan for the sequences."""
    request = urllib.request.Request(
        settings.SYSQUAN_PEPTIDE_TISSUES_URL,
        data=json.dumps({'peptides': sorted(sequences)}).encode(),
        headers={'Content-Type': 'application/json',
                 'User-Agent': 'peptide-library-tissue-refresh'})
    with urllib.request.urlopen(request,
                                timeout=REQUEST_TIMEOUT_SECONDS) as response:
        return [tuple(row) for row in json.load(response)['rows']]


def replace_peptide_tissues(rows):
    with transaction.atomic():
        PeptideTissue.objects.all().delete()
        PeptideTissue.objects.bulk_create(
            [PeptideTissue(peptide_sequence=peptide, tissue=tissue,
                           species=species)
             for peptide, tissue, species in set(rows)],
            batch_size=2000)


def refresh_tissues(fetch=fetch_peptide_tissues):
    """Mirror SysQuan's tissues for every published sequence and record the
    run. The fetch finishes before anything is written, so a SysQuan outage
    leaves the previous tissues in place."""
    started = time.monotonic()
    run = SyncRun(step='tissues', source=settings.SYSQUAN_PEPTIDE_TISSUES_URL)
    try:
        sequences = set(PublicPeptide.objects.values_list(
            'peptide_sequence', flat=True))
        rows = fetch(sequences)
        replace_peptide_tissues(rows)
        run.rows_seen = len(sequences)
        run.rows_created = len(rows)
        run.ok = True
    except Exception as exc:
        run.error = f'{type(exc).__name__}: {exc}'
    run.duration_seconds = round(time.monotonic() - started, 2)
    run.save()
    return run


def tissues_by_sequence(sequences):
    """{sequence: [PeptideTissue, ...]} ordered by species, then tissue."""
    tissues = defaultdict(list)
    for row in PeptideTissue.objects.filter(peptide_sequence__in=sequences):
        tissues[row.peptide_sequence].append(row)
    return tissues


def is_cell_line_species(species):
    """SysQuan's feed holds mouse tissues and human cell lines only: it leaves
    out every human sample measured against a mouse standard, which is what a
    human tissue is. The species therefore says which of the two a sample is
    (Peter 2026-12-12: no sample-kind field)."""
    return species == 'Human'


def sample_names_by_kind():
    """Measured sample names as the option groups of the library filter."""
    tissues, cell_lines = set(), set()
    for name, species in (PeptideTissue.objects.order_by()
                          .values_list('tissue', 'species').distinct()):
        (cell_lines if is_cell_line_species(species) else tissues).add(name)
    return [{'name': label, 'options': sorted(names, key=str.casefold)}
            for label, names in (('Tissues', tissues),
                                 ('Cell lines', cell_lines)) if names]


def sequences_measured_in(tissue):
    return PeptideTissue.objects.filter(tissue=tissue).values('peptide_sequence')


def _catalog_tissue_rows():
    return PeptideTissue.objects.filter(
        peptide_sequence__in=PublicPeptide.objects.values('peptide_sequence')
    ).order_by()


def measured_peptide_count():
    return (_catalog_tissue_rows().values('peptide_sequence')
            .distinct().count())


def measured_protein_count():
    """Library proteins with at least one peptide sequence found in SysQuan."""
    return (PublicPeptide.objects.exclude(uniprot_id='')
            .filter(peptide_sequence__in=PeptideTissue.objects.values(
                'peptide_sequence'))
            .values('uniprot_id').distinct().count())


def tissue_summary_by_species():
    """Per sample species: how many tissues or cell lines, and how many
    library sequences were found in them."""
    return list(_catalog_tissue_rows().values('species')
                .annotate(tissues=Count('tissue', distinct=True),
                          sequences=Count('peptide_sequence', distinct=True))
                .order_by('-tissues', 'species'))
