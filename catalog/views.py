import os
import re
from collections import Counter

from django.conf import settings
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db.models import Case, Q, Value, When
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from .models import (FastaAnnotation, Pathway, PublicPeptide, QuoteRequest,
                     QuoteRequestItem, SyncRun)
from .pathway_diagrams import diagram_overlay, diagram_svg_path
from .pathway_refresh import mirrored_release
from .tissues import (measured_peptide_count, measured_protein_count,
                      tissue_summary_by_species,
                      sample_names_by_kind, sequences_measured_in,
                      tissues_by_sequence)
from .pathways import (accessions_in_pathway_called,
                       accessions_in_pathways_named, ancestor_trail,
                       child_pathways, covered_pathway_names,
                       pathway_coverage_summary,
                       proteins_in_a_pathway_count,
                       most_specific_pathways_by_accession,
                       pathway_peptide_ids, pathway_proteins,
                       pathway_species, pathways_matching,
                       pathways_with_coverage, top_level_pathways)

PAGE_SIZE = 50
SELECTION_SESSION_KEY = 'selection'
BULK_TOKEN_LIMIT = 500


def _selection(request):
    return request.session.get(SELECTION_SESSION_KEY, [])


def _hero_stats():
    public = PublicPeptide.objects
    species_values = (public.exclude(species='')
                      .values_list('species', flat=True).distinct())
    # Count single species: a conserved 'Human + Mouse' row is not a species
    # of its own.
    species_count = len({part for value in species_values
                         for part in value.split(' + ')})
    return {
        'total': public.count(),
        'proteins': (public.exclude(uniprot_id='')
                     .values('uniprot_id').distinct().count()),
        'species_count': species_count,
    }


def search(request):
    query = (request.GET.get('q') or '').strip()
    availability = request.GET.get('availability') or ''
    species = request.GET.get('species') or ''
    bulk = (request.GET.get('bulk') or '').strip()
    pathway_name = request.GET.get('pathway_name') or ''
    pathway_keyword = (request.GET.get('pathway') or '').strip()
    tissue = request.GET.get('tissue') or ''

    # Best stock first (SIS+NAT, then SIS, then NAT-only), annotated before
    # blank: alphabetical-by-gene alone put every blank-gene row on page 1,
    # which read as "most peptides are unannotated".
    peptides = PublicPeptide.objects.annotate(
        availability_rank=Case(
            When(sis_available=True, nat_available=True, then=Value(0)),
            When(sis_available=True, then=Value(1)),
            default=Value(2)),
        uniprot_missing=Case(When(uniprot_id='', then=Value(1)),
                             default=Value(0)),
        gene_missing=Case(When(gene_name='', then=Value(1)),
                          default=Value(0))
    ).order_by('availability_rank', 'uniprot_missing', 'gene_missing',
               'gene_name', 'peptide_sequence')
    unmatched_tokens = []
    if bulk:
        peptides, unmatched_tokens = _bulk_filter(peptides, bulk)
    elif query:
        peptides = peptides.filter(
            Q(peptide_sequence__icontains=query)
            | Q(gene_name__icontains=query)
            | Q(uniprot_id__iexact=query)
            | Q(protein_name__icontains=query))
    # Christoph's three classes (2026-10-16): NAT/SIS paired means both forms
    # of the SAME sequence exist, which one row per sequence guarantees.
    if availability == 'paired':
        peptides = peptides.filter(sis_available=True, nat_available=True)
    elif availability == 'sis_only':
        peptides = peptides.filter(sis_available=True, nat_available=False)
    elif availability == 'nat_only':
        peptides = peptides.filter(sis_available=False, nat_available=True)
    if species:
        # Component match, not equality: a conserved "Human + Mouse" peptide
        # belongs in both the Human and the Mouse filter.
        peptides = peptides.filter(species__icontains=species)
    if pathway_name:
        peptides = peptides.filter(
            uniprot_id__in=accessions_in_pathway_called(pathway_name))
    elif pathway_keyword:
        peptides = peptides.filter(
            uniprot_id__in=accessions_in_pathways_named(pathway_keyword))
    if tissue:
        peptides = peptides.filter(
            peptide_sequence__in=sequences_measured_in(tissue))

    page = Paginator(peptides, PAGE_SIZE).get_page(request.GET.get('page'))
    _attach_pathways(page.object_list)
    _attach_tissues(page.object_list)
    selected_ids = set(_selection(request))
    species_options = sorted({
        part for value in PublicPeptide.objects.exclude(species='')
        .values_list('species', flat=True).distinct()
        for part in value.split(' + ')
    })
    return render(request, 'catalog/search.html', {
        'page': page,
        'selected_ids': selected_ids,
        'query': query,
        'bulk': bulk,
        'availability': availability,
        'species': species,
        'species_options': species_options,
        'pathway_name': pathway_name,
        'pathway_keyword': pathway_keyword,
        'tissue': tissue,
        'sample_groups': sample_names_by_kind(),
        'unmatched_tokens': unmatched_tokens,
        'selection_count': len(_selection(request)),
        'filtered': bool(query or bulk or availability or species
                         or pathway_name or pathway_keyword or tissue),
        **_hero_stats(),
    })


