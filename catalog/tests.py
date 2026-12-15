import json
import os
import tempfile

from django.db import connections
from django.test import SimpleTestCase, TestCase, override_settings

from .annotation import assignment_from_matches, match_peptides
from .models import (FastaAnnotation, Pathway, PublicPeptide, QuoteRequest,
                     SourcePeptideLot)
from .publish import normalize_species, publish_catalog
from .sync.sources import normalize_label_tag, rows_from_xlsx
from .sync.upsert import upsert_rows


def lot_row(**overrides):
    row = {
        'source': 'sysquan_workflow', 'source_key': 'MRMP-1',
        'mrmp_id': 'MRMP-1', 'peptide_sequence': 'LVNEVTEFAK',
        'label_type': 'SIS', 'label_tag': 'K+8', 'native_mutant': 'Native',
        'species_raw': 'Homo Sapiens', 'phospho_present': False,
        'uniprot_id': 'P02768', 'gene_name': 'ALB', 'protein_name': '',
        'mass_confirmed': True, 'purity_confirmed': True,
        'cze_purity': 0.95, 'aaa_ratio': 1.01,
        'workflow_status': '9_inventory', 'project_category': 'In-house',
        'kit_name': '',
    }
    row.update(overrides)
    return row


class UpsertTests(TestCase):
    def test_create_update_unchanged(self):
        run = upsert_rows([lot_row()], 'test')
        self.assertEqual((run.rows_created, run.rows_updated), (1, 0))

        run = upsert_rows([lot_row()], 'test')
        self.assertEqual((run.rows_created, run.rows_unchanged), (0, 1))

        run = upsert_rows([lot_row(gene_name='ALB2')], 'test')
        self.assertEqual(run.rows_updated, 1)
        self.assertEqual(SourcePeptideLot.objects.get().gene_name, 'ALB2')

    def test_dry_run_writes_nothing(self):
        run = upsert_rows([lot_row()], 'test', dry_run=True)
        self.assertEqual(run.rows_created, 1)
        self.assertEqual(SourcePeptideLot.objects.count(), 0)


class PublishTests(TestCase):
    def test_one_row_per_sequence_with_availability(self):
        upsert_rows([
            lot_row(),
            lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                    label_type='NAT', label_tag='-'),
            lot_row(source_key='MRMP-2b', mrmp_id='MRMP-2b', label_tag='K+8'),
            lot_row(source_key='MRMP-3', mrmp_id='MRMP-3',
                    peptide_sequence='AGLQFPVGR', gene_name='H2AX',
                    uniprot_id='P16104', label_tag='R+10'),
        ], 'test')
        run, rejected = publish_catalog()
        self.assertEqual(PublicPeptide.objects.count(), 2)
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertTrue(alb.sis_available)
        self.assertTrue(alb.nat_available)
        self.assertEqual(alb.lot_count, 3)
        self.assertEqual(alb.sis_label_tags, 'K+8')
        self.assertEqual(alb.species, 'Human')
        self.assertEqual(alb.annotation_source, 'curated')
        h2ax = PublicPeptide.objects.get(peptide_sequence='AGLQFPVGR')
        self.assertFalse(h2ax.nat_available)

    def test_ineligible_and_nonstandard_lots_held_back(self):
        upsert_rows([
            lot_row(workflow_status='4_purification'),
            lot_row(source_key='MRMP-4', mrmp_id='MRMP-4',
                    peptide_sequence='FGRAK(+8)LLGAEE'),
        ], 'test')
        run, rejected = publish_catalog()
        self.assertEqual(PublicPeptide.objects.count(), 0)
        self.assertEqual(len(rejected), 1)

    def test_client_and_private_projects_never_publish(self):
        upsert_rows([
            lot_row(project_category='Acme Pharma - Client'),
            lot_row(source_key='MRMP-5', mrmp_id='MRMP-5',
                    peptide_sequence='AGLQFPVGR', project_category='private'),
        ], 'test')
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.count(), 0)

    def test_client_lot_does_not_hide_sequence_with_public_lot(self):
        upsert_rows([
            lot_row(project_category='Client'),
            lot_row(source_key='MRMP-6', mrmp_id='MRMP-6',
                    label_type='NAT', label_tag='-'),
        ], 'test')
        publish_catalog()
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertFalse(alb.sis_available)
        self.assertTrue(alb.nat_available)
        self.assertEqual(alb.lot_count, 1)

    def test_nat_only_sequence_publishes(self):
        upsert_rows([lot_row(label_type='NAT', label_tag='-')], 'test')
        publish_catalog()
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertFalse(alb.sis_available)
        self.assertTrue(alb.nat_available)

    def test_fasta_fills_blanks_but_curated_wins(self):
        upsert_rows([
            lot_row(gene_name='', uniprot_id='', species_raw=''),
            lot_row(source_key='MRMP-5', mrmp_id='MRMP-5',
                    peptide_sequence='AGLQFPVGR', gene_name='CURATED',
                    uniprot_id='P16104', label_tag='R+10'),
        ], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            gene_name='ALB', protein_name='Serum albumin',
            species='Homo sapiens', match_count=1)
        FastaAnnotation.objects.create(
            peptide_sequence='AGLQFPVGR', uniprot_id='OTHER',
            gene_name='FASTA_GENE', protein_name='Other', species='Human',
            match_count=1)
        publish_catalog()
        filled = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertEqual(filled.gene_name, 'ALB')
        self.assertEqual(filled.protein_name, 'Serum albumin')
        self.assertEqual(filled.species, 'Human')
        self.assertEqual(filled.annotation_source, 'fasta')
        curated = PublicPeptide.objects.get(peptide_sequence='AGLQFPVGR')
        self.assertEqual(curated.gene_name, 'CURATED')
        self.assertEqual(curated.uniprot_id, 'P16104')

    def test_non_human_mouse_species_stay_internal(self):
        upsert_rows([
            lot_row(),
            lot_row(source_key='MRMP-BOV', mrmp_id='MRMP-BOV',
                    peptide_sequence='LVNELTEFAK',
                    species_raw='Bos taurus (Bovine)'),
        ], 'test')
        publish_catalog()
        sequences = set(PublicPeptide.objects.values_list(
            'peptide_sequence', flat=True))
        self.assertEqual(sequences, {'LVNEVTEFAK'})

    def test_species_normalization(self):
        self.assertEqual(normalize_species('homo Sapiens'), 'Human')
        self.assertEqual(normalize_species('Macaca fascicularis'), 'Macaque')
        self.assertEqual(normalize_species(''), '')
        self.assertEqual(normalize_species('rattus norvegicus'),
                         'Rattus norvegicus')
        self.assertEqual(normalize_species('Mus musculus + Homo sapiens'),
                         'Human + Mouse')

    def test_conserved_peptide_lists_both_species(self):
        upsert_rows([lot_row(gene_name='', uniprot_id='', species_raw='')],
                    'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='',
            gene_name='ALB', protein_name='Albumin',
            species='Homo sapiens + Mus musculus', match_count=2)
        publish_catalog()
        public = PublicPeptide.objects.get()
        self.assertEqual(public.species, 'Human + Mouse')

        response = self.client.get('/', {'species': 'Mouse'})
        self.assertContains(response, 'LVNEVTEFAK')


