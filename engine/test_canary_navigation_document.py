"""Private navigation document evidence through the installed dispatcher and cold native readers."""
from types import SimpleNamespace
import time
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as NavigationTimeout

from . import browser as supplier_browser
from . import test_canary_supplier_timeout as timeout_fixture


def document_summary(request, response, *, status=None):
    """Describe the expected versioned receipt without external request data."""
    result = dict(version=1, request=request, response=response,
                  commit='unknown' if request == 'unknown' else 'unconfirmed')
    if status is not None:
        result['http_status'] = status
    return result


class NavigationDocumentTests(timeout_fixture.CanarySupplierTimeoutTests):
    """Use only the existing page.goto and passive callbacks with controlled CDP events."""

    def navigation_capture(self, events, *, unavailable=False, dropped=False, late_response=False):
        """Return a real Browser.page capture driven by a synthetic Playwright/CDP target."""
        clock = timeout_fixture.FakeMonotonic()

        def capture(browser, _position, url, **fields):
            """Produce exactly one navigation failure, optionally delivering later cleanup events."""
            page, channel = MagicMock(), MagicMock()
            browser.context = MagicMock()
            browser.context.new_page.return_value = page
            page.context.new_cdp_session.return_value = channel
            tree = {'frameTree': {'frame': {'id': 'main'}}}
            channel.send.return_value = {} if unavailable else tree
            callbacks = {}
            channel.on.side_effect = callbacks.__setitem__
            close_events = []

            def request(rid='doc', *, frame='main', kind='Document', request_url=url, **parts):
                """Emit one document or dependency event at the existing request listener."""
                params = dict(requestId=rid, type=kind, frameId=frame, loaderId='loader',
                              request={'url': request_url, 'headers': {'cookie': 'PRIVATE'}})
                callbacks['Network.requestWillBeSent']({**params, **parts})

            def response(rid='doc', *, frame='main', kind='Document', response_url=url, status=503, **parts):
                """Emit a typed response at the existing CDP listener."""
                params = dict(requestId=rid, type=kind, frameId=frame, loaderId='loader',
                              response={'status': status, 'url': response_url,
                                        'headers': {'private': 'PRIVATE'}})
                callbacks['Network.responseReceived']({**params, **parts})

            def failed(rid='doc', *, kind='Document', **parts):
                """Emit a terminal resource failure at the existing callback."""
                params = dict(requestId=rid, type=kind, errorText='net::ERR_CONNECTION_RESET')
                callbacks['Network.loadingFailed']({**params, **parts})

            def goto(*args, **kwargs):
                """Drive the active navigation, then raise its typed timeout."""
                for event, parameters in events:
                    {'request': request, 'response': response, 'failed': failed}[event](**parameters)
                if dropped:
                    for index in range(page._kac_arrival_trace.MAX_REQUESTS + 1):
                        request(str(index), kind='Script')
                clock.advance(4.0)
                raise NavigationTimeout('PRIVATE browser error')

            def cleanup(**kwargs):
                """Model events delivered after the failure while the browser is closing."""
                if late_response:
                    response()
                    close_events.append('response')

            page.goto.side_effect = goto
            page.close.side_effect = cleanup
            try:
                with patch.object(supplier_browser, 'time', SimpleNamespace(monotonic=clock.now, time=time.time)):
                    with browser.page(url):
                        self.fail('navigation timeout must fail the current capture')
            finally:
                self.assertEqual(close_events, ['response'] if late_response else [])

        return capture

    def assert_document_attempt(self, expected, events=(), **options):
        """Check exactly the same document snapshot in the terminal and native attempt."""
        capture = self.navigation_capture(events, **options)
        before, result, after = self.dispatch(capture)
        self.assert_timeout(before, result, after, stage='browser_navigation',
                            timeout_class='NavigationTimeout', elapsed=4.0, document=expected)

    def test_summary_reliable_no_request(self):
        """A usable listener distinguishes no document observed from unavailable capture."""
        self.assert_document_attempt(document_summary('not_observed', 'not_observed'))

    def test_summary_request_only_ignores_subresources_and_late_cleanup(self):
        """A real request is observed; subresources and close-time responses prove no main response."""
        self.assert_document_attempt(
            document_summary('observed', 'not_observed'),
            (('request', {}), ('request', {'rid': 'asset', 'kind': 'Script'}),
             ('response', {'rid': 'asset', 'kind': 'Script'})), late_response=True,
        )

    def test_summary_main_response_before_goto_confirmation(self):
        """A response bound to the exact loader/generation contributes only a safe HTTP status."""
        self.assert_document_attempt(document_summary('observed', 'observed', status=503),
                                     (('request', {}), ('response', {})))

    def test_summary_unknown_without_cdp(self):
        """Unavailable CDP supplies no affirmative claim of phase absence."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'), unavailable=True)

    def test_summary_unknown_after_redirect(self):
        """A response to an earlier redirect cannot qualify a different main generation."""
        self.assert_document_attempt(
            document_summary('unknown', 'unknown'),
            (('request', {}), ('request', {'request_url': 'https://shop.test/redirect',
                                           'redirectResponse': {'status': 302}}), ('response', {})),
        )

    def test_summary_unknown_after_dropped_events(self):
        """An exhausted trace bound disqualifies negative claims even for the same card."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'), dropped=True)

    def test_summary_unknown_for_unmatched_main_response(self):
        """A response from a different loader cannot contribute phase or status evidence."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'),
                                     (('request', {}), ('response', {'loaderId': 'other'})))

    def test_summary_unknown_on_cdp_callback_failure(self):
        """A malformed protocol callback invalidates the apparent absence of a request."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'),
                                     (('request', {'request': None}),))

    def test_summary_unknown_if_redirect_response_precedes_next_document(self):
        """A currently unresolved redirect status supplies no final-document response."""
        self.assert_document_attempt(
            document_summary('unknown', 'unknown'),
            (('request', {}), ('response', {'status': 302})),
        )

    def test_summary_unknown_when_subresource_reuses_main_request_id(self):
        """A conflicting request ID cannot confirm any phase of the main request."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'),
                                     (('request', {}), ('request', {'kind': 'Script'})))

    def test_summary_unknown_if_main_document_fails_before_timeout(self):
        """A failed document supplies no affirmative claim of phase absence or network cause."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'),
                                     (('request', {}), ('failed', {})))

    def test_summary_unknown_for_document_response_on_script_request_id(self):
        """A main-document response conflicting with the recorded resource prevents negative claims."""
        self.assert_document_attempt(
            document_summary('unknown', 'unknown'),
            (('request', {'rid': 'asset', 'kind': 'Script'}),
             ('response', {'rid': 'asset', 'kind': 'Document'})),
        )

    def test_summary_unknown_for_orphan_document_failure(self):
        """A terminal Document failure without a captured request leaves the main phases unknown."""
        self.assert_document_attempt(document_summary('unknown', 'unknown'), (('failed', {}),))

    def test_summary_ignores_definitely_unrelated_response_and_failure(self):
        """An explicit other frame and unrelated script failures preserve a reliable negative."""
        self.assert_document_attempt(
            document_summary('not_observed', 'not_observed'),
            (('request', {'rid': 'asset', 'kind': 'Script'}),
             ('response', {'rid': 'asset', 'frame': 'other'}),
             ('request', {'rid': 'frame', 'frame': 'other'}),
             ('response', {'rid': 'frame', 'frame': None}),
             ('failed', {'rid': 'frame'}),
             ('failed', {'rid': 'other-frame', 'frameId': 'other'}),
             ('failed', {'rid': 'script', 'kind': 'Script'})),
        )
