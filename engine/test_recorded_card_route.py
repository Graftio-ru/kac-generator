"""Recorded-card regression through real dispatch, source verification and Cloud.ru shaping."""
from contextlib import ExitStack
import json
from unittest.mock import patch

import httpx

from . import cloudru, config, region_policy
from .search import agent, card_attachments, card_batch, http_card
from .search.catalogue import CatalogueStore
from .search.catalogue_producer import publish_snapshot
from .search.product_identity import card_host, http_identity
from .test_runner_price_refresh import PriceRefreshTests, KEY


class RecordedCardRouteTests(PriceRefreshTests):
    """Keep installed RUNNER, CONTROL and native storage, replacing only actual I/O."""

    def setup_route(self, *, approved=True, giga=True, approved_url=None, card_model=None):
        """Use the verified official-route configuration and a disposable retained-source cache."""
        context = self.enterContext(ExitStack())
        values = {
            'runner_role': 'executor', 'llm_provider': 'cloudru',
            'cloudru_base_url': 'https://foundation-models.api.cloud.ru/v1',
            'cloudru_proxy_server': '', 'cloudru_api_key': 'synthetic-only',
            'cloudru_model_fast': 'deepseek-ai/DeepSeek-V4-Flash',
            'cloudru_card_extraction_model': (cloudru.GIGA_CARD_MODEL if giga else '') if card_model is None else card_model,
            'cloudru_text_fallback_models': 'deepseek-ai/DeepSeek-V4-Pro',
        }
        for field, value in values.items():
            context.enter_context(patch.object(config.settings, field, value))
        for module in (config, agent, http_card):
            context.enter_context(patch.object(module, 'CACHE_DIR', self.catalogue.root))
        def approved_source(offer):
            """Model an operator region entry for just the fixture's exact card."""
            return approved and offer['url'] == (approved_url or self.catalogue.url)

        context.enter_context(patch.object(region_policy, 'region_approval', side_effect=approved_source))
        return context

    def snapshot(self, *, unit, source_url=None, price=80):
        """Create an immutable HTTP owner with a current exact price and fixture denomination."""
        url = source_url or self.catalogue.url
        position = self.catalogue.pos
        host = card_host(url)
        body = (
            '<main itemscope itemtype="https://schema.org/Product"><h1>Изделие ABC123</h1>'
            '<p itemprop="sku">ABC123</p><section itemprop="offers" itemscope '
            'itemtype="https://schema.org/Offer"><meta itemprop="priceCurrency" content="RUB">'
            f'<p><span itemprop="price">{price}</span> ₽ с НДС</p><p>{unit}</p>'
            '<div itemprop="seller" itemscope itemtype="https://schema.org/Organization">'
            '<span itemprop="name">ООО Supplier</span><span itemprop="taxID">7842224734</span></div>'
            '</section></main>'
        )
        response = httpx.Response(200, text=body, request=httpx.Request('GET', url),
                                  headers={'content-type': 'text/html; charset=utf-8'})
        record, source = http_card.save_response(response, url)
        owned = http_card.main_product(body, url)
        proof = http_identity(record, owned, source, position.type_mark, position.name, host)
        self.assertTrue(proof)
        return card_batch.CardSnapshot.create({
            'url': url, 'requested_url': url, 'supplier_host': host,
            'text': owned['text'], 'title': owned['title'], 'main_title': owned['title'],
            'page_article': owned['article'], 'expected_name': position.name,
            'expected_type_mark': position.type_mark, 'expected_unit': position.unit,
            'expected_qty': 1, 'captured_at': record['observed_at'],
            'identity_evidence': proof, 'http_source': source, 'adapter': {}, 'roll_length': None,
            'screenshot_context': '', 'context_capture_evidence': {},
            'context_capture_review_reason': 'fixture',
        })

    def dispatch_snapshot(self, unit, result=None, *, canary=True, source_url=None, retained=None):
        """Produce a newly retained HTTP card after reservation and stub the model transport."""
        def deliver(*args, **kwargs):
            """Retain the current snapshot at the actual supplier capture boundary."""
            self.captured_snapshot = retained if retained is not None else self.snapshot(unit=unit, source_url=source_url)
            return self.captured_snapshot

        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=canary)
        self.service.boot()
        with (patch.object(agent, '_capture_card', side_effect=deliver) as capture,
              patch.object(cloudru, 'provider_post', side_effect=result) as post):
            self.assertEqual(self.run_refresh(capture=card_attachments.collect_current)['job_id'], job)
        capture.assert_called_once()
        return self.cold_control().public(job), post

    def assert_price_preserved(self, before):
        """Compare immutable current and history, including the last good date."""
        after = self.cold_catalogue()
        self.assertEqual((after['heads'], after['history']), (before['heads'], before['history']))
        self.assertFalse(self.catalogue.store.has_pending_recorded_refresh())
        return after['refresh_attempts'][-1]

    def test_strict_giga_404_receipt_does_not_send_legacy_or_change_price(self):
        """An eligible source uses the exact strict Giga request and freezes safe 404 facts."""
        self.setup_route()
        before = self.cold_catalogue()
        def reject(*args, **kwargs):
            """Model an official 404 response with unsafe fields excluded from the receipt."""
            return httpx.Response(404, json={'error':{'code':'model_not_found',
                'type':'invalid_request_error','message':'private-body https://invalid.example/private'}})

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', reject)
        self.assertIsNone(agent._deterministic_card_data(self.captured_snapshot))
        wire.assert_called_once()
        request = wire.call_args.kwargs['json']
        self.assertEqual(request['model'], cloudru.GIGA_CARD_MODEL)
        schema = request['response_format']['json_schema']
        self.assertIs(schema['strict'], True)
        item = schema['schema']['properties']['cards']['items']
        self.assertEqual(item['properties']['id']['enum'], [self.captured_snapshot.card_id])
        self.assertNotIn('price_with_vat', item['properties']['extraction']['properties'])
        self.assertNotIn('region_status', item['properties']['extraction']['properties'])
        self.assertEqual(receipt['model_failure'], {'type':'llm_unavailable', 'http_status':404,
                            'provider_code':'model_not_found', 'provider_type':'invalid_request_error'})
        self.assertNotIn('private-body', json.dumps(receipt))
        self.assertNotIn(self.catalogue.url, json.dumps(receipt))
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual((receipt['recorded_cards'], receipt['observed_cards']), (1, 0))
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')
        self.idle_stop()

    def test_ineligible_source_never_sends_legacy(self):
        """An unapproved source cannot use Giga or fall through to configured general models."""
        self.setup_route(approved=False)
        before = self.cold_catalogue()
        receipt, wire = self.dispatch_snapshot('Отпуск: штука',
                                               AssertionError('unexpected model transport'))
        self.assertIsNone(agent._deterministic_card_data(self.captured_snapshot))
        wire.assert_not_called()
        self.assertEqual(receipt['dispatch_state'], 'done')
        self.assertTrue(receipt['partial'])
        self.assertNotIn('model_failure', receipt)
        self.assertEqual(receipt['canary']['outcome'], 'parse_error')
        self.assertEqual(self.assert_price_preserved(before)['reason'], 'refresh_card_model_not_applicable')
        self.idle_stop()

    def test_bound_native_price_updates_without_model(self):
        """A qualifying literal price and unit finish without either model route."""
        self.setup_route(giga=False)
        receipt, wire = self.dispatch_snapshot('Цена за 1 шт',
                                               AssertionError('unexpected model transport'),
                                               canary=False)
        wire.assert_not_called()
        self.assertEqual((receipt['dispatch_state'], receipt['observed_cards']), ('done', 1))
        self.assertEqual(self.cold_catalogue()['heads'][0]['current']['raw_amount'], 80)
        self.idle_stop()


    def test_exact_card_url_is_required_before_model_send(self):
        """A valid owned document for a different URL cannot authorize this stored card."""
        self.setup_route()
        before = self.cold_catalogue()
        receipt, wire = self.dispatch_snapshot(
            'Отпуск: штука', AssertionError('unexpected model transport'),
            source_url='https://shop.test/other/ABC123',
        )
        wire.assert_not_called()
        self.assertEqual(receipt['observed_cards'], 0)
        self.assertEqual(self.assert_price_preserved(before)['reason'], 'catalogue_source_binding_invalid')

    def test_approved_source_without_giga_does_not_send_general_model(self):
        """An approved source remains unpaid when the installed strict Giga opt-in is absent."""
        self.setup_route(giga=False)
        before = self.cold_catalogue()
        receipt, wire = self.dispatch_snapshot('Отпуск: штука',
                                               AssertionError('unexpected model transport'))
        wire.assert_not_called()
        self.assertEqual(receipt['model_failure'], {'type':'recorded_card_model_unavailable'})
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')

    def test_transient_giga_error_does_not_send_deepseek_reserve(self):
        """Keep the one approved model even when the regular lane could retry another model."""
        self.setup_route()
        before = self.cold_catalogue()
        def unavailable(*args, **fields):
            """Return one transient HTTP rejection at the existing adapter boundary."""
            return httpx.Response(503)

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', unavailable)
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], cloudru.GIGA_CARD_MODEL)
        self.assertEqual(receipt['model_failure'], {'type':'llm_operation_failed', 'http_status':503})
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')

    def structured_reply_with_unit(self, unit):
        """Generate a strict reply from the actual card ID and unresolved field contract."""
        def respond(*args, **fields):
            """Send a synthetic JSON envelope without altering native ownership evidence."""
            body = fields['json']
            request, = json.loads(body['messages'][1]['content'])['cards']
            known = {'listed_price_with_vat': 80, 'price_unit': unit}
            extraction = {field: known.get(field) for field in request['unresolved_fields']}
            result = {'cards': [{'id': request['id'], 'extraction': extraction}]}
            return httpx.Response(200, json={'choices': [
                {'finish_reason': 'stop', 'message': {'content': json.dumps(result)}},
            ]})

        return respond

    def test_strict_giga_reply_still_needs_native_price_and_unit_evidence(self):
        """A valid source-only response cannot invent a sale unit that the card never proves."""
        self.setup_route()
        before = self.cold_catalogue()
        receipt, wire = self.dispatch_snapshot('Отпуск: штука', self.structured_reply_with_unit('м'))
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], cloudru.GIGA_CARD_MODEL)
        self.assertEqual(receipt['observed_cards'], 0)
        self.assert_price_preserved(before)

    def test_strict_giga_reply_uses_underlying_card_to_publish(self):
        """Allow a strict Giga reply only when current native facts independently confirm it."""
        self.setup_route()
        before = self.cold_catalogue()['heads'][0]['current']
        receipt, wire = self.dispatch_snapshot('Отпуск: штука', self.structured_reply_with_unit('шт'))
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], cloudru.GIGA_CARD_MODEL)
        self.assertEqual(receipt['observed_cards'], 1)
        current = self.cold_catalogue()['heads'][0]['current']
        self.assertEqual((current['raw_amount'], current['sale_unit']), (80, 'шт'))
        self.assertEqual(current['observation_id'], receipt['canary']['observation_id'])
        self.assertGreater(current['observed_at'], before['observed_at'])

    def test_pre_reservation_retained_card_cannot_send_model(self):
        """A valid but older retained card is not evidence of this recorded refresh."""
        self.setup_route()
        before = self.cold_catalogue()
        stale = self.snapshot(unit='Отпуск: штука')

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', AssertionError('unexpected model transport'),
                                               retained=stale)
        wire.assert_not_called()
        self.assertEqual(receipt['observed_cards'], 0)
        self.assertEqual(self.assert_price_preserved(before)['reason'], 'refresh_stale_observation')

    def dispatch_two_sources(self, *, canary, first_approved=False, giga=True, provider_reply=None):
        """Start the real runner with ordered heads on two distinct source hosts."""
        from unittest.mock import Mock

        first = self.catalogue.url
        second = 'https://z-shop.test/item/ABC123'
        self.setup_route(giga=giga, approved_url=first if first_approved else second)
        store = CatalogueStore(self.catalogue.root/'two-sources.sqlite3')
        self.catalogue.store = store
        store.acquire_unknown(self.catalogue.identity, [card_host(first), card_host(second)], owner='fixture')
        for url in (first, second):
            seed = self.snapshot(unit='Цена за 1 шт', source_url=url, price=100)
            publish_snapshot(store, self.catalogue.identity, self.catalogue.pos,
                             seed, image_store=self.catalogue.images)
        before = self.cold_catalogue()
        self.assertEqual([head['url'] for head in before['heads']], [first, second])
        visited = []

        def capture(_browser, url, *args, **fields):
            """Capture a model-needing first card or a literal second price at its actual URL."""
            visited.append(url)
            unit = 'Отпуск: штука' if url == first else 'Цена за 1 шт'
            return self.snapshot(unit=unit, source_url=url)

        provider = Mock(return_value=provider_reply,
                        side_effect=AssertionError('unexpected model transport') if provider_reply is None else None)
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=canary)
        self.service.boot()
        with (patch.object(agent, '_capture_card', side_effect=capture),
              patch.object(cloudru, 'provider_post', provider)):
            self.assertEqual(self.run_refresh(capture=card_attachments.collect_current)['job_id'], job)
        self.assertFalse(CatalogueStore(store.path).has_pending_recorded_refresh())
        return self.cold_control().public(job), before, self.cold_catalogue(), visited, provider

    def assert_local_refusal(self, before, after):
        """Verify that the first card keeps its current and last-good observation/date."""
        self.assertEqual(after['heads'][0], before['heads'][0])
        events = [entry for entry in after['refresh_attempts'] if entry['url'] == before['heads'][0]['url']]
        pending, settled = events
        self.assertEqual((pending['recorded_refresh']['state'], settled['recorded_refresh']['state']),
                         ('pending', 'settled'))
        self.assertEqual(pending['recorded_refresh']['operation_id'], settled['recorded_refresh']['operation_id'])
        self.assertEqual((settled['outcome'], settled['reason'], settled['observation_id']),
                         ('parse_error', 'refresh_card_model_not_applicable', None))

    def test_full_refresh_continues_after_local_source_model_refusal(self):
        """Skip the unapproved source and refresh the second head with zero model calls."""
        receipt, before, after, visited, wire = self.dispatch_two_sources(canary=False)
        wire.assert_not_called()
        self.assertEqual(visited, [head['url'] for head in before['heads']])
        self.assertEqual((receipt['dispatch_state'], receipt['recorded_cards'], receipt['observed_cards']),
                         ('done', 2, 1))
        self.assertTrue(receipt['partial'])
        self.assertNotIn('model_failure', receipt)
        self.assert_local_refusal(before, after)
        second = after['heads'][1]['current']
        self.assertEqual(second['raw_amount'], 80)
        self.assertGreater(second['observed_at'], before['heads'][1]['current']['observed_at'])
        self.assertEqual(after['refresh_attempts'][-1]['observation_id'], second['observation_id'])
        self.idle_stop()

    def test_canary_does_not_replace_locally_refused_card_with_second(self):
        """Settle the nominated first card without falling through to the next source."""
        receipt, before, after, visited, wire = self.dispatch_two_sources(canary=True)
        wire.assert_not_called()
        self.assertEqual(visited, [before['heads'][0]['url']])
        self.assertEqual((receipt['dispatch_state'], receipt['recorded_cards'], receipt['observed_cards']),
                         ('done', 1, 0))
        self.assertTrue(receipt['partial'])
        self.assertEqual(receipt['canary']['observation_id'], before['heads'][0]['current']['observation_id'])
        self.assertEqual(receipt['canary']['outcome'], 'parse_error')
        self.assert_local_refusal(before, after)
        self.assertEqual(after['heads'][1], before['heads'][1])
        self.idle_stop()

    def test_full_refresh_stops_on_global_404_before_second_head(self):
        """A real adapter rejection remains a typed global stop, with no second capture."""
        reply = httpx.Response(404, json={'error':{'code':'model_not_found','type':'invalid_request_error'}})
        receipt, before, after, visited, wire = self.dispatch_two_sources(
            canary=False, first_approved=True, provider_reply=reply,
        )
        self.assertEqual(visited, [before['heads'][0]['url']])
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], cloudru.GIGA_CARD_MODEL)
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual(receipt['model_failure']['http_status'], 404)
        self.assertEqual(receipt['model_failure']['provider_code'], 'model_not_found')
        self.assertEqual(after['heads'], before['heads'])
        self.idle_stop()

    def test_full_refresh_stops_when_approved_card_has_no_giga_configuration(self):
        """The missing shared configuration remains a system refusal after real approval."""
        receipt, before, after, visited, wire = self.dispatch_two_sources(
            canary=False, first_approved=True, giga=False,
        )
        wire.assert_not_called()
        self.assertEqual(visited, [before['heads'][0]['url']])
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual(receipt['model_failure'], {'type':'recorded_card_model_unavailable'})
        self.assertEqual(after['heads'], before['heads'])
        self.idle_stop()


    def test_malformed_card_model_stops_safely_before_any_provider_call(self):
        """Mark malformed config explicitly and preserve the last price and date."""
        raw = 'fixture/model?unsafe=do-not-expose'
        self.setup_route(card_model=raw)
        before = self.cold_catalogue()
        receipt, wire = self.dispatch_snapshot('Отпуск: штука',
                                               AssertionError('unexpected model transport'))
        wire.assert_not_called()
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual(receipt['model_failure'], {'type':'card_extraction_model_invalid'})
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')
        self.assertNotIn(raw, json.dumps(receipt))

    def test_alternate_strict_card_publishes_only_native_bound_price(self):
        """Use the alternate ID and retain native proof of the selected unit and date."""
        model = 'fixture-org/strict-json-v2'
        self.setup_route(card_model=model)
        before = self.cold_catalogue()['heads'][0]['current']
        receipt, wire = self.dispatch_snapshot('Отпуск: штука', self.structured_reply_with_unit('шт'))
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], model)
        self.assertEqual(receipt['observed_cards'], 1)
        current = self.cold_catalogue()['heads'][0]['current']
        self.assertEqual((current['raw_amount'], current['sale_unit']), (80, 'шт'))
        self.assertGreater(current['observed_at'], before['observed_at'])

    def test_alternate_schema_rejection_has_no_model_fallback(self):
        """The provider's refusal of the schema is terminal and does not change the price."""
        model = 'fixture-org/strict-json-v2'
        self.setup_route(card_model=model)
        before = self.cold_catalogue()

        def reject(*args, **fields):
            """Return the approved structured provider error with an unexported raw body."""
            return httpx.Response(400, json={'error': {
                'code':'invalid_request', 'type':'invalid_request_error',
                'message':'private diagnostic https://fixture.invalid/model',
            }})

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', reject)
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], model)
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual(receipt['model_failure'], {
            'type':'llm_unavailable', 'http_status':400, 'provider_code':'invalid_request',
            'provider_type':'invalid_request_error',
        })
        self.assertNotIn('private diagnostic', json.dumps(receipt))
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')

    def test_alternate_transient_provider_error_never_uses_general_reserve(self):
        """A transient failure still stays on the configured single-model lane."""
        model = 'fixture-org/strict-json-v2'
        self.setup_route(card_model=model)
        before = self.cold_catalogue()

        def unavailable(*args, **fields):
            """Supply one transient official completion response."""
            return httpx.Response(503, json={'error': {
                'code':'internal_error', 'type':'server_error',
            }})

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', unavailable)
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], model)
        self.assertEqual(receipt['model_failure']['http_status'], 503)
        self.assertEqual(receipt['model_failure']['provider_code'], 'internal_error')
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'unknown')

    def test_alternate_reply_cannot_bypass_strict_schema_or_owner(self):
        """A successful HTTP response with extra sale conversion fields is not a new price."""
        model = 'fixture-org/strict-json-v2'
        self.setup_route(card_model=model)
        before = self.cold_catalogue()

        def invalid_response(*args, **fields):
            """Supply an exact-card reply containing an unauthorized normalized amount."""
            body = fields['json']
            request, = json.loads(body['messages'][1]['content'])['cards']
            extraction = {field:None for field in request['unresolved_fields']}
            extraction.update(price_unit='шт', listed_price_with_vat=80, price_with_vat=1)
            content = json.dumps({'cards':[{'id':request['id'], 'extraction':extraction}]})
            return httpx.Response(200, json={'choices': [
                {'finish_reason':'stop', 'message':{'content':content}},
            ]})

        receipt, wire = self.dispatch_snapshot('Отпуск: штука', invalid_response)
        wire.assert_called_once()
        self.assertEqual(wire.call_args.kwargs['json']['model'], model)
        self.assertEqual(receipt['observed_cards'], 0)
        self.assertEqual(receipt['dispatch_state'], 'error')
        self.assertEqual(receipt['model_failure'], {'type':'model_output_invalid'})
        self.assertEqual(self.assert_price_preserved(before)['outcome'], 'parse_error')
