"""Read side of the pathway mirror. A protein is monitorable when the
published catalog holds a peptide of it; that is always computed here from
PublicPeptide, never stored, so pathways follow the catalog without a
refresh of their own."""
from collections import defaultdict

from django.db.models import Count, Exists, OuterRef, Q

from .models import (Pathway, PathwayProtein, PathwayRelation, PublicPeptide,
                     ReferenceProtein)


def library_accessions():
    return PublicPeptide.objects.exclude(uniprot_id='').values('uniprot_id')


def pathways_with_coverage():
    """Pathways holding at least one monitorable protein, each with
    protein_total, protein_monitorable and has_children, best covered first."""
    return (Pathway.objects
            .annotate(protein_total=Count('members'),
                      protein_monitorable=Count(
                          'members',
                          filter=Q(members__accession__in=library_accessions())),
                      has_children=Exists(PathwayRelation.objects.filter(
                          parent=OuterRef('pk'))))
            .filter(protein_monitorable__gt=0)
            .order_by('-protein_monitorable', 'name'))


def top_level_pathways(covered):
    return covered.filter(is_top_level=True)


def child_pathways(covered, parent):
    return covered.filter(pk__in=PathwayRelation.objects.filter(
        parent=parent).values('child_id'))


def pathways_matching(covered, query):
    """Pathways whose name contains the query, or that contain the protein
    the query names by gene or accession."""
    accessions = set(PublicPeptide.objects.filter(
        Q(gene_name__iexact=query) | Q(uniprot_id__iexact=query))
        .values_list('uniprot_id', flat=True))
    accessions |= set(ReferenceProtein.objects.filter(
        Q(gene_name__iexact=query) | Q(accession__iexact=query))
        .values_list('accession', flat=True))
    return covered.filter(
        Q(name__icontains=query) | Q(stable_id__iexact=query)
        | Q(pk__in=PathwayProtein.objects.filter(
            accession__in=accessions).values('pathway_id')))


def pathway_species():
    return sorted(Pathway.objects.order_by()
                  .values_list('species', flat=True).distinct())


def ancestor_trail(pathway):
    """Pathways from a top-level one down to the given pathway's parent.
    The hierarchy is a graph; where a pathway has several parents the trail
    follows the alphabetically first, so it is the same on every visit."""
    trail = []
    seen = {pathway.pk}
    current = pathway
    while True:
        link = (PathwayRelation.objects.filter(child=current)
                .exclude(parent_id__in=seen)
                .select_related('parent').order_by('parent__name').first())
        if link is None:
            return list(reversed(trail))
        current = link.parent
        seen.add(current.pk)
        trail.append(current)


def pathway_proteins(pathway, selected_peptide_ids):
    """Every protein of the pathway as a dict, monitorable ones first, each
    with its catalog peptides (in_list marks those already in the visitor's
    list)."""
    member_accessions = PathwayProtein.objects.filter(
        pathway=pathway).values('accession')
    peptides_by_accession = defaultdict(list)
    for peptide in (PublicPeptide.objects
                    .filter(uniprot_id__in=member_accessions)
                    .order_by('peptide_sequence')):
        peptide.in_list = peptide.id in selected_peptide_ids
        peptides_by_accession[peptide.uniprot_id].append(peptide)
    references = {r.accession: r for r in ReferenceProtein.objects.filter(
        accession__in=member_accessions)}
    proteins = []
    for accession in member_accessions.values_list('accession', flat=True):
        peptides = peptides_by_accession.get(accession, [])
        reference = references.get(accession)
        # The catalog's own gene and protein name win for a covered protein,
        # so the pathway page never names it differently from the library.
        named = peptides[0] if peptides else reference
        proteins.append({
            'accession': accession,
            'gene_name': named.gene_name if named else '',
            'protein_name': named.protein_name if named else '',
            'peptides': peptides,
        })
    proteins.sort(key=lambda p: (not p['peptides'],
                                 (p['gene_name'] or p['accession']).upper()))
    return proteins


def most_specific_pathways_by_accession(accessions):
    """{accession: [Pathway, ...]}: for each protein, the pathways it takes
    part in that have no sub-pathway also containing it. Reactome lists a
    protein in a pathway and in all its ancestors; the most specific ones
    carry the information, the ancestors are one click up from there."""
    pathway_ids_by_accession = defaultdict(set)
    pathways = {}
    for member in (PathwayProtein.objects.filter(accession__in=accessions)
                   .select_related('pathway')):
        pathway_ids_by_accession[member.accession].add(member.pathway_id)
        pathways[member.pathway_id] = member.pathway
    children_by_parent = defaultdict(set)
    for parent_id, child_id in (PathwayRelation.objects
                                .filter(parent_id__in=list(pathways))
                                .values_list('parent_id', 'child_id')):
        children_by_parent[parent_id].add(child_id)
    return {
        accession: sorted(
            (pathways[pathway_id] for pathway_id in pathway_ids
             if not children_by_parent[pathway_id] & pathway_ids),
            key=lambda pathway: pathway.name)
        for accession, pathway_ids in pathway_ids_by_accession.items()
    }


def accessions_in_pathways_named(keyword):
    """Accessions of every protein in a pathway whose name contains the
    keyword (or whose stable id is the keyword)."""
    return PathwayProtein.objects.filter(
        Q(pathway__name__icontains=keyword)
        | Q(pathway__stable_id__iexact=keyword)).values('accession')


def accessions_in_pathway_called(name):
    """Accessions of every protein in the pathway of exactly this name, in
    every species that has it."""
    return PathwayProtein.objects.filter(pathway__name=name).values('accession')


def covered_pathway_names():
    """Names a library filter can offer without ever finding nothing."""
    return sorted(set(pathways_with_coverage().values_list('name', flat=True)),
                  key=str.casefold)


def pathway_peptide_ids(pathway):
    return PublicPeptide.objects.filter(
        uniprot_id__in=PathwayProtein.objects.filter(pathway=pathway)
        .values('accession')).values_list('id', flat=True)


def proteins_in_a_pathway_count():
    return (PathwayProtein.objects.filter(accession__in=library_accessions())
            .values('accession').distinct().count())


def library_proteins_in_pathways_by_species():
    """{species: library proteins found in that species' pathways}."""
    return dict(PathwayProtein.objects
                .filter(accession__in=library_accessions())
                .values_list('pathway__species')
                .annotate(Count('accession', distinct=True)))


def pathway_coverage_summary():
    """Pathways holding a library protein, of all pathways, for the species
    whose pathways hold most library proteins; None before the first
    pathway refresh.

    One species, not all: pathways join by UniProt accession and a peptide
    conserved across species carries one accession only, so the other
    species' count would read far below what the library can monitor."""
    proteins_by_species = library_proteins_in_pathways_by_species()
    if not proteins_by_species:
        return None
    species = max(proteins_by_species, key=proteins_by_species.get)
    return {
        'species': species,
        'pathways_covered': pathways_with_coverage().filter(
            species=species).count(),
        'pathways_total': Pathway.objects.filter(species=species).count(),
    }