FASTA = """>sp|P02768|ALBU_HUMAN Serum albumin OS=Homo sapiens (Human) OX=9606 GN=ALB PE=1 SV=2
MKWVTFISLLFLFSSAYSLVNEVTEFAKTCVADESAENCDK
>sp|P16104|H2AX_HUMAN Histone H2AX OS=Homo sapiens (Human) OX=9606 GN=H2AX PE=1 SV=2
AGLQFPVGRVHRLLRKGNY
>sp|Q00001|FAKE1_HUMAN Shared protein one OS=Homo sapiens (Human) OX=9606 GN=SHRD PE=1 SV=1
AAASHAREDPEPK
>sp|Q00002|FAKE2_HUMAN Shared protein two OS=Homo sapiens (Human) OX=9606 GN=SHRD PE=1 SV=1
GGGSHAREDPEPK
>sp|Q00003|FAKE3_HUMAN Ambiguous protein OS=Homo sapiens (Human) OX=9606 GN=AMBI PE=1 SV=1
CCCSHAREDPEPK
>sp|I00001|KV101_HUMAN Ig kappa variable 1 OS=Homo sapiens (Human) OX=9606 PE=1 SV=1
DDDFGQGTKVEIK
>sp|I00002|KV102_HUMAN Ig kappa variable 2 OS=Homo sapiens (Human) OX=9606 PE=1 SV=1
EEEFGQGTKVEIK
"""


class AnnotationTests(TestCase):
    def _fasta_path(self):
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        return f.name

    def test_unique_match_annotates_fully(self):
        matches, proteins, positions = match_peptides({'LVNEVTEFAK'},
                                                      [self._fasta_path()])
        assignment = assignment_from_matches(matches['LVNEVTEFAK'])
        self.assertEqual(assignment['uniprot_id'], 'P02768')
        self.assertEqual(assignment['gene_name'], 'ALB')
        self.assertEqual(assignment['protein_name'], 'Serum albumin')
        self.assertEqual(assignment['species'], 'Human')
        self.assertEqual(assignment['match_count'], 1)
        self.assertIn('LVNEVTEFAK', proteins['P02768'])
        self.assertEqual(positions[('LVNEVTEFAK', 'P02768')], 18)

    def test_shared_peptide_gets_representative_accession(self):
        matches, _, _ = match_peptides({'SHAREDPEPK'}, [self._fasta_path()])
        entries = matches['SHAREDPEPK']
        self.assertEqual(len(entries), 3)
        assignment = assignment_from_matches(entries)
        self.assertEqual(assignment['gene_name'], 'SHRD')
        self.assertEqual(assignment['uniprot_id'], 'Q00001')
        self.assertEqual(assignment['match_count'], 3)

    def test_unmatched_scores_zero(self):
        matches, _, _ = match_peptides({'WWWWWWWWWW'}, [self._fasta_path()])
        assignment = assignment_from_matches(matches.get('WWWWWWWWWW', []))
        self.assertEqual(assignment['match_count'], 0)

    def test_variant_peptide_maps_to_parent_protein(self):
        upsert_rows([lot_row(peptide_sequence='LVNEVTEAAK', gene_name='',
                             uniprot_id='', species_raw='',
                             native_mutant='Mutant')], 'test')
        from django.core.management import call_command
        call_command('annotate_from_fasta', self._fasta_path())
        annotation = FastaAnnotation.objects.get(peptide_sequence='LVNEVTEAAK')
        self.assertTrue(annotation.variant_match)
        self.assertEqual(annotation.uniprot_id, 'P02768')
        self.assertEqual(annotation.match_start, 18)
        public = PublicPeptide.objects.get()
        self.assertEqual(public.uniprot_id, 'P02768')
        response = self.client.get('/peptide/LVNEVTEAAK/')
        self.assertContains(response, 'does not occur exactly')
        self.assertContains(response, 'F in the protein')
        self.assertContains(response, 'A in the peptide')
        self.assertContains(response, 'background:#f3b6b6')
        public.refresh_from_db()
        self.assertEqual(public.sequence_variant, 'mutant')

    def test_command_end_to_end(self):
        upsert_rows([lot_row(gene_name='', uniprot_id='', species_raw='')],
                    'test')
        from django.core.management import call_command
        call_command('annotate_from_fasta', self._fasta_path())
        public = PublicPeptide.objects.get()
        self.assertEqual(public.gene_name, 'ALB')
        self.assertEqual(public.annotation_source, 'fasta')
        annotation = FastaAnnotation.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertIn('LVNEVTEFAK', annotation.protein_sequence)

    def test_detail_highlights_peptide_in_protein(self):
        upsert_rows([lot_row(gene_name='', uniprot_id='', species_raw='')],
                    'test')
        from django.core.management import call_command
        call_command('annotate_from_fasta', self._fasta_path())
        response = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertContains(response, '<mark')
        self.assertContains(response, 'Peptide in protein')
        self.assertContains(response, 'P02768')

    def test_republish_keeps_row_ids_and_urls(self):
        upsert_rows([lot_row()], 'test')
        publish_catalog()
        row_id = PublicPeptide.objects.get().id
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.get().id, row_id)
        response = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertEqual(response.status_code, 200)


class SyncAutoAnnotationTests(TestCase):
    def test_sync_annotates_sequences_it_has_never_seen(self):
        import openpyxl
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(['Peptide Sequence', 'Label', 'NAT available', 'Kit'])
        sheet.append(['LVNEVTEFAK', 'K+8', 'yes', 'Demo kit'])
        xlsx = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        workbook.save(xlsx.name)
        fasta = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta',
                                            delete=False)
        fasta.write(FASTA)
        fasta.close()

        from django.core.management import call_command
        with override_settings(PQL_FASTA_PATHS=[fasta.name]):
            call_command('sync_catalog', '--from-xlsx', xlsx.name)
        public = PublicPeptide.objects.get()
        self.assertEqual(public.gene_name, 'ALB')
        self.assertEqual(public.uniprot_id, 'P02768')
        self.assertEqual(public.annotation_source, 'fasta')


