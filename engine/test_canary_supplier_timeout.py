"""One-card supplier timeout integrity through the actual dispatcher and native journal."""
from contextlib import contextmanager
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from playwright.sync_api import TimeoutError as NavigationTimeout

from . import browser as supplier_browser
from .llm import LLMUnavailable
from .search import card_attachments
from .search.failure_policy import FailureContext
from .search.session import SearchBudgetExceeded, research_session
from .test_runner_price_refresh import KEY, PriceRefreshTests


class FakeMonotonic:
    """Advance only the browser's clock at controlled wire boundaries."""

    def __init__(self):
        """Start near the real parent deadline, without changing its clock."""
        self.value = time.monotonic()

    def now(self):
        """Return elapsed fixture clock for production boundary timing."""
        return self.value

    def advance(self, seconds):
        """Account for one explicitly simulated operation or cleanup."""
        self.value += seconds


class CanarySupplierTimeoutTests(PriceRefreshTests):
    """Use real native publication and CONTROL with disposable supplier I/O."""

    def dispatch(self, capture, *, canary=True):
        """Perform the private command and cold-read its exact operation and price."""
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=canary)
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=capture)['job_id'], job)
        result = self.cold_control().public(job)
        self.assertEqual(self.cold_runner(job), 'acknowledged')
        return before, result, self.cold_catalogue()

    def assert_timeout(self, before, result, after, *, stage, timeout_class, elapsed=None, document=None):
        """Join safe operation facts to the exact settled record, leaving the price intact."""
        self.assertEqual(result['dispatch_state'], 'done')
        self.assertNotIn('model_failure', result)
        self.assertEqual((after['heads'], after['history']), (before['heads'], before['history']))
        pending, attempt = after['refresh_attempts'][len(before['refresh_attempts']):]
        self.assertEqual(pending['recorded_refresh']['state'], 'pending')
        self.assertNotIn('supplier_timeout', pending)
        self.assertEqual(attempt['recorded_refresh']['state'], 'settled')
        self.assertEqual(attempt['reason'], 'supplier_card_network_timeout')
        card = result['canary']
        self.assertEqual(card['observation_id'], before['heads'][0]['current']['observation_id'])
        self.assertEqual(card['attempt_id'], attempt['catalogue_attempt_id'])
        self.assertEqual(card['operation_id'], attempt['recorded_refresh']['operation_id'])
        self.assertEqual(card['reason'], attempt['reason'])
        expected = dict(job_id=result['job_id'], operation_id=card['operation_id'],
                        stage=stage, timeout_class=timeout_class)
        if elapsed is not None:
            expected['elapsed_seconds'] = elapsed
        if document is not None:
            expected['document'] = document
        self.assertEqual(card['supplier_timeout'], expected)
        self.assertEqual(attempt['supplier_timeout'], expected)
        self.assertNotIn('PRIVATE', json.dumps(card))
        self.assertNotIn(self.catalogue.url, json.dumps(card))
        self.assertFalse(self.catalogue.store.has_pending_recorded_refresh())
        self.idle_stop()

    def http_capture(self, *, read_body=False, redirected=False, allocation=False, foreign=False):
        """Call the installed bounded HTTP path with one controlled underlying stream."""
        clock = FakeMonotonic()
        operations = []

        class TimeoutBody(httpx.SyncByteStream):
            """Model a typed failure while the real bounded path consumes raw bytes."""

            def __iter__(self):
                """Wait for one body read and fail with the original typed exception."""
                clock.advance(2.5)
                raise httpx.ReadTimeout('PRIVATE', request=httpx.Request('GET', operations[-1]))

        @contextmanager
        def stream(_method, wire_url, **fields):
            """Support a first redirect and measure the following request separately."""
            operations.append(wire_url)
            request_url = 'https://shop.test/another/card' if foreign else wire_url
            request = httpx.Request('GET', request_url)
            if redirected and len(operations) == 1:
                clock.advance(5.0)
                yield httpx.Response(302, headers={'location': '/redirected/card'}, request=request)
                return
            if read_body:
                yield httpx.Response(200, stream=TimeoutBody(), request=request)
                return
            clock.advance(1.25)
            if allocation:
                raise SearchBudgetExceeded('PRIVATE nested allocation')
            raise httpx.ConnectTimeout('PRIVATE', request=request)

        def capture(_browser, _position, url, **fields):
            """Enter the true supplier HTTP boundary instead of invoking a provider."""
            client = MagicMock()
            client.__enter__.return_value = client
            client.stream.side_effect = stream
            with (patch.object(supplier_browser, 'time', SimpleNamespace(monotonic=clock.now, time=time.time)),
                  patch.object(supplier_browser.httpx, 'Client', return_value=client)):
                supplier_browser.supplier_http_get(url, max_bytes=1024, max_redirects=3)

        return capture, operations

    def test_wire_connect_timeout_after_redirect(self):
        """The time spent on a completed redirect does not count toward the failed hop."""
        capture, operations = self.http_capture(redirected=True)
        before, result, after = self.dispatch(capture)
        self.assertEqual(operations, [self.catalogue.url, 'https://shop.test/redirected/card'])
        self.assert_timeout(before, result, after, stage='http_connect',
                            timeout_class='ConnectTimeout', elapsed=1.25)

    def test_wire_read_timeout(self):
        """Typed body read failure retains the duration of its exact HTTP request."""
        capture, _ = self.http_capture(read_body=True)
        before, result, after = self.dispatch(capture)
        self.assert_timeout(before, result, after, stage='http_read',
                            timeout_class='ReadTimeout', elapsed=2.5)

    def test_allocation_is_not_a_wire_read_timeout(self):
        """The existing synthesized ReadTimeout only proves that the inner budget ran out."""
        capture, _ = self.http_capture(allocation=True)
        before, result, after = self.dispatch(capture)
        self.assert_timeout(before, result, after, stage='http_allocation',
                            timeout_class='SearchBudgetExceeded')

    def test_goto_timeout_excludes_page_acquisition_and_cleanup(self):
        """Only the physical goto boundary counts toward a navigation timeout."""
        clock = FakeMonotonic()

        def capture(browser, _position, url, **fields):
            """Enter real Browser.page with a controlled Playwright target."""
            page = MagicMock()
            browser.context = MagicMock()

            def create_page():
                """Account for page setup separately from supplier navigation."""
                clock.advance(3.0)
                return page

            def goto(*args, **kwargs):
                """Fail the actual native navigation after its own elapsed time."""
                clock.advance(4.0)
                raise NavigationTimeout('PRIVATE')

            def cleanup(**kwargs):
                """Spend additional clock time after the failed goto."""
                clock.advance(6.0)

            browser.context.new_page.side_effect = create_page
            page.goto.side_effect = goto
            page.close.side_effect = cleanup
            with patch.object(supplier_browser, 'time', SimpleNamespace(monotonic=clock.now, time=time.time)):
                with browser.page(url):
                    self.fail('timed out navigation cannot yield a page')

        before, result, after = self.dispatch(capture)
        self.assert_timeout(before, result, after, stage='browser_navigation',
                            timeout_class='NavigationTimeout', elapsed=4.0,
                            document=dict(version=1, request='unknown', response='unknown', commit='unknown'))

    def test_other_same_host_request_has_no_timing_claim(self):
        """A valid host alone does not bind a different request to the recorded card."""
        capture, _ = self.http_capture(foreign=True)
        before, result, after = self.dispatch(capture)
        self.assertEqual(after['heads'], before['heads'])
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])
        self.assertNotIn('supplier_timeout', result['canary'])
        self.assertEqual(result['canary']['reason'], 'supplier_card_network_timeout')

    def test_legacy_context_has_no_new_timing_claim(self):
        """A legacy context classifies the reason but supplies no evidence for a stage or elapsed time."""
        def earlier(*args, **fields):
            """Recreate the old FailureContext without a witnessed transport interval."""
            failure = httpx.ReadTimeout('PRIVATE', request=httpx.Request('GET', self.catalogue.url))
            failure._kac_supplier_failure = FailureContext(
                'supplier_http', 'local', 'network_timeout', time.time(), host='shop.test',
            )
            raise failure

        before, result, after = self.dispatch(earlier)
        self.assertEqual(after['heads'], before['heads'])
        self.assertEqual(result['canary']['reason'], 'supplier_card_network_timeout')
        self.assertNotIn('supplier_timeout', result['canary'])
        self.assertEqual(after['refresh_attempts'][-1]['reason'], 'supplier_card_network_timeout')
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])

    def test_full_refresh_does_not_collect_canary_diagnostics(self):
        """The same real HTTP timeout in a full refresh keeps the legacy journal shape."""
        capture, operations = self.http_capture()
        before, result, after = self.dispatch(capture, canary=False)
        self.assertEqual(operations, [self.catalogue.url])
        self.assertEqual(after['heads'], before['heads'])
        self.assertNotIn('canary', result)
        self.assertEqual(after['refresh_attempts'][-1]['reason'], 'supplier_card_network_timeout')
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])

    def test_unannotated_timeout_is_not_supplier_evidence(self):
        """An exception carrying a request URL alone supplies no admitted transport facts."""
        def capture(_browser, _position, url, **fields):
            """Raise a typed exception outside any actual supplier adapter."""
            raise httpx.ReadTimeout('PRIVATE', request=httpx.Request('GET', url))

        before, result, after = self.dispatch(capture)
        self.assertEqual(after['heads'], before['heads'])
        self.assertEqual(result['dispatch_state'], 'done')
        self.assertEqual(after['refresh_attempts'][-1]['reason'], 'refresh_failed')
        self.assertNotIn('reason', result['canary'])
        self.assertNotIn('supplier_timeout', result['canary'])
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])

    def test_success_and_its_new_observation_carry_no_timeout(self):
        """An admitted update publishes its new observation with the old receipt shape."""
        before, result, after = self.dispatch(self.capture)
        card = result['canary']
        current = after['heads'][0]['current']
        self.assertEqual(current['raw_amount'], 80)
        self.assertGreater(current['observed_at'], before['heads'][0]['current']['observed_at'])
        self.assertEqual(card['observation_id'], current['observation_id'])
        self.assertNotIn('reason', card)
        self.assertNotIn('supplier_timeout', card)
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])
        self.idle_stop()

    def test_model_stop_is_separate_from_supplier_timeout(self):
        """A model failure retains the existing typed stop without supplier metadata."""
        def capture(_browser, _position, _url, **fields):
            """Fail model work outside the supplier adapter after native admission."""
            raise LLMUnavailable('PRIVATE')

        before, result, after = self.dispatch(capture)
        self.assertEqual(after['heads'], before['heads'])
        self.assertEqual(result['dispatch_state'], 'error')
        self.assertEqual(result['model_failure']['type'], 'llm_unavailable')
        self.assertNotIn('supplier_timeout', result)
        self.assertNotIn('supplier_timeout', after['refresh_attempts'][-1])
        self.idle_stop()

    def test_real_native_capture_reports_final_navigation_after_http_timeout(self):
        """A failed fallback contributes only its own terminal goto, never the earlier HTTP hop."""
        clock = FakeMonotonic()
        operations = []

        def stream(_method, wire_url, **fields):
            """Spend time on the first attempt and let native code choose the render fallback."""
            operations.append('http')
            clock.advance(5.0)
            raise httpx.ConnectTimeout('PRIVATE HTTP', request=httpx.Request('GET', wire_url))

        def goto(*args, **fields):
            """Fail the final actual navigation with a separately measured duration."""
            operations.append('navigation')
            clock.advance(3.75)
            raise NavigationTimeout('PRIVATE navigation')

        native_capture = card_attachments.collect_current

        def capture(browser, position, url, **fields):
            """Pass through the real native collector with only the supplier wire replaced."""
            browser.context = MagicMock()
            browser.context.new_page.return_value.goto.side_effect = goto
            client = MagicMock()
            client.__enter__.return_value = client
            client.stream.side_effect = stream
            with (patch.object(supplier_browser, 'time', SimpleNamespace(monotonic=clock.now, time=time.time)),
                  patch.object(supplier_browser.httpx, 'Client', return_value=client)):
                return native_capture(browser, position, url, **fields)

        before, result, after = self.dispatch(capture)
        self.assertEqual(operations, ['http', 'navigation'])
        self.assert_timeout(before, result, after, stage='browser_navigation',
                            timeout_class='NavigationTimeout', elapsed=3.75,
                            document=dict(version=1, request='unknown', response='unknown', commit='unknown'))

    def test_parent_cancel_takes_priority_over_http_allocation(self):
        """A simultaneous cancellation propagates its own control outcome from the adapter."""
        cancelled = False
        url = self.catalogue.url

        def is_cancelled():
            """Expose the owning scope's cancellation while unwinding nested HTTP work."""
            return cancelled

        def stream(*args, **fields):
            """Cancel the parent when the nested request reaches its allocation limit."""
            nonlocal cancelled
            cancelled = True
            raise SearchBudgetExceeded('nested HTTP allocation')

        client = MagicMock()
        client.__enter__.return_value = client
        client.stream.side_effect = stream
        with (research_session(cancelled=is_cancelled),
              patch.object(supplier_browser.httpx, 'Client', return_value=client)):
            with self.assertRaises(SearchBudgetExceeded) as caught:
                supplier_browser.supplier_http_get(url, max_bytes=1024)
        self.assertEqual(caught.exception._budget_observation['cause'], 'cancelled')
        self.assertFalse(hasattr(caught.exception, '_kac_supplier_failure'))
