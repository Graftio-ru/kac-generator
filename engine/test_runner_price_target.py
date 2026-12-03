"""Private target admission through the real dispatcher and cold native/control readers."""
import json
import sqlite3
from unittest.mock import patch

from fastapi.testclient import TestClient

from . import app, test_runner_price_refresh as fixtures
from .runner_control import DispatchError
from .runner_executor import RunnerExecutionError
from .runner_price_refresh import PriceRefreshExecutionError
from .runner_protocol import ProtocolError, command, digest


class PinnedPriceRefreshTests(fixtures.PriceRefreshTests):
    """Use disposable catalogues with two valid heads and no physical supplier calls."""

    def target(self, head):
        """Create a command pin from the exact fixture head's opaque identifiers."""
        return dict(product_id=self.catalogue.identity.key,
                    starting_observation_id=head["current"]["observation_id"])

    def enqueue_target(self, target):
        """Submit the target through the private service-owned entrance."""
        return self.control.enqueue_price_refresh(fixtures.KEY, work_seconds=180, canary=True, target=target)

    def test_pinned_target_chooses_nonfirst_head(self):
        """The target rather than default head order governs the only admitted capture."""
        first, second = self.add_canary_second_head()
        target = self.target(second)
        job = self.enqueue_target(target)
        self.service.boot()
        nominations = []

        def capture(browser, position, url, **fields):
            """Read the witnessed nomination before delivering an exact fixture observation."""
            nominations.append(self.cold_control().public(job)["canary"])
            return self.capture_canary_card(browser, position, url, **fields)

        with patch.object(self.catalogue.store, "first_recorded_product",
                          side_effect=AssertionError("pinned canary selected the default head")):
            self.assertEqual(self.run_refresh(capture=capture)["job_id"], job)
        self.assertEqual(self.capture_calls, [second["url"]])
        cold = self.cold_catalogue()
        by_url = {head["url"]: head for head in cold["heads"]}
        self.assertEqual(by_url[first["url"]], first)
        updated = by_url[second["url"]]["current"]
        self.assertEqual(updated["raw_amount"], 80)
        self.assertGreater(updated["observed_at"], second["current"]["observed_at"])
        pending, attempt = cold["refresh_attempts"]
        self.assertEqual(pending["recorded_refresh"]["current_id"], target["starting_observation_id"])
        state = self.cold_control().public(job)
        card = self.assert_canary_receipt(state, attempt, updated, adapter="returned")
        self.assertEqual(card["target"], target)
        self.assertEqual(nominations[0]["target"], target)
        self.assertNotIn(second["url"], json.dumps(card))
        self.verify_successor_foreground_and_idle()

    def assert_target_skip(self, job, target, reason, before):
        """Check exact durable refusal, no supplier I/O, and no refresh price or journal writes."""
        result = self.cold_control().public(job)
        self.assertEqual((result["dispatch_state"], result["recorded_cards"], result["observed_cards"]),
                         ("done", 0, 0))
        card = result["canary"]
        self.assertEqual((card["state"], card["admitted"], card["adapter"], card["outcome"]),
                         ("skipped", False, "not_called", reason))
        self.assertEqual(card["target"], target)
        self.assertNotIn("attempt_id", card)
        self.assertEqual(self.cold_runner(job), "acknowledged")
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.cold_catalogue(), before)
        self.assertFalse(self.catalogue.store.has_pending_recorded_refresh())

    def test_pinned_absent_target_skips_without_starting_browser(self):
        """An unknown observation in a real product must never fall back to the first head."""
        before = self.cold_catalogue()
        target = dict(product_id=self.catalogue.identity.key, starting_observation_id="f" * 32)
        job = self.enqueue_target(target)
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        self.assert_target_skip(job, target, "refresh_target_not_current", before)
        self.assertEqual(self.browser_events, [])
        self.verify_successor_foreground_and_idle()

    def test_pinned_old_observation_is_skipped(self):
        """A real historical observation cannot authorize capturing its replacement."""
        target = self.target(self.cold_catalogue()["heads"][0])
        self.catalogue.publish(price=82)
        newer = self.cold_catalogue()
        job = self.enqueue_target(target)
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        self.assert_target_skip(job, target, "refresh_target_not_current", newer)
        self.assertEqual(self.browser_events, [])
        self.idle_stop()

    def test_pinned_read_to_reserve_race_refuses_without_attempt(self):
        """A real competing publication before SQLite reservation fails the existing CAS."""
        target = self.target(self.cold_catalogue()["heads"][0])
        job = self.enqueue_target(target)
        self.service.boot()
        reserve = self.catalogue.store.begin_recorded_refresh
        concurrent = []

        def publish_before_reserve(refresh):
            """Change the target atomically after selection and before the original begin."""
            self.assertEqual(refresh.current_id, target["starting_observation_id"])
            self.catalogue.publish(price=83)
            concurrent.append(self.cold_catalogue())
            return reserve(refresh)

        with patch.object(self.catalogue.store, "begin_recorded_refresh", side_effect=publish_before_reserve):
            self.assertEqual(self.run_refresh()["job_id"], job)
        self.assertEqual(len(concurrent), 1)
        self.assert_target_skip(job, target, "refresh_head_changed", concurrent[0])
        self.verify_successor_foreground_and_idle()

    def test_pinned_target_has_closed_shape_private_authority_and_sealed_hash(self):
        """Reject foreign fields and altered targets without changing an existing immutable request."""
        first, second = self.add_canary_second_head()
        target = self.target(first)
        envelope = {**fixtures.COMMAND, "payload": {"canary": True, "target": target}}
        self.assertEqual(command(envelope), envelope)
        for payload in ({"target": target}, {"canary": False, "target": target}, {"canary": True, "target": None},
                        {"canary": True, "target": {**target, "url": self.catalogue.url}},
                        {"canary": True, "target": {**target, "starting_observation_id": "A" * 32}},
                        {"canary": True, "target": {"product_id": target["product_id"]}}):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                command({**fixtures.COMMAND, "payload": payload})
        with self.assertRaisesRegex(DispatchError, "runner_service_command_refused"):
            self.control.enqueue(envelope, fixtures.KEY, fixtures.ACTOR)
        with (patch.object(app, "_remote_control", return_value=True),
              patch.object(app, "_runner_store", return_value=self.control),
              TestClient(app.app) as client):
            result = client.post("/research", json=envelope, headers={"Idempotency-Key": fixtures.KEY})
            self.assertEqual(result.status_code, 422)
        self.assertEqual(self.control.power_demand()["queued"], 0)
        with self.assertRaisesRegex(DispatchError, "runner_price_refresh_payload_invalid"):
            self.control.enqueue_price_refresh(fixtures.KEY, work_seconds=180, target=target)

        job = self.enqueue_target(target)
        self.assertEqual(self.enqueue_target(dict(reversed(tuple(target.items())))), job)
        with self.assertRaisesRegex(DispatchError, "idempotency_conflict"):
            self.enqueue_target(self.target(second))
        with sqlite3.connect(f"{self.control.path.as_uri()}?mode=ro", uri=True) as db:
            stored, request_hash = db.execute("SELECT input,request_sha FROM dispatch WHERE id=?", (job,)).fetchone()
        self.assertEqual(json.loads(stored), envelope)
        self.assertEqual(request_hash, digest(envelope))

        self.service.boot()
        claim = self.control.claim("test-runner-pinned", self.control.seal)
        claim["request"]["payload"]["target"] = self.target(second)
        with self.assertRaisesRegex(RunnerExecutionError, "runner_claim_changed"):
            self.executor().execute(claim, self.control.seal)
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])

    def test_pinned_observation_does_not_authorize_another_product(self):
        """The known observation ID alone cannot select a card for a different product."""
        before = self.cold_catalogue()
        target = self.target(before["heads"][0])
        target["product_id"] = "f" * 64
        job = self.enqueue_target(target)
        self.service.boot()
        self.assertEqual(self.run_refresh()["job_id"], job)
        self.assert_target_skip(job, target, "refresh_target_not_current", before)
        self.assertEqual(self.browser_events, [])
        self.idle_stop()

    def test_control_refuses_terminal_target_different_from_sealed_input(self):
        """Terminal evidence cannot overwrite the target or substitute the nomination."""
        first, second = self.add_canary_second_head()
        target = self.target(second)
        job = self.enqueue_target(target)
        self.service.boot()
        claim = self.control.claim("test-runner-pinned", self.control.seal)
        token, fence = claim["lease_token"], claim["fence"]
        self.control.begin(job, token, fence)
        for card in (
                {"target": self.target(first), "admitted": False},
                {"target": target, "admitted": True, **self.target(first)},
        ):
            with self.subTest(card=card), self.assertRaisesRegex(
                    DispatchError, "runner_price_refresh_target_receipt_mismatch"):
                self.control.complete(job, token, fence, [], {"job_id": job, "canary": card}, "done")
        self.assertEqual(self.cold_control().public(job)["dispatch_state"], "started")
        self.assertEqual(self.capture_calls, [])

    def test_control_begin_rejects_recomputed_claim_digest_before_supplier(self):
        """A changed claim with an internally consistent digest cannot override CONTROL's original request."""
        first, second = self.add_canary_second_head()
        job = self.enqueue_target(self.target(second))
        before = self.cold_catalogue()
        self.service.boot()
        claim = self.control.claim("test-runner-pinned", self.control.seal)
        claim["request"]["payload"]["target"] = self.target(first)
        claim["input_sha256"] = digest(claim["request"])
        with self.assertRaisesRegex(PriceRefreshExecutionError, "runner_price_refresh_begin_unconfirmed"):
            self.executor().execute(claim, self.control.seal)
        self.assertEqual(self.cold_runner(job), "uncertain")
        self.assertEqual(self.capture_calls, [])
        self.assertEqual(self.browser_events, [])
        self.assertEqual(self.cold_catalogue(), before)
