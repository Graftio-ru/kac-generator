"""Price maintenance through the real dispatcher, power FSM, and cold native stores."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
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
from engine.runner_protocol import ProtocolError, command, digest, public_snapshot
from engine.runner_service import RunnerPolling
from engine.search.acquisition_source_intent import components
from engine.search.catalogue import CatalogueStore, CatalogueStoreError, ProductIdentity, RecordedRefresh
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

    def queue_scheduled_refresh(self, work_seconds=300):
        """Submit the runner fixture's current native UTC occurrence."""
        minute = datetime.fromtimestamp(self.service.now[0], timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        return self.control.enqueue_scheduled_refresh(minute, work_seconds=work_seconds)["job_id"]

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

    def idle_stop(self, *, cycles=1):
        """Drive the fixture through idle and confirm every expected power cycle."""
        self.assertEqual(self.service.supervisor.tick()["state"], "idle_grace")
        self.service.now[0] += 4
        self.service.supervisor.tick()
        self.service.cold_supervisor()
        self.service.supervisor.tick()
        self.assertEqual(self.cold_control().power_demand()["lifecycle"]["phase"], "STOPPED")
        self.assertEqual(self.power_mutations(), ["running", "stopped"] * cycles)

    def cold_scheduled_cursor(self):
        """Read the exact singleton directly from the disposable native SQLite file."""
        with closing(sqlite3.connect(self.catalogue.store.path)) as db:
            return db.execute(
                "SELECT product_id,host,url,job_id,operation_id,revision FROM scheduled_refresh_cursor"
            ).fetchone()

    def assert_cursor_matches(self, job: str, attempt: dict) -> None:
        """Join the cold position to the same job, card, operation, and settled revision."""
        self.assertEqual(attempt["recorded_refresh"]["state"], "settled")
        self.assertEqual(self.cold_scheduled_cursor(), (
            self.catalogue.identity.key, attempt["host"], attempt["url"], job,
            attempt["recorded_refresh"]["operation_id"], attempt["catalogue_attempt_revision"],
        ))

    def test_service_authority_is_closed_at_protocol_queue_and_http(self):
        """Refuse caller-supplied native inputs and preserve public route boundaries."""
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

    def add_canary_second_head(self):
        """Publish a second native card of the same product and capture stable head order."""
        other = self.catalogue.url.replace("id=7", "id=8")
        with patch.object(self.catalogue, "url", other):
            self.catalogue.publish(stamp=time.time() - 90)
        heads = self.cold_catalogue()["heads"]
        self.assertEqual(len(heads), 2)
        return sorted(heads, key=lambda head: (head["host"], head["url"]))

    def capture_canary_card(self, browser, position, url, **fields):
        """Return a real fixture quote bound to the exact selected URL."""
        with patch.object(self.catalogue, "url", url):
            return self.capture(browser, position, url, **fields)

    def verify_successor_foreground_and_idle(self, *, cycles=1):
        """Run actual catalogue-read research behind refresh, then drive idle shutdown."""
        foreground = test_estimator_approval375.EstimatorApproval375Tests()
        foreground.setUp()
        try:
            foreground.confirm()
            job = self.service.enqueue(request={"positions": [foreground.position.model_dump(mode="json")],
                                               "acquisition_mode": "catalogue_read"})
            with (
                patch.object(app, "RESEARCH_JOB_DIR", self.root / "canary-successor-jobs"),
                patch.object(app, "CACHE_DIR", foreground.cache),
                patch.object(app, "_browser_factory", side_effect=AssertionError("known read used browser")),
            ):
                try:
                    self.assertEqual(RunnerPolling(self.executor(), enabled=True).tick()["job_id"], job)
                    self.assertEqual(self.cold_control().public(job)["dispatch_state"], "done")
                    self.assertEqual(self.cold_control().public(job)["rows"][0]["found"], 3)
                finally:
                    app._research_store().close()
                    bind_remote(None)
        finally:
            foreground.doCleanups()
        self.idle_stop(cycles=cycles)

    def test_canary_closed_opt_in_and_idempotency(self):
        """Only the exact optional boolean marker can reach the private queue."""
        canary = {**COMMAND, "payload": {"canary": True}}
        self.assertEqual(command(canary), canary)
        for payload in ({"canary": False}, {"canary": 1}, {"canary": None},
                        {"canary": True, "url": self.catalogue.url}):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                command({**COMMAND, "payload": payload})
        for actor in ("server-basic:fixture", ACTOR):
            with self.assertRaisesRegex(DispatchError, "runner_service_command_refused"):
                self.control.enqueue(canary, KEY, actor)
        with (
            patch.object(app, "_remote_control", return_value=True),
            patch.object(app, "_runner_store", return_value=self.control),
            TestClient(app.app) as client,
        ):
            self.assertEqual(client.post("/research", json=canary,
                                         headers={"Idempotency-Key": KEY}).status_code, 422)
        self.assertEqual(self.control.power_demand()["queued"], 0)
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.assertEqual(self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True), job)
        with self.assertRaisesRegex(DispatchError, "idempotency_conflict"):
            self.control.enqueue_price_refresh(KEY, work_seconds=180)
        with self.assertRaises(DispatchError):
            self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=1)

    def test_canary_refreshes_one_card_then_foreground_runs_and_power_stops(self):
        """Refresh only the first cold head and finish normally on the shared FIFO."""
        first, second = self.add_canary_second_head()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        nominations = []

        def capture_nominated(browser, position, url, **fields):
            """Read the durable nomination and reservation before the adapter delivers a quote."""
            nominations.append((self.cold_control().public(job),
                                self.cold_catalogue()["refresh_attempts"][-1]))
            return self.capture_canary_card(browser, position, url, **fields)

        with patch.object(self.catalogue.store, "all_snapshot",
                          side_effect=AssertionError("canary read the full catalogue")):
            self.assertEqual(self.run_refresh(capture=capture_nominated)["job_id"], job)
        self.assertEqual(self.capture_calls, [first["url"]])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        cold = self.cold_catalogue()
        by_url = {head["url"]: head for head in cold["heads"]}
        updated = by_url[first["url"]]["current"]
        self.assertEqual(updated["raw_amount"], 80)
        self.assertGreater(updated["observed_at"], first["current"]["observed_at"])
        self.assertNotEqual(updated["observation_id"], first["current"]["observation_id"])
        self.assertEqual(by_url[second["url"]], second)
        attempts = [attempt for attempt in cold["refresh_attempts"] if "recorded_refresh" in attempt]
        self.assertEqual([attempt["recorded_refresh"]["state"] for attempt in attempts],
                         ["pending", "settled"])
        self.assertEqual(attempts[-1]["outcome"], "observed")
        self.assertEqual(attempts[-1]["observation_id"], updated["observation_id"])
        self.assertFalse(CatalogueStore(self.catalogue.store.path).has_pending_recorded_refresh())
        state = self.cold_control().public(job)
        self.assertEqual((state["dispatch_state"], state["recorded_cards"], state["observed_cards"]),
                         ("done", 1, 1))
        self.assertEqual(self.cold_runner(job), "acknowledged")
        result = self.assert_canary_receipt(state, attempts[-1], updated, adapter="returned")
        (checkpoint, pending), = nominations
        self.assertEqual(checkpoint["dispatch_state"], "started")
        self.assertEqual(checkpoint["canary"]["state"], "nominated")
        self.assertEqual(checkpoint["canary"]["operation_id"], result["operation_id"])
        self.assertEqual(checkpoint["canary"]["starting_observation_id"], first["current"]["observation_id"])
        self.assertEqual(pending["recorded_refresh"]["state"], "pending")
        self.assertEqual(result["operation_id"], pending["recorded_refresh"]["operation_id"])
        self.verify_successor_foreground_and_idle()

    def assert_canary_receipt(self, state, settled, observation, *, adapter, soft_stop=False):
        """Join a cold CONTROL receipt to the exact journal event and stored price/date."""
        result = state["canary"]
        self.assertEqual(result["state"], "settled")
        self.assertTrue(result["admitted"])
        self.assertEqual(result["adapter"], adapter)
        self.assertEqual(result["soft_stop"], soft_stop)
        self.assertEqual(result["outcome"], settled["outcome"])
        self.assertEqual(result["attempt_id"], settled["catalogue_attempt_id"])
        self.assertEqual(result["operation_id"], settled["recorded_refresh"]["operation_id"])
        self.assertEqual(result["starting_observation_id"], settled["recorded_refresh"]["current_id"])
        self.assertNotIn(self.catalogue.url, json.dumps(result))
        cold = CatalogueStore(self.catalogue.store.path)
        saved = cold.resolve_observation(result["product_id"], result["observation_id"])["observation"]
        for field in ("observation_id", "raw_amount", "observed_at"):
            self.assertEqual(saved[field], observation[field])
        return result

    def test_canary_soft_cutoff_settles_without_poisoning_shared_dispatch(self):
        """Expire only the soft work budget while a real fenced publication is pending."""
        from engine.search import session

        self.add_canary_second_head()
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        offset = 0

        def monotonic():
            """Move RUNNER's budget clock without expiring the CONTROL wall clock."""
            return time.monotonic() + offset

        def reach_soft_cutoff(browser, position, url, **fields):
            """Return the quote just after soft expiry, within the grant and hard deadline."""
            nonlocal offset
            result = self.capture_canary_card(browser, position, url, **fields)
            soft_remaining = research_deadline() - time.monotonic()
            self.assertGreater(soft_remaining, 30)
            self.assertLessEqual(soft_remaining, 90)
            # Move only native budget time. The CONTROL lease and its monotonic
            # safety clock stay real so this cannot accidentally exercise hard loss.
            offset = soft_remaining + .1
            return result

        with patch.object(session, "time", Mock(monotonic=monotonic, time=time.time)):
            self.assertEqual(self.run_refresh(capture=reach_soft_cutoff)["job_id"], job)
        self.assertEqual(len(self.capture_calls), 1)
        self.assertEqual(self.browser_events, ["opened", "closed"])
        cold = self.cold_catalogue()
        self.assertEqual((cold["heads"], cold["history"]), (before["heads"], before["history"]))
        pending, settled = cold["refresh_attempts"][len(before["refresh_attempts"]):]
        self.assertEqual(pending["recorded_refresh"]["state"], "pending")
        self.assertEqual(settled["recorded_refresh"]["state"], "settled")
        self.assertEqual(pending["recorded_refresh"]["operation_id"], settled["recorded_refresh"]["operation_id"])
        self.assertEqual(settled["outcome"], "cancelled")
        self.assertIsNone(settled["observation_id"])
        self.assertFalse(CatalogueStore(self.catalogue.store.path).has_pending_recorded_refresh())
        status = self.cold_control().public(job)
        self.assertEqual(status["dispatch_state"], "error")
        self.assertEqual(status["error_code"], "runner_price_refresh_canary_budget")
        self.assertEqual((status["recorded_cards"], status["observed_cards"]), (1, 0))
        saved = next(head["current"] for head in before["heads"] if head["url"] == self.capture_calls[0])
        self.assert_canary_receipt(status, settled, saved, adapter="returned", soft_stop=True)
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.verify_successor_foreground_and_idle()

    def test_canary_insufficient_budget_never_opens_browser_or_reserves_card(self):
        """A claim with insufficient time for a canary ends cleanly before supplier admission."""
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=110, canary=True)
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])
        self.assertEqual(self.cold_catalogue(), before)
        state = self.cold_control().public(job)
        self.assertEqual((state["dispatch_state"], state["error_code"]),
                         ("error", "runner_price_refresh_canary_budget"))
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.assertEqual(state["recorded_cards"], 0)
        self.assertEqual(state["canary"], {"state": "skipped", "admitted": False,
                                          "adapter": "not_called", "soft_stop": True,
                                          "outcome": "work_budget"})
        self.verify_successor_foreground_and_idle()

    def check_canary_rejects_foreign_observation(self, column):
        """Corrupt one pointer in disposable SQLite with a valid foreign same-source row."""
        before = self.cold_catalogue()
        original = before["heads"][0]["current"]
        foreign = ProductIdentity("model", "OTHER456", "", "Foreign fixture")
        self.catalogue.store.acquire_unknown(foreign, ["shop.test"], owner="fixture")
        foreign_id = uuid.uuid4().hex
        with sqlite3.connect(self.catalogue.store.path) as db:
            row = db.execute("SELECT payload FROM observations WHERE id=?", (original["observation_id"],)).fetchone()
            payload = json.loads(row[0])
            payload.update(observation_id=foreign_id, identity=foreign.payload())
            payload["image"]["observation_id"] = foreign_id
            db.execute("INSERT INTO observations SELECT ?,?,host,url,observed_at,?,revision "
                       "FROM observations WHERE id=?",
                       (foreign_id, foreign.key, json.dumps(payload), original["observation_id"]))
            self.assertIn(column, {"current_id", "last_good_id"})
            db.execute(f"UPDATE heads SET {column}=? WHERE product_id=?", (foreign_id, before["product_id"]))
            attempts_before = db.execute("SELECT count(*) FROM attempts").fetchone()[0]
        saved = self.catalogue.store.resolve_observation(foreign.key, foreign_id)
        self.assertEqual(saved["observation"]["url"], self.catalogue.url)
        from engine.runner_price_refresh import PriceRefreshExecutionError

        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        with self.assertRaises((CatalogueStoreError, PriceRefreshExecutionError)) as rejection:
            self.run_refresh(capture=self.capture_canary_card)
        self.assertEqual(self.capture_calls, [])
        with sqlite3.connect(self.catalogue.store.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM attempts").fetchone()[0], attempts_before)
        self.assertIsInstance(rejection.exception, CatalogueStoreError)
        self.assertFalse(CatalogueStore(self.catalogue.store.path).has_pending_recorded_refresh())
        self.assertEqual(self.cold_runner(job), "uncertain")

    def test_canary_rejects_foreign_current_from_same_url(self):
        """Refuse a current pointer from another product before reserving supplier work."""
        self.check_canary_rejects_foreign_observation("current_id")

    def test_canary_rejects_foreign_last_good_from_same_url(self):
        """Apply the same product custody check to the saved last-good pointer."""
        self.check_canary_rejects_foreign_observation("last_good_id")

    def test_canary_checkpoint_ack_unknown_cannot_admit_capture(self):
        """A lost nomination acknowledgement halts before any native reservation or adapter call."""
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        transport = DirectControl(self.control)
        action = transport.action

        def lose_nomination_reply(job_id, name, token, fence, **fields):
            """Commit the real nomination and drop only its reply."""
            response = action(job_id, name, token, fence, **fields)
            if name == "checkpoint" and "canary" in fields["public_snapshot"]:
                raise TimeoutError("synthetic checkpoint transport loss")
            return response

        with patch.object(transport, "action", side_effect=lose_nomination_reply):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=transport)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_catalogue(), before)
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.service.now[0] += 31
        state = self.cold_control().public(job)
        self.assertEqual(state["dispatch_state"], "uncertain")
        self.assertEqual(state["canary"]["state"], "nominated")
        self.assertNotIn("admitted", state["canary"])
        self.assertNotIn("adapter", state["canary"])
        self.assertEqual(state["canary"]["starting_observation_id"],
                         before["heads"][0]["current"]["observation_id"])
        self.idle_stop()

    def test_canary_ordinary_pending_head_receipts_exact_skip(self):
        """A refused first head is reported; another card is never used as a fallback."""
        first, _ = self.add_canary_second_head()
        product = self.cold_catalogue()["product_id"]
        ordinary = self.catalogue.store.card_operation(product, first["host"], first["url"],
                                                        operation_id=uuid.uuid4().hex)
        self.assertTrue(ordinary["allowed"])
        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_catalogue(), before)
        snapshot = self.cold_control().public(job)
        self.assertEqual(snapshot["dispatch_state"], "done")
        self.assertEqual(snapshot["recorded_cards"], 0)
        receipt = snapshot["canary"]
        self.assertEqual((receipt["state"], receipt["admitted"], receipt["adapter"], receipt["outcome"]),
                         ("skipped", False, "not_called", "refresh_prior_operation_unknown"))
        self.assertEqual(receipt["observation_id"], first["current"]["observation_id"])
        self.assertEqual(receipt["product_id"], product)
        self.assertNotIn("attempt_id", receipt)
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.verify_successor_foreground_and_idle()

    def test_canary_interrupted_adapter_does_not_claim_a_return(self):
        """An adapter that raises can settle a stop without claiming a completed return."""
        from engine.search.session import SearchBudgetExceeded

        before = self.cold_catalogue()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()

        def interrupted(browser, position, url, **fields):
            """Model an in-call control stop with no provider result."""
            self.capture_calls.append(url)
            raise SearchBudgetExceeded("synthetic adapter interruption")

        self.assertEqual(self.run_refresh(capture=interrupted)["job_id"], job)
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        after = self.cold_catalogue()
        self.assertEqual(after["heads"], before["heads"])
        state = self.cold_control().public(job)
        self.assertEqual((state["dispatch_state"], state["error_code"]),
                         ("error", "runner_price_refresh_stopped"))
        self.assert_canary_receipt(state, after["refresh_attempts"][-1],
                                   before["heads"][0]["current"], adapter="unconfirmed")
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.idle_stop()

    def test_canary_lost_complete_preserves_uncertain_dispatch(self):
        """A missing terminal acknowledgement remains uncertain after one real native attempt."""
        first, _ = self.add_canary_second_head()
        job = self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True)
        self.service.boot()
        transport = DirectControl(self.control)
        action = transport.action

        def lose_complete(job_id, name, token, fence, **fields):
            """Drop only the terminal RPC and allow the ordinary drain path to run."""
            if name == "complete":
                raise TimeoutError("synthetic terminal transport loss")
            return action(job_id, name, token, fence, **fields)

        with patch.object(transport, "action", side_effect=lose_complete):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=transport, capture=self.capture_canary_card)
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.assertEqual(self.control.enqueue_price_refresh(KEY, work_seconds=180, canary=True), job)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.assertEqual(self.capture_calls, [first["url"]])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        self.assertFalse(CatalogueStore(self.catalogue.store.path).has_pending_recorded_refresh())
        self.service.now[0] += 31
        state = self.cold_control().public(job)
        self.assertEqual((state["dispatch_state"], state["error_code"]),
                         ("uncertain", "runner_execution_uncertain"))
        self.assertEqual(state["canary"]["state"], "nominated")
        self.assertNotIn("admitted", state["canary"])
        self.assertNotIn("adapter", state["canary"])
        self.assertEqual(state["canary"]["operation_id"],
                         self.cold_catalogue()["refresh_attempts"][-1]["recorded_refresh"]["operation_id"])
        self.idle_stop()

    def test_empty_payload_still_refreshes_both_heads(self):
        """A normal service job still uses the complete recorded frontier."""
        heads = self.add_canary_second_head()
        job = self.queue_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        self.assertCountEqual(self.capture_calls, [head["url"] for head in heads])
        self.assertEqual(self.cold_control().public(job)["recorded_cards"], 2)
        self.idle_stop()

    def test_full_refresh_preserves_first_settlement_at_soft_cutoff(self):
        """Stop the second card at the work cutoff, then execute foreground work and idle."""
        from engine.search import session

        self.add_canary_second_head()
        with patch.object(self.catalogue, "url", self.catalogue.url.replace("id=7", "id=9")):
            self.catalogue.publish(stamp=time.time() - 85)
        before = self.cold_catalogue()
        urls = sorted(head["url"] for head in before["heads"])
        job = self.queue_scheduled_refresh()
        self.service.boot()
        offset = 0.0
        connection = self.catalogue.store._connection
        cutoff_witness = []

        def monotonic():
            """Move the supplier budget clock without changing the CONTROL or lease clocks."""
            return time.monotonic() + offset

        @contextmanager
        def cross_cutoff_under_writer(write=False):
            """Advance the work clock after real second-card BEGIN, before publication."""
            nonlocal offset
            with connection(write) as db:
                if write and len(self.capture_calls) == 2 and not cutoff_witness:
                    self.assertTrue(db.in_transaction)
                    self.assertGreater(research_deadline(), time.monotonic())
                    cutoff_witness.append(True)
                    offset = research_deadline() - time.monotonic() + .1
                yield db

        with (patch.object(session, "time", Mock(monotonic=monotonic, time=time.time)),
              patch.object(self.catalogue.store, "_connection", side_effect=cross_cutoff_under_writer)):
            self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        self.assertEqual(cutoff_witness, [True])
        terminal = self.cold_control().public(job)
        self.assertEqual((terminal["dispatch_state"], terminal["error_code"]),
                         ("error", "runner_price_refresh_work_budget"))
        self.assertEqual(terminal["recorded_cards"], 1)
        self.assertEqual(terminal["observed_cards"], 1)
        self.assertTrue(terminal["partial"])
        self.assertEqual(terminal["refresh_progress"],
                         {"planned": 3, "checked": 1, "changed": 1, "unchanged": 0,
                          "comparison_unknown": 0, "skipped": 0, "interrupted": 1, "not_reached": 1})
        self.assertEqual(self.capture_calls, urls[:2])
        self.assertEqual(self.browser_events, ["opened", "closed"])
        cold = self.cold_catalogue()
        current = {head["url"]: head["current"] for head in cold["heads"]}
        original = {head["url"]: head["current"] for head in before["heads"]}
        self.assertEqual(current[urls[0]]["raw_amount"], 80)
        self.assertEqual(current[urls[1]], original[urls[1]])
        self.assertEqual(current[urls[2]], original[urls[2]])
        attempts = cold["refresh_attempts"][len(before["refresh_attempts"]):]
        self.assertEqual([(row["url"], row["recorded_refresh"]["state"], row["outcome"]) for row in attempts], [
            (urls[0], "pending", "unknown"), (urls[0], "settled", "observed"),
            (urls[1], "pending", "unknown"), (urls[1], "settled", "cancelled"),
        ])
        self.assertFalse(CatalogueStore(self.catalogue.store.path).has_pending_recorded_refresh())
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.assert_cursor_matches(job, attempts[-1])
        self.verify_successor_foreground_and_idle()

    def test_scheduled_cold_slots_rotate_and_wrap_once(self):
        """Across cold slots, continue past interrupted cards and serve the next estimate."""
        from engine.search import session

        for card in range(1, 5):
            url = self.catalogue.url.replace("id=7", f"id={card}")
            with patch.object(self.catalogue, "url", url):
                self.catalogue.publish(stamp=time.time() - 90 + card)
        urls = sorted(head["url"] for head in self.cold_catalogue()["heads"])
        self.assertEqual(len(urls), 5)
        jobs, operations = set(), set()
        for ordinal, shift in enumerate((0, 2, 4), 1):
            with self.subTest(slot=ordinal):
                self.service.now[0] += 60
                self.service.cold_supervisor()
                self.control = self.service.control
                self.catalogue.store = CatalogueStore(self.catalogue.store.path)
                self.capture_calls.clear()
                before = self.cold_catalogue()
                job = self.queue_scheduled_refresh(work_seconds=120)
                jobs.add(job)
                self.assertEqual(self.queue_scheduled_refresh(work_seconds=120), job)
                self.service.boot()
                connection = self.catalogue.store._connection
                offset = 0.0
                crossed = []

                def work_clock():
                    """Advance only this slot's work clock while keeping actual lease time."""
                    return time.monotonic() + offset

                @contextmanager
                def cross_cutoff_under_writer(write=False):
                    """Force the second observed price to reach the writer after soft expiry."""
                    nonlocal offset
                    with connection(write) as db:
                        if write and len(self.capture_calls) == 2 and not crossed:
                            self.assertTrue(db.in_transaction)
                            crossed.append(True)
                            offset = research_deadline() - time.monotonic() + .1
                        yield db

                with (patch.object(session, "time", Mock(monotonic=work_clock, time=time.time)),
                      patch.object(self.catalogue.store, "_connection", side_effect=cross_cutoff_under_writer)):
                    self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
                self.assertEqual(crossed, [True])
                expected = urls[shift:] + urls[:shift]
                self.assertEqual(self.capture_calls, expected[:2])
                terminal = self.cold_control().public(job)
                self.assertEqual((terminal["dispatch_state"], terminal["error_code"]),
                                 ("error", "runner_price_refresh_work_budget"))
                self.assertEqual(terminal["refresh_progress"], {
                    "planned": 5, "checked": 1, "changed": 1, "unchanged": 0,
                    "comparison_unknown": 0, "skipped": 0, "interrupted": 1, "not_reached": 3,
                })
                after = self.cold_catalogue()
                current = {head["url"]: head["current"] for head in after["heads"]}
                original = {head["url"]: head["current"] for head in before["heads"]}
                self.assertEqual(current[expected[0]]["raw_amount"], 80)
                self.assertNotEqual(current[expected[0]]["observation_id"],
                                    original[expected[0]]["observation_id"])
                self.assertEqual([current[url] for url in expected[1:]], [original[url] for url in expected[1:]])
                attempts = after["refresh_attempts"][len(before["refresh_attempts"]):]
                self.assertEqual([(a["url"], a["recorded_refresh"]["state"], a["outcome"]) for a in attempts], [
                    (expected[0], "pending", "unknown"), (expected[0], "settled", "observed"),
                    (expected[1], "pending", "unknown"), (expected[1], "settled", "cancelled"),
                ])
                for pending, settled in zip(attempts[::2], attempts[1::2]):
                    event = settled["recorded_refresh"]
                    self.assertEqual(pending["recorded_refresh"]["operation_id"], event["operation_id"])
                    self.assertEqual(event["current_id"], original[settled["url"]]["observation_id"])
                    operations.add(event["operation_id"])
                self.assert_cursor_matches(job, attempts[-1])
                self.assertEqual(self.cold_runner(job), "acknowledged")
                if ordinal < 3:
                    self.idle_stop(cycles=ordinal)
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len(operations), 6)
        self.verify_successor_foreground_and_idle(cycles=3)

    def test_scheduled_first_adapter_cutoff_advances_past_slow_source(self):
        """A proved first-card soft interruption saves position and lets the next slot start later."""
        from engine.search import session

        heads = self.add_canary_second_head()
        job = self.queue_scheduled_refresh(work_seconds=120)
        self.service.boot()
        offset = 0.0

        def work_clock():
            """Use a separate clock for the controlled work cutoff."""
            return time.monotonic() + offset

        def exhaust_budget(browser, position, url, **fields):
            """Enter the first adapter and let its nested operation see the enclosing cutoff."""
            nonlocal offset
            self.capture_calls.append(url)
            offset = research_deadline() - time.monotonic() + .1
            session.bounded_timeout(1)

        with patch.object(session, "time", Mock(monotonic=work_clock, time=time.time)):
            self.assertEqual(self.run_refresh(capture=exhaust_budget)["job_id"], job)
        self.assertEqual(self.capture_calls, [heads[0]["url"]])
        latest = self.cold_catalogue()
        self.assertEqual(latest["heads"], heads)
        self.assert_cursor_matches(job, latest["refresh_attempts"][-1])
        self.assertEqual(self.cold_control().public(job)["error_code"], "runner_price_refresh_work_budget")
        self.capture_calls.clear()
        self.service.now[0] += 60
        job = self.queue_scheduled_refresh()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        self.assertEqual(self.capture_calls, [heads[1]["url"], heads[0]["url"]])
        self.idle_stop()

    def test_scheduled_local_supplier_timeout_keeps_price_and_continues(self):
        """Settle a source-local timeout without classifying the whole slot as expired."""
        import httpx
        from engine.search.failure_policy import FailureContext

        heads = self.add_canary_second_head()
        job = self.queue_scheduled_refresh()
        self.service.boot()
        witnessed = []

        def timed_out_then_available(browser, position, url, **fields):
            """Fail the first supplier boundary with the real local transport annotation."""
            if url == heads[0]["url"]:
                self.capture_calls.append(url)
                error = httpx.ReadTimeout("fixture", request=httpx.Request("GET", url))
                error._kac_supplier_failure = FailureContext(
                    "supplier_http", "local", "network_timeout", time.time(),
                    host=heads[0]["host"], transport_error_code="ReadTimeout",
                )
                raise error
            witnessed.append(self.cold_scheduled_cursor())
            return self.capture_canary_card(browser, position, url, **fields)

        self.assertEqual(self.run_refresh(capture=timed_out_then_available)["job_id"], job)
        self.assertEqual(self.capture_calls, [head["url"] for head in heads])
        saved = self.cold_catalogue()
        self.assertEqual(saved["heads"][0], heads[0])
        failed, observed = saved["refresh_attempts"][1::2]
        self.assertEqual((failed["outcome"], failed["reason"]), ("network_error", "supplier_card_network_timeout"))
        self.assertEqual(witnessed, [(saved["product_id"], failed["host"], failed["url"], job,
                                     failed["recorded_refresh"]["operation_id"], failed["catalogue_attempt_revision"])])
        self.assert_cursor_matches(job, observed)
        self.assertEqual(self.cold_control().public(job)["dispatch_state"], "done")
        self.idle_stop()

    def test_scheduled_soft_cutoff_after_reservation_before_adapter_does_not_advance(self):
        """A reserved card may settle cancellation without any adapter entry or progress."""
        from engine.search import session

        job = self.queue_scheduled_refresh(work_seconds=120)
        self.service.boot()
        before = self.cold_catalogue()
        begin = self.catalogue.store.begin_recorded_refresh
        offset = 0.0

        def work_clock():
            """Advance the scheduled clock while the hard lease remains usable."""
            return time.monotonic() + offset

        def reserve_then_exhaust(refresh):
            """Move time only after the actual native reservation succeeds."""
            nonlocal offset
            result = begin(refresh)
            offset = research_deadline() - time.monotonic() + .1
            return result

        with (patch.object(session, "time", Mock(monotonic=work_clock, time=time.time)),
              patch.object(self.catalogue.store, "begin_recorded_refresh", side_effect=reserve_then_exhaust)):
            self.assertEqual(self.run_refresh()["job_id"], job)
        self.assertEqual(self.capture_calls, [])
        self.assert_stopped_attempt(before)
        self.assertIsNone(self.cold_scheduled_cursor())
        self.assertEqual(self.cold_control().public(job)["error_code"], "runner_price_refresh_work_budget")
        self.idle_stop()

    def test_scheduled_early_admission_refusal_does_not_advance(self):
        """A changed fresh head is skipped with no native reservation or position write."""
        job = self.queue_scheduled_refresh()
        self.service.boot()
        begin = self.catalogue.store.begin_recorded_refresh

        def replace_before_reservation(refresh):
            """Commit a competing head before the original begin CAS."""
            self.catalogue.publish(price=120)
            return begin(refresh)

        with patch.object(self.catalogue.store, "begin_recorded_refresh", side_effect=replace_before_reservation):
            self.assertEqual(self.run_refresh()["job_id"], job)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_catalogue()["refresh_attempts"], [])
        self.assertIsNone(self.cold_scheduled_cursor())
        self.assertEqual(self.cold_control().public(job)["refresh_progress"]["skipped"], 1)
        self.idle_stop()

    def test_scheduled_cancel_after_adapter_keeps_previous_cursor(self):
        """A later slot cancelled after entry must preserve the earliest committed position."""
        heads = self.add_canary_second_head()
        first = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], first)
        previous = self.cold_scheduled_cursor()
        before = self.cold_catalogue()["heads"]
        self.service.now[0] += 60
        current = self.queue_scheduled_refresh()
        self.capture_calls.clear()

        def cancel_during_capture(browser, position, url, **fields):
            """Latch actual CONTROL cancellation before a completed no-price return."""
            self.capture_calls.append(url)
            self.control.cancel(current)
            return None, None

        self.assertEqual(self.run_refresh(capture=cancel_during_capture)["job_id"], current)
        self.assertEqual(self.capture_calls, [heads[0]["url"]])
        self.assertEqual(self.cold_catalogue()["heads"], before)
        self.assertEqual(self.cold_scheduled_cursor(), previous)
        self.assertEqual(self.cold_control().public(current)["dispatch_state"], "cancelled")
        self.idle_stop()

    def test_scheduled_fence_expires_under_no_price_writer(self):
        """An under-lock authority refusal cannot move position, even after adapter entry."""
        self.check_scheduled_fence_expiry(after_cursor_write=False)

    def test_scheduled_fence_expires_before_commit(self):
        """A last hard check rolls back an already staged cursor and settlement."""
        self.check_scheduled_fence_expiry(after_cursor_write=True)

    def check_scheduled_fence_expiry(self, *, after_cursor_write: bool) -> None:
        """Expire hard authority at one of two real writer boundaries."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        job = self.queue_scheduled_refresh()
        self.service.boot()
        connection = self.catalogue.store._connection
        expired = []

        def expire():
            """Move CONTROL beyond the current acknowledged lease once."""
            if not expired:
                self.service.now[0] += 31
                expired.append(True)

        def expire_on_cursor_write(statement):
            """Remove hard authority after authorization but before SQLite commit."""
            if statement.lstrip().startswith("INSERT INTO scheduled_refresh_cursor"):
                expire()

        def no_price(browser, position, url, **fields):
            """Record a completed adapter invocation with no price proof."""
            self.capture_calls.append(url)
            return None, None

        @contextmanager
        def expire_after_begin(write=False):
            """Expire the acknowledged fixture lease after SQLite has obtained the writer."""
            with connection(write) as db:
                if write and self.capture_calls and not expired:
                    self.assertTrue(db.in_transaction)
                    if after_cursor_write:
                        db.set_trace_callback(expire_on_cursor_write)
                    else:
                        expire()
                yield db

        with patch.object(self.catalogue.store, "_connection", side_effect=expire_after_begin):
            with self.assertRaises((DispatchError, PriceRefreshExecutionError)):
                self.run_refresh(capture=no_price)
        self.assertEqual(expired, [True])
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.assertIsNone(self.cold_scheduled_cursor())
        self.assertEqual(self.cold_catalogue()["refresh_attempts"][-1]["outcome"], "cancelled")
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.idle_stop()

    def check_scheduled_native_write_loss(self, *, commit: bool, late_soft: bool = False) -> None:
        """Inject before or after actual SQLite COMMIT and check exact read-only reconciliation."""
        from engine.runner_price_refresh import PriceRefreshExecutionError
        from engine.search import session

        self.add_canary_second_head()
        first = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], first)
        previous = self.cold_scheduled_cursor()
        original = self.cold_catalogue()
        self.service.now[0] += 60
        job = self.queue_scheduled_refresh(work_seconds=120)
        self.capture_calls.clear()
        connection = self.catalogue.store._connection
        witnesses = []
        offset = 0.0

        def work_clock():
            """Keep lease and work time independent for the late-soft case."""
            return time.monotonic() + offset

        def capture(browser, position, url, **fields):
            """Enter the first adapter and return a quote or let the enclosing cutoff expire."""
            nonlocal offset
            if late_soft:
                self.capture_calls.append(url)
                offset = research_deadline() - time.monotonic() + .1
                session.bounded_timeout(1)
            return self.capture_canary_card(browser, position, url, **fields)

        @contextmanager
        def perturb_only_cursor_transaction(write=False):
            """Lose ACK for the exact cursor transaction, preserving original SQLite semantics."""
            hit = False
            with connection(write) as db:
                yield db
                if write:
                    row = db.execute("SELECT job_id,operation_id FROM scheduled_refresh_cursor").fetchone()
                    if row is not None and row["job_id"] == job:
                        witnesses.append(row["operation_id"])
                        hit = True
                        if not commit:
                            raise CatalogueStoreError("fixture rolled back")
            if hit:
                raise CatalogueStoreError("fixture reply lost")

        error_type = CatalogueStoreError if commit else PriceRefreshExecutionError
        expected_error = "write acknowledgement was lost" if commit else "runner_price_refresh_native_outcome_uncertain"
        with (patch.object(session, "time", Mock(monotonic=work_clock, time=time.time)),
              patch.object(self.catalogue.store, "_connection", side_effect=perturb_only_cursor_transaction),
              patch.object(self.catalogue.store, "confirm_scheduled_refresh_settlement",
                           wraps=self.catalogue.store.confirm_scheduled_refresh_settlement) as reconcile):
            with self.assertRaisesRegex(error_type, expected_error):
                self.run_refresh(capture=capture)
            reconcile.assert_called_once()
            reconciled, = reconcile.call_args.args
            self.assertEqual((reconciled.job_id, reconciled.refresh.operation_id), (job, witnesses[0]))
        self.assertEqual(len(witnesses), 1)
        latest = self.cold_catalogue()
        attempts = latest["refresh_attempts"][len(original["refresh_attempts"]):]
        self.assertEqual([a["recorded_refresh"]["operation_id"] for a in attempts], witnesses * len(attempts))
        if commit:
            self.assertEqual(len(attempts), 2)
            self.assert_cursor_matches(job, attempts[-1])
            self.assertEqual(attempts[-1]["outcome"], "cancelled" if late_soft else "observed")
        else:
            self.assertEqual(self.cold_scheduled_cursor(), previous)
            self.assertEqual([a["recorded_refresh"]["state"] for a in attempts], ["pending"])
        if late_soft or not commit:
            self.assertEqual(latest["heads"], original["heads"])
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.assertEqual(self.queue_scheduled_refresh(work_seconds=120), job)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.assertEqual(len(self.capture_calls), 1)

    def test_scheduled_rollback_keeps_previous_cursor_and_native_pending(self):
        """Both price/settlement and position roll back when commit fails."""
        self.check_scheduled_native_write_loss(commit=False)

    def test_scheduled_committed_price_survives_lost_native_ack(self):
        """Find the original committed price and cursor without replaying the supplier."""
        self.check_scheduled_native_write_loss(commit=True)

    def test_scheduled_committed_soft_cutoff_survives_lost_native_ack(self):
        """Find the original no-price settlement and cursor after a lost native reply."""
        self.check_scheduled_native_write_loss(commit=True, late_soft=True)

    def test_scheduled_lost_admission_ack_leaves_only_original_pending(self):
        """A missing reservation acknowledgement is reconciled without adapter entry."""
        from engine.runner_price_refresh import PriceRefreshExecutionError

        job = self.queue_scheduled_refresh()
        self.service.boot()
        begin = self.catalogue.store.begin_recorded_refresh

        def lose_after_reservation(refresh):
            """Commit pending with the original operation, then drop its response."""
            self.assertEqual(begin(refresh), "")
            raise CatalogueStoreError("fixture lost reservation acknowledgement")

        with (patch.object(self.catalogue.store, "begin_recorded_refresh", side_effect=lose_after_reservation),
              patch.object(self.catalogue.store, "confirm_scheduled_refresh_settlement",
                           wraps=self.catalogue.store.confirm_scheduled_refresh_settlement) as reconcile):
            with self.assertRaisesRegex(PriceRefreshExecutionError, "runner_price_refresh_native_outcome_uncertain"):
                self.run_refresh()
            reconcile.assert_called_once()
        self.assertEqual(self.capture_calls, [])
        self.assertIsNone(self.cold_scheduled_cursor())
        pending, = self.cold_catalogue()["refresh_attempts"]
        self.assertEqual(pending["recorded_refresh"]["state"], "pending")
        self.assertEqual(reconcile.call_args.args[0].refresh.operation_id,
                         pending["recorded_refresh"]["operation_id"])
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.assertEqual(self.queue_scheduled_refresh(), job)
        self.assertEqual(self.run_refresh()["state"], "idle")

    def test_scheduled_lost_control_complete_ack_preserves_cursor(self):
        """A lost CONTROL reply preserves committed position without a same-job replay."""
        client = DirectControl(self.control)
        action = client.action
        job = self.queue_scheduled_refresh()
        self.service.boot()

        def lose_complete_after_commit(identifier, name, token, fence, **fields):
            """Let the real CONTROL commit, then drop only its terminal transport reply."""
            reply = action(identifier, name, token, fence, **fields)
            if name == "complete":
                raise TimeoutError("fixture lost terminal acknowledgement")
            return reply

        with patch.object(client, "action", side_effect=lose_complete_after_commit):
            with self.assertRaises(TimeoutError):
                self.run_refresh(client=client)
        self.assert_cursor_matches(job, self.cold_catalogue()["refresh_attempts"][-1])
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.assertEqual(self.cold_control().public(job)["dispatch_state"], "done")
        self.assertEqual(self.queue_scheduled_refresh(), job)
        self.assertEqual(self.run_refresh()["state"], "idle")
        self.assertEqual(self.capture_calls, [self.catalogue.url])
        self.idle_stop()

    def test_scheduled_deleted_key_retains_order_with_new_cards(self):
        """A missing cursor head remains a lexical position across insertions on either side."""
        self.add_canary_second_head()
        job = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        cursor = self.cold_scheduled_cursor()
        product, host, deleted = cursor[:3]
        lower = self.catalogue.url.replace("id=7", "id=6")
        higher = self.catalogue.url.replace("id=7", "id=9")
        for url in (lower, higher):
            with patch.object(self.catalogue, "url", url):
                self.catalogue.publish()
        with closing(sqlite3.connect(self.catalogue.store.path)) as db, db:
            db.execute("DELETE FROM heads WHERE product_id=? AND host=? AND url=?", (product, host, deleted))
        self.assertEqual(self.cold_scheduled_cursor(), cursor)
        self.catalogue.store = CatalogueStore(self.catalogue.store.path)
        self.service.now[0] += 60
        job = self.queue_scheduled_refresh()
        self.capture_calls.clear()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        self.assertEqual(self.capture_calls, [higher, lower, self.catalogue.url])
        self.assert_cursor_matches(job, self.cold_catalogue()["refresh_attempts"][-1])
        self.idle_stop()

    def test_scheduled_redirect_keeps_the_request_key(self):
        """A committed redirect advances by the reserved request URL, even after it disappears."""
        from engine.search.card_batch import CardSnapshot
        from engine.search.product_identity import rendered_identity

        requested = self.catalogue.url
        actual = requested.replace("id=7", "id=9")
        job = self.queue_scheduled_refresh()
        self.service.boot()

        def redirected_quote(browser, position, url, **fields):
            """Produce real acquisition facts binding the original request to the final page."""
            self.capture_calls.append(url)
            snapshot, offer = self.catalogue.capture(price=75)
            facts = snapshot.facts()
            facts.update(url=actual, requested_url=url, identity_evidence=rendered_identity(
                url, actual, "Изделие ABC123", "ABC123", "ABC123", "Изделие", "shop.test",
            ))
            offer.url = actual
            offer.source_quote_evidence["url"] = actual
            return CardSnapshot.create(facts), offer

        self.assertEqual(self.run_refresh(capture=redirected_quote)["job_id"], job)
        saved = self.cold_catalogue()
        self.assertEqual([head["url"] for head in saved["heads"]], [actual])
        settlement = saved["refresh_attempts"][-1]
        self.assertEqual((settlement["url"], settlement["source_url"]), (requested, actual))
        self.assert_cursor_matches(job, settlement)
        self.assertEqual(self.cold_scheduled_cursor()[2], requested)
        self.idle_stop()

    def test_scheduled_frontier_spans_native_products_and_hosts(self):
        """Order actual catalogue heads by product then host then the requested URL."""
        from dataclasses import replace
        from engine.test_catalogue import CatalogueTests

        store = self.catalogue.store
        catalogue_fixture = CatalogueTests()
        article = ProductIdentity("article", "XYZ567", "Maker")
        store.acquire_unknown(article, ["s0.test", "s1.test"], owner="fixture")
        expected = [(self.catalogue.identity.key, "shop.test", self.catalogue.url)]
        for host, query in (("s1.test", "b"), ("s0.test", "z"), ("s0.test", "a")):
            url = f"https://{host}/card?id={query}"
            observation = catalogue_fixture.observation(identity=article, url=url, image=False)
            store.append_observation(article.key, replace(observation, supplier_host=host))
            expected.append((article.key, host, url))
        self.assertEqual(
            [(product["product_id"], head["host"], head["url"])
             for product, head in store.scheduled_refresh_cards()],
            sorted(expected),
        )

    def test_scheduled_empty_catalogue_never_opens_adapter(self):
        """A cold empty catalogue completes with zero planned work and no position."""
        self.catalogue.store = CatalogueStore(self.root / "empty-catalogue.sqlite3")
        job = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        terminal = self.cold_control().public(job)
        self.assertEqual((terminal["dispatch_state"], terminal["refresh_progress"]["planned"]), ("done", 0))
        self.assertEqual((self.capture_calls, self.browser_events), ([], []))
        self.assertIsNone(self.cold_scheduled_cursor())
        self.idle_stop()

    def test_scheduled_heads_share_the_cursor_read_transaction(self):
        """A WAL writer committing after cursor read cannot alter that pass's frozen heads."""
        self.add_canary_second_head()
        job = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        original = self.cold_catalogue()
        store = self.catalogue.store
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        reader = CatalogueStore(store.path)
        read_cursor = reader._read_scheduled_refresh_cursor

        def append_after_cursor(db):
            """Publish concurrently through a separate native SQLite connection."""
            cursor = read_cursor(db)
            self.assertIsNotNone(cursor)
            self.catalogue.publish(price=123)
            return cursor

        with patch.object(reader, "_read_scheduled_refresh_cursor", side_effect=append_after_cursor):
            frozen = reader.scheduled_refresh_cards()
        self.assertEqual([head for _, head in frozen], original["heads"])
        self.assertNotEqual(self.cold_catalogue()["heads"], original["heads"])
        self.idle_stop()

    def test_scheduled_cursor_does_not_change_manual_or_canary_order(self):
        """Manual full and pinned and unpinned canary runs leave a settled cursor intact."""
        heads = self.add_canary_second_head()
        job = self.queue_scheduled_refresh()
        self.service.boot()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], job)
        cursor = self.cold_scheduled_cursor()
        self.capture_calls.clear()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["state"], "idle")
        manual = self.queue_refresh()
        self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], manual)
        self.assertEqual(self.capture_calls, [head["url"] for head in heads])
        self.assertEqual(self.cold_scheduled_cursor(), cursor)
        second = self.cold_catalogue()["heads"][-1]
        cases = ((None, heads[0]["url"]), ({
            "product_id": self.catalogue.identity.key,
            "starting_observation_id": second["current"]["observation_id"],
        }, heads[1]["url"]))
        for index, (target, expected) in enumerate(cases):
            self.capture_calls.clear()
            canary = self.control.enqueue_price_refresh(
                f"cursor-canary-case-{index}", work_seconds=180, canary=True, target=target,
            )
            self.assertEqual(self.run_refresh(capture=self.capture_canary_card)["job_id"], canary)
            self.assertEqual(self.capture_calls, [expected])
            self.assertEqual(self.cold_scheduled_cursor(), cursor)
        self.idle_stop()

    def test_scheduled_refresh_equal_quote_is_checked_but_unchanged(self):
        """A newly committed timestamp and observation ID do not imply a price change."""
        before = self.cold_catalogue()["heads"][0]["current"]
        job = self.queue_scheduled_refresh()
        self.service.boot()

        def same_price(browser, position, url, **fields):
            """Extract a new observation using the same actual raw quote."""
            return self.catalogue.capture(price=100)

        self.assertEqual(self.run_refresh(capture=same_price)["job_id"], job)
        current = self.cold_catalogue()["heads"][0]["current"]
        self.assertGreater(current["observed_at"], before["observed_at"])
        self.assertNotEqual(current["observation_id"], before["observation_id"])
        result = self.cold_control().public(job)
        self.assertEqual(result["dispatch_state"], "done")
        self.assertEqual(result["refresh_progress"],
                         {"planned": 1, "checked": 1, "changed": 0, "unchanged": 1,
                          "comparison_unknown": 0, "skipped": 0, "interrupted": 0, "not_reached": 0})
        self.idle_stop()

    def test_scheduled_price_reappearance_compares_current_quote_only_not_last_good(self):
        """A reappearing raw quote counts as changed even when the historical price matches."""
        from engine.test_recorded_refresh import RecordedRefreshTests

        neutral = RecordedRefreshTests()
        neutral.fixture = self.catalogue
        neutral.store = self.catalogue.store
        quote_only = neutral.neutral("ABC123", "Цена по запросу", kind="explicit_price_on_request")
        source_reference = self.catalogue.root / "suppliers.md"
        source_reference.write_text("| ООО Seller | 123 | 7610131367 | https://shop.test |\n")
        with patch("engine.search.whitelist.SUPPLIERS_FILE", source_reference):
            neutral.refresh(quote_only)
        saved = self.cold_catalogue()
        head = saved["heads"][0]
        self.assertIsNone(head["current"]["raw_amount"], saved["refresh_attempts"][-1]["reason"])
        self.assertEqual(head["last_good"]["raw_amount"], 100)
        later = self.queue_scheduled_refresh()
        self.service.boot()

        def reappearing_quote(browser, position, url, **fields):
            """Supply the same raw price that was last seen before the quote-only state."""
            return self.catalogue.capture(price=100)

        self.assertEqual(self.run_refresh(capture=reappearing_quote)["job_id"], later)
        result = self.cold_control().public(later)
        self.assertEqual(result["refresh_progress"]["changed"], 1)
        self.assertEqual(result["refresh_progress"]["comparison_unknown"], 0)
        self.idle_stop()

    def test_scheduled_short_hard_budget_touches_no_sources(self):
        """Reserve finalization time even when the work interval has no usable budget."""
        job = self.queue_scheduled_refresh(work_seconds=60)
        self.service.boot()
        before = self.cold_catalogue()
        self.assertEqual(self.run_refresh()["job_id"], job)
        terminal = self.cold_control().public(job)
        self.assertEqual(terminal["error_code"], "runner_price_refresh_work_budget")
        self.assertEqual(terminal["refresh_progress"]["not_reached"], 1)
        self.assertEqual(terminal["refresh_progress"]["interrupted"], 0)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])
        self.assertEqual(self.cold_catalogue(), before)
        self.assertIsNone(self.cold_scheduled_cursor())
        self.idle_stop()

    def test_scheduled_late_cancel_wins_soft_terminal_ack(self):
        """Cancel at the actual terminal transport boundary without reclassifying the job as error."""
        job = self.queue_scheduled_refresh(work_seconds=60)
        self.service.boot()
        client = DirectControl(self.control)
        action = client.action

        def cancel_before_complete(identifier, name, token, fence, **fields):
            """Record a real CONTROL cancellation after the runner prepares its partial receipt."""
            if name == "complete":
                self.assertEqual(fields["public_snapshot"]["error_code"], "runner_price_refresh_work_budget")
                self.control.cancel(identifier)
            return action(identifier, name, token, fence, **fields)

        with patch.object(client, "action", side_effect=cancel_before_complete):
            self.assertEqual(self.run_refresh(client=client)["job_id"], job)
        terminal = self.cold_control().public(job)
        self.assertEqual(terminal["dispatch_state"], "cancelled")
        self.assertNotIn("error_code", terminal)
        self.assertEqual(terminal["refresh_progress"]["not_reached"], 1)
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.idle_stop()

    def test_scheduled_raced_head_refusal_is_checked_not_a_skip(self):
        """Distinguish a post-reservation native CAS failure from a never-admitted card."""
        job = self.queue_scheduled_refresh()
        self.service.boot()

        def competing_head(browser, position, url, **fields):
            """Commit a competing native head before the scheduled quote reaches its CAS."""
            snapshot, offer = self.catalogue.capture(price=120)
            test_catalogue_producer.publish_snapshot(
                CatalogueStore(self.catalogue.store.path), self.catalogue.identity, self.catalogue.pos,
                snapshot, offer=offer, image_store=self.catalogue.images,
            )
            return self.catalogue.capture(price=80)

        self.assertEqual(self.run_refresh(capture=competing_head)["job_id"], job)
        latest = self.cold_catalogue()
        terminal = self.cold_control().public(job)
        self.assertEqual(latest["heads"][0]["current"]["raw_amount"], 120)
        self.assertEqual(latest["refresh_attempts"][-1]["reason"], "refresh_head_changed")
        self.assertEqual(terminal["refresh_progress"],
                         {"planned": 1, "checked": 1, "changed": 0, "unchanged": 0,
                          "comparison_unknown": 0, "skipped": 0, "interrupted": 0, "not_reached": 0})
        self.idle_stop()

    def test_scheduled_model_stop_keeps_earlier_settlement_and_typed_failure(self):
        """Return the acknowledged first result and keep a model account stop primary."""
        from engine.llm import LLMAccountError

        self.add_canary_second_head()
        job = self.queue_scheduled_refresh()
        self.service.boot()

        def account_stops_second_card(browser, position, url, **fields):
            """Supply one valid quote before a typed, synthetic account refusal."""
            if self.capture_calls:
                raise LLMAccountError(402, provider="Cloud.ru")
            return self.capture_canary_card(browser, position, url, **fields)

        self.assertEqual(self.run_refresh(capture=account_stops_second_card)["job_id"], job)
        terminal = self.cold_control().public(job)
        self.assertEqual(terminal["error_code"], "runner_price_refresh_stopped")
        self.assertEqual(terminal["model_failure"], {"type": "llm_insufficient_balance", "http_status": 402})
        self.assertEqual((terminal["refresh_progress"]["checked"], terminal["refresh_progress"]["interrupted"]),
                         (1, 1))
        self.assertEqual(terminal["observed_cards"], 1)
        earlier, stopped = self.cold_catalogue()["refresh_attempts"][1::2]
        self.assertEqual(stopped["outcome"], "account_error")
        self.assert_cursor_matches(job, earlier)
        self.idle_stop()

    def test_scheduled_progress_is_closed_and_bound_to_terminal(self):
        """Refuse invalid counters, nonterminal publication and a manual job claiming scheduled evidence."""
        job = self.queue_refresh()
        self.service.boot()
        claim = self.control.claim("fixture", self.control.seal)
        token, fence = claim["lease_token"], claim["fence"]
        self.control.begin(job, token, fence)
        progress = {"planned": 1, "checked": 0, "changed": 0, "unchanged": 0, "comparison_unknown": 0,
                    "skipped": 0, "interrupted": 0, "not_reached": 1}
        snapshot = dict(job_id=job, command=KIND, status="error", partial=True, recorded_cards=0,
                        observed_cards=0, refresh_progress=progress, error_code="runner_price_refresh_work_budget")
        for invalid in (dict(progress, checked=False), dict(progress, not_reached=2), dict(progress, url="private")):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ProtocolError, "runner_refresh_progress_invalid"):
                    public_snapshot(dict(snapshot, refresh_progress=invalid), job)
        with self.assertRaisesRegex(DispatchError, "runner_refresh_progress_terminal_only"):
            self.control.checkpoint(job, token, fence, 1, snapshot)
        with self.assertRaisesRegex(DispatchError, "runner_refresh_progress_unbound"):
            self.control.complete(job, token, fence, [], snapshot, "error")
        self.assertEqual(self.cold_control().public(job)["dispatch_state"], "started")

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
        """Cancel the scheduled producer after lookup and before its adapter call."""
        before = self.cold_catalogue()
        refresh = self.queue_scheduled_refresh()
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
        self.assertIsNone(self.cold_scheduled_cursor())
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