class XlsxSourceTests(TestCase):
    def _xlsx(self, header, rows):
        import openpyxl
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(header)
        for row in rows:
            sheet.append(row)
        f = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        workbook.save(f.name)
        return f.name

    def test_nat_available_emits_second_lot(self):
        path = self._xlsx(
            ['Peptide Sequence', 'Gene', 'UniProt', 'Label', 'NAT available'],
            [['LVNEVTEFAK', 'ALB', 'P02768', 'K+8', 'yes'],
             ['AGLQFPVGR', 'H2AX', 'P16104', 'R+10', '']])
        rows = list(rows_from_xlsx(path))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]['label_type'], 'NAT')
        self.assertEqual(rows[1]['peptide_sequence'], 'LVNEVTEFAK')

    def test_missing_sequence_column_raises(self):
        path = self._xlsx(['Gene', 'UniProt'], [['ALB', 'P02768']])
        with self.assertRaises(ValueError):
            list(rows_from_xlsx(path))

    def test_nat_label_defaults_to_dash(self):
        self.assertEqual(normalize_label_tag('', 'NAT'), '-')
        self.assertEqual(normalize_label_tag('', 'SIS'), '')

    def test_placeholder_annotations_blanked(self):
        path = self._xlsx(
            ['Peptide Sequence', 'Gene', 'UniProt', 'Species'],
            [['LVNEVTEFAK', '#N/A', '0', 'n/a'],
             ['AGLQFPVGR', 'H2AX', 'P16104', 'Human']])
        rows = list(rows_from_xlsx(path))
        self.assertEqual((rows[0]['gene_name'], rows[0]['uniprot_id'],
                          rows[0]['species_raw']), ('', '', ''))
        self.assertEqual(rows[1]['gene_name'], 'H2AX')


class PublicViewTests(TestCase):
    def setUp(self):
        upsert_rows([
            lot_row(),
            lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                    label_type='NAT', label_tag='-'),
            lot_row(source_key='MRMP-3', mrmp_id='MRMP-3',
                    peptide_sequence='AGLQFPVGR', gene_name='H2AX',
                    uniprot_id='P16104', label_tag='R+10'),
        ], 'test')
        publish_catalog()

    def test_landing_shows_catalog_and_stats(self):
        response = self.client.get('/')
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertContains(response, 'AGLQFPVGR')

    def test_search_and_availability_filter(self):
        response = self.client.get('/', {'q': 'ALB'})
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertNotContains(response, 'AGLQFPVGR')

        response = self.client.get('/', {'availability': 'paired'})
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertNotContains(response, 'AGLQFPVGR')

    def test_bulk_paste_matches_and_reports_unmatched(self):
        response = self.client.get('/', {'bulk': 'ALB\nP16104, NOSUCHGENE'})
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertContains(response, 'AGLQFPVGR')
        self.assertContains(response, 'NOSUCHGENE')

    def test_selection_and_quote_flow(self):
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        response = self.client.post('/selection/', {
            'action': 'add', 'peptide': [alb.id], 'next': '/'})
        self.assertRedirects(response, '/')

        response = self.client.get('/request/')
        self.assertContains(response, 'LVNEVTEFAK')

        response = self.client.post('/request/', {
            'submit_request': '1',
            f'sis_{alb.id}': 'on', f'nat_{alb.id}': 'on',
            'name': 'Jane Doe', 'email': 'jane@example.org',
            'organization': 'Example Lab', 'message': '2 nmol each'})
        self.assertRedirects(response, '/request/done/')
        quote = QuoteRequest.objects.get()
        item = quote.items.get()
        self.assertTrue(item.want_sis)
        self.assertTrue(item.want_nat)
        self.assertEqual(self.client.session['selection'], [])

    def test_quote_requires_contact_and_a_form(self):
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.client.post('/selection/', {'action': 'add', 'peptide': [alb.id],
                                         'next': '/'})
        response = self.client.post('/request/', {
            'submit_request': '1', 'name': 'Jane', 'email': 'jane@example.org'})
        self.assertContains(response, 'required')
        self.assertEqual(QuoteRequest.objects.count(), 0)

    def test_added_rows_show_in_list_mark_and_stay_visible(self):
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.client.post('/selection/', {'action': 'add', 'peptide': [alb.id],
                                         'next': '/'})
        response = self.client.get('/')
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertContains(response, 'in list')
        self.assertNotContains(response, f'name="peptide" value="{alb.id}"')
        self.assertContains(response, 'id="check-page"')

    def test_clear_list_button_empties_selection(self):
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.client.post('/selection/', {'action': 'add', 'peptide': [alb.id],
                                         'next': '/'})
        response = self.client.get('/request/')
        self.assertContains(response, 'id="clear-list"')
        self.client.post('/selection/', {'action': 'clear', 'next': '/request/'})
        self.assertEqual(self.client.session['selection'], [])

    def test_selection_remove(self):
        alb = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.client.post('/selection/', {'action': 'add', 'peptide': [alb.id],
                                         'next': '/'})
        self.client.post('/selection/', {'action': 'remove', 'peptide': alb.id,
                                         'next': '/request/'})
        self.assertEqual(self.client.session['selection'], [])


@override_settings(PQL_ADMIN_TOKEN='sekret')
class AdminApiTests(TestCase):
    def test_token_gate(self):
        self.assertEqual(self.client.get('/api/admin/health/').status_code, 403)
        response = self.client.get('/api/admin/health/',
                                   headers={'X-Admin-Token': 'sekret'})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn('git_head', body)
        self.assertIn('curation_gaps', body)

    @override_settings(PQL_ADMIN_TOKEN='')
    def test_unconfigured_token_refuses(self):
        self.assertEqual(self.client.get('/api/admin/health/').status_code, 503)

    def test_test_email_sends_via_configured_backend(self):
        response = self.client.post(
            '/api/admin/test-email/', '{"to": "pk@example.org"}',
            content_type='application/json', headers={'X-Admin-Token': 'sekret'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['sent'], 1)
        from django.core import mail
        self.assertEqual(mail.outbox[0].to, ['pk@example.org'])

    def test_quote_requests_listing_and_handling(self):
        upsert_rows([lot_row()], 'test')
        publish_catalog()
        peptide = PublicPeptide.objects.get()
        self.client.post('/selection/', {'action': 'add',
                                         'peptide': [peptide.id], 'next': '/'})
        self.client.post('/request/', {
            'submit_request': '1', f'sis_{peptide.id}': 'on',
            'name': 'Jane', 'email': 'jane@example.org'})
        response = self.client.get('/api/admin/quote-requests/',
                                   headers={'X-Admin-Token': 'sekret'})
        listed = response.json()['quote_requests']
        self.assertEqual(len(listed), 1)
        self.assertIn('[SIS]', listed[0]['items'][0])

        response = self.client.post(
            '/api/admin/quote-requests/mark-handled/',
            json.dumps({'id': listed[0]['id']}),
            content_type='application/json',
            headers={'X-Admin-Token': 'sekret'})
        self.assertEqual(response.json()['updated'], 1)


class ExportImportTests(TestCase):
    def test_round_trip_republishes(self):
        upsert_rows([lot_row(),
                     lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                             label_type='NAT', label_tag='-')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            gene_name='ALB', match_count=1)
        from django.core.management import call_command
        with tempfile.NamedTemporaryFile(suffix='.json', delete=False) as f:
            call_command('export_catalog', f.name)
            SourcePeptideLot.objects.all().delete()
            FastaAnnotation.objects.all().delete()
            PublicPeptide.objects.all().delete()
            call_command('import_catalog', f.name)
        self.assertEqual(SourcePeptideLot.objects.count(), 2)
        self.assertEqual(FastaAnnotation.objects.count(), 1)
        public = PublicPeptide.objects.get()
        self.assertTrue(public.sis_available and public.nat_available)


class SequenceVariantTests(TestCase):
    def _publish_one(self, **lot_overrides):
        upsert_rows([lot_row(**lot_overrides)], 'test')
        publish_catalog()
        return PublicPeptide.objects.get()

    def test_curated_native_and_mutant_win(self):
        self.assertEqual(self._publish_one(native_mutant='Native').sequence_variant,
                         'wildtype')
        PublicPeptide.objects.all().delete()
        SourcePeptideLot.objects.all().delete()
        self.assertEqual(self._publish_one(native_mutant='MT').sequence_variant,
                         'mutant')

    def test_conflicting_curation_stays_na(self):
        upsert_rows([lot_row(native_mutant='Native'),
                     lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                             label_type='NAT', native_mutant='Mutant')], 'test')
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.get().sequence_variant, '')

    def test_placeholder_curation_falls_back_to_fasta(self):
        upsert_rows([lot_row(native_mutant='#N/A')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            match_count=1, variant_match=False)
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.get().sequence_variant,
                         'wildtype')

    def test_variant_match_alone_is_not_evidence_of_mutation(self):
        # No exact hit in the loaded proteomes can mean another species,
        # an isoform or a TrEMBL-only protein just as well as a mutant.
        upsert_rows([lot_row(native_mutant='-')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            match_count=1, variant_match=True, match_start=18)
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.get().sequence_variant, '')

    def test_short_peptide_exact_hit_does_not_imply_wildtype(self):
        upsert_rows([lot_row(peptide_sequence='LVNEV', native_mutant='')],
                    'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEV', uniprot_id='P02768',
            match_count=1, variant_match=False)
        publish_catalog()
        self.assertEqual(PublicPeptide.objects.get().sequence_variant, '')

    def test_table_shows_wt_mt_and_protein_name(self):
        self._publish_one(native_mutant='Native',
                          protein_name='Serum albumin')
        response = self.client.get('/')
        self.assertContains(response, 'Wild type')
        self.assertContains(response, 'Serum albumin')
        self.assertContains(response, '<th>WT/MT</th>')


