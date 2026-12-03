"""Private generic-failure attribution through real dispatch and cold native SQLite."""
from contextlib import contextmanager
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from playwright.sync_api import Error as PlaywrightError

from . import browser as supplier_browser, http_representation
from .search import card_attachments
from .search.card_batch import CardSnapshot
from . import test_canary_supplier_timeout as timeout_fixture


class CaptureFailureTests(timeout_fixture.CanarySupplierTimeoutTests):
    """Use the production dispatcher, storage and transport boundaries with disposable I/O."""

    def assert_generic_failure(self, capture, *, stage=None, error_type=None):
        """Check exact settlement, safe metadata and unchanged heads through cold readers."""
        before, terminal, after = self.dispatch(capture)
        self.assertEqual((terminal['dispatch_state'], terminal['recorded_cards'], terminal['observed_cards']),
                         ('done', 1, 0))
        card = terminal['canary']
        self.assertEqual((card['state'], card['admitted'], card['outcome'], card['adapter'], card['soft_stop']),
                         ('settled', True, 'unknown', 'unconfirmed', False))
        self.assertEqual((after['heads'], after['history']), (before['heads'], before['history']))
        pending, attempt = after['refresh_attempts'][len(before['refresh_attempts']):]
        self.assertEqual(pending['recorded_refresh']['state'], 'pending')
        self.assertNotIn('capture_failure', pending)
        self.assertEqual(attempt['recorded_refresh']['state'], 'settled')
        self.assertEqual((attempt['outcome'], attempt['reason']), ('unknown', 'refresh_failed'))
        self.assertEqual(card['observation_id'], before['heads'][0]['current']['observation_id'])
        self.assertEqual(card['attempt_id'], attempt['catalogue_attempt_id'])
        self.assertEqual(card['operation_id'], attempt['recorded_refresh']['operation_id'])
        self.assertNotIn('model_failure', terminal)
        self.assertNotIn('supplier_timeout', card)
        if stage is None:
            self.assertNotIn('capture_failure', card)
            self.assertNotIn('capture_failure', attempt)
        else:
            expected = dict(version=1, job_id=terminal['job_id'], operation_id=card['operation_id'],
                            stage=stage, error_type=error_type)
            self.assertEqual(card['capture_failure'], expected)
            self.assertEqual(attempt['capture_failure'], expected)
        self.assertNotIn(self.catalogue.url, json.dumps(card))
        self.assertNotIn('PRIVATE', json.dumps(card))
        self.assertFalse(self.catalogue.store.has_pending_recorded_refresh())
        self.idle_stop()
        return card

    def test_generic_shape_matches_historical_4033(self):
        """Reproduce the live terminal shape without inferring which historical exception occurred."""
        def unsupported(*args, **fields):
            """Throw an exception outside any instrumented boundary."""
            raise ValueError('PRIVATE fixture')

        historical = Path('/Users/MmM/WebstormProjects/graftio/sources/kac-generator/operations/'
                          'guarded-canary-document-release-6adf1fc/control-run-015720cc5d73/terminal.json')
        live = json.loads(historical.read_bytes())
        card = self.assert_generic_failure(unsupported)
        self.assertEqual(set(card), set(live['canary']))
        self.assertEqual(live['canary']['attempt_id'], 4033)

    def test_generic_page_setup_is_pre_adapter(self):
        """The same exception from acquiring a browser page occurs before the first adapter call."""
        def capture(browser, _position, url, **fields):
            """Fail native page creation and verify no goto took place."""
            browser.context = MagicMock()
            browser.context.new_page.side_effect = OSError('PRIVATE setup')
            with browser.page(url):
                self.fail('setup failure cannot yield a page')

        self.assert_generic_failure(capture, stage='pre_supplier_adapter', error_type='OSError')

    def test_generic_navigation_adapter(self):
        """A generic Playwright failure at the exact goto belongs to that adapter invocation."""
        self.assert_generic_failure(self.goto_capture(), stage='supplier_adapter', error_type='PlaywrightError')

    def goto_capture(self, *, cleanup_failure=False):
        """Produce a page with a failed goto and optional secondary close failure."""
        def capture(browser, _position, url, **fields):
            """Enter the real browser boundary with a controlled native error."""
            browser.context = MagicMock()
            page = browser.context.new_page.return_value
            page.goto.side_effect = PlaywrightError('PRIVATE goto')
            if cleanup_failure:
                page.close.side_effect = OSError('PRIVATE close')
            with browser.page(url):
                self.fail('failed goto cannot yield a page')
        return capture

    def http_failure_capture(self, *, read_body=False, foreign=False, repeat=False, cleanup_failure=False):
        """Drive the existing bounded HTTP adapter and inject a request-bound protocol error."""
        def capture(_browser, _position, url, **fields):
            """Replace only the supplier wire component in the existing adapter."""
            request = httpx.Request('GET', 'https://shop.test/another/card' if foreign else url)
            failure = httpx.RemoteProtocolError('PRIVATE HTTP', request=request)

            class WireBody(httpx.SyncByteStream):
                """Raise the wire error during iteration of the existing response body."""

                def __iter__(self):
                    """Serve no body after an exact adapter error."""
                    raise failure

            @contextmanager
            def stream(*args, **kwargs):
                """Raise before headers or provide a stream that fails during read."""
                if not read_body:
                    raise failure
                try:
                    yield httpx.Response(200, stream=WireBody(), request=request)
                finally:
                    if cleanup_failure:
                        raise httpx.RemoteProtocolError('PRIVATE stream cleanup', request=request)

            client = MagicMock()
            client.__enter__.return_value = client
            client.stream.side_effect = stream
            with patch.object(supplier_browser.httpx, 'Client', return_value=client):
                if repeat:
                    with self.assertRaises(httpx.RemoteProtocolError):
                        supplier_browser.supplier_http_get(url, max_bytes=1024)
                supplier_browser.supplier_http_get(url, max_bytes=1024)

        return capture

    def test_generic_exact_http_enter(self):
        """An exact same-card error raised by stream entry has closed adapter provenance."""
        self.assert_generic_failure(self.http_failure_capture(), stage='supplier_adapter',
                                    error_type='RemoteProtocolError')

    def test_generic_exact_http_read(self):
        """Only the raw SDK read can mark this failure rather than nearby local decoding."""
        self.assert_generic_failure(self.http_failure_capture(read_body=True), stage='supplier_adapter',
                                    error_type='RemoteProtocolError')

    def test_generic_local_processing_of_returned_facts(self):
        """A local snapshot rebuild after exact retained facts has its own boundary."""
        quote = self.catalogue.capture(price=80)
        collect = card_attachments.collect_current

        def capture(browser, position, url, **fields):
            """Supply retained facts through the collector and fail their local normalization."""
            with (patch.object(card_attachments, 'capture_current', return_value=quote),
                  patch.object(CardSnapshot, 'create', side_effect=ValueError('PRIVATE rebuild'))):
                return collect(browser, position, url, **fields)

        self.assert_generic_failure(capture, stage='local_processing', error_type='ValueError')

    def test_generic_foreign_adapter_is_unknown(self):
        """A transport exception from a different URL has no nominated request provenance."""
        self.assert_generic_failure(self.http_failure_capture(foreign=True))

    def test_generic_repeated_adapter_is_unknown(self):
        """Reusing the same exception object across two calls cannot attribute the terminal stage."""
        self.assert_generic_failure(self.http_failure_capture(repeat=True))

    def test_generic_cleanup_is_unknown(self):
        """A secondary browser cleanup failure invalidates the narrow goto evidence."""
        self.assert_generic_failure(self.goto_capture(cleanup_failure=True))

    def test_generic_protocol_error_from_local_decoder_is_unknown(self):
        """A transport-like exception raised during decoding cannot borrow adapter provenance."""
        def capture(_browser, _position, url, **fields):
            """Enter a successful SDK response before injecting an error in the local decoder."""
            request = httpx.Request('GET', url)
            client = MagicMock()
            client.__enter__.return_value = client
            client.stream.return_value.__enter__.return_value = httpx.Response(200, content=b'data', request=request)
            with (patch.object(supplier_browser.httpx, 'Client', return_value=client),
                  patch.object(http_representation, 'decode_chunks',
                               side_effect=httpx.RemoteProtocolError('PRIVATE decoder', request=request))):
                supplier_browser.supplier_http_get(url, max_bytes=1024)

        self.assert_generic_failure(capture)

    def test_generic_handled_error_raised_again_is_unknown(self):
        """A previously handled adapter failure cannot label a later explicit raise."""
        original = self.http_failure_capture()

        def capture(browser, position, url, **fields):
            """Re-raise the same instance after it has left the original propagation chain."""
            try:
                original(browser, position, url, **fields)
            except httpx.RemoteProtocolError as error:
                handled = error
            raise handled

        self.assert_generic_failure(capture)

    def test_generic_handled_error_raised_from_another_frame_is_unknown(self):
        """A handled SDK exception cannot lend evidence to a later local raise in a different frame."""
        original = self.http_failure_capture()

        def handle_and_return(browser, position, url, **fields):
            """Consume the exact observed HTTP failure without propagating it."""
            try:
                original(browser, position, url, **fields)
            except httpx.RemoteProtocolError as error:
                return error
            self.fail('protocol error must enter local handling')

        def raise_during_local_work(error):
            """Raise the previously handled instance at a separate local boundary."""
            raise error

        def capture(browser, position, url, **fields):
            """Demonstrate the two-helper re-raise with no repeated traceback frame."""
            error = handle_and_return(browser, position, url, **fields)
            raise_during_local_work(error)

        self.assert_generic_failure(capture)

    def test_generic_stream_cleanup_failure_is_unknown(self):
        """A close-time exception cannot borrow the SDK body failure provenance."""
        self.assert_generic_failure(self.http_failure_capture(read_body=True, cleanup_failure=True))

    def test_generic_native_http_to_browser_fallback_is_unknown(self):
        """Do not attribute a generic terminal exception after the native adapter changes."""
        operations = []
        collect = card_attachments.collect_current

        def stream(_method, wire_url, **fields):
            """Start the installed HTTP fallback path with a typed first-attempt refusal."""
            operations.append('http')
            raise httpx.ConnectTimeout('PRIVATE first', request=httpx.Request('GET', wire_url))

        def goto(*args, **fields):
            """Fail the fallback SDK call with a different, generic exception."""
            operations.append('browser')
            raise PlaywrightError('PRIVATE fallback')

        def capture(browser, position, url, **fields):
            """Use the ordinary native fallback, replacing only the two SDK boundaries."""
            browser.context = MagicMock()
            browser.context.new_page.return_value.goto.side_effect = goto
            client = MagicMock()
            client.__enter__.return_value = client
            client.stream.side_effect = stream
            with patch.object(supplier_browser.httpx, 'Client', return_value=client):
                return collect(browser, position, url, **fields)

        self.assert_generic_failure(capture)
        self.assertEqual(operations, ['http', 'browser'])

    def test_generic_legacy_redirecting_http_is_unknown(self):
        """A convenience call with internal redirects and cleanup supplies no narrow boundary."""
        def capture(_browser, _position, url, **fields):
            """Fail the existing redirect-following HTTP call outside the bounded path."""
            error = httpx.RemoteProtocolError('PRIVATE convenience', request=httpx.Request('GET', url))
            with patch.object(supplier_browser.httpx, 'get', side_effect=error):
                supplier_browser.supplier_http_get(url)

        self.assert_generic_failure(capture)
