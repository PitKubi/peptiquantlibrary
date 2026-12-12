"""Mirror of the Reactome pathway release: which pathways exist for the
public species, how they nest, and which proteins take part in each. Nothing
about the library is stored here, so the mirror only changes when Reactome
publishes a release."""
import json
import time
import urllib.request

from django.conf import settings
from django.db import transaction

from .accession import canonical_accession
from .annotation import parse_fasta
from .models import (Pathway, PathwayProtein, PathwayRelation,
                     ReferenceProtein, SyncRun)
from .publish import PUBLIC_SPECIES, normalize_species

REACTOME_RELEASE_URL = 'https://reactome.org/ContentService/data/database/version'
# Versioned folder, not /current/: the three files must come from one release.
REACTOME_FILE_URL = 'https://reactome.org/download/{release}/{name}'
REACTOME_SPECIES_URL = 'https://reactome.org/ContentService/data/species/main'
REACTOME_HIERARCHY_URL = ('https://reactome.org/ContentService/data/'
                          'eventsHierarchy/{tax_id}')
PATHWAYS_FILE = 'ReactomePathways.txt'
RELATIONS_FILE = 'ReactomePathwaysRelation.txt'
MEMBERSHIPS_FILE = 'UniProt2Reactome_All_Levels.txt'
REQUEST_TIMEOUT_SECONDS = 120
# reactome.org answers 403 to urllib's default user agent.
REQUEST_HEADERS = {'User-Agent': 'peptide-library-pathway-refresh'}
BULK_BATCH_SIZE = 2000


def _open_reactome(url):
    request = urllib.request.Request(url, headers=REQUEST_HEADERS)
    return urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS)


def current_reactome_release():
    with _open_reactome(REACTOME_RELEASE_URL) as response:
        return response.read().decode().strip()


def reactome_file_rows(release, name):
    """Yield the tab-separated fields of each line of a release file,
    streamed: the membership file is over 100 MB."""
    url = REACTOME_FILE_URL.format(release=release, name=name)
    with _open_reactome(url) as response:
        for line in response:
            yield line.decode('utf-8', 'replace').rstrip('\n').split('\t')


def reactome_json(url):
    with _open_reactome(url) as response:
        return json.load(response)


def stable_ids_with_own_diagram(read_json=reactome_json):
    """Stable ids of the pathways of public species that Reactome draws in a
    diagram of their own, from its event hierarchy (one request per
    species)."""
    with_diagram = set()
    for species in read_json(REACTOME_SPECIES_URL):
        if normalize_species(species['displayName']) not in PUBLIC_SPECIES:
            continue
        pending = list(read_json(
            REACTOME_HIERARCHY_URL.format(tax_id=species['taxId'])))
        while pending:
            event = pending.pop()
            if event.get('diagram'):
                with_diagram.add(event['stId'])
            pending.extend(event.get('children', []))
    return with_diagram


def parse_public_pathways(rows):
    """{stable id: (name, species)} of the pathways of public species."""
    pathways = {}
    for stable_id, name, species in rows:
        species = normalize_species(species)
        if species in PUBLIC_SPECIES:
            pathways[stable_id] = (name, species)
    return pathways


def parse_relations(rows, pathway_ids):
    return {(parent, child) for parent, child in rows
            if parent in pathway_ids and child in pathway_ids}


def parse_memberships(rows, pathway_ids):
    """{(stable id, canonical accession)}. Reactome lists a protein once per
    evidence code and per isoform; both collapse to one membership."""
    return {(row[1], canonical_accession(row[0])) for row in rows
            if row[1] in pathway_ids}


def reference_proteins(fasta_paths, accessions):
    """{accession: (gene, protein name)} for the wanted accessions."""
    proteins = {}
    for path in fasta_paths:
        for accession, gene, protein_name, _species, _sequence in parse_fasta(path):
            if accession in accessions:
                proteins[accession] = (gene, protein_name)
    return proteins


def replace_pathway_mirror(pathways, relations, memberships, proteins,
                           with_diagram):
    """Swap the whole mirror in one transaction. Delete and insert rather
    than row-by-row upsert: nothing links to these rows by id (pages address
    a pathway by its Reactome stable id), and one bulk write holds the write
    lock for seconds where 240,000 single saves would hold it for minutes."""
    top_level = set(pathways) - {child for _parent, child in relations}
    with transaction.atomic():
        Pathway.objects.all().delete()
        ReferenceProtein.objects.all().delete()
        Pathway.objects.bulk_create(
            [Pathway(stable_id=stable_id, name=name[:255], species=species,
                     is_top_level=stable_id in top_level,
                     has_diagram=stable_id in with_diagram)
             for stable_id, (name, species) in pathways.items()],
            batch_size=BULK_BATCH_SIZE)
        PathwayRelation.objects.bulk_create(
            [PathwayRelation(parent_id=parent, child_id=child)
             for parent, child in relations], batch_size=BULK_BATCH_SIZE)
        PathwayProtein.objects.bulk_create(
            [PathwayProtein(pathway_id=stable_id, accession=accession)
             for stable_id, accession in memberships],
            batch_size=BULK_BATCH_SIZE)
        ReferenceProtein.objects.bulk_create(
            [ReferenceProtein(accession=accession, gene_name=gene[:100],
                              protein_name=protein_name[:255])
             for accession, (gene, protein_name) in proteins.items()],
            batch_size=BULK_BATCH_SIZE)


def mirrored_release():
    """Release of the last successful refresh, or '' when there is none."""
    last = SyncRun.objects.filter(step='pathways', ok=True).first()
    return last.source if last else ''


def refresh_pathways(force=False, release_reader=current_reactome_release,
                     rows_reader=reactome_file_rows,
                     diagram_ids_reader=stable_ids_with_own_diagram):
    """Bring the mirror to the current Reactome release and record the run.
    Returns (SyncRun, changed). Everything is fetched and parsed before the
    write, so a failed download leaves the previous mirror in place."""
    started = time.monotonic()
    run = SyncRun(step='pathways')
    changed = False
    try:
        release = release_reader()
        run.source = release
        if force or release != mirrored_release():
            pathways = parse_public_pathways(rows_reader(release, PATHWAYS_FILE))
            relations = parse_relations(rows_reader(release, RELATIONS_FILE),
                                        pathways.keys())
            memberships = parse_memberships(
                rows_reader(release, MEMBERSHIPS_FILE), pathways.keys())
            proteins = reference_proteins(
                settings.PQL_FASTA_PATHS,
                {accession for _stable_id, accession in memberships})
            replace_pathway_mirror(pathways, relations, memberships, proteins,
                                   diagram_ids_reader())
            run.rows_seen = len(memberships)
            run.rows_created = len(pathways)
            changed = True
        run.ok = True
    except Exception as exc:
        run.error = f'{type(exc).__name__}: {exc}'
    run.duration_seconds = round(time.monotonic() - started, 2)
    run.save()
    return run, changed
