"""Price maintenance through the real dispatcher, power FSM, and cold native stores."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from fastapi.testclient import TestClient

from engine import app, runner_executor, test_catalogue_producer, test_estimator_approval375, test_runner_service383
from engine.browser import Browser
from engine.runner_control import DispatchError, RunnerControl
from engine.runner_executor import DirectControl, NativeResearchRunner
from engine.runner_protocol import ProtocolError, command, digest
from engine.runner_service import RunnerPolling
from engine.search.acquisition_source_intent import components
from engine.search.catalogue import CatalogueStore, RecordedRefresh
from engine.search.session import research_deadline
from engine.supplier_methods import bind_remote

KIND = "catalogue_price_refresh"
ACTOR = "service:catalogue-price-refresh"
COMMAND = {"version": 1, "kind": KIND, "payload": {}}
KEY = "test-price-refresh-command-123"


class PriceRefreshTests(unittest.TestCase):
    """Use actual dispatch admission and execution with isolated supplier/power fixtures."""

    def setUp(self):
        """Own a control queue, fake power transport, and a product with a confirmed price."""
        self.service = test_runner_service383.Service383Tests()
        self.service.setUp()
        self.addCleanup(self.service.doCleanups)
        self.service.setup_power(seal=digest(components(Path(runner_executor.__file__).parent)))
        self.catalogue = test_catalogue_producer.CatalogueProducerTests()
        self.catalogue.setUp()
        self.addCleanup(self.catalogue.doCleanups)
        self.catalogue.publish(stamp=time.time() - 100)
        self.control = self.service.control
        self.root = self.service.root
        self.capture_calls = []
        self.browser_events = []
        self.fail_browser_cleanup = False

    def queue_refresh(self):
        """Submit one service event with a synthetic execution limit through real admission."""
        self.assertTrue(callable(getattr(self.control, "enqueue_price_refresh", None)),
                        "native service price admission is unavailable")
        return self.control.enqueue_price_refresh(KEY, work_seconds=120)

    def executor(self, client=None):
        """Use the real runner and its durable journal, with the fixture's wall clock."""
        return NativeResearchRunner(
            self.root / "runner", client or DirectControl(self.control), app,
            heartbeat_seconds=.02, clock=self.control.clock,
        )

    def browser(self):
        """Use real Browser cleanup with an injected, non-network Playwright driver."""
        self.browser_events.append("opened")
        browser = Browser(headed=False)

        def stop():
            """Record driver closure or simulate a missing shutdown acknowledgement."""
            if self.fail_browser_cleanup:
                self.browser_events.append("close_failed")
                raise OSError("synthetic driver stop failure")
            self.browser_events.append("closed")
        browser._pw = Mock()
        browser._pw.stop.side_effect = stop
        return browser

    def capture(self, browser, position, url, **kwargs):
        """Deliver a real native format fixture quote at the provider boundary."""
        self.capture_calls.append(url)
        self.assertIsNotNone(research_deadline(), "native price lost its dispatch deadline")
        return self.catalogue.capture(price=80)

    def run_refresh(self, *, client=None, capture=None):
        """Exercise polling, dispatch, and native capture without any physical supplier request."""
        with (
            patch.object(app, "_catalogue_store", return_value=self.catalogue.store),
            patch.object(app, "_catalogue_image_store", return_value=self.catalogue.images),
            patch.object(app, "_browser_factory", side_effect=self.browser),
            patch("engine.search.card_attachments.collect_current", side_effect=capture or self.capture),
        ):
            return RunnerPolling(self.executor(client), enabled=True).tick()

    def cold_catalogue(self):
        """Read the actual price and immutable history after reopening native SQLite."""
        return CatalogueStore(self.catalogue.store.path).lookup(self.catalogue.identity, include_history=True)

    def cold_control(self):
        """Inspect the durable control state without reusing the original controller object."""
        return RunnerControl(self.root / "control", self.control.seal, clock=self.control.clock)

    def cold_runner(self, job):
        """Read the runner execution disposition from independent SQLite."""
        with sqlite3.connect(self.root / "runner" / "executions.sqlite3") as db:
            return db.execute("SELECT state FROM executions WHERE job=?", (job,)).fetchone()[0]

    def power_mutations(self):
        """Return synthetic cloud power states without request headers."""
        return [json.loads(entry[2])[0]["state"] for entry in self.service.puts()]

    def idle_stop(self):
        """Drive the existing power supervisor through a fixture-only idle grace and cold restart."""
        self.assertEqual(self.service.supervisor.tick()["state"], "idle_grace")
        self.service.now[0] += 4
        self.service.supervisor.tick()
        self.service.cold_supervisor()
        self.service.supervisor.tick()
        self.assertEqual(self.cold_control().power_demand()["lifecycle"]["phase"], "STOPPED")
        self.assertEqual(self.power_mutations(), ["running", "stopped"])

    def test_service_authority_is_closed_at_protocol_queue_and_http(self):
        """Admit only empty internal commands and preserve public route boundaries."""
        self.assertEqual(command(COMMAND), COMMAND)
        for payload in ({"positions": []}, {"path": "/catalogue.sqlite3"}, {"work_seconds": 1},
                        {"proof_job": "a" * 12}, [], None):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError):
                    command({**COMMAND, "payload": payload})
        for actor in ("server-basic:fixture", ACTOR):
            with self.assertRaisesRegex(DispatchError, "runner_service_command_refused"):
                self.control.enqueue(COMMAND, KEY, actor)
        with self.assertRaisesRegex(DispatchError, "runner_service_command_refused"):
            self.control.enqueue(test_runner_service383.REQUEST, KEY, ACTOR)
        with self.assertRaises(DispatchError):
            self.control.enqueue_price_refresh(KEY, work_seconds=True)
        with (
            patch.object(app, "_remote_control", return_value=True),
            patch.object(app, "_runner_store", return_value=self.control),
            TestClient(app.app) as client,
        ):
            headers = {"Idempotency-Key": KEY}
            self.assertEqual(client.post("/research", json=COMMAND, headers=headers).status_code, 422)
            self.assertEqual(client.post("/research", json={
                "positions": [{"number": 1, "name": "Fixture", "qty": 1, "unit": "шт"}],
                "acquisition_mode": KIND,
            }, headers=headers).status_code, 422)
            self.assertIn(client.post("/runner/v1/catalogue-price-refresh", json=COMMAND).status_code, (404, 405))
        self.assertEqual(self.control.power_demand()["queued"], 0)
        job = self.queue_refresh()
        self.assertEqual(self.queue_refresh(), job)
        self.assertEqual(self.control.power_demand()["queued"], 1)

    def test_dispatcher_serializes_with_real_foreground_and_idles(self):
        """An active foreground fence excludes refresh, then both real commands finish normally."""
        self.service.supervisor.tick()
        self.assertEqual(self.power_mutations(), [])
        foreground = test_estimator_approval375.EstimatorApproval375Tests()
        foreground.setUp()
        try:
            foreground.confirm()
            job = self.service.enqueue(request={"positions": [foreground.position.model_dump(mode="json")],
                                               "acquisition_mode": "catalogue_read"})
            refresh = self.queue_refresh()
            self.service.boot()
            claim = self.control.claim("foreground", self.control.seal)
            self.assertEqual(claim["job_id"], job)
            self.assertEqual(self.run_refresh()["state"], "idle")
            self.assertEqual(self.capture_calls, [])
            self.assertEqual(self.control.public(refresh)["dispatch_state"], "queued")
            self.assertEqual(self.service.supervisor.tick()["state"], "blocked")

            with (
                patch.object(app, "RESEARCH_JOB_DIR", self.root / "jobs"),
                patch.object(app, "CACHE_DIR", foreground.cache),
                patch.object(app, "_browser_factory", side_effect=AssertionError("known read used browser")),
            ):
                try:
                    self.executor().execute(claim, self.control.seal)
                    self.assertEqual(self.control.public(job)["dispatch_state"], "done")
                    self.assertEqual(self.control.public(job)["rows"][0]["found"], 3)
                finally:
                    app._research_store().close()
                    bind_remote(None)
        finally:
            foreground.doCleanups()
        client = DirectControl(self.control)
        action = client.action
        worker_renewed = threading.Event()

        def watch_heartbeat(job, name, token, fence, **fields):
            """Record a real renewal from the heartbeat thread during the native capture."""
            result = action(job, name, token, fence, **fields)
            if name == "heartbeat" and threading.current_thread() is not threading.main_thread():
                worker_renewed.set()
            return result

        def wait_for_heartbeat(browser, position, url, **kwargs):
            """Keep the fixture capture active until independent renewal is observed."""
            self.assertTrue(worker_renewed.wait(timeout=2))
            return self.capture(browser, position, url, **kwargs)

        with patch.object(client, "action", side_effect=watch_heartbeat):
            self.assertEqual(self.run_refresh(client=client, capture=wait_for_heartbeat)["job_id"], refresh)
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        self.assertEqual(self.cold_control().public(refresh)["observed_cards"], 1)
        self.assertEqual(self.cold_catalogue()["heads"][0]["current"]["raw_amount"], 80)
        self.assertEqual(self.cold_runner(refresh), "acknowledged")
        self.idle_stop()

    def test_completed_product_failure_preserves_price_and_allows_idle_stop(self):
        """A missing current supplier response records partial progress, preserving history."""
        before = self.cold_catalogue()
        refresh = self.queue_refresh()
        self.service.boot()

        def no_facts(browser, position, url, **kwargs):
            """Model one failed product request without creating evidence of price removal."""
            self.capture_calls.append(url)
            return None, None

        self.assertEqual(self.run_refresh(capture=no_facts)["job_id"], refresh)
        after = self.cold_catalogue()
        self.assertEqual(after["heads"], before["heads"])
        self.assertEqual(after["history"], before["history"])
        self.assertEqual(after["refresh_attempts"][-1]["outcome"], "parse_error")
        status = self.cold_control().public(refresh)
        self.assertEqual((status["status"], status["recorded_cards"], status["observed_cards"]),
                         ("done", 1, 0))
        self.assertTrue(status["partial"])
        self.assertEqual(status["downloads"], [])
        self.idle_stop()

    def test_lost_begin_ack_keeps_unproved_hold_without_supplier_effect(self):
        """A committed begin without acknowledgement never admits browser or drain proof."""
        refresh = self.queue_refresh()
        self.service.boot()
        transport = DirectControl(self.control)
        original = transport.action
        actions = []
        bound_begin = []

        def lost_reply(job, action, token, fence, **fields):
            """Lose begin acknowledgement on the real transport after CONTROL has committed it."""
            actions.append(action)
            reply = original(job, action, token, fence, **fields)
            if action == "begin":
                bound_begin.append((job, token, fence))
                raise TimeoutError("synthetic transport loss")
            return reply

        with patch.object(transport, "action", side_effect=lost_reply):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=transport)
        self.assertEqual(actions, ["begin"])
        self.assertEqual(self.cold_runner(refresh), "uncertain")
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])
        with self.assertRaisesRegex(DispatchError, "runner_drained_proof_refused"):
            self.control.record_drained_work(*bound_begin[0])
        self.assertEqual(self.queue_refresh(), refresh)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.service.now[0] += 31
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "uncertain")
        self.assertEqual(self.service.supervisor.tick()["state"], "blocked")
        self.assertEqual(self.power_mutations(), ["running"])

    def test_lost_complete_ack_after_commit_never_repeats_native_work(self):
        """A committed terminal publication survives lost ACK and same-key reenqueue."""
        refresh = self.queue_refresh()
        self.service.boot()
        transport = DirectControl(self.control)
        original = transport.action

        def lost_reply(job, action, token, fence, **fields):
            """Lose the terminal reply after the same authority committed it."""
            reply = original(job, action, token, fence, **fields)
            if action == "complete":
                raise TimeoutError("synthetic transport loss")
            return reply

        with patch.object(transport, "action", side_effect=lost_reply):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=transport)
        self.assertEqual(self.cold_runner(refresh), "uncertain")
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "done")
        self.assertEqual(self.queue_refresh(), refresh)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.cold_catalogue()["heads"][0]["current"]["raw_amount"], 80)
        self.idle_stop()

    def test_lost_complete_before_commit_drains_power_without_unlocking_dispatch(self):
        """A confirmed browser/heartbeat drain permits power stop while command remains uncertain."""
        from engine.runner_partial_publication import recover_drained_report

        refresh = self.queue_refresh()
        self.service.boot()
        transport = DirectControl(self.control)
        original = transport.action
        drain = []

        def fail_complete(job, action, token, fence, **fields):
            """Drop terminal send and inspect resource closure before the real drain RPC."""
            if action == "complete":
                raise TimeoutError("synthetic transport loss")
            if action == "work-drained":
                self.assertEqual(self.browser_events, ["opened", "closed"])
                self.assertFalse(any(thread.is_alive() and thread.name == f"price-refresh-heartbeat-{job}"
                                     for thread in threading.enumerate()))
                drain.append((job, token, fence))
            return original(job, action, token, fence, **fields)

        with patch.object(transport, "action", side_effect=fail_complete):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=transport)
        job, token, fence = drain[0]
        self.assertEqual(len(drain), 1)
        self.assertEqual(job, refresh)
        with self.assertRaises(DispatchError):
            self.control.record_drained_work(job, token, fence + 1)
        self.assertEqual(self.cold_runner(refresh), "uncertain")
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.service.supervisor.tick()["state"], "blocked")
        self.service.now[0] += 31
        queued = self.service.enqueue()
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.idle_stop()
        cold = self.cold_control()
        before_recovery = cold.public(refresh)
        recover_drained_report(cold)
        self.assertEqual(cold.public(refresh), before_recovery)
        self.assertEqual(before_recovery["downloads"], [])
        self.assertEqual(cold.public(refresh)["dispatch_state"], "uncertain")
        self.assertEqual(cold.public(queued)["dispatch_state"], "queued")
        self.assertEqual(self.queue_refresh(), refresh)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.cold_catalogue()["heads"][0]["current"]["raw_amount"], 80)

    def test_cancel_and_expiry_inside_capture_prevent_late_price(self):
        """Force the actual controller transition between supplier I/O and native append."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        for case in ("cancelled", "expired"):
            with self.subTest(case=case):
                self.service = test_runner_service383.Service383Tests()
                self.service.setUp()
                self.addCleanup(self.service.doCleanups)
                self.service.setup_power(seal=digest(components(Path(runner_executor.__file__).parent)))
                self.control = self.service.control
                self.root = self.service.root
                before = self.cold_catalogue()
                refresh = self.queue_refresh()
                self.service.boot()
                self.capture_calls.clear()
                self.browser_events.clear()

                def stop_during_capture(browser, position, url, **kwargs):
                    """Trigger cancellation or lease expiry before returning an otherwise valid price."""
                    self.capture_calls.append(url)
                    if case == "cancelled":
                        self.control.cancel(refresh)
                    else:
                        self.service.now[0] += 31
                    return self.catalogue.capture(price=80)

                if case == "cancelled":
                    self.assertEqual(self.run_refresh(capture=stop_during_capture)["job_id"], refresh)
                    self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "cancelled")
                else:
                    with self.assertRaises((DispatchError, PriceRefreshExecutionError)):
                        self.run_refresh(capture=stop_during_capture)
                    self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "uncertain")
                self.assertEqual(self.capture_calls, [self.catalogue.url])
                self.assertEqual(self.browser_events, ["opened", "closed"])
                after = self.cold_catalogue()
                self.assertEqual(after["heads"], before["heads"])
                self.assertEqual(after["history"], before["history"])
                self.assertEqual(after["refresh_attempts"][-1]["outcome"], "cancelled")
                self.idle_stop()

    def test_cancel_after_native_lookup_never_calls_supplier(self):
        """Cancel after the ordinary producer reads the head and before its adapter call."""
        before = self.cold_catalogue()
        refresh = self.queue_refresh()
        self.service.boot()
        lookup = self.catalogue.store.lookup
        injected = []

        def cancel_after_lookup(*args, **kwargs):
            """Read the real product and cancel exactly once before returning it."""
            product = lookup(*args, **kwargs)
            if not injected:
                injected.append(bool(product))
                self.control.cancel(refresh)
            return product

        with patch.object(self.catalogue.store, "lookup", side_effect=cancel_after_lookup):
            self.assertEqual(self.run_refresh()["job_id"], refresh)
        self.assertEqual(injected, [True])
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "cancelled")
        self.assertEqual(self.browser_events, ["opened", "closed"])
        self.assert_stopped_attempt(before)
        self.idle_stop()

    def assert_stopped_attempt(self, before):
        """Compare exact cold prices, observation dates, heads and the settled attempt."""
        from engine.search.catalogue_projection import project_product

        cold = CatalogueStore(self.catalogue.store.path)
        after = cold.lookup(self.catalogue.identity, include_history=True)
        self.assertEqual(after["heads"][0]["current"]["raw_amount"], 100)
        projected = project_product(cold, self.catalogue.identity, self.catalogue.pos)
        offer, = projected.all_offers
        self.assertEqual(offer.price_with_vat, 100)
        self.assertEqual(offer.catalogue_observed_at, before["heads"][0]["current"]["observed_at"])
        for field in ("heads", "history"):
            self.assertEqual(after[field], before[field], field)
        attempts = after["refresh_attempts"][len(before["refresh_attempts"]):]
        self.assertEqual(len(attempts), 2)
        pending, settled = attempts
        self.assertEqual(pending["recorded_refresh"]["state"], "pending")
        self.assertEqual(settled["recorded_refresh"]["state"], "settled")
        self.assertEqual(pending["recorded_refresh"]["operation_id"],
                         settled["recorded_refresh"]["operation_id"])
        self.assertEqual(settled["recorded_refresh"]["current_id"],
                         before["heads"][0]["current"]["observation_id"])
        self.assertEqual(settled["outcome"], "cancelled")
        self.assertIsNone(settled["observation_id"])

    def check_stop_before_write_begin(self, *, stop):
        """Force cancellation or expiry after preflight but before SQLite begins writing."""
        from engine import runner_price_refresh

        before = self.cold_catalogue()
        refresh = self.queue_refresh()
        self.service.boot()
        connection = self.catalogue.store._connection
        injected = []
        monotonic_offset = 0

        def monotonic():
            """Advance the runner's monotonic clock independently of CONTROL's wall clock."""
            return time.monotonic() + monotonic_offset

        @contextmanager
        def stop_before_begin(write=False):
            """Inject exactly once on the first write after receiving the supplier quote."""
            nonlocal monotonic_offset
            if write and self.capture_calls and not injected:
                injected.append(True)
                if stop == "cancel":
                    self.control.cancel(refresh)
                elif stop == "wall":
                    self.service.now[0] += 31
                else:
                    monotonic_offset = 31
            with connection(write) as db:
                yield db

        with (patch.object(self.catalogue.store, "_connection", side_effect=stop_before_begin),
              patch.object(runner_price_refresh, "time", Mock(monotonic=monotonic))):
            if stop == "cancel":
                self.assertEqual(self.run_refresh()["job_id"], refresh)
            else:
                with self.assertRaises((DispatchError, runner_price_refresh.PriceRefreshExecutionError)):
                    self.run_refresh()
        self.assertEqual(injected, [True])
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        self.assert_stopped_attempt(before)
        if stop == "monotonic":
            self.assertEqual(self.service.supervisor.tick()["state"], "blocked")
            self.service.now[0] += 31
        expected = "cancelled" if stop == "cancel" else "uncertain"
        self.cold_control().power_demand()  # Apply lease expiry in the normal CONTROL transaction.
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], expected)
        self.idle_stop()

    def test_cancel_after_preflight_before_sqlite_begin(self):
        """A valid preflight cannot authorize publication after CONTROL cancels."""
        self.check_stop_before_write_begin(stop="cancel")

    def test_lease_expires_after_preflight_before_sqlite_begin(self):
        """An expired short lease cannot authorize a price within the outer job deadline."""
        self.check_stop_before_write_begin(stop="wall")

    def test_monotonic_lease_expires_while_control_clock_has_not_advanced(self):
        """The local cutoff refuses a stale grant without depending on wall-clock progress."""
        self.check_stop_before_write_begin(stop="monotonic")

    def test_slow_control_ack_releases_native_writer_before_transport_returns(self):
        """Hold the genuine after-lock heartbeat and prove SQLite rolls back first."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        before = self.cold_catalogue()
        refresh = self.queue_refresh()
        self.service.boot()
        connection = self.catalogue.store._connection
        client = DirectControl(self.control)
        action = client.action
        writer_locked = threading.Event()
        heartbeat_waiting = threading.Event()
        release_heartbeat = threading.Event()
        rollback_times = []

        def stall_heartbeat(job, name, token, fence, **fields):
            """Simulate a delayed transport on the real heartbeat that starts under the writer."""
            if name == "heartbeat" and writer_locked.is_set():
                heartbeat_waiting.set()
                if not release_heartbeat.wait(timeout=4):
                    raise TimeoutError("synthetic transport timeout")
            return action(job, name, token, fence, **fields)

        @contextmanager
        def observe_writer(write=False):
            """After rollback, independently take the SQLite writer before releasing CONTROL."""
            if not (write and self.capture_calls and not rollback_times):
                with connection(write) as db:
                    yield db
                return
            started = time.monotonic()
            try:
                with connection(write) as db:
                    writer_locked.set()
                    yield db
            finally:
                rollback_times.append(time.monotonic() - started)
                writer_locked.clear()
                try:
                    self.assertTrue(heartbeat_waiting.is_set())
                    with closing(sqlite3.connect(self.catalogue.store.path, timeout=0)) as witness:
                        witness.execute("BEGIN IMMEDIATE")
                finally:
                    release_heartbeat.set()

        with (patch.object(self.catalogue.store, "_connection", side_effect=observe_writer),
              patch.object(client, "action", side_effect=stall_heartbeat)):
            with self.assertRaises((DispatchError, PriceRefreshExecutionError)):
                self.run_refresh(client=client)
        self.assertEqual(len(rollback_times), 1)
        self.assertLess(rollback_times[0], 2)
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        self.assert_stopped_attempt(before)
        self.assertEqual(self.cold_runner(refresh), "uncertain")
        self.assertIsNone(self.cold_control().claim("second-runner", self.control.seal))
        self.assertEqual(self.service.supervisor.tick()["state"], "blocked")
        self.service.now[0] += 31
        self.idle_stop()

    def test_orphaned_recorded_reservation_holds_without_claiming_drain(self):
        """The new executor cannot give drain proof for unresolved prior scheduled native work."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        refresh = self.queue_refresh()
        current = self.cold_catalogue()["heads"][0]["current"]
        pending = RecordedRefresh(
            self.catalogue.identity.key, "shop.test", self.catalogue.url,
            current["observation_id"], uuid.uuid4().hex, time.time(),
        )
        self.assertEqual(self.catalogue.store.begin_recorded_refresh(pending), "")
        self.service.boot()
        with self.assertRaisesRegex(PriceRefreshExecutionError, "runner_price_refresh_prior_work_uncertain"):
            self.run_refresh()
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])
        self.service.now[0] += 31
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "uncertain")
        self.assertEqual(self.service.supervisor.tick()["state"], "blocked")

    def test_native_driver_close_failure_never_attests_to_drain(self):
        """A swallowed best-effort browser shutdown failure retains power and dispatch holds."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        refresh = self.queue_refresh()
        self.service.boot()
        self.fail_browser_cleanup = True
        transport = DirectControl(self.control)
        with patch.object(transport, "action", wraps=transport.action) as actions:
            with self.assertRaisesRegex(PriceRefreshExecutionError, "runner_price_refresh_browser_not_drained"):
                self.run_refresh(client=transport)
        self.assertEqual(self.browser_events, ["opened", "close_failed"])
        self.assertNotIn("work-drained", [call.args[1] for call in actions.call_args_list])
        self.assertNotIn("complete", [call.args[1] for call in actions.call_args_list])
        self.service.now[0] += 31
        self.assertEqual(self.cold_control().public(refresh)["dispatch_state"], "uncertain")
        self.assertEqual(self.service.supervisor.tick()["state"], "blocked")
