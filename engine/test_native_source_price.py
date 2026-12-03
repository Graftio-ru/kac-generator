"""Regressions for source-only card reuse and review after a received invalid model reply."""

from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from . import config, llm, region_policy
from .models import SpecPosition
from .search import agent, card_batch, http_card
from .search.card_attachments import collect_current
from .search.catalogue import CatalogueConflict, CatalogueStore, identity_for_position
from .search.catalogue_images import CatalogueImageStore
from .search.catalogue_producer import (
    _native_source_price, capture_and_publish, native_source_price_scope, publish_snapshot,
)
from .search.catalogue_projection import project_product
from .search.product_identity import http_identity
from .search.session import SearchBudgetExceeded, research_session


class NativeSourcePriceTests(unittest.TestCase):
    """Use owned native HTML records, immutable observations, and no outbound transport."""

    def setUp(self):
        """Allocate one real temporary catalogue and isolate every capture cache."""
        self.stack = self.enterContext(ExitStack())
        self.root = Path(self.stack.enter_context(TemporaryDirectory()))
        for module in (config, agent, http_card):
            self.stack.enter_context(patch.object(module, 'CACHE_DIR', self.root))
        self.store = CatalogueStore(self.root/'catalogue.sqlite3')
        self.images = CatalogueImageStore(self.root)
        self.position = SpecPosition(number=1, name='Cable', type_mark='ABC123', unit='м', qty=1)
        self.identity = identity_for_position(self.position)
        self.host = 'supplier.example'
        self.url = 'https://supplier.example/item'
        self.admission = self.store.acquire_unknown(self.identity, [self.host], owner='test')

    def snapshot(self, price=120, unit_text='Единица измерения: шт', *, extra=''):
        """Own an actual supplier document and retain the article/date/URL binding."""
        body = (
            '<main itemscope itemtype="https://schema.org/Product"><h1>Cable ABC123</h1>'
            '<p itemprop="sku">ABC123</p><section itemprop="offers" itemscope '
            'itemtype="https://schema.org/Offer"><meta itemprop="priceCurrency" content="RUB">'
            f'<p><span itemprop="price">{price}</span> ₽</p><p>{unit_text}</p>{extra}'
            '<div itemprop="seller" itemscope itemtype="https://schema.org/Organization">'
            '<span itemprop="name">ООО Supplier</span><span itemprop="taxID">7842224734</span></div>'
            '</section></main>'
        )
        response = httpx.Response(200, text=body, request=httpx.Request('GET', self.url),
                                  headers={'content-type': 'text/html; charset=utf-8'})
        record, source = http_card.save_response(response, self.url)
        owned = http_card.main_product(body, self.url)
        identity = http_identity(record, owned, source, self.position.type_mark,
                                 self.position.name, self.host)
        self.assertTrue(identity)
        return card_batch.CardSnapshot.create({
            'url': self.url, 'requested_url': self.url, 'supplier_host': self.host,
            'text': owned['text'], 'title': owned['title'], 'main_title': owned['title'],
            'page_article': owned['article'], 'expected_name': self.position.name,
            'expected_type_mark': self.position.type_mark, 'expected_unit': self.position.unit,
            'expected_qty': self.position.qty, 'captured_at': record['observed_at'],
            'identity_evidence': identity, 'http_source': source, 'adapter': {}, 'roll_length': None,
            'screenshot_context': '', 'context_capture_evidence': {},
            'context_capture_review_reason': 'fixture',
        })

    def publish_through_capture(self, snapshot, failure, *, native=True):
        """Exercise actual collection and storage while replacing only capture and reply I/O."""
        from contextlib import nullcontext

        scope = native_source_price_scope() if native else nullcontext()
        with (scope, patch.object(agent, '_capture_card', return_value=snapshot),
              patch.object(card_batch, 'extract_batch', side_effect=failure) as call):
            try:
                return capture_and_publish(
                    self.store, self.identity, self.position, self.url, browser=object(),
                    image_store=self.images, capture=collect_current, supplier_host=self.host,
                    acquisition=self.admission,
                )
            finally:
                call.assert_called_once()

    def test_bad_reply_retains_owned_raw_amount_and_supplier_unit(self):
        """The refusal is bound to the review observation and cannot qualify a conversion."""
        capture = self.snapshot()
        self.assertIsNone(agent._deterministic_card_data(capture))
        fault = card_batch.CardBatchSchemaInvalid('wrapper')
        observed = self.publish_through_capture(capture, fault)
        self.assertEqual((observed.raw_amount, observed.sale_unit, observed.state), (120, 'шт', 'review'))
        self.assertEqual(observed.observed_at, capture.facts()['captured_at'])
        saved = self.store.read_coverage(self.identity.key, self.host)
        self.assertEqual(saved['status'], 'review')
        self.assertEqual(saved['diagnostics'][0]['observation_id'], observed.observation_id)
        self.assertEqual(saved['diagnostics'][0]['observed_at'], observed.observed_at)
        self.assertIs(saved['diagnostics'][0]['automatic_replay'], False)
        self.assertEqual(project_product(self.store, self.identity, self.position).offers, [])

    def test_review_preserves_existing_head_and_records_new_amount(self):
        """A newer source price survives in history without replacing existing eligibility."""
        original = publish_snapshot(
            self.store, self.identity, self.position, self.snapshot(100, 'Цена за 1 м'),
            image_store=self.images, acquisition=self.admission,
        )
        new = self.publish_through_capture(self.snapshot(125), card_batch.CardBatchSchemaInvalid('cards'))
        current = self.store.lookup(self.identity)['heads'][0]['current']
        self.assertEqual((current['observation_id'], current['raw_amount']), (original.observation_id, 100))
        resolved = self.store.resolve_observation(self.identity.key, new.observation_id)
        self.assertIs(resolved['current'], False)
        self.assertEqual(resolved['observation']['raw_amount'], 125)
        coverage = self.store.read_coverage(self.identity.key, self.host)
        self.assertEqual(coverage['observation_id'], original.observation_id)
        self.assertEqual(coverage['diagnostics'][-1]['observation_id'], new.observation_id)
        self.assertEqual(coverage['status'], 'found')

    def test_identity_conflict_and_multiple_source_amounts_have_no_authority(self):
        """An article mismatch or ambiguous price leaves the optional source fallback disabled."""
        snapshot = self.snapshot()
        wrong = self.position.model_copy(update={'type_mark': 'XYZ789'})
        self.assertIsNone(_native_source_price(wrong, snapshot, image_store=self.images))
        multiple = self.snapshot(extra='<p>Другая текущая цена 250 ₽</p>')
        self.assertIsNone(_native_source_price(self.position, multiple, image_store=self.images))

    def article_capture(self, url, supplier_article, labelled_code):
        """Build a real owned HTTP capture without asserting an identity match."""
        body = (
            '<main itemscope itemtype="https://schema.org/Product">'
            f'<h1>Кабель {supplier_article}</h1>{labelled_code}'
            '<section itemprop="offers" itemscope itemtype="https://schema.org/Offer">'
            '<meta itemprop="priceCurrency" content="RUB">'
            '<p><span itemprop="price">95</span> ₽</p><p>Единица измерения: шт</p>'
            '</section></main>'
        )
        response = httpx.Response(200, text=body, request=httpx.Request('GET', url),
                                  headers={'content-type': 'text/html; charset=utf-8'})
        record, source = http_card.save_response(response, url)
        owned = http_card.main_product(body, url)
        self.assertIsNotNone(owned)
        facts = self.snapshot().facts()
        facts.update(url=url, requested_url=url, supplier_host=http_card.card_host(url),
                     main_title=owned['title'], title=owned['title'], text=owned['text'],
                     captured_at=record['observed_at'], http_source=source, identity_evidence={},
                     page_article=owned['article'])
        return card_batch.CardSnapshot.create(facts)

    def test_explicit_foreign_article_is_retained_and_skipped_before_model(self):
        """Skip two owned foreign codes without publishing either neutral packet or paid reply."""
        from .search import catalogue_producer

        for article, url in (('XYZ789', self.url), ('8402K', 'https://other.example/owned')):
            with self.subTest(article=article, url=url):
                capture = self.article_capture(url, article, f'<p itemprop="mpn">{article}</p>')
                self.assertIsNone(agent._deterministic_card_data(capture))
                retained = []

                def deliver(*args, render_consumer, **kwargs):
                    """Leave a neutral packet present when acquisition receives the capture."""
                    render_consumer({'coherent': {'host_independent': True}})
                    return capture

                def retained_input(snapshot, reference):
                    """Prove the capture was retained before the article refusal."""
                    self.assertEqual(snapshot.card_id, capture.card_id)
                    self.assertTrue((self.root/reference['ref']).is_file())
                    retained.append(reference['card_id'])

                def collect(*args, **kwargs):
                    """Exercise the normal collector with its existing retained-input hook."""
                    return collect_current(*args, on_retained=retained_input, **kwargs)

                with (native_source_price_scope(), agent.capture_card_diagnostics() as diagnostics,
                      patch.object(agent, '_capture_card', side_effect=deliver),
                      patch.object(card_batch, 'extract_batch') as model,
                      patch.object(catalogue_producer, 'publish_facts') as publish):
                    result = capture_and_publish(self.store, self.identity, self.position, url,
                        browser=object(), image_store=self.images, capture=collect, acquisition=self.admission)
                self.assertIsNone(result)
                self.assertEqual(retained, [capture.card_id])
                model.assert_not_called()
                publish.assert_not_called()
                mismatch, = [line for line in diagnostics if line['code'] == 'article_mismatch']
                self.assertEqual((mismatch['observed_article'], mismatch['failure_cause']), (article, 'identity_conflict'))
        self.assertEqual(self.store.lookup(self.identity)['heads'], [])
        # A subsequent compatible capture still runs through the normal publisher.
        accepted = self.publish_through_capture(self.snapshot(), card_batch.CardBatchSchemaInvalid('cards'))
        self.assertEqual((accepted.raw_amount, accepted.sale_unit), (120, 'шт'))

    def test_matching_alternative_and_untyped_article_keep_normal_extraction(self):
        """An exact match, approved alternative or shop-only SKU cannot trip the guard."""
        from .search.card_attachments import capture_current

        article = 'XYZ789'
        typed = self.article_capture(self.url, article, f'<p itemprop="mpn">{article}</p>')
        seller = self.article_capture(self.url, article, f'<p itemprop="sku">{article}</p>')
        matching = card_batch.CardSnapshot.create({**typed.facts(), 'expected_type_mark': article})
        with patch.object(card_batch, 'extract_batch', side_effect=llm.LLMUnavailable('test')) as model:
            for position, capture in (
                (self.position.model_copy(update={'type_mark': article}), matching),
                (self.position.model_copy(update={'alternative_articles': [article]}), typed),
                (self.position, seller),
                (self.position, matching),
            ):
                with (self.subTest(position=position.type_mark, card=capture.card_id),
                      patch.object(agent, '_capture_card', return_value=capture),
                      self.assertRaises(llm.LLMUnavailable)):
                    capture_current(object(), position, self.url, photos=False, source_price=self.no_source_price)
        self.assertEqual(model.call_count, 4)

    def test_structured_article_requires_one_bound_primary_manufacturer(self):
        """Reject ambiguous, unrelated or changed DOM claims without inferring an MPN."""
        from hashlib import sha256
        import time
        from uuid import uuid4

        title = 'Кабель XYZ789'
        structured = {'@context': 'https://schema.org', '@type': 'Product',
                      'name': title, 'mpn': 'XYZ789', 'sku': '99999'}
        body = f'<main><h1>{title}</h1><p>Артикул: XYZ789</p></main>'
        data = json.dumps(structured, ensure_ascii=False)
        nested = json.dumps({'@type': 'ItemList', 'itemListElement': [structured]}, ensure_ascii=False)
        expanded = json.dumps({**structured, '@type': ['https://schema.org/Product'], 'mpn': 'ABC123'},
                              ensure_ascii=False)
        cases = (
            (data, '', 'XYZ789'),
            (json.dumps({**structured, 'name': 'Похожий товар'}, ensure_ascii=False), '', ''),
            (json.dumps({**structured, 'url': 'https://other.example/owned'}, ensure_ascii=False), '', ''),
            (data, nested, ''),
            (data, expanded, ''),
            (data[:-1] + ', "mpn": "XYZ789"}', '', ''),
            (data.replace('"mpn": "XYZ789", ', ''), '', ''),
            (json.dumps({**structured, 'isVariantOf': 'another'}, ensure_ascii=False), '', ''),
        )
        for description, extra, expected in cases:
            with self.subTest(description=description, extra=bool(extra)):
                html = f'{body}<script type="application/ld+json">{description}</script>'
                if extra:
                    html += f'<script type="application/ld+json">{extra}</script>'
                owner = http_card._neutral_owner(html, self.url)
                frame = {'version': 1, 'role': 'main_card_facts', 'document_url': self.url,
                         'main_title': title, 'article': 'XYZ789', 'owner_text': owner['text'],
                         'purchase_text': '', 'owner_bound': True, 'owner_truncated': False,
                         'observed_at': time.time()}
                frame['rendered_source'] = http_card.save_rendered_dom(html, frame, self.url)
                path = self.root/'main_facts'/f'{uuid4().hex}.json'
                path.parent.mkdir(exist_ok=True)
                raw = json.dumps(frame).encode()
                path.write_bytes(raw)
                facts = dict(url=self.url, requested_url=self.url, main_title=title,
                             captured_at=frame['observed_at'], text=frame['owner_text'],
                             main_facts=dict(ref=f'main_facts/{path.name}', sha256=sha256(raw).hexdigest(),
                                             observed_at=frame['observed_at']))
                self.assertEqual(http_card.captured_manufacturer_article(facts), expected)
                if expected:
                    changes = ({'page_article': 'ABC123'}, {'captured_at': frame['observed_at'] + 1},
                               {'identity_evidence': {'main_article': 'ABC123'}}, {'text': 'Другой товар'})
                    for change in changes:
                        self.assertEqual(http_card.captured_manufacturer_article({**facts, **change}), '')

    def test_rendered_owner_title_accepts_only_html_whitespace_differences(self):
        """Bind visible heading variants, while preserving article, target and bytes checks."""
        from hashlib import sha256
        import time
        from uuid import uuid4

        title = 'Кабель XYZ789'
        cases = (
            ('Кабель  XYZ789', title, 'XYZ789', True),
            ('Кабель\t XYZ789', title, 'XYZ789', True),
            ('Кабель XYZ789', 'Кабель усиленный XYZ789', 'XYZ789', False),
            ('Кабель  XYZ789', title, 'ABC123', False),
        )
        for heading, frame_title, frame_article, bound in cases:
            with self.subTest(heading=heading, frame_title=frame_title, frame_article=frame_article):
                body = f'<main><h1>{heading}</h1><p>Артикул: XYZ789</p></main>'
                product = {'@context':'https://schema.org','@type':'Product',
                           'name':heading,'mpn':'XYZ789'}
                body += f'<script type="application/ld+json">{json.dumps(product, ensure_ascii=False)}</script>'
                owner = http_card._neutral_owner(body,self.url)
                frame = {'version':1,'role':'main_card_facts','document_url':self.url,
                         'main_title':frame_title,'article':frame_article,'owner_text':owner['text'],
                         'purchase_text':'','owner_bound':True,'owner_truncated':False,
                         'observed_at':time.time()}
                frame['rendered_source'] = http_card.save_rendered_dom(body,frame,self.url)
                path = self.root/'main_facts'/f'{uuid4().hex}.json'
                path.parent.mkdir(exist_ok=True)
                raw = json.dumps(frame).encode()
                path.write_bytes(raw)
                reference = {'ref':f'main_facts/{path.name}','sha256':sha256(raw).hexdigest(),
                             'observed_at':frame['observed_at']}
                facts = dict(url=self.url,requested_url=self.url,main_title=frame_title,
                             captured_at=frame['observed_at'],text=frame['owner_text'],main_facts=reference)
                source = http_card.rendered_source(frame,reference)
                self.assertEqual(bool(http_card.read_identity_source(source)),bound)
                if bound:
                    self.assertIsNone(http_card.read_source(source,allow_rendered=True))
                    self.assertEqual(http_card.captured_manufacturer_article(facts),'XYZ789')
                    self.assertEqual(http_card.captured_manufacturer_article(
                        dict(facts,main_title='Кабель усиленный XYZ789')),'')
                    path.write_bytes(raw+b'\n')
                    self.assertIsNone(http_card.read_identity_source(source))

    def test_http_manufacturer_title_binding_stays_exact(self):
        """Check the final title guard on an otherwise verified HTTP manufacturer source."""
        record = {'url':self.url,'requested_url':self.url,'observed_at':1}
        owned = {'title':'Кабель  XYZ789','article':'XYZ789','text':'Артикул: XYZ789',
                 'identity_basis':'manufacturer_code'}
        facts = dict(url=self.url,requested_url=self.url,captured_at=1,text=owned['text'],
                     http_source={'role':'http_primary_dom'},main_title='Кабель XYZ789')
        with patch.object(http_card,'read_source',return_value=(record,owned)):
            self.assertEqual(http_card.captured_manufacturer_article(facts),'')
            self.assertEqual(http_card.captured_manufacturer_article(dict(facts,main_title=owned['title'])),'XYZ789')

    @staticmethod
    def no_source_price(_snapshot):
        """Activate the ordinary mode without granting independent price authority."""
        return None

    def test_paid_unknown_and_non_reply_errors_leave_no_observation(self):
        """Global failures, unresolved sends, and input refusals still propagate unchanged."""
        for fault in (
            card_batch.CardBatchInputLimit(), llm.LLMUnavailable('fixture'),
            llm.LLMOperationFailed('transport_error'),
        ):
            with self.subTest(fault=type(fault).__name__), self.assertRaises(type(fault)):
                self.publish_through_capture(self.snapshot(), fault)
        with self.assertRaises(card_batch.CardBatchSchemaInvalid):
            self.publish_through_capture(self.snapshot(), card_batch.CardBatchSchemaInvalid('wrapper'), native=False)
        self.assertEqual(self.store.lookup(self.identity)['heads'], [])

    def test_cancellation_after_reply_prevents_salvage(self):
        """A newly authoritative cancellation wins before the raw write."""
        stopped = []

        def invalid(_cards):
            """Produce known-invalid output only after cancellation becomes visible."""
            stopped.append(True)
            raise card_batch.CardBatchSchemaInvalid('wrapper')

        with research_session(cancelled=lambda: bool(stopped)), self.assertRaises(SearchBudgetExceeded):
            self.publish_through_capture(self.snapshot(), invalid)
        self.assertEqual(self.store.lookup(self.identity)['heads'], [])

    def test_revoked_acquisition_cannot_append_recovered_raw(self):
        """The observation writer still requires the live acquisition owner after the reply."""

        def lose_owner(_cards):
            """Revoke the native acquisition before returning a known-bad response."""
            self.assertTrue(self.store.cancel_acquisition(self.admission, owner='test'))
            raise card_batch.CardBatchSchemaInvalid('cards')

        with self.assertRaises(CatalogueConflict):
            self.publish_through_capture(self.snapshot(), lose_owner)
        self.assertEqual(self.store.lookup(self.identity)['history'], [])

    def test_bad_report_attempt_shapes_cannot_claim_retained_price(self):
        """Malformed and unrelated event metadata preserve generic unknown wording."""
        from .builders.research_report_xlsx import _attempt_kept_source_price

        observation_id = 'a' * 32
        offer = SimpleNamespace(catalogue_ref={'observation_id': observation_id})
        check = {'status': 'review', 'observation_id': observation_id}
        for operation in (
            'foreign',
            {'operation_id': observation_id, 'state': 'pending', 'evidence': 'broken'},
            {'operation_id': 'b' * 32, 'state': 'pending', 'evidence': {'captured_input': {}}},
            {'operation_id': observation_id, 'state': 'resolved', 'evidence': {'basis': 'proven_presend'}},
        ):
            with self.subTest(operation=operation):
                attempt = {'outcome': 'unknown', 'card_operation': operation}
                self.assertFalse(_attempt_kept_source_price(self.position, offer, check, attempt))

    def test_approved_model_gets_raw_fields_and_ignores_unsolicited_region_or_math(self):
        """The approved card keeps its literal amount and no model-authored conversion."""
        snapshot = self.snapshot()
        unsolicited = dict(region_status=['broken'], region_evidence={}, city=False, moscow_pickup=7,
                           price_with_vat='bad', package_quantity={},
                           listed_price_covers_multiple_requested_units='unknown')
        answer = {'cards': [{'id': snapshot.card_id, 'extraction': {
            'listed_price_with_vat': 120, 'price_unit': 'шт', **unsolicited,
        }}]}
        with (native_source_price_scope(), patch.object(region_policy, 'region_approval', return_value={'fixture': True}) as approval,
              patch.object(llm, 'complete_json', return_value=answer) as model):
            result, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
        self.assertIsNone(error)
        self.assertEqual((result['listed_price_with_vat'], result['price_unit']), (120, 'шт'))
        self.assertTrue(set(unsolicited).isdisjoint(result))
        approval.assert_called_once_with({'url': self.url})
        model.assert_called_once()
        request = json.loads(model.call_args.args[0])['cards'][0]
        self.assertTrue(set(unsolicited).isdisjoint(request['unresolved_fields']))
        self.assertTrue(set(unsolicited).isdisjoint(request['readonly_observed_fields']))
        self.assertNotIn('price_with_vat (число', model.call_args.kwargs['system'])
        self.assertNotIn('region_status', model.call_args.kwargs['system'])

    def test_mixed_approval_has_one_call_and_legacy_card_validation(self):
        """Restrict approved fields per exact ID even if the answer order changes."""
        approved = self.snapshot()
        unlisted = card_batch.CardSnapshot.create({**approved.facts(), 'url': 'https://other.example/item'})
        with (native_source_price_scope(),
              patch.object(region_policy, 'region_approval', side_effect=lambda offer: offer['url'] == self.url) as authority,
              patch.object(llm, 'complete_json', return_value={'cards': [
                  {'id': unlisted.card_id, 'extraction': {'region_status': 'bad'}},
                  {'id': approved.card_id, 'extraction': {'region_status': 'bad', 'listed_price_with_vat': 120}},
              ]}) as model):
            result = card_batch.extract_batch([approved, unlisted])
        self.assertIsNone(result[approved.card_id][1])
        self.assertIsInstance(result[unlisted.card_id][1], card_batch.CardBatchSchemaInvalid)
        self.assertEqual(authority.call_count, 2)
        model.assert_called_once()
        records = {record['id']: record for record in json.loads(model.call_args.args[0])['cards']}
        self.assertEqual(records[approved.card_id]['price_policy'], 'source_only')
        self.assertIn('region_status', records[unlisted.card_id]['unresolved_fields'])
        self.assertIn('только первый раздел', model.call_args.kwargs['system'])

    def test_approved_price_conflict_still_rejected_and_native_math_preserved(self):
        """Unsolicited math cannot overwrite readonly amounts, and literal mismatch still fails."""
        snapshot = self.snapshot(unit_text='Цена за 1 м')
        reply = {'id': snapshot.card_id, 'extraction': {'price_with_vat': 999, 'package_quantity': 999}}
        with (native_source_price_scope(), patch.object(region_policy, 'region_approval', return_value=True),
              patch.object(llm, 'complete_json', return_value={'cards': [reply]})):
            good, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
            self.assertIsNone(error)
            self.assertEqual(good['price_with_vat'], 120)
            self.assertEqual(good['package_quantity'], 1)
            reply['extraction']['listed_price_with_vat'] = 999
            data, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
            self.assertIsNone(data)
            self.assertEqual(error.diagnostic()['batch_schema_stage'], 'readonly_mismatch')
            reply['id'] = 'f' * 32
            with self.assertRaises(card_batch.CardBatchSchemaInvalid):
                card_batch.extract_batch([snapshot])

    def test_capped_and_non_native_card_requests_keep_legacy_contract(self):
        """Approval alone does not affect a legacy entry point or bounded run."""
        from contextlib import nullcontext

        snapshot = self.snapshot()
        caps = {'cloud': 1, 'search_query': 1, 'search_account': 1}
        for native, guard in ((False, None), (True, llm.LLMRequestGuard(run_limits=caps))):
            scope = native_source_price_scope() if native else nullcontext()
            with (scope, llm.llm_request_scope(guard), patch.object(region_policy, 'region_approval', return_value=True),
                  patch.object(llm, 'complete_json', return_value={'cards': [
                      {'id': snapshot.card_id, 'extraction': {'region_status': 'bad'}},
                  ]}) as model):
                _, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
            self.assertIsInstance(error, card_batch.CardBatchSchemaInvalid)
            self.assertIn('moscow_pickup', model.call_args.kwargs['system'])
            self.assertIn('region_status', json.loads(model.call_args.args[0])['cards'][0]['unresolved_fields'])

    def test_approved_raw_reply_has_no_model_conversion_in_catalogue(self):
        """The native publisher keeps owned raw amount even without a supported requested-unit conversion."""
        snapshot = self.snapshot()
        answer = {'cards': [{'id': snapshot.card_id, 'extraction': {
            'listed_price_with_vat': 120, 'price_unit': 'шт', 'region_status': 'wrong-enum',
            'price_with_vat': 40, 'package_quantity': 3,
        }}]}
        with (native_source_price_scope(), patch.object(region_policy, 'region_approval', return_value=True),
              patch.object(agent, '_capture_card', return_value=snapshot),
              patch.object(llm, 'complete_json', return_value=answer) as model):
            observed = capture_and_publish(self.store, self.identity, self.position, self.url, browser=object(),
                                           image_store=self.images, capture=collect_current, supplier_host=self.host,
                                           acquisition=self.admission)
        model.assert_called_once()
        self.assertEqual((observed.raw_amount, observed.sale_unit, observed.state), (120, 'шт', 'review'))
        self.assertEqual(observed.region_status, 'unknown')
        projected = project_product(self.store, self.identity, self.position)
        self.assertEqual(projected.offers, [])
        self.assertEqual(len(projected.all_offers), 1)
        self.assertEqual(projected.all_offers[0].listed_price_with_vat, 120)
        self.assertTrue(projected.all_offers[0].unit_review_required)

    @contextmanager
    def giga_card_runtime(self, *, guard=None, **settings):
        """Set isolated exact Giga request conditions without changing service configuration."""
        guard = llm.LLMRequestGuard() if guard is None else guard
        values = {'runner_role':'executor', 'llm_provider':'cloudru',
                  'cloudru_base_url':'https://foundation-models.api.cloud.ru/v1',
                  'cloudru_proxy_server':'', 'cloudru_api_key':'offline-fixture',
                  'cloudru_model_fast':'deepseek-ai/DeepSeek-V4-Flash',
                  'cloudru_card_extraction_model':'ai-sage/GigaChat3-10B-A1.8B',
                  'cloudru_text_fallback_models':'deepseek-ai/DeepSeek-V4-Pro', **settings}
        with ExitStack() as context:
            for name, value in values.items():
                context.enter_context(patch.object(config.settings, name, value))
            with (native_source_price_scope(), llm.llm_request_scope(guard),
                  patch.object(region_policy, 'region_approval', return_value=True)):
                yield

    @staticmethod
    def giga_completion(text):
        """Supply only a generated Cloud.ru HTTP reply at the transport edge."""
        return httpx.Response(200, json={'choices':[{'finish_reason':'stop', 'message':{'content':text}}]})

    def test_strict_giga_wire_binds_exact_id_and_nullable_source_fields(self):
        """Use the real adapter and preserve the original source amount without conversion."""
        from . import cloudru

        snapshot = self.snapshot()
        response = {'cards':[{'id':snapshot.card_id, 'extraction':{
            'price_unit':'шт', 'listed_price_with_vat':120, 'seller_inn':None,
        }}]}
        with (self.giga_card_runtime(), patch.object(cloudru, 'provider_post',
                return_value=self.giga_completion(json.dumps(response))) as post):
            fields, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
        post.assert_called_once()
        self.assertIsNone(error)
        self.assertEqual((fields['listed_price_with_vat'], fields['price_unit']), (120, 'шт'))
        self.assertIs(fields['matches_requested_product'], True)
        self.assertNotIn('seller_inn', fields)
        self.assertNotIn('price_with_vat', fields)
        body = post.call_args.kwargs['json']
        self.assertEqual(body['model'], 'ai-sage/GigaChat3-10B-A1.8B')
        self.assertIn('верни null', body['messages'][0]['content'])
        self.assertNotIn('Пропускай', body['messages'][0]['content'])
        self.assertEqual(body['response_format']['type'], 'json_schema')
        format_ = body['response_format']['json_schema']
        self.assertIs(format_['strict'], True)
        root = format_['schema']
        item = root['properties']['cards']['items']
        self.assertEqual(item['properties']['id']['enum'], [snapshot.card_id])
        extraction = item['properties']['extraction']
        self.assertEqual(extraction['properties']['listed_price_with_vat']['type'], ['number','null'])
        request = json.loads(body['messages'][1]['content'])['cards'][0]
        self.assertEqual(set(extraction['properties']), set(request['unresolved_fields']))
        self.assertEqual(set(extraction['required']), set(request['unresolved_fields']))
        self.assertTrue(all(not node['additionalProperties'] for node in (root, item, extraction)))

    def test_strict_giga_rejects_bad_envelopes_keys_and_amount_types(self):
        """Reject wrong IDs, old flattened output, additions, and ill-typed price values."""
        from . import cloudru

        snapshot = self.snapshot()
        extraction = {'price_unit':'шт','listed_price_with_vat':120,'seller_inn':None}
        item = {'id':snapshot.card_id,'extraction':extraction}
        responses = (
            {'cards':[{'id':snapshot.card_id, **extraction}]},
            {'cards':[{**item,'id':'0'*32}]},
            {'cards':[item,item]},
            {'cards':[]},
            {'cards':[item],'extra':True},
            {'cards':[{**item,'extraction':{'price_unit':'шт'}}]},
            *({'cards':[{**item,'extraction':{**extraction, **fields}}]} for fields in (
                {'price_with_vat':40}, {'region_status':'confirmed'}, {'product_title':'Cable ABC123'},
                {'listed_price_with_vat':'120'}, {'listed_price_with_vat':True},
                {'listed_price_with_vat':10**400},
            )),
        )
        for index, response in enumerate(responses):
            with (self.subTest(index=index), self.giga_card_runtime(),
                  patch.object(cloudru,'provider_post',return_value=self.giga_completion(json.dumps(response))) as post):
                try:
                    data, failure = card_batch.extract_batch([snapshot])[snapshot.card_id]
                except llm.ModelOutputInvalid as error:
                    data, failure = None, error
                self.assertIsNone(data)
                self.assertIsInstance(failure, card_batch.CardBatchSchemaInvalid)
                post.assert_called_once()

    def test_strict_giga_refuses_json_repair_and_has_no_fallback(self):
        """Duplicate/nonstandard replies and a transient failure use no retry or repair."""
        from . import cloudru

        snapshot = self.snapshot()
        raw = json.dumps({'cards':[{'id':snapshot.card_id,'extraction':{
            'price_unit':'шт', 'listed_price_with_vat':120, 'seller_inn':None,
        }}]})
        for bad in (raw.replace('120', 'NaN'), raw.replace('120', '1e309'),
                    raw.replace('120', '120, "listed_price_with_vat": 120'), '```json\n'+raw+'\n```'):
            with (self.giga_card_runtime(),
                  patch.object(cloudru,'provider_post',return_value=self.giga_completion(bad)) as post):
                try:
                    data, failure = card_batch.extract_batch([snapshot])[snapshot.card_id]
                except llm.ModelOutputInvalid as error:
                    data, failure = None, error
                self.assertIsNone(data)
                self.assertIsInstance(failure, llm.ModelOutputInvalid)
                post.assert_called_once()
        with (self.giga_card_runtime(), patch.object(cloudru,'provider_post',
                return_value=httpx.Response(503, json={'error':{}})) as post,
              self.assertRaises(llm.LLMUnavailable)):
            card_batch.extract_batch([snapshot])
        post.assert_called_once()

    def test_other_card_routes_keep_original_format(self):
        """Mixed batches, disabled settings, capped runs and custom routes keep their format."""
        from . import cloudru

        first = self.snapshot()
        second = card_batch.CardSnapshot.create({**first.facts(), 'url':'https://other.example/owned'})
        caps = {'cloud':1,'search_query':1,'search_account':1}
        for cards, guard, settings in (
            ([first, second], None, {}),
            ([first], llm.LLMRequestGuard(run_limits=caps), {}),
            ([first], None, {'cloudru_card_extraction_model':''}),
            ([first], None, {'runner_role':'control'}),
            ([first], None, {'cloudru_base_url':'https://compat.example/v1'}),
        ):
            answer = {'cards':[{'id':snapshot.card_id,'extraction':{}} for snapshot in cards]}
            with (self.giga_card_runtime(guard=guard, **settings),
                  patch.object(region_policy,'region_approval',side_effect=self.approve_original_url),
                  patch.object(cloudru,'provider_post',return_value=self.giga_completion(json.dumps(answer))) as post):
                result = card_batch.extract_batch(cards)
            self.assertTrue(all(error is None for _fields,error in result.values()))
            post.assert_called_once()
            self.assertEqual(post.call_args.kwargs['json']['model'], 'deepseek-ai/DeepSeek-V4-Flash')
            self.assertEqual(post.call_args.kwargs['json']['response_format'], {'type':'json_object'})

    def approve_original_url(self, offer):
        """Distinguish a server-approved card from an unrelated supplier in scope tests."""
        return offer['url'] == self.url

    def test_isolated_card_opt_in_preserves_other_fast_smart_and_vision_wire(self):
        """The real generic Cloud.ru adapter emits the same requests with the card opt-in on or off."""
        from . import cloudru

        for request in ({}, {'smart':True}, {'images':['fixture.png']}):
            wires = []
            for value in ('', cloudru.GIGA_CARD_MODEL, 'fixture-org/strict-json-v2', 'invalid model'):
                with (self.giga_card_runtime(cloudru_card_extraction_model=value),
                      patch.object(cloudru,'_deepseek_image_block',return_value={'type':'image_url','image_url':{}}),
                      patch.object(cloudru,'provider_post', return_value=self.giga_completion('{"value":1}')) as post):
                    self.assertEqual(llm.complete_json('Проверь данные', **request), {'value':1})
                post.assert_called_once()
                wires.append(post.call_args.kwargs['json'])
            self.assertEqual(wires[0], wires[1])
            self.assertEqual(wires[0], wires[2])
            self.assertEqual(wires[0], wires[3])
            self.assertNotEqual(wires[1]['model'], cloudru.GIGA_CARD_MODEL)

    def test_control_knows_usage_with_opt_in_off_and_worker_binds_activated_route(self):
        """CONTROL's persisted policy can retain executor-only usage after an opt-in."""
        from . import app, cloudru
        from .research_store import ResearchStore

        with self.giga_card_runtime(runner_role='control',cloudru_card_extraction_model=''):
            control_policy = app._research_policy()
            self.assertNotIn('card_extraction_model', app._catalogue_frontier_runtime())
        with self.giga_card_runtime(cloudru_card_extraction_model='invalid value'):
            invalid = app._catalogue_frontier_runtime()
            self.assertNotIn('card_extraction_model', invalid)
            self.assertEqual(invalid['card_extraction_model_state'], 'invalid')
            self.assertNotIn('invalid value', app._research_policy()['usage']['cloudru'])
        with self.giga_card_runtime():
            self.assertEqual(app._catalogue_frontier_runtime()['card_extraction_model'], cloudru.GIGA_CARD_MODEL)
            self.assertEqual(config.settings.cloudru_model_fast, 'deepseek-ai/DeepSeek-V4-Flash')
        event = {'stage':'llm_usage','provider':'cloudru','model':cloudru.GIGA_CARD_MODEL,
                 'input_tokens':15,'output_tokens':7,'cache_hit_tokens':0}
        self.assertEqual(ResearchStore._sanitize(event, control_policy), event)

    def test_configured_alternate_strict_card_is_the_wire_and_usage_model(self):
        """Recognize the configured ID in the strict request, usage event and frozen policy."""
        from . import app, cloudru, telemetry
        from .research_store import ResearchStore

        model = 'fixture-org/strict-json-v2'
        snapshot = self.snapshot()
        answer = {'cards': [{'id': snapshot.card_id, 'extraction': {
            'price_unit': 'шт', 'listed_price_with_vat': 120, 'seller_inn': None,
        }}]}
        usage = {'prompt_tokens': 9, 'completion_tokens': 4}
        response = httpx.Response(200, json={'choices': [
            {'finish_reason': 'stop', 'message': {'content': json.dumps(answer)}},
        ], 'usage': usage})
        with (self.giga_card_runtime(cloudru_card_extraction_model=model),
              telemetry.capture_metrics() as metrics,
              patch.object(cloudru, 'provider_post', return_value=response) as post):
            selected, error = card_batch.extract_batch([snapshot])[snapshot.card_id]
            policy = app._research_policy()
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['json']['model'], model)
        self.assertIs(post.call_args.kwargs['json']['response_format']['json_schema']['strict'], True)
        self.assertIsNone(error)
        self.assertEqual(selected['listed_price_with_vat'], 120)
        self.assertNotIn('price_with_vat', selected)
        event, = [event for event in metrics.events if event['stage'] == 'llm_usage']
        self.assertEqual(event['model'], model)
        self.assertEqual(ResearchStore._sanitize(event, policy), event)
        self.assertIn('cloudru:'+model, metrics.summary()['llm_usage'])
        with self.giga_card_runtime(runner_role='control', cloudru_card_extraction_model=model):
            self.assertEqual(ResearchStore._sanitize(event, app._research_policy()), event)
            self.assertNotIn('card_extraction_model', app._catalogue_frontier_runtime())

    def test_alternate_card_model_cannot_reuse_old_frontier_authority(self):
        """Changing only the configured wire ID invalidates a prior frontier grant."""
        from . import app, cloudru
        from .search.acquisition_source_intent import IntentInvalid, components, verify

        sources = components(Path(app.__file__).parent)
        with self.giga_card_runtime(cloudru_card_extraction_model=cloudru.GIGA_CARD_MODEL):
            original = app._catalogue_frontier_runtime()
            grant = app._catalogue_source_attestation()
        frontier = {'route_intent_sha256': grant['legacy_sha256']}
        self.assertEqual(verify(grant, original, sources, frontier), grant)
        model = 'fixture-org/strict-json-v2'
        with self.giga_card_runtime(cloudru_card_extraction_model=model):
            alternate = app._catalogue_frontier_runtime()
            alternate_intent = app._catalogue_source_attestation()
        self.assertEqual(alternate['card_extraction_model'], model)
        self.assertEqual(alternate, {**original, 'card_extraction_model': model})
        self.assertNotEqual(grant['runtime_sha256'], alternate_intent['runtime_sha256'])
        with self.assertRaisesRegex(IntentInvalid, 'acquisition_source_changed'):
            verify(grant, alternate, sources, frontier)

    def test_previous_source_seal_reads_without_authorizing_current_schema(self):
        """Read an older v7 digest, while current execution still requires the added adapter."""
        from .search.acquisition_source_intent import (IntentInvalid, attest, components, digest, validate, verify)

        sources = components(Path(config.__file__).parent)
        current = attest({}, sources)
        previous = {**current, 'components':{name:value for name,value in sources.items() if name != 'cloudru.py'}}
        previous['sha256'] = digest({name:value for name,value in previous.items() if name != 'sha256'})
        self.assertEqual(validate(previous), previous)
        with self.assertRaisesRegex(IntentInvalid, 'acquisition_source_changed'):
            verify(previous, {}, sources, {})