def _attach_pathways(peptides):
    pathways = most_specific_pathways_by_accession(
        {p.uniprot_id for p in peptides if p.uniprot_id})
    for peptide in peptides:
        peptide.pathways = pathways.get(peptide.uniprot_id, [])


def _attach_tissues(peptides):
    tissues = tissues_by_sequence([p.peptide_sequence for p in peptides])
    for peptide in peptides:
        peptide.tissues = tissues.get(peptide.peptide_sequence, [])


def _bulk_filter(peptides, bulk):
    """Match a pasted target list: each token against gene, UniProt accession
    or exact sequence."""
    tokens = [t for t in re.split(r'[\s,;]+', bulk) if t][:BULK_TOKEN_LIMIT]
    matched = Q()
    unmatched = []
    for token in tokens:
        token_q = (Q(gene_name__iexact=token) | Q(uniprot_id__iexact=token)
                   | Q(peptide_sequence__iexact=token))
        if PublicPeptide.objects.filter(token_q).exists():
            matched |= token_q
        else:
            unmatched.append(token)
    if not matched:
        return peptides.none(), unmatched
    return peptides.filter(matched), unmatched


def peptide_detail(request, sequence):
    peptide = get_object_or_404(PublicPeptide,
                                peptide_sequence=sequence.strip().upper())
    _attach_pathways([peptide])
    _attach_tissues([peptide])
    return render(request, 'catalog/detail.html', {
        'peptide': peptide,
        'protein_view': _protein_with_peptide_highlighted(peptide),
        'selection_count': len(_selection(request)),
    })


def _protein_with_peptide_highlighted(peptide):
    """Segments of the assigned protein's sequence with the peptide's
    occurrences marked, for the detail page."""
    annotation = FastaAnnotation.objects.filter(
        peptide_sequence=peptide.peptide_sequence).first()
    if annotation is None or not annotation.protein_sequence:
        return None
    protein = annotation.protein_sequence
    target = peptide.peptide_sequence
    segments = []
    positions = []
    cursor = 0
    while True:
        found = protein.find(target, cursor)
        if found < 0:
            break
        if found > cursor:
            segments.append({'text': protein[cursor:found], 'match': False})
        segments.append({'text': target, 'match': True})
        positions.append(found + 1)
        cursor = found + len(target)
    if cursor < len(protein):
        segments.append({'text': protein[cursor:], 'match': False})
    substitution = None
    if not positions and annotation.variant_match and annotation.match_start is not None:
        # Variant peptide: no exact occurrence; show the aligned region of the
        # parent protein with the one substituted residue marked explicitly,
        # so the highlight is never mistaken for an exact occurrence
        # (Christoph read exactly that into it, 2026-10-16).
        start = annotation.match_start
        region = protein[start:start + len(target)]
        diffs = [i for i, (protein_aa, peptide_aa)
                 in enumerate(zip(region, target)) if protein_aa != peptide_aa]
        if len(region) != len(target) or len(diffs) != 1:
            # Stored alignment does not fit a single substitution: showing it
            # would assert a wrong mapping, so show nothing (audit flags it).
            return None
        diff = diffs[0]
        segments = [
            {'text': protein[:start], 'match': False},
            {'text': region[:diff], 'match': True},
            {'text': region[diff], 'match': True, 'substituted': True},
            {'text': region[diff + 1:], 'match': True},
            {'text': protein[start + len(target):], 'match': False},
        ]
        positions = [start + 1]
        substitution = {'protein_position': start + diff + 1,
                        'protein_aa': region[diff], 'peptide_aa': target[diff]}
    if not positions:
        return None
    return {
        'accession': annotation.uniprot_id,
        'length': len(protein),
        'positions': positions,
        'segments': segments,
        'variant_match': annotation.variant_match,
        'substitution': substitution,
        'match_count': annotation.match_count,
    }


