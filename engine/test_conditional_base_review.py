"""Prove the native review-only path for an owned conditional base amount."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from . import config
from .schemas import PositionIn
from .search import agent, card_batch, http_card, whitelist
from .search.card_attachments import collect_current
from .search.catalogue import CatalogueStore, ImageEvidence, SourceObservation, identity_for_position
from .search.catalogue_images import CatalogueImageStore
from .search.catalogue_producer import capture_and_publish, native_source_price_scope
from .search.catalogue_projection import catalogue_scope, project_product
from .search.owned_purchase_row import conditional_base_price
from .search.product_identity import rendered_identity


class ConditionalBaseReviewTests(unittest.TestCase):
    """Use actual immutable DOM, the approved-supplier loader and SQLite in temporary storage."""

    def setUp(self):
        """Own an isolated catalogue, source cache, and synthetic approved supplier."""
        self.stack = self.enterContext(ExitStack())
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))/'cache'
        self.root.mkdir()
        for module in (config, agent, http_card):
            self.stack.enter_context(patch.object(module, 'CACHE_DIR', self.root))
        suppliers = self.root/'suppliers.md'
        suppliers.write_text('| ООО Контрольный поставщик | | 7842224734 | https://supplier.example |\n')
        self.stack.enter_context(patch.object(whitelist, 'SUPPLIERS_FILE', suppliers))
        # Restore the original globals along with their owned supplier-file binding.
        for name in ('_BY_HOST','_ACTIVE_HOSTS','_ACTIVE_SOURCE_SHA','_PRIMARY_REFERENCE_REVISION'):
            self.stack.enter_context(patch.object(whitelist, name, getattr(whitelist, name)))
        self.assertIsNotNone(whitelist.seller_reference_for('https://supplier.example/item'))
        self.store = CatalogueStore(self.root/'catalogue.sqlite3')
        self.images = CatalogueImageStore(self.root)
        self.request = PositionIn(number=1, name='Кабель', type_mark='XYZ789', unit='компл.', qty=1,
            source_evidence={'reader':'native_pdf','cells':{'name':'Кабель','article':'XYZ789','maker':'DKC','model':''}})
        self.position = self.request.to_result().position
        self.identity = identity_for_position(self.position)
        self.assertEqual(self.identity.code, 'XYZ789')
        self.host = 'supplier.example'
        self.url = 'https://supplier.example/item'
        self.admission = self.store.acquire_unknown(self.identity, [self.host], owner='test')
        self.terms = ('Цена кабеля DKC XYZ789 зависит от общего объёма заказа, '
                      'на сайте указана базовая стоимость, точную цену уточняйте у менеджера.')

    def snapshot(self, *, cell='Кабель DKC XYZ789', price='470,25 ₽', extra='', terms=None):
        """Capture a synthetic primary product with separate purchase, quantity and stock cells."""
        terms = self.terms if terms is None else terms
        body = (
            '<main itemscope itemtype="https://schema.org/Product"><h1>Кабель  XYZ789</h1>'
            '<p>Артикул: XYZ789</p><p>Производитель: DKC</p><table>'
            '<tr itemprop="offers" itemscope itemtype="https://schema.org/Offer">'
            f'<td>{cell}</td><td>110 уп.</td><td>{price}<meta itemprop="price" content="470.25">'
            '<meta itemprop="priceCurrency" content="RUB"></td>'
            f'<td><input value="1">шт.</td>{extra}</tr></table><p>{terms}</p></main>'
            '<script type="application/ld+json">{"@context":"https://schema.org",'
            '"@type":"Product","name":"Кабель  XYZ789","mpn":"XYZ789"}</script>'
        )
        owner = http_card._neutral_owner(body, self.url)
        stamp = time.time()
        frame = {'version':1,'role':'main_card_facts','document_url':self.url,
            'main_title':'Кабель XYZ789','article':'XYZ789','owner_text':owner['text'],
            'purchase_text':'','owner_bound':True,'owner_truncated':False,'observed_at':stamp}
        frame['rendered_source'] = http_card.save_rendered_dom(body,frame,self.url)
        path = self.root/'main_facts'/f'{uuid4().hex}.json'
        path.parent.mkdir(exist_ok=True)
        raw = json.dumps(frame).encode()
        path.write_bytes(raw)
        reference = {'ref':f'main_facts/{path.name}','sha256':sha256(raw).hexdigest(),
                     'observed_at':stamp}
        identity = rendered_identity(self.url,self.url,frame['main_title'],frame['article'],
            self.position.type_mark,self.position.name,self.host,observed_at=stamp)
        self.assertTrue(identity)
        return card_batch.CardSnapshot.create({
            'url':self.url,'requested_url':self.url,'supplier_host':self.host,'text':owner['text'],
            'title':frame['main_title'],'main_title':frame['main_title'],'page_article':frame['article'],
            'expected_name':self.position.name,'expected_type_mark':self.position.type_mark,
            'expected_unit':self.position.unit,'expected_qty':self.position.qty,'captured_at':stamp,
            'identity_evidence':identity,'adapter':{},'roll_length':None,'screenshot_context':'',
            'context_capture_evidence':{},'context_capture_review_reason':'fixture',
            'main_facts':reference,'capture_transport':'rendered',
        })

    def publish(self, capture):
        """Run ordinary capture and catalogue publication with only the browser boundary replaced."""
        with (native_source_price_scope(), patch.object(agent, '_capture_card', return_value=capture),
              patch.object(card_batch, 'extract_batch', side_effect=AssertionError('unexpected model')) as model):
            observed = capture_and_publish(self.store,self.identity,self.position,self.url,
                browser=object(),image_store=self.images,capture=collect_current,supplier_host=self.host,
                acquisition=self.admission)
        model.assert_not_called()
        return observed

    def test_native_reports_show_raw_amount_without_financial_fields(self):
        """Read both cold native artifacts and verify source, raw amount, condition and exclusion."""
        capture = self.snapshot()
        self.assertIsNone(agent._deterministic_card_data(capture))
        observed = self.publish(capture)
        self.assertEqual((observed.raw_amount,observed.sale_unit,observed.state),(470.25,'unknown','review'))
        self.assertEqual(observed.observed_at,capture.facts()['captured_at'])
        from .builders.research_report_xlsx import _reportable_offer
        projected = project_product(self.store,self.identity,self.position)
        self.assertEqual(projected.offers,[])
        offer, = projected.all_offers
        with catalogue_scope(self.store):
            self.assertTrue(_reportable_offer(offer,self.position))
            for alteration in (
                {'listed_price_with_vat':999},
                {'url':self.url+'/other'},
                {'catalogue_observed_at':observed.observed_at+1},
                {'unit_review_reason':offer.unit_review_reason+' изменено'},
                {'catalogue_source_sha256':'0'*64},
            ):
                with self.subTest(alteration=alteration):
                    self.assertFalse(_reportable_offer(offer.model_copy(update=alteration),self.position))
        self.assertTrue(self.store.finish_acquisition(self.admission))
        self.assert_native_reports(observed.observed_at)

    def assert_native_reports(self, observed_at):
        """Use a separate ordinary catalogue-read command to verify both registered reports."""
        from openpyxl import load_workbook
        from . import app
        from .runner_control import RunnerControl
        from .runner_executor import NativeResearchRunner, DirectControl
        from .runner_protocol import digest
        from .search.acquisition_source_intent import components

        seal = digest(components(Path(__file__).parent))
        control_root = self.root/'control'
        control = RunnerControl(control_root,seal,lease_seconds=1800)
        with control.lifecycle_fence('de4fbff1-83ab-449b-8b35-b3dbcc3816db','start','test-start') as grant:
            grant.publish_intent('test-conditional-base')
            control.reconcile_lifecycle(grant,'running')
        job = control.enqueue({'positions':[self.request.model_dump(mode='json')],
                               'acquisition_mode':'catalogue_read'},
                              'base_conditional_fixture_123456789','server-basic:fixture',work_seconds=900)
        claim = control.claim('fixture-runner',seal)
        with (patch.object(app,'_catalogue_store',return_value=self.store),
              patch.object(app,'RESEARCH_JOB_DIR',self.root/'native'),
              patch.object(app,'CACHE_DIR',self.root)):
            try:
                NativeResearchRunner(self.root/'runner',DirectControl(control),app,
                                     heartbeat_seconds=10000).execute(claim,seal)
            finally:
                app._research_store().close()
        cold = RunnerControl(control_root,seal)
        result = cold.public(job)
        self.assertEqual(result['dispatch_state'],'done')
        files = {item['name']:cold.artifact(job,item['sha256'])[0].read_bytes() for item in result['downloads']}
        xlsx = files['supplier-research-summary.xlsx']
        with ZipFile(BytesIO(files['supplier-research-package.zip'])) as archive:
            self.assertIsNone(archive.testzip())
            name, = [name for name in archive.namelist() if name.endswith('.xlsx')]
            self.assertEqual(archive.read(name),xlsx)
        workbook = load_workbook(BytesIO(xlsx))
        try:
            sheet = workbook['Предложения']
            self.assertEqual(sheet['M2'].value,470.25)
            self.assertEqual(sheet['O2'].value.count(self.terms),1)
            self.assertIn(sheet['G2'].value,(None,''))
            self.assertEqual(sheet['H2'].value,'Не подтверждена')
            self.assertEqual(sheet['Q2'].value,'Нет')
            self.assertIn(self.url,[cell.value for cell in sheet[2]])
            self.assertIn(datetime.fromtimestamp(observed_at, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC'),
                          [cell.value for cell in sheet[2]])
            reasons = [cell.value for cell in workbook['Позиции × сайты']['L'][1:]]
            self.assertEqual(sum(reason.count(self.terms) for reason in reasons if reason),1)
        finally:
            workbook.close()

    def run_known_capture(self, *, extract=True, explicit=True, matching_parent=True, extra=''):
        """Drive an actual sealed runner command over one isolated historic pending target."""
        from . import app, known_card_runner
        from .runner_control import RunnerControl
        from .runner_executor import DirectControl, NativeResearchRunner
        from .runner_protocol import digest
        from .search.acquisition_source_intent import components
        from .search.known_capture_intent import issue_authority

        binding = dict(product_id=self.identity.key,host=self.host,url=self.url)
        parent = uuid4().hex
        admitted = self.store.card_operation(**binding,operation_id=parent,acquisition=self.admission,
            evidence={'job_id':'test','generation':self.admission.generation})
        self.assertTrue(admitted['allowed'])
        self.assertTrue(self.store.finish_acquisition(self.admission))
        snapshot = self.snapshot(extra=extra)
        self.assertIsNone(agent._deterministic_card_data(snapshot))
        seal = digest(components(Path(__file__).parent))
        root = self.root/'known-control'
        control = RunnerControl(root,seal,lease_seconds=1800)
        with control.lifecycle_fence('de4fbff1-83ab-449b-8b35-b3dbcc3816db','start','test-start') as grant:
            grant.publish_intent('test-conditional-known')
            control.reconcile_lifecycle(grant,'running')
        actor = 'server-basic:fixture'
        targets = [{'index':0,'url':self.url}]
        payload = dict(positions=[self.request.model_dump(mode='json')],targets=targets,extract=extract)
        new_operation = None
        if explicit:
            payload['authorization'] = issue_authority([self.request],targets,
                [{'index':0,'operation_ids':[parent] if matching_parent else []}],
                actor=actor,source_seal=seal,reason='Isolated explicit conditional source test')
            new_operation = payload['authorization']['captures'][0]['new_operation_id']
        envelope = dict(version=1,kind='known_cards_new_capture' if explicit else 'known_cards',payload=payload)
        job = control.enqueue(envelope,'conditional_known_fixture_123456789',actor,work_seconds=900)
        claim = control.claim('fixture-runner',seal)

        @contextmanager
        def browser():
            """Provide the configured synthetic browser boundary without network or processes."""
            yield object()

        def reject_model(_snapshots):
            """Observe a legacy capped fallback without invoking any model provider."""
            from .search.catalogue_producer import _NATIVE_SOURCE_PRICE
            self.assertFalse(_NATIVE_SOURCE_PRICE.get())
            raise card_batch.CardBatchSchemaInvalid('cards')

        with (patch.object(app,'_catalogue_store',return_value=self.store),
              patch.object(app,'RESEARCH_JOB_DIR',self.root/'known-native'),
              patch.object(app,'CACHE_DIR',self.root),
              patch.object(app,'_browser_factory',browser),
              patch.object(known_card_runner,'selected',return_value={'host':self.host,'method':'browser'}),
              patch.object(agent,'_capture_card',return_value=snapshot) as capture,
              patch.object(card_batch,'extract_batch',side_effect=reject_model) as model):
            try:
                NativeResearchRunner(self.root/'known-runner',DirectControl(control),app,
                                     heartbeat_seconds=10000).execute(claim,seal)
            finally:
                app._research_store().close()
        result = RunnerControl(root,seal).public(job)
        self.assertEqual(result['downloads'],[])
        product = self.store.lookup(self.identity)
        attempts = [item['card_operation'] for item in product['refresh_attempts'] if item.get('card_operation')]
        states = {item['operation_id']:item['state'] for item in attempts}
        self.assertEqual(states[parent],'pending')
        return result, snapshot, new_operation, states, capture.call_count, model.call_count

    def test_explicit_extract_records_new_conditional_observation_without_replaying_parent(self):
        """The verified exact-card action stores review-only cash after its own durable input link."""
        result, snapshot, operation, states, captures, models = self.run_known_capture()
        self.assertEqual((captures,models),(1,0))
        self.assertEqual(states[operation],'resolved')
        self.assertEqual(len(states),2)
        self.assertEqual(result['dispatch_state'],'done')
        target = result['rows'][0]['known_card_result']
        self.assertEqual((target['status'],target['observation_id'],target['quote_qualified']),
                         ('observed',operation,False))
        self.assertTrue(result['report_unavailable'])
        journal = self.store.lookup(self.identity)['refresh_attempts']
        references = [item['card_operation']['evidence']['captured_input'] for item in journal
                      if item.get('card_operation',{}).get('operation_id')==operation
                      and item['card_operation']['evidence'].get('captured_input')]
        self.assertTrue(references)
        for reference in references:
            self.assertEqual(reference['snapshot_sha256'],snapshot.sha256)
            self.assertEqual(reference['record_sha256'],sha256((self.root/reference['ref']).read_bytes()).hexdigest())
        spent, = (self.root.parent/'known_capture_spends').glob('*.spent')
        self.assertTrue(spent.name.endswith(f'-{operation}.spent'))
        coverage = self.store.read_coverage(self.identity.key,self.host)
        self.assertEqual(coverage['diagnostics'][-1]['code'],'conditional_base_price')
        safe = self.store.resolve_observation(self.identity.key,operation)['observation']
        self.assertEqual((safe['raw_amount'],safe['sale_unit'],safe['state']),(470.25,'unknown','review'))
        self.assertEqual(safe['observed_at'],snapshot.facts()['captured_at'])
        self.assert_native_reports(safe['observed_at'])

    def test_ambiguous_explicit_extract_preserves_legacy_capped_model_path(self):
        """Without a single proven amount the existing model seam and unresolved state remain."""
        result, _, operation, states, captures, models = self.run_known_capture(extra='<td>123,45 ₽</td>')
        self.assertEqual((captures,models),(1,1))
        self.assertEqual(states[operation],'pending')
        self.assertEqual(result['dispatch_state'],'error')
        self.assertEqual(self.store.lookup(self.identity)['heads'],[])

    def test_explicit_extract_false_preserves_existing_neutral_publication(self):
        """The no-extraction path retains its existing neutral result without the new diagnostic."""
        result, _, operation, states, captures, models = self.run_known_capture(extract=False)
        self.assertEqual((captures,models),(1,0))
        self.assertEqual(states[operation],'resolved')
        self.assertEqual(result['dispatch_state'],'done')
        coverage = self.store.read_coverage(self.identity.key,self.host)
        self.assertNotIn('conditional_base_price',[item['code'] for item in coverage.get('diagnostics',[])])

    def test_explicit_parent_mismatch_prevents_new_operation_and_any_capture(self):
        """An incorrect parent set cannot reach retained-input, conditional or model processing."""
        result, _, operation, states, captures, models = self.run_known_capture(matching_parent=False)
        self.assertEqual((captures,models),(0,0))
        self.assertNotIn(operation,states)
        self.assertFalse(result['rows'][0]['known_card_result']['quote_qualified'])

    def test_ordinary_known_card_cannot_repeat_the_historical_pending_operation(self):
        """The legacy exact-card path cannot acquire explicit-new capture authority."""
        result, _, _, states, captures, models = self.run_known_capture(explicit=False)
        self.assertEqual((captures,models),(0,0))
        self.assertEqual(len(states),1)
        self.assertEqual(result['rows'][0]['known_card_result']['reason_code'],'card_pending_unknown')

    def test_ambiguous_monetary_roles_and_wrong_article_do_not_grant_raw_authority(self):
        """Reject suffixes, other currencies, tiers, a second price and missing own terms."""
        cases = (
            {'cell':'Кабель DKC XYZ789-HDZ'},
            {'extra':'<td>123,45 ₽</td>'},
            {'extra':'<td>470,25 ₽</td>'},
            {'extra':'<td>USD 11</td>'},
            {'extra':'<td>Акция</td>'},
            {'price':'-470,25 ₽'},
            {'terms':'Цена кабеля DKC OTHER123 зависит от объёма заказа, указана базовая цена.'},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIsNone(conditional_base_price(self.snapshot(**changes).facts()))
        capture = self.snapshot()
        with self.subTest(case='capture chronology'):
            self.assertIsNone(conditional_base_price(
                dict(capture.facts(),captured_at=capture.facts()['captured_at']+1)))
        with self.subTest(case='capture text'):
            self.assertIsNone(conditional_base_price(
                dict(capture.facts(),text=capture.facts()['text']+' changed')))

    def test_existing_head_survives_review_and_history_keeps_the_new_amount(self):
        """A newer conditional base price records its own audit reference without replacing the head."""
        original_text = 'Кабель DKC XYZ789\nЦена 100 ₽ за комплект'
        observation_id = uuid4().hex
        stamp = time.time()
        original = SourceObservation(observation_id=observation_id,identity=self.identity,
            supplier_host=self.host,requested_url=self.url,url=self.url,observed_at=stamp,
            issuer='supplier_rendered',title='Кабель DKC XYZ789',manufacturer_code='XYZ789',
            source_text=original_text,source_sha256=sha256(original_text.encode()).hexdigest(),
            raw_amount=100,currency='RUB',vat='included',sale_unit='компл.',state='observed',
            seller_name='ООО Контрольный поставщик',seller_inn='7842224734',
            lot_quantity=1,package_quantity=None,purchase_terms='',availability='unknown',
            image=ImageEvidence(observation_id,self.url,stamp,'missing',error='fixture_without_photo'),
            validation_version='catalogue-native-v1')
        self.assertTrue(self.store.append_observation(self.identity.key,original,acquisition=self.admission,
                                                     coverage_status='found'))
        observed = self.publish(self.snapshot())
        head, = self.store.lookup(self.identity)['heads']
        self.assertEqual(head['current']['observation_id'],original.observation_id)
        coverage = self.store.read_coverage(self.identity.key,self.host)
        self.assertEqual(coverage['observation_id'],original.observation_id)
        self.assertEqual(coverage['diagnostics'][-1]['observation_id'],observed.observation_id)
        retained = self.store.resolve_observation(self.identity.key,observed.observation_id)
        self.assertIs(retained['current'],False)
        self.assertEqual(retained['observation']['raw_amount'],470.25)