class FormsFilterTests(TestCase):
    def setUp(self):
        upsert_rows([
            lot_row(),
            lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                    label_type='NAT', label_tag='-'),
            lot_row(source_key='MRMP-3', mrmp_id='MRMP-3',
                    peptide_sequence='AGLQFPVGR', gene_name='H2AX',
                    uniprot_id='P16104'),
            lot_row(source_key='MRMP-4', mrmp_id='MRMP-4',
                    peptide_sequence='TCVADESAENCDK', gene_name='ALB',
                    label_type='NAT', label_tag='-'),
        ], 'test')
        publish_catalog()

    def test_three_classes(self):
        paired = self.client.get('/', {'availability': 'paired'})
        self.assertContains(paired, 'LVNEVTEFAK')
        self.assertNotContains(paired, 'AGLQFPVGR')
        sis_only = self.client.get('/', {'availability': 'sis_only'})
        self.assertContains(sis_only, 'AGLQFPVGR')
        self.assertNotContains(sis_only, 'LVNEVTEFAK')
        nat_only = self.client.get('/', {'availability': 'nat_only'})
        self.assertContains(nat_only, 'TCVADESAENCDK')
        self.assertNotContains(nat_only, 'AGLQFPVGR')


class VariantGatingTests(TestCase):
    def test_multi_gene_variant_stays_unmatched(self):
        # SHAREDPEPR is one substitution from SHAREDPEPK, which occurs in
        # proteins of two genes (SHRD, AMBI): no defensible parent protein.
        upsert_rows([lot_row(peptide_sequence='SHAREDPEPR', gene_name='',
                             uniprot_id='', species_raw='',
                             native_mutant='')], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        annotation = FastaAnnotation.objects.get(peptide_sequence='SHAREDPEPR')
        self.assertEqual(annotation.match_count, 0)
        self.assertFalse(annotation.variant_match)
        self.assertEqual(PublicPeptide.objects.get().sequence_variant, '')

    def test_blank_gene_hits_do_not_pool_into_one_parent(self):
        # FGQGTKVEIR is one substitution from FGQGTKVEIK, present in two
        # unrelated GN=-less Ig entries: no single gene, no single accession.
        upsert_rows([lot_row(peptide_sequence='FGQGTKVEIR', gene_name='',
                             uniprot_id='', species_raw='',
                             native_mutant='')], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        annotation = FastaAnnotation.objects.get(peptide_sequence='FGQGTKVEIR')
        self.assertEqual(annotation.match_count, 0)

    def test_single_accession_without_gene_is_an_acceptable_parent(self):
        upsert_rows([lot_row(peptide_sequence='DDDFGQGTR', gene_name='',
                             uniprot_id='', species_raw='',
                             native_mutant='')], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        annotation = FastaAnnotation.objects.get(peptide_sequence='DDDFGQGTR')
        self.assertTrue(annotation.variant_match)
        self.assertEqual(annotation.uniprot_id, 'I00001')

    def test_curated_accession_chosen_as_representative(self):
        # SHAREDPEPK occurs in Q00001/Q00002/Q00003; curation says Q00003,
        # so the mapped protein on the detail page must be Q00003 too.
        upsert_rows([lot_row(peptide_sequence='SHAREDPEPK', gene_name='',
                             uniprot_id='Q00003', species_raw='',
                             native_mutant='')], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        annotation = FastaAnnotation.objects.get(peptide_sequence='SHAREDPEPK')
        self.assertEqual(annotation.uniprot_id, 'Q00003')
        self.assertEqual(annotation.match_count, 3)
        self.assertIn('SHAREDPEPK', annotation.protein_sequence)


class AuditTests(TestCase):
    def _annotated_catalog(self):
        upsert_rows([lot_row(gene_name='', uniprot_id='', species_raw='',
                             native_mutant='')], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)

    def test_clean_catalog_passes(self):
        from .audit import audit_catalog
        self._annotated_catalog()
        report = audit_catalog()
        self.assertTrue(report['ok'], report['errors'])
        self.assertEqual(report['sequence_variant']['wildtype'], 1)

    def test_wrong_protein_sequence_is_an_error(self):
        from .audit import audit_catalog
        self._annotated_catalog()
        FastaAnnotation.objects.update(protein_sequence='WWWWWWWWWWWWWWWWWW')
        report = audit_catalog()
        self.assertFalse(report['ok'])
        self.assertIn('exact_annotation_peptide_not_in_protein',
                      report['errors'])

    def test_stale_public_field_is_an_error(self):
        from .audit import audit_catalog
        self._annotated_catalog()
        PublicPeptide.objects.update(gene_name='WRONG')
        report = audit_catalog()
        self.assertIn('published_fields_stale', report['errors'])

    def test_broken_variant_region_hides_protein_view(self):
        upsert_rows([lot_row(native_mutant='Mutant')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            protein_sequence='MKWVTFISLLFLFSSAYSAAAAAAAAAATCVADESAENCDK',
            match_count=1, variant_match=True, match_start=18)
        publish_catalog()
        response = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertNotContains(response, 'Peptide in protein')
        from .audit import audit_catalog
        report = audit_catalog()
        self.assertIn('variant_region_not_single_substitution',
                      report['errors'])

    def test_stale_gate_violating_variant_is_an_error(self):
        from .audit import audit_catalog
        upsert_rows([lot_row(native_mutant='Mutant')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P01629', gene_name='',
            match_count=17, variant_match=True, match_start=0,
            protein_sequence='LVNEVTEFACAAAAAAAAAA')
        publish_catalog()
        report = audit_catalog()
        self.assertIn('variant_annotation_violates_acceptance_gate',
                      report['errors'])

    @override_settings(PQL_ADMIN_TOKEN='secret')
    def test_audit_endpoint(self):
        self._annotated_catalog()
        refused = self.client.get('/api/admin/audit/')
        self.assertEqual(refused.status_code, 403)
        response = self.client.get('/api/admin/audit/',
                                   HTTP_X_ADMIN_TOKEN='secret')
        self.assertTrue(json.loads(response.content)['ok'])


class DetailReconciliationTests(TestCase):
    ALB = 'MKWVTFISLLFLFSSAYSLVNEVTEFAKTCVADESAENCDK'
    ALB_WITH_SUBSTITUTED_REGION = 'MKWVTFISLLFLFSSAYSLVNEVTEAAKTCVADESAENCDK'

    def test_curated_wildtype_with_variant_mapping_is_reconciled(self):
        upsert_rows([lot_row(native_mutant='Native')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            protein_sequence=self.ALB_WITH_SUBSTITUTED_REGION,
            match_count=1, variant_match=True, match_start=18)
        publish_catalog()
        response = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertContains(response, 'curated as wild type')

    def test_curated_mutant_with_exact_occurrence_is_reconciled(self):
        upsert_rows([lot_row(native_mutant='Mutant')], 'test')
        FastaAnnotation.objects.create(
            peptide_sequence='LVNEVTEFAK', uniprot_id='P02768',
            protein_sequence=self.ALB, match_count=1,
            variant_match=False, match_start=18)
        publish_catalog()
        response = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertContains(response, 'curated as mutant')


class InferredMutantTests(TestCase):
    def test_variant_with_wildtype_counterpart_in_catalog_is_inferred_mutant(self):
        upsert_rows([
            lot_row(peptide_sequence='LVNEVTEAAK', gene_name='', uniprot_id='',
                    species_raw='', native_mutant=''),
            lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                    peptide_sequence='LVNEVTEFAK', gene_name='', uniprot_id='',
                    species_raw='', native_mutant=''),
        ], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        variant = PublicPeptide.objects.get(peptide_sequence='LVNEVTEAAK')
        self.assertEqual(variant.sequence_variant, 'mutant_inferred')
        wildtype = PublicPeptide.objects.get(peptide_sequence='LVNEVTEFAK')
        self.assertEqual(wildtype.sequence_variant, 'wildtype')
        response = self.client.get('/peptide/LVNEVTEAAK/')
        self.assertContains(response, 'Mutant (inferred)')
        self.assertContains(response, 'not yet curated')

    def test_curation_still_outranks_the_inference(self):
        upsert_rows([
            lot_row(peptide_sequence='LVNEVTEAAK', native_mutant='Native',
                    gene_name='', uniprot_id='', species_raw=''),
            lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                    peptide_sequence='LVNEVTEFAK', gene_name='', uniprot_id='',
                    species_raw='', native_mutant=''),
        ], 'test')
        f = tempfile.NamedTemporaryFile(mode='w', suffix='.fasta', delete=False)
        f.write(FASTA)
        f.close()
        from django.core.management import call_command
        call_command('annotate_from_fasta', f.name)
        variant = PublicPeptide.objects.get(peptide_sequence='LVNEVTEAAK')
        self.assertEqual(variant.sequence_variant, 'wildtype')


class KitNameTests(TestCase):
    def test_kit_names_from_cell(self):
        from .sync.sources import kit_names_from_cell
        self.assertEqual(kit_names_from_cell('BAK270 kit'), 'BAK270')
        self.assertEqual(kit_names_from_cell('Master inventory + BAK270 kit'),
                         'BAK270')
        self.assertEqual(kit_names_from_cell('Master inventory'), '')
        self.assertEqual(kit_names_from_cell(''), '')

    def test_xlsx_source_column_fills_kit_and_table_shows_it(self):
        import openpyxl
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(['Peptide Sequence', 'Label', 'NAT available', 'Source'])
        sheet.append(['LVNEVTEFAK', 'K+8', 'yes', 'Master inventory + BAK270 kit'])
        xlsx = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        workbook.save(xlsx.name)
        from django.core.management import call_command
        call_command('sync_catalog', '--from-xlsx', xlsx.name)
        public = PublicPeptide.objects.get()
        self.assertEqual(public.kit_names, 'BAK270')
        response = self.client.get('/')
        self.assertContains(response, '<th>Kit</th>')
        self.assertContains(response, 'BAK270')
        detail = self.client.get('/peptide/LVNEVTEFAK/')
        self.assertContains(detail, 'BAK270')

    @override_settings(PQL_ADMIN_TOKEN='secret')
    def test_sync_xlsx_endpoint_requires_file(self):
        refused = self.client.post('/api/admin/sync-xlsx/')
        self.assertEqual(refused.status_code, 403)
        response = self.client.post('/api/admin/sync-xlsx/',
                                    HTTP_X_ADMIN_TOKEN='secret')
        self.assertEqual(response.status_code, 400)


class XlsxEligibilityTests(TestCase):
    def test_non_kit_spreadsheet_rows_never_publish(self):
        # A spreadsheet's "master inventory" copy carries no project
        # category, so it must not bypass Maria's tool (a client peptide
        # reached the public site that way on 2026-10-16).
        import openpyxl
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(['Peptide Sequence', 'Label', 'NAT available', 'Source'])
        sheet.append(['LVNEVTEFAK', 'K+8', 'yes', 'Master inventory'])
        sheet.append(['AGLQFPVGR', 'R+10', 'yes', 'BAK270 kit'])
        xlsx = tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False)
        workbook.save(xlsx.name)
        from django.core.management import call_command
        call_command('sync_catalog', '--from-xlsx', xlsx.name)
        self.assertEqual(
            list(PublicPeptide.objects.values_list('peptide_sequence',
                                                   flat=True)),
            ['AGLQFPVGR'])


class SqliteConcurrencyTests(SimpleTestCase):
    """The test runner uses an in-memory DB, where WAL is impossible, so open a
    real file through the configured backend: a sync must never lock the site
    out again (2026-11-19 outage)."""

    def test_fresh_file_connection_uses_wal_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_dict = dict(connections.settings['default'],
                                 NAME=os.path.join(tmp, 'fresh.sqlite3'))
            wrapper = connections['default'].__class__(settings_dict, alias='wal_probe')
            try:
                with wrapper.cursor() as cursor:
                    cursor.execute('PRAGMA journal_mode')
                    self.assertEqual(cursor.fetchone()[0], 'wal')
                    cursor.execute('PRAGMA busy_timeout')
                    self.assertEqual(cursor.fetchone()[0], 20000)
            finally:
                wrapper.close()


def reactome_rows(pathways, relations, memberships):
    """rows_reader for refresh_pathways serving the three release files from
    in-memory fixtures instead of reactome.org."""
    from . import pathway_refresh
    files = {pathway_refresh.PATHWAYS_FILE: pathways,
             pathway_refresh.RELATIONS_FILE: relations,
             pathway_refresh.MEMBERSHIPS_FILE: memberships}
    return lambda release, name: iter(files[name])


HEMOSTASIS_ROWS = dict(
    pathways=[['R-HSA-1', 'Hemostasis', 'Homo sapiens'],
              ['R-HSA-2', 'Dissolution of Fibrin Clot', 'Homo sapiens'],
              ['R-MMU-2', 'Dissolution of Fibrin Clot', 'Mus musculus'],
              ['R-BTA-2', 'Dissolution of Fibrin Clot', 'Bos taurus']],
    relations=[['R-HSA-1', 'R-HSA-2'], ['R-BTA-1', 'R-BTA-2']],
    memberships=[
        ['P02768', 'R-HSA-1', 'url', 'Hemostasis', 'TAS', 'Homo sapiens'],
        ['P02768', 'R-HSA-2', 'url', 'Dissolution', 'TAS', 'Homo sapiens'],
        ['P02768', 'R-HSA-2', 'url', 'Dissolution', 'IEA', 'Homo sapiens'],
        ['P00747-2', 'R-HSA-2', 'url', 'Dissolution', 'TAS', 'Homo sapiens'],
        ['P00747', 'R-HSA-1', 'url', 'Hemostasis', 'TAS', 'Homo sapiens'],
        ['Q00001', 'R-BTA-2', 'url', 'Dissolution', 'IEA', 'Bos taurus'],
    ])


def load_hemostasis(release='98', **overrides):
    from .pathway_refresh import refresh_pathways
    return refresh_pathways(
        release_reader=lambda: release,
        rows_reader=reactome_rows(**{**HEMOSTASIS_ROWS, **overrides}),
        diagram_ids_reader=lambda: {'R-HSA-1'})


class PathwayRefreshTests(TestCase):
    def test_mirrors_public_species_only_and_collapses_duplicates(self):
        from .models import Pathway, PathwayProtein, PathwayRelation
        run, changed = load_hemostasis()
        self.assertTrue(run.ok and changed)
        self.assertEqual(run.step, 'pathways')
        self.assertEqual(
            set(Pathway.objects.values_list('stable_id', 'species')),
            {('R-HSA-1', 'Human'), ('R-HSA-2', 'Human'), ('R-MMU-2', 'Mouse')})
        self.assertEqual(PathwayRelation.objects.count(), 1)
        self.assertEqual(
            set(PathwayProtein.objects.filter(pathway_id='R-HSA-2')
                .values_list('accession', flat=True)),
            {'P02768', 'P00747'})
        self.assertEqual(
            set(Pathway.objects.filter(is_top_level=True)
                .values_list('stable_id', flat=True)),
            {'R-HSA-1', 'R-MMU-2'})

    def test_unchanged_release_is_skipped_and_new_release_replaces(self):
        from .models import Pathway
        load_hemostasis()
        run, changed = load_hemostasis(pathways=[])
        self.assertTrue(run.ok)
        self.assertFalse(changed)
        self.assertEqual(Pathway.objects.count(), 3)

        run, changed = load_hemostasis(
            release='99',
            pathways=[['R-HSA-1', 'Hemostasis', 'Homo sapiens']])
        self.assertTrue(changed)
        self.assertEqual(
            list(Pathway.objects.values_list('stable_id', flat=True)),
            ['R-HSA-1'])

    def test_failed_download_keeps_the_previous_mirror(self):
        from .models import Pathway, SyncRun
        from .pathway_refresh import refresh_pathways
        load_hemostasis()

        def broken_reader(release, name):
            raise OSError('reactome.org unreachable')

        run, changed = refresh_pathways(release_reader=lambda: '99',
                                        rows_reader=broken_reader,
                                        diagram_ids_reader=set)
        self.assertFalse(run.ok)
        self.assertFalse(changed)
        self.assertIn('unreachable', run.error)
        self.assertEqual(Pathway.objects.count(), 3)
        self.assertEqual(
            SyncRun.objects.filter(step='pathways', ok=True).first().source,
            '98')

    def test_pathway_runs_do_not_pass_for_the_last_library_sync(self):
        from .management.commands.catalog_stats import catalog_stats
        upsert_rows([lot_row()], 'sysquan_db')
        publish_catalog()
        load_hemostasis()
        stats = catalog_stats()
        self.assertEqual(stats['last_sync']['source'], 'sysquan_db')
        self.assertEqual(stats['last_publish']['source'], 'publish')
        self.assertEqual(stats['last_pathway_refresh']['source'], '98')


class PathwayPageTests(TestCase):
    def setUp(self):
        load_hemostasis()
        upsert_rows([lot_row()], 'test')
        publish_catalog()

    def test_about_counts_pathways_holding_a_library_protein(self):
        context = self.client.get('/about/').context
        self.assertEqual(context['proteins_in_a_pathway'], 1)
        coverage = context['pathway_coverage']
        self.assertEqual(coverage['species'], 'Human')
        self.assertEqual(coverage['pathways_covered'], 2)
        self.assertEqual(coverage['pathways_total'], 2)

    def test_library_filters_by_pathway_keyword(self):
        self.assertEqual(self.client.get('/', {'pathway': 'FIBRIN clot'})
                         .context['page'].paginator.count, 1)
        self.assertEqual(self.client.get('/', {'pathway': 'no such pathway'})
                         .context['page'].paginator.count, 0)

    def test_picked_pathway_matches_its_exact_name_only(self):
        def count(**params):
            return (self.client.get('/', params)
                    .context['page'].paginator.count)
        name = Pathway.objects.get(pk='R-HSA-2').name
        self.assertEqual(count(pathway_name=name), 1)
        self.assertEqual(count(pathway_name=name[:-1]), 0)
        self.assertEqual(count(pathway=name[:-1]), 1)

    def test_pathway_names_offer_only_pathways_with_a_library_protein(self):
        def offered():
            return self.client.get('/pathways/names.json').json()[0]['options']
        self.assertEqual(offered(), sorted(
            Pathway.objects.filter(species='Human')
            .values_list('name', flat=True), key=str.casefold))
        PublicPeptide.objects.all().delete()
        self.assertEqual(offered(), [])

    def test_new_peptide_joins_its_pathways_without_a_refresh(self):
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertContains(response, 'LVNEVTEFAK')
        self.assertNotContains(response, 'EAQLPVIENK')
        self.assertEqual(len(response.context['monitorable_proteins']), 1)
        self.assertEqual(len(response.context['other_proteins']), 1)

        upsert_rows([lot_row(source_key='MRMP-2', mrmp_id='MRMP-2',
                             peptide_sequence='EAQLPVIENK',
                             uniprot_id='P00747', gene_name='PLG')], 'test')
        publish_catalog()
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertContains(response, 'EAQLPVIENK')
        self.assertEqual(len(response.context['monitorable_proteins']), 2)

    def test_uncovered_proteins_are_listed_apart_from_the_monitorable(self):
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertEqual([p['accession'] for p in
                          response.context['monitorable_proteins']], ['P02768'])
        self.assertEqual([p['accession'] for p in
                          response.context['other_proteins']], ['P00747'])
        self.assertContains(response, 'id="P00747"')

    def test_add_all_puts_the_pathway_peptides_in_the_list(self):
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertEqual(response.context['addable_peptide_count'], 1)
        self.client.post('/selection/', {'action': 'add_pathway',
                                         'pathway': 'R-HSA-2',
                                         'next': '/pathways/R-HSA-2/'})
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertEqual(response.context['addable_peptide_count'], 0)
        self.assertContains(response, 'class="inlist"')

    def test_selected_peptides_arrive_joined_in_one_field(self):
        peptide_id = PublicPeptide.objects.get().id
        self.client.post('/selection/', {'action': 'add',
                                         'peptide_ids': f'{peptide_id},{peptide_id}'})
        self.assertEqual(self.client.session['selection'], [peptide_id])

    def test_next_cannot_leave_the_site(self):
        response = self.client.post('/selection/', {
            'action': 'add', 'next': '//example.com/x'})
        self.assertEqual(response.headers['Location'], '/')

    def test_list_shows_top_level_then_children_with_coverage(self):
        listed = list(self.client.get('/pathways/').context['page'])
        self.assertEqual([p.stable_id for p in listed], ['R-HSA-1'])
        self.assertEqual((listed[0].protein_monitorable,
                          listed[0].protein_total), (1, 2))
        self.assertTrue(listed[0].has_children)
        children = list(self.client.get(
            '/pathways/?under=R-HSA-1').context['page'])
        self.assertEqual([p.stable_id for p in children], ['R-HSA-2'])

    def test_pathways_without_a_covered_protein_are_not_listed(self):
        listed = self.client.get('/pathways/?species=Mouse').context['page']
        self.assertEqual(list(listed), [])

    def test_search_finds_pathways_by_name_gene_and_accession(self):
        for query in ('fibrin', 'ALB', 'P02768'):
            listed = list(self.client.get(
                '/pathways/', {'q': query}).context['page'])
            self.assertIn('R-HSA-2', [p.stable_id for p in listed], query)

    def test_catalog_row_lists_only_the_most_specific_pathways(self):
        peptide = self.client.get('/').context['page'].object_list[0]
        self.assertEqual([p.stable_id for p in peptide.pathways], ['R-HSA-2'])
        self.assertContains(self.client.get('/peptide/LVNEVTEFAK/'),
                            '/pathways/R-HSA-2/')

    def test_audit_warns_when_an_accession_cannot_join_pathways(self):
        from .audit import audit_catalog
        self.assertNotIn('published_accession_not_canonical_no_pathways',
                         audit_catalog()['warnings'])
        upsert_rows([lot_row(uniprot_id='P02768-2')], 'test')
        publish_catalog()
        self.assertIn('published_accession_not_canonical_no_pathways',
                      audit_catalog()['warnings'])


class RefreshLibraryTests(TestCase):
    def test_a_failed_step_does_not_stop_the_next_one(self):
        from unittest import mock

        from django.core.management import call_command
        from django.core.management.base import CommandError
        calls = []

        def fake_call_command(name, **options):
            calls.append(name)
            if name == 'sync_catalog':
                raise CommandError('SYSQUAN_DB_DSN is not set')

        with mock.patch(
                'catalog.management.commands.refresh_library.call_command',
                fake_call_command):
            with self.assertRaises(CommandError):
                call_command('refresh_library')
        self.assertEqual(calls, ['sync_catalog', 'refresh_pathways',
                                 'refresh_pathway_diagrams',
                                 'refresh_tissues'])

    @override_settings(PQL_ADMIN_TOKEN='sekret')
    def test_refresh_pathways_endpoint_is_token_gated(self):
        self.assertEqual(
            self.client.post('/api/admin/refresh-pathways/').status_code, 403)


class TissueTests(TestCase):
    def setUp(self):
        upsert_rows([lot_row()], 'test')
        publish_catalog()

    def _refresh(self, rows):
        from .tissues import refresh_tissues
        asked = []

        def fetch(sequences):
            asked.append(set(sequences))
            return rows

        return refresh_tissues(fetch=fetch), asked

    def test_mirror_asks_for_published_sequences_and_replaces_stale_rows(self):
        from .models import PeptideTissue
        run, asked = self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse'),
                                    ('LVNEVTEFAK', 'Jurkat', 'Human')])
        self.assertTrue(run.ok)
        self.assertEqual(run.step, 'tissues')
        self.assertEqual(asked, [{'LVNEVTEFAK'}])
        self._refresh([('LVNEVTEFAK', 'Kidney', 'Mouse')])
        self.assertEqual(
            list(PeptideTissue.objects.values_list('tissue', flat=True)),
            ['Kidney'])

    def test_about_counts_sequences_and_proteins_measured_in_sysquan(self):
        self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse'),
                       ('LVNEVTEFAK', 'Jurkat', 'Human')])
        context = self.client.get('/about/').context
        self.assertEqual(context['measured_peptides'], 1)
        self.assertEqual(context['measured_proteins'], 1)
        self.assertEqual(sorted((row['species'], row['tissues'], row['sequences'])
                                for row in context['tissue_species']),
                         [('Human', 1, 1), ('Mouse', 1, 1)])

    def test_library_filters_by_tissue(self):
        self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse')])
        self.assertEqual(
            self.client.get('/?tissue=Liver').context['page'].paginator.count, 1)
        self.assertEqual(
            self.client.get('/?tissue=Kidney').context['page'].paginator.count, 0)

    def test_tissue_filter_groups_tissues_and_cell_lines(self):
        self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse'),
                       ('LVNEVTEFAK', 'Brain stem', 'Mouse'),
                       ('LVNEVTEFAK', 'Jurkat', 'Human')])
        self.assertEqual(self.client.get('/').context['sample_groups'], [
            {'name': 'Tissues', 'options': ['Brain stem', 'Liver']},
            {'name': 'Cell lines', 'options': ['Jurkat']}])

    def test_failed_fetch_keeps_previous_tissues_and_records_the_failure(self):
        from .models import PeptideTissue
        from .tissues import refresh_tissues
        self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse')])

        def unreachable(sequences):
            raise OSError('sysquan.com unreachable')

        run = refresh_tissues(fetch=unreachable)
        self.assertFalse(run.ok)
        self.assertIn('unreachable', run.error)
        self.assertEqual(PeptideTissue.objects.count(), 1)

    def test_catalog_and_detail_show_the_tissues(self):
        self._refresh([('LVNEVTEFAK', 'Liver', 'Mouse'),
                       ('LVNEVTEFAK', 'Jurkat', 'Human')])
        peptide = self.client.get('/').context['page'].object_list[0]
        self.assertEqual([(t.tissue, t.species) for t in peptide.tissues],
                         [('Jurkat', 'Human'), ('Liver', 'Mouse')])
        self.assertContains(self.client.get('/peptide/LVNEVTEFAK/'),
                            'Jurkat (Human), Liver (Mouse)')

    def test_refresh_library_runs_the_tissue_step(self):
        from .management.commands.refresh_library import REFRESH_STEPS
        self.assertEqual([name for name, _options in REFRESH_STEPS],
                         ['sync_catalog', 'refresh_pathways',
                          'refresh_pathway_diagrams', 'refresh_tissues'])