def pathways(request):
    query = (request.GET.get('q') or '').strip()
    species_options = pathway_species()
    species = request.GET.get('species') or ''
    if species not in species_options:
        species = species_options[0] if species_options else ''
    covered = pathways_with_coverage().filter(species=species)
    parent = None
    if query:
        listed = pathways_matching(covered, query)
    elif request.GET.get('under'):
        parent = get_object_or_404(Pathway, pk=request.GET['under'],
                                   species=species)
        listed = child_pathways(covered, parent)
    else:
        listed = top_level_pathways(covered)
    return render(request, 'catalog/pathways.html', {
        'page': Paginator(listed, PAGE_SIZE).get_page(request.GET.get('page')),
        'query': query,
        'species': species,
        'species_options': species_options,
        'parent': parent,
        'trail': ancestor_trail(parent) if parent else [],
        'selection_count': len(_selection(request)),
    })


def pathway_names(request):
    """Option groups of the library's pathway filter."""
    return JsonResponse([{'name': '', 'options': covered_pathway_names()}],
                        safe=False)


def pathway_detail(request, stable_id):
    pathway = get_object_or_404(Pathway, pk=stable_id)
    proteins = pathway_proteins(pathway, set(_selection(request)))
    monitorable = [p for p in proteins if p['peptides']]
    return render(request, 'catalog/pathway.html', {
        'pathway': pathway,
        'diagram': diagram_overlay(pathway),
        'trail': ancestor_trail(pathway),
        'children': child_pathways(
            pathways_with_coverage().filter(species=pathway.species), pathway),
        'monitorable_proteins': monitorable,
        'protein_total': len(proteins),
        'other_proteins': [p for p in proteins if not p['peptides']],
        'addable_peptide_count': sum(
            not peptide.in_list for protein in monitorable
            for peptide in protein['peptides']),
        'selection_count': len(_selection(request)),
    })


def pathway_diagram_svg(request, stable_id):
    path = diagram_svg_path(os.path.basename(stable_id))
    if not os.path.exists(path):
        raise Http404
    response = FileResponse(open(path, 'rb'), content_type='image/svg+xml')
    # The file is stored gzipped and sent as it is.
    response['Content-Encoding'] = 'gzip'
    response['Cache-Control'] = 'public, max-age=86400'
    return response


def selection(request):
    """Session-backed 'Your list'. action=add|add_pathway|remove|clear; add
    takes the peptide checkboxes of the submitting form, add_pathway every
    peptide of the named pathway, remove a single id."""
    if request.method != 'POST':
        return redirect('search')
    action = request.POST.get('action', 'add')
    current = _selection(request)
    if action == 'add':
        current = _with_added(current, _posted_peptide_ids(request))
    elif action == 'add_pathway':
        pathway = get_object_or_404(Pathway, pk=request.POST.get('pathway'))
        current = _with_added(current, pathway_peptide_ids(pathway))
    elif action == 'remove':
        peptide_id = request.POST.get('peptide', '')
        if peptide_id.isdigit() and int(peptide_id) in current:
            current.remove(int(peptide_id))
    elif action == 'clear':
        current = []
    request.session[SELECTION_SESSION_KEY] = current
    next_url = request.POST.get('next', '')
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts=None):
        return redirect(next_url)
    return redirect('search' if action in ('add', 'add_pathway')
                    else 'quote_request')


def _posted_peptide_ids(request):
    # A pathway page can hold more peptide checkboxes than Django accepts as
    # separate form fields (1,656 on Metabolism), so its script posts the
    # ticked ids joined in one field; plain checkbox posts still arrive as
    # a list.
    posted = request.POST.getlist('peptide')
    posted += request.POST.get('peptide_ids', '').split(',')
    return [int(value) for value in posted if value.isdigit()]


def _with_added(current, peptide_ids):
    already = set(current)
    return current + [peptide_id for peptide_id in dict.fromkeys(peptide_ids)
                      if peptide_id not in already]


def quote_request(request):
    if request.method == 'POST' and request.POST.get('submit_request'):
        return _save_quote_request(request)
    peptides = PublicPeptide.objects.filter(id__in=_selection(request))
    return render(request, 'catalog/request.html', {
        'peptides': peptides,
        'selection_count': len(_selection(request)),
    })


