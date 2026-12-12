"""Stored Reactome pathway diagrams and the coverage highlight laid over
them.

How each kind of pathway is drawn follows Reactome's own files:
  * a pathway with a diagram of its own: that diagram;
  * a pathway without one: the diagram of its nearest ancestor that has
    one, where Reactome's graph file names the reactions of the sub-pathway
    and so the boxes that belong to it;
  * an overview diagram (top levels): its boxes are sub-pathways, which
    link on to their own pages.
Most proteins are drawn inside a complex or set, so the unit of highlight is
the drawn box with the proteins it holds, never a protein that is not
drawn."""
import gzip
import os
import re
import time
from collections import defaultdict

from django.conf import settings

from .accession import canonical_accession
from .models import Pathway, PathwayDiagram, PathwayRelation, SyncRun
from .pathway_refresh import (_open_reactome, mirrored_release,
                              reactome_json)
from .pathways import library_accessions, pathways_with_coverage

LAYOUT_URL = 'https://reactome.org/download/{release}/diagram/{stable_id}.json'
GRAPH_URL = ('https://reactome.org/download/{release}/diagram/'
             '{stable_id}.graph.json')
# ehld=false: the illustrated version Reactome serves by default for some
# pathways is a picture without boxes; the standard drawing is the one the
# layout file describes.
SVG_URL = ('https://reactome.org/ContentService/exporter/diagram/'
           '{stable_id}.svg?ehld=false')
VIEW_BOX = re.compile(rb'viewBox="([^"]+)"')
PROTEIN_REFERENCE_TYPES = {'ReferenceGeneProduct', 'ReferenceIsoform'}
EDGE_PARTICIPANT_ROLES = ('inputs', 'outputs', 'catalysts', 'activators',
                          'inhibitors')
FAILURE_EXAMPLES_KEPT = 5
# The coverage count sits just above its box, in diagram units, so it does
# not cover the name Reactome writes inside the box.
COUNT_LABEL_GAP = 4


def diagram_svg_path(stable_id):
    return os.path.join(settings.PQL_DIAGRAM_DIR, f'{stable_id}.svg.gz')


def nearest_diagram_ids(pathway_id, parents_by_child, with_diagram):
    """The pathway itself when it has a diagram, else the first ancestors
    that have one, on every path up the hierarchy."""
    found = set()
    seen = set()
    pending = [pathway_id]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if current in with_diagram:
            found.add(current)
        else:
            pending.extend(parents_by_child[current])
    return found


def _parents_by_child():
    parents = defaultdict(set)
    for parent_id, child_id in PathwayRelation.objects.values_list(
            'parent_id', 'child_id'):
        parents[child_id].add(parent_id)
    return parents


def diagram_ids_needed():
    """Diagrams that draw at least one pathway the Pathways tab lists."""
    parents = _parents_by_child()
    with_diagram = set(Pathway.objects.filter(has_diagram=True)
                       .values_list('stable_id', flat=True))
    needed = set()
    for pathway_id in pathways_with_coverage().values_list('pk', flat=True):
        needed |= nearest_diagram_ids(pathway_id, parents, with_diagram)
    return needed


def fetch_diagram_source(release, stable_id):
    """(layout dict, graph dict, svg bytes) of one diagram from Reactome."""
    layout = reactome_json(LAYOUT_URL.format(release=release,
                                             stable_id=stable_id))
    graph = reactome_json(GRAPH_URL.format(release=release,
                                           stable_id=stable_id))
    with _open_reactome(SVG_URL.format(stable_id=stable_id)) as response:
        svg = response.read()
    return layout, graph, svg


def _protein_accessions(graph_node, graph_nodes):
    """Canonical accessions of every protein inside a graph node (itself,
    or the members of a complex or set, to any depth)."""
    accessions = set()
    pending = [graph_node]
    seen = set()
    while pending:
        node = pending.pop()
        if node['dbId'] in seen:
            continue
        seen.add(node['dbId'])
        if (node.get('referenceType') in PROTEIN_REFERENCE_TYPES
                and node.get('identifier')):
            accessions.add(canonical_accession(node['identifier']))
        pending.extend(graph_nodes[child] for child in node.get('children', [])
                       if child in graph_nodes)
    return accessions


def build_glyphs(layout, graph):
    """Drawn boxes that stand for proteins or for a sub-pathway, in the
    shape PathwayDiagram.glyphs documents."""
    graph_nodes = {node['dbId']: node for node in graph['nodes']}
    glyphs = []
    for drawn in layout['nodes']:
        graph_node = graph_nodes.get(drawn['reactomeId'])
        if graph_node is None:
            continue
        is_pathway = graph_node.get('schemaClass') in ('Pathway',
                                                       'TopLevelPathway')
        accessions = ([] if is_pathway else
                      sorted(_protein_accessions(graph_node, graph_nodes)))
        if not is_pathway and not accessions:
            continue
        box = drawn['prop']
        glyphs.append({
            'id': drawn['id'], 'x': box['x'], 'y': box['y'],
            'width': box['width'], 'height': box['height'],
            'accessions': accessions,
            'pathway': graph_node['stId'] if is_pathway else '',
        })
    return glyphs


def build_subpathway_glyph_ids(layout, graph):
    """{sub-pathway stable id: [ids of the drawn boxes taking part in its
    reactions]}."""
    participants_by_event = defaultdict(set)
    for edge in layout.get('edges', []):
        for role in EDGE_PARTICIPANT_ROLES:
            for participant in edge.get(role, []):
                participants_by_event[edge['reactomeId']].add(participant['id'])
    return {
        subpathway['stId']: sorted(
            {glyph_id for event in subpathway['events']
             for glyph_id in participants_by_event[event]})
        for subpathway in graph.get('subpathways', [])
    }