DIAGRAM_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-15 -15 300 200"></svg>'
# Hemostasis (R-HSA-1) has the diagram; it draws albumin on its own, a
# complex of albumin and plasminogen, a chemical, and the reaction of its
# sub-pathway R-HSA-2, which has no diagram of its own.
DIAGRAM_LAYOUT = {
    'nodes': [
        {'id': 1, 'reactomeId': 101, 'prop': {'x': 10, 'y': 10, 'width': 60, 'height': 30}},
        {'id': 2, 'reactomeId': 102, 'prop': {'x': 100, 'y': 10, 'width': 80, 'height': 40}},
        {'id': 3, 'reactomeId': 103, 'prop': {'x': 10, 'y': 90, 'width': 30, 'height': 20}},
        {'id': 4, 'reactomeId': 105, 'prop': {'x': 200, 'y': 90, 'width': 60, 'height': 30}},
    ],
    'edges': [{'id': 9, 'reactomeId': 500,
               'inputs': [{'id': 1}], 'outputs': [{'id': 2}],
               'catalysts': [{'id': 3}]}],
}
DIAGRAM_GRAPH = {
    'nodes': [
        {'dbId': 101, 'stId': 'R-HSA-101', 'schemaClass': 'EntityWithAccessionedSequence',
         'referenceType': 'ReferenceGeneProduct', 'identifier': 'P02768'},
        {'dbId': 102, 'stId': 'R-HSA-102', 'schemaClass': 'Complex',
         'children': [101, 104]},
        {'dbId': 103, 'stId': 'R-ALL-103', 'schemaClass': 'SimpleEntity',
         'referenceType': 'ReferenceMolecule', 'identifier': '15377'},
        {'dbId': 104, 'stId': 'R-HSA-104', 'schemaClass': 'EntityWithAccessionedSequence',
         'referenceType': 'ReferenceIsoform', 'identifier': 'P00747-2'},
        {'dbId': 105, 'stId': 'R-HSA-2', 'schemaClass': 'Pathway'},
    ],
    'subpathways': [{'dbId': 2, 'stId': 'R-HSA-2', 'events': [500]}],
}