def _save_quote_request(request):
    peptides = list(PublicPeptide.objects.filter(id__in=_selection(request)))
    name = (request.POST.get('name') or '').strip()
    email = (request.POST.get('email') or '').strip()
    wanted = [
        (p, request.POST.get(f'sis_{p.id}') == 'on',
            request.POST.get(f'nat_{p.id}') == 'on')
        for p in peptides
    ]
    wanted = [(p, sis, nat) for p, sis, nat in wanted if sis or nat]
    if not name or not email or not wanted:
        return render(request, 'catalog/request.html', {
            'peptides': peptides,
            'error': 'Name, email and at least one selected form (SIS or NAT) are required.',
            'name': name, 'email': email,
            'organization': request.POST.get('organization', ''),
            'message': request.POST.get('message', ''),
            'selection_count': len(peptides),
        })
    quote = QuoteRequest.objects.create(
        name=name, email=email,
        organization=(request.POST.get('organization') or '').strip(),
        message=(request.POST.get('message') or '').strip())
    for peptide, want_sis, want_nat in wanted:
        QuoteRequestItem.objects.create(
            request=quote, peptide=peptide,
            peptide_sequence=peptide.peptide_sequence,
            want_sis=want_sis, want_nat=want_nat,
            uniprot_id=peptide.uniprot_id, gene_name=peptide.gene_name)
    _notify_team(quote)
    request.session[SELECTION_SESSION_KEY] = []
    return redirect('request_done')


def _notify_team(quote):
    if not settings.PQL_QUOTE_NOTIFY_EMAILS:
        return
    lines = []
    for item in quote.items.all():
        forms = '+'.join(f for f, on in [('SIS', item.want_sis),
                                         ('NAT', item.want_nat)] if on)
        lines.append(f'{item.peptide_sequence} [{forms}] '
                     f'{item.gene_name} {item.uniprot_id}'.strip())
    body = (f'From: {quote.name} <{quote.email}>\n'
            f'Organization: {quote.organization}\n\n'
            f'Peptides:\n' + '\n'.join(lines) + f'\n\n{quote.message}')
    send_mail(f'PeptiQuant Library quote request #{quote.id}', body,
              settings.DEFAULT_FROM_EMAIL, settings.PQL_QUOTE_NOTIFY_EMAILS,
              fail_silently=True)


def request_done(request):
    return render(request, 'catalog/request_done.html',
                  {'selection_count': 0})


def _availability_breakdown(public):
    total = public.count() or 1
    rows = [
        ('SIS + NAT', public.filter(sis_available=True, nat_available=True).count()),
        ('SIS only', public.filter(sis_available=True, nat_available=False).count()),
        ('NAT only', public.filter(sis_available=False, nat_available=True).count()),
    ]
    return [{'label': label, 'count': count,
             'pct': round(100 * count / total, 1)} for label, count in rows]


def _peptides_per_protein(public):
    per_protein = Counter(public.exclude(uniprot_id='')
                          .values_list('uniprot_id', flat=True))
    buckets = Counter()
    for n in per_protein.values():
        buckets['1' if n == 1 else '2' if n == 2 else '3+'] += 1
    peak = max(buckets.values(), default=1) or 1
    return [{'label': label, 'count': buckets.get(label, 0),
             'pct': round(100 * buckets.get(label, 0) / peak, 1)}
            for label in ('1', '2', '3+')]


def _length_histogram(public):
    counts = Counter(len(s) for s in
                     public.values_list('peptide_sequence', flat=True))
    bars = ([('<7', sum(c for length, c in counts.items() if length < 7))]
            + [(str(length), counts.get(length, 0)) for length in range(7, 26)]
            + [('>25', sum(c for length, c in counts.items() if length > 25))])
    peak = max((c for _, c in bars), default=1) or 1
    return [{'label': label, 'count': count,
             'pct': round(100 * count / peak, 1)} for label, count in bars]


def about(request):
    public = PublicPeptide.objects
    last_sync = (SyncRun.objects.filter(ok=True, step__in=('catalog', 'publish'))
                 .order_by('-started_at').first())
    return render(request, 'catalog/about.html', {
        'selection_count': len(_selection(request)),
        'availability': _availability_breakdown(public),
        'per_protein': _peptides_per_protein(public),
        'length_histogram': _length_histogram(public),
        'last_sync': last_sync.started_at if last_sync else None,
        'reactome_release': mirrored_release(),
        'proteins_in_a_pathway': proteins_in_a_pathway_count(),
        'pathway_coverage': pathway_coverage_summary(),
        'measured_peptides': measured_peptide_count(),
        'measured_proteins': measured_protein_count(),
        'tissue_species': tissue_summary_by_species(),
        **_hero_stats(),
    })