def store_diagram(stable_id, release, layout, graph, svg):
    view_box = VIEW_BOX.search(svg)
    if view_box is None:
        raise ValueError(f'{stable_id}: exported SVG has no viewBox')
    os.makedirs(settings.PQL_DIAGRAM_DIR, exist_ok=True)
    # Written beside the final name and moved into place, so a run that is
    # killed half way never leaves a truncated file for the page to serve.
    final_path = diagram_svg_path(stable_id)
    with gzip.open(final_path + '.part', 'wb') as svg_file:
        svg_file.write(svg)
    os.replace(final_path + '.part', final_path)
    PathwayDiagram.objects.update_or_create(
        stable_id=stable_id,
        defaults={'release': release,
                  'view_box': view_box.group(1).decode(),
                  'glyphs': build_glyphs(layout, graph),
                  'subpathway_glyph_ids': build_subpathway_glyph_ids(layout,
                                                                    graph)})


def drop_diagram(stable_id):
    PathwayDiagram.objects.filter(stable_id=stable_id).delete()
    if os.path.exists(diagram_svg_path(stable_id)):
        os.remove(diagram_svg_path(stable_id))


def refresh_pathway_diagrams(fetch=fetch_diagram_source, log=lambda line: None):
    """Store every needed diagram that is missing or from an older release,
    drop the ones no longer needed, and record the run. One diagram failing
    does not stop the others; it is fetched again on the next run."""
    started = time.monotonic()
    run = SyncRun(step='diagrams')
    failures = []
    try:
        release = mirrored_release()
        run.source = release
        needed = diagram_ids_needed()
        current = set(PathwayDiagram.objects.filter(release=release)
                      .values_list('stable_id', flat=True))
        for stable_id in sorted(needed - current):
            try:
                store_diagram(stable_id, release, *fetch(release, stable_id))
                run.rows_created += 1
            except Exception as exc:
                failures.append(f'{stable_id}: {type(exc).__name__}: {exc}')
            log(f'{stable_id} ({run.rows_created + len(failures)}'
                f' / {len(needed - current)})')
        for stable_id in (set(PathwayDiagram.objects.values_list(
                'stable_id', flat=True)) - needed):
            drop_diagram(stable_id)
        run.rows_seen = len(needed)
        run.rows_unchanged = len(needed & current)
        run.rows_skipped = len(failures)
        run.ok = not failures
        if failures:
            run.error = (f'{len(failures)} diagrams failed, e.g. '
                         + '; '.join(failures[:FAILURE_EXAMPLES_KEPT]))
    except Exception as exc:
        run.error = f'{type(exc).__name__}: {exc}'
    run.duration_seconds = round(time.monotonic() - started, 2)
    run.save()
    return run


def stored_diagram_for(pathway):
    """(PathwayDiagram, ids of the glyphs that belong to the pathway) or
    (None, None) when nothing is stored. The ids are None when the diagram
    is the pathway's own, where every glyph belongs to it."""
    if pathway.has_diagram:
        own = PathwayDiagram.objects.filter(pk=pathway.pk).first()
        return (own, None) if own else (None, None)
    with_diagram = set(Pathway.objects.filter(has_diagram=True)
                       .values_list('stable_id', flat=True))
    candidates = nearest_diagram_ids(pathway.pk, _parents_by_child(),
                                     with_diagram)
    for diagram in PathwayDiagram.objects.filter(pk__in=candidates).order_by('pk'):
        if pathway.pk in diagram.subpathway_glyph_ids:
            return diagram, set(diagram.subpathway_glyph_ids[pathway.pk])
    return None, None


def diagram_overlay(pathway):
    """What the pathway page needs to draw the diagram with its coverage
    highlight, or None when no diagram is stored for the pathway."""
    diagram, own_glyph_ids = stored_diagram_for(pathway)
    if diagram is None:
        return None
    glyphs = [glyph for glyph in diagram.glyphs
              if own_glyph_ids is None or glyph['id'] in own_glyph_ids]
    drawn_accessions = {a for glyph in glyphs for a in glyph['accessions']}
    covered_accessions = set(library_accessions().filter(
        uniprot_id__in=drawn_accessions).values_list('uniprot_id', flat=True))
    linked = {p.pk: p for p in pathways_with_coverage().filter(
        pk__in=[glyph['pathway'] for glyph in glyphs if glyph['pathway']])}
    overlay = []
    for glyph in glyphs:
        if glyph['pathway']:
            subpathway = linked.get(glyph['pathway'])
            if subpathway is None:
                continue
            covered, total = (subpathway.protein_monitorable,
                              subpathway.protein_total)
        else:
            covered = len(covered_accessions & set(glyph['accessions']))
            total = len(glyph['accessions'])
        overlay.append({**glyph, 'covered': covered, 'total': total,
                        'label_y': glyph['y'] - COUNT_LABEL_GAP,
                        'accession_list': ' '.join(glyph['accessions'])})
    min_x, min_y, width, height = diagram.view_box.split()
    return {
        'stable_id': diagram.stable_id,
        'is_own': own_glyph_ids is None,
        'drawn_in': (None if own_glyph_ids is None
                     else Pathway.objects.filter(pk=diagram.pk).first()),
        'view_box': diagram.view_box,
        'min_x': min_x, 'min_y': min_y, 'width': width, 'height': height,
        'glyphs': overlay,
    }