class PathwayDiagramTests(TestCase):
    def setUp(self):
        self.diagram_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.diagram_dir.cleanup)
        settings_override = override_settings(
            PQL_DIAGRAM_DIR=self.diagram_dir.name)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        load_hemostasis()
        upsert_rows([lot_row()], 'test')
        publish_catalog()

    def _refresh(self, fetch=None):
        from .pathway_diagrams import refresh_pathway_diagrams
        fetched = []

        def fixture_fetch(release, stable_id):
            fetched.append(stable_id)
            return DIAGRAM_LAYOUT, DIAGRAM_GRAPH, DIAGRAM_SVG

        return refresh_pathway_diagrams(fetch=fetch or fixture_fetch), fetched

    def test_only_diagrams_that_draw_a_listed_pathway_are_stored_once(self):
        from .models import PathwayDiagram
        run, fetched = self._refresh()
        self.assertTrue(run.ok)
        self.assertEqual(fetched, ['R-HSA-1'])
        self.assertEqual(run.step, 'diagrams')
        stored = PathwayDiagram.objects.get()
        self.assertEqual(stored.view_box, '-15 -15 300 200')
        run, fetched = self._refresh()
        self.assertEqual((fetched, run.rows_unchanged), ([], 1))

    def test_glyphs_hold_the_proteins_inside_and_skip_non_proteins(self):
        from .models import PathwayDiagram
        self._refresh()
        glyphs = {g['id']: g for g in PathwayDiagram.objects.get().glyphs}
        self.assertEqual(sorted(glyphs), [1, 2, 4])
        self.assertEqual(glyphs[1]['accessions'], ['P02768'])
        self.assertEqual(glyphs[2]['accessions'], ['P00747', 'P02768'])
        self.assertEqual(glyphs[4]['pathway'], 'R-HSA-2')

    def test_own_diagram_highlights_boxes_with_a_covered_protein(self):
        self._refresh()
        diagram = self.client.get('/pathways/R-HSA-1/').context['diagram']
        self.assertTrue(diagram['is_own'])
        coverage = {g['id']: (g['covered'], g['total'])
                    for g in diagram['glyphs']}
        self.assertEqual(coverage, {1: (1, 1), 2: (1, 2), 4: (1, 2)})

    def test_pathway_without_diagram_uses_its_boxes_in_the_ancestor(self):
        self._refresh()
        response = self.client.get('/pathways/R-HSA-2/')
        diagram = response.context['diagram']
        self.assertEqual(diagram['stable_id'], 'R-HSA-1')
        self.assertEqual(diagram['drawn_in'].stable_id, 'R-HSA-1')
        self.assertEqual([g['id'] for g in diagram['glyphs']], [1, 2])
        self.assertContains(response, 'data-accessions="P00747 P02768"')

    def test_page_works_without_a_stored_diagram(self):
        response = self.client.get('/pathways/R-HSA-2/')
        self.assertIsNone(response.context['diagram'])
        self.assertContains(response, 'LVNEVTEFAK')

    def test_stored_svg_is_served_gzipped_and_unknown_ones_are_404(self):
        import gzip
        self._refresh()
        response = self.client.get('/pathways/diagram/R-HSA-1.svg')
        self.assertEqual(response['Content-Encoding'], 'gzip')
        self.assertEqual(gzip.decompress(b''.join(response.streaming_content)),
                         DIAGRAM_SVG)
        self.assertEqual(
            self.client.get('/pathways/diagram/R-HSA-9.svg').status_code, 404)

    def test_failed_diagram_is_reported_and_fetched_again_next_run(self):
        from .models import PathwayDiagram

        def unreachable(release, stable_id):
            raise OSError('reactome.org unreachable')

        run, _fetched = self._refresh(fetch=unreachable)
        self.assertFalse(run.ok)
        self.assertEqual(run.rows_skipped, 1)
        self.assertEqual(PathwayDiagram.objects.count(), 0)
        run, fetched = self._refresh()
        self.assertEqual((run.ok, fetched), (True, ['R-HSA-1']))

    def test_diagram_no_longer_needed_is_dropped(self):
        from .models import PathwayDiagram, SourcePeptideLot
        self._refresh()
        SourcePeptideLot.objects.all().delete()
        publish_catalog()
        self._refresh()
        self.assertEqual(PathwayDiagram.objects.count(), 0)
        self.assertEqual(os.listdir(self.diagram_dir.name), [])
