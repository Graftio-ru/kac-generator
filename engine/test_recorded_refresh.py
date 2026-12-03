"""Offline stock price lifecycle through the recorded-card producer and cold SQLite."""
import hashlib
import json
import time
import unittest
import uuid
from unittest.mock import patch

import httpx

from . import test_catalogue_producer
from .search.catalogue import CatalogueStore, CatalogueStoreError
from .search.catalogue_producer import refresh_recorded
from .search.catalogue_projection import project_product
from .search.failure_policy import FailureContext


class RecordedRefreshTests(unittest.TestCase):
    """Retained source frames establish what the updater may publish."""

    def setUp(self):
        """Own one test product and an approved synthetic seller to qualify its price."""
        self.fixture = test_catalogue_producer.CatalogueProducerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.identity = self.fixture.identity
        self.url = self.fixture.url
        reference = self.fixture.root / "suppliers.md"
        reference.write_text("| ООО Seller | 123 | 7610131367 | https://shop.test |\n")
        supplier_patch = patch("engine.search.whitelist.SUPPLIERS_FILE", reference)
        supplier_patch.start()
        self.addCleanup(supplier_patch.stop)
        self.initial = self.fixture.publish(stamp=time.time() - 100)
        self.assertEqual(self.projected_prices(), [100])

    def cold_product(self):
        """Reload the durable product from independent connections and include its history."""
        return CatalogueStore(self.store.path).lookup(self.identity, include_history=True)

    def projected_prices(self):
        """Read the real price selection from a new store with no fixture projection mock."""
        cold = CatalogueStore(self.store.path)
        result = project_product(cold, self.identity, self.fixture.pos)
        return [offer.price_with_vat for offer in result.offers]

    def refresh(self, capture, *, store=None):
        """Run one production recorded refresh over the injected supplier observations."""
        with patch("engine.search.agent.CACHE_DIR", self.fixture.root):
            return refresh_recorded(store or self.store, browser=object(),
                                    image_store=self.fixture.images, capture=capture)

    def neutral(self, article, text, *, kind="partial"):
        """Return a capture callback delivering an immutable, owner-bound neutral frame."""
        def deliver(browser, position, url, *, neutral_sink):
            """Persist the framed same-generation primary text before returning no quote."""
            title = f"Изделие {article}"
            stamp = time.time()
            fields = dict(owner_bound=True, owner_truncated=False, main_title=title, article=article,
                          owner_text=f"{title}\nАртикул: {article}\n{text}", purchase_text=text,
                          observed_at=stamp, document_url=url)
            path = self.fixture.root / "main_facts" / f"{uuid.uuid4().hex}.json"
            path.parent.mkdir(exist_ok=True)
            base_url = url.split("?", 1)[0]
            data = json.dumps(dict(fields, version=1, role="main_card_facts", requested_url=base_url,
                                   document_url=base_url)).encode()
            path.write_bytes(data)
            neutral_sink(dict(coherent={**fields, "kind": kind}, requested_url=url,
                              source=dict(ref=str(path.relative_to(self.fixture.root)),
                                          sha256=hashlib.sha256(data).hexdigest(), observed_at=stamp),
                              identity_observation=dict(main_title=title, main_article=article,
                                                        canonical_url=url, observed_at=stamp)))
            return None, None
        return deliver

    def assert_initial_price(self):
        """Verify that a settled failure preserved the exact current and history reference."""
        product = self.cold_product()
        head = product["heads"][0]
        self.assertEqual(head["current"], self.initial.payload())
        self.assertEqual(head["last_good"], self.initial.payload())
        self.assertEqual(product["history"], [self.initial.payload()])
        self.assertEqual(self.projected_prices(), [100])

    def test_partial_and_foreign_frames_preserve_price(self):
        """Incomplete DOM and another article do not remove a price or refresh its date."""
        cases = (
            (self.neutral("ABC123", ""), "no_new_owned_facts"),
            (self.neutral("OTHER999", "Цена по запросу"), "refresh_identity_unconfirmed"),
        )
        for capture, reason in cases:
            with self.subTest(reason=reason):
                self.refresh(capture)
                self.assert_initial_price()
                attempt = self.cold_product()["refresh_attempts"][-1]
                self.assertEqual(attempt["outcome"], "parse_error")
                self.assertEqual(attempt["reason"], reason)
                self.assertIsNone(attempt["observation_id"])

    def test_bound_quote_only_excludes_price_and_keeps_history(self):
        """Only verified quote-only evidence moves the current pointer to an unpriced observation."""
        outcome, = self.refresh(self.neutral("ABC123", "Цена по запросу", kind="explicit_price_on_request"))
        product = self.cold_product()
        head = product["heads"][0]
        self.assertEqual(outcome["outcome"], "observed")
        self.assertEqual(head["current"]["state"], "unpriced")
        self.assertEqual(head["last_good"], self.initial.payload())
        self.assertEqual(len(product["history"]), 2)
        notice, = product["coverage"]["shop.test"]["diagnostics"]
        self.assertEqual(notice["code"], "price_on_request")
        self.assertEqual(notice["observation_id"], head["current"]["observation_id"])
        self.assertEqual(notice["observed_at"], head["current"]["observed_at"])
        self.assertEqual(product["refresh_attempts"][-1]["observation_id"], notice["observation_id"])
        self.assertEqual(self.projected_prices(), [])
        self.assertEqual(
            [event["recorded_refresh"]["state"] for event in product["refresh_attempts"]],
            ["pending", "settled"],
        )
        current = CatalogueStore(self.store.path).lookup(self.identity)
        attempt, = current["refresh_attempts"]
        self.assertEqual(attempt["recorded_refresh"]["state"], "settled")

        def reappeared(browser, position, url, **kwargs):
            """Use the last observed denomination to check a price that has reappeared."""
            self.assertEqual(position.unit, "шт")
            return self.fixture.capture(price=120)

        self.refresh(reappeared)
        self.assertEqual(self.projected_prices(), [120])

    def test_out_of_stock_and_unconfirmed_absence_leave_current_price(self):
        """Availability or a search miss cannot act as confirmed quote-only evidence."""
        from .search import agent

        def absent(*args, **kwargs):
            """Record a real diagnostic shape without returning admissible source facts."""
            agent._CARD_DIAGNOSTICS.get().append(dict(url=self.url, code="not_found", reason="PRIVATE"))
            return None, None

        for capture in (self.neutral("ABC123", "Нет в наличии"), absent):
            outcome, = self.refresh(capture)
            self.assertEqual(outcome["outcome"], "parse_error")
            self.assert_initial_price()
            self.assertNotIn("PRIVATE", str(self.cold_product()["refresh_attempts"][-1]))

    def test_transport_failures_are_safe_and_later_price_replaces_both_directions(self):
        """Timeout, 503 and challenge settle without poisoning a later independent pass."""
        request = httpx.Request("GET", self.url)
        failures = (
            (httpx.ReadTimeout("PRIVATE", request=request), "network_timeout", None),
            (httpx.HTTPStatusError("PRIVATE", request=request, response=httpx.Response(503, request=request)),
             "http_unavailable", 503),
            (httpx.HTTPStatusError("PRIVATE", request=request, response=httpx.Response(403, request=request)),
             "bot_protection", 403),
        )
        for failure, cause, status in failures:
            failure._kac_supplier_failure = FailureContext(
                "supplier_http", "local", cause, time.time(), status=status, host="shop.test",
            )

            def fail(*args, **kwargs):
                """Raise the classified synthetic supplier failure before any observation."""
                raise failure

            with self.subTest(cause=cause):
                self.refresh(fail)
                self.assert_initial_price()
                attempt = self.cold_product()["refresh_attempts"][-1]
                self.assertEqual(attempt["reason"], "supplier_card_" + cause)
                self.assertNotIn("PRIVATE", str(attempt))
        for price in (80, 120):
            def observed(*args, **kwargs):
                """Deliver a newer ordinary snapshot at the next fixture price."""
                return self.fixture.capture(price=price)

            self.refresh(observed)
            self.assertEqual(self.projected_prices(), [price])
            product = self.cold_product()
            self.assertEqual(product["heads"][0]["current"]["raw_amount"], price)
            self.assertEqual(product["refresh_attempts"][-1]["observation_id"],
                             product["heads"][0]["current"]["observation_id"])

    def test_raced_newer_head_refuses_stale_operation_even_with_later_observation(self):
        """A losing operation cannot overwrite a concurrent head using a later timestamp."""
        def race(*args, **kwargs):
            """Commit a competing native write while the refresh is outside its transaction."""
            snapshot, offer = self.fixture.capture(price=120)
            competing = test_catalogue_producer.publish_snapshot(
                CatalogueStore(self.store.path), self.identity, self.fixture.pos,
                snapshot, offer=offer, image_store=self.fixture.images,
            )
            self.assertGreater(competing.observed_at, self.initial.observed_at)
            later, later_offer = self.fixture.capture(price=80)
            self.assertGreater(later.facts()["captured_at"], competing.observed_at)
            return later, later_offer

        self.refresh(race)
        product = self.cold_product()
        self.assertEqual(self.projected_prices(), [120])
        self.assertEqual(len(product["history"]), 2)
        self.assertEqual(product["refresh_attempts"][-1]["reason"], "refresh_head_changed")

    def test_unknown_ack_keeps_durable_claim_and_bars_physical_repeat(self):
        """A failed terminal write leaves an unresolved claim across a cold restart."""
        calls = []

        def capture(*args, **kwargs):
            """Record each simulated physical capture without changing the saved price."""
            calls.append(1)
            return None, None

        def lost_ack(*args, **kwargs):
            """Model an unavailable terminal persistence acknowledgement."""
            raise CatalogueStoreError("PRIVATE")

        with patch.object(self.store, "record_refresh_attempt", side_effect=lost_ack):
            with self.assertRaises(CatalogueStoreError):
                self.refresh(capture)
        self.assert_initial_price()
        cold = CatalogueStore(self.store.path)
        self.refresh(capture, store=cold)
        self.assertEqual(calls, [1])
        self.assert_initial_price()
        stored, = self.cold_product()["refresh_attempts"]
        self.assertEqual(stored["recorded_refresh"]["state"], "pending")
        # A maintenance reservation does not become an ordinary acquisition journal entry.
        admission = cold.card_operation(self.identity.key, "shop.test", self.url, operation_id=uuid.uuid4().hex)
        self.assertTrue(admission["allowed"])

    def test_unknown_admission_ack_leaves_zero_physical_attempts(self):
        """A lost acknowledgement immediately after reservation must halt before capture."""
        begin = self.store.begin_recorded_refresh
        dispatched = []

        def capture(*args, **kwargs):
            """Count any physical capture attempted without confirmed admission."""
            dispatched.append(1)
            return None, None

        def lose_admission_ack(refresh):
            """Commit a real reservation, then lose the caller's acknowledgement."""
            self.assertEqual(begin(refresh), "")
            raise CatalogueStoreError("PRIVATE")

        with patch.object(self.store, "begin_recorded_refresh", side_effect=lose_admission_ack):
            with self.assertRaises(CatalogueStoreError):
                self.refresh(capture)
        self.refresh(capture, store=CatalogueStore(self.store.path))
        self.assertEqual(dispatched, [])
        self.assert_initial_price()

    def test_atomic_settlement_failure_rolls_back_observation_and_blocks_repeat(self):
        """A lost publication acknowledgement cannot leave an unjournaled new price."""
        calls = []

        def capture(*args, **kwargs):
            """Deliver a valid new price and count physical capture invocations."""
            calls.append(1)
            return self.fixture.capture(price=80)

        with patch.object(self.store, "_settle_recorded_refresh", side_effect=CatalogueStoreError("PRIVATE")):
            with self.assertRaises(CatalogueStoreError):
                self.refresh(capture)
        self.assert_initial_price()
        cold = CatalogueStore(self.store.path)
        blocked, = self.refresh(capture, store=cold)
        self.assertEqual(blocked["reason"], "refresh_prior_operation_unknown")
        self.assertEqual(calls, [1])
        self.assert_initial_price()

    def run_refresh_cli(self, photo_capture=None, *, price_capture=None):
        """Run the CLI with instrumented suppliers and an optional canonical proof job."""
        import io
        from contextlib import nullcontext, redirect_stdout

        from .research_publication import IntegrationStore
        from .run_catalogue_refresh import main
        from .schemas import PositionIn

        job_id = "123456789abc"
        jobs_dir = self.fixture.root / "jobs"
        arguments = ["--catalogue", str(self.store.path)]
        if photo_capture is not None:
            arguments += ["--jobs-dir", str(jobs_dir), "--proof-job", job_id]
        if photo_capture is not None and not jobs_dir.exists():
            jobs = IntegrationStore(jobs_dir)
            try:
                position = PositionIn.model_validate(self.fixture.pos.model_dump())
                jobs.create_job(job_id, [position.model_dump(mode="json")], ["shop.test"])
            finally:
                jobs.close()
        calls = []

        def price(browser, position, url, **kwargs):
            """Count price-stage navigation and deliver controlled evidence if supplied."""
            calls.append(("price", url))
            if price_capture is not None:
                return price_capture(browser, position, url, **kwargs)
            return None, None

        def photo(browser, position, url, **kwargs):
            """Count photo-stage navigation before handing back controlled primary facts."""
            calls.append(("photo", url))
            self.assertIsNotNone(photo_capture, "Standalone refresh requested a photo")
            return photo_capture(browser, position, url, **kwargs)

        output = io.StringIO()
        with (
            patch("engine.config.CACHE_DIR", self.fixture.root),
            patch("engine.search.agent.CACHE_DIR", self.fixture.root),
            patch("engine.search.card_attachments.collect_current", side_effect=price),
            patch("engine.search.card_attachments.capture_current", side_effect=photo),
            redirect_stdout(output),
        ):
            status = main(
                arguments,
                image_store=self.fixture.images,
                browser_factory=lambda: nullcontext(object()),  # A browser token with no network access.
            )
        self.assertEqual(status, 0)
        return json.loads(output.getvalue())["results"], calls

    def test_proof_job_out_of_stock_photo_preserves_price_and_date(self):
        """Proof-only refresh may see an unavailable card after the price stage finds no facts."""
        from .search import agent

        def unavailable(browser, position, url, *, neutral_sink, **kwargs):
            """Deliver the same product's stock rejection and its retained native frame."""
            agent._CARD_DIAGNOSTICS.get().append(dict(url=url, code="out_of_stock", reason="Нет в наличии"))
            return self.neutral("ABC123", "Нет в наличии")(browser, position, url, neutral_sink=neutral_sink)

        report, calls = self.run_refresh_cli(unavailable)
        self.assertEqual(calls, [("price", self.url), ("photo", self.url)])
        self.assertEqual(report["prices"][0]["outcome"], "parse_error")
        self.assert_initial_price()
        self.assertEqual(report["proofs"]["positions"][0]["failures"][0]["reason"], "refresh_out_of_stock")
        journal = self.cold_product()["refresh_attempts"]
        self.assertEqual([entry["recorded_refresh"]["state"] for entry in journal],
                         ["pending", "settled", "pending", "settled"])
        self.assertEqual(journal[-1]["reason"], "refresh_out_of_stock")
        self.assertTrue(all("card_operation" not in entry for entry in journal))

    def test_proof_job_does_not_capture_durable_pending_card_after_reopen(self):
        """Neither price nor photo may revisit a source with an unknown maintenance acknowledgement."""
        from .search.catalogue import RecordedRefresh

        refresh = RecordedRefresh(self.identity.key, "shop.test", self.url,
                                  self.initial.observation_id, uuid.uuid4().hex, time.time())
        self.assertEqual(self.store.begin_recorded_refresh(refresh), "")
        journal_before = self.cold_product()["refresh_attempts"]

        def no_evidence(*args, **kwargs):
            """Return no facts if an implementation reaches the forbidden adapter."""
            return None, None

        report, calls = self.run_refresh_cli(no_evidence)
        self.assertEqual(calls, [])
        self.assert_initial_price()
        self.assertEqual(report["prices"][0]["reason"], "refresh_prior_operation_unknown")
        self.assertEqual(report["proofs"]["positions"][0]["failures"][0]["reason"],
                         "refresh_prior_operation_unknown")
        self.assertEqual(self.cold_product()["refresh_attempts"], journal_before)

    def test_proof_job_publishes_current_photo_and_reuses_one_journal(self):
        """Confirmed photo evidence at the same price can replace the selected head."""
        from PIL import Image

        from .search.card_attachments import CaptureFinancialOutcome, CaptureFinancialResult
        from .search.card_batch import CardSnapshot
        from .search.catalogue_projection import catalogue_scope
        from .search.selected_proofs import price_candidates, proof_ready

        def photographed(browser, position, url, *, financial_outcome, **kwargs):
            """Return a current price frame carrying real PNG bytes and binding metadata."""
            snapshot, offer = self.fixture.capture(price=100)
            facts = snapshot.facts()
            path = self.fixture.root / "captured-photo.png"
            Image.new("RGB", (20, 10), "white").save(path)
            context = dict(version=1, role="review_context", filename=path.name,
                           sha256=hashlib.sha256(path.read_bytes()).hexdigest(), url=url,
                           captured_at=time.time(), width=20, height=10, document_width=20,
                           document_height=10, truncated=False)
            facts.update(screenshot_context=str(path), context_capture_evidence=context)
            financial_outcome(CaptureFinancialResult(CaptureFinancialOutcome.ACCEPTED))
            return CardSnapshot.create(facts), offer

        report, calls = self.run_refresh_cli(photographed)
        self.assertEqual(calls, [("price", self.url), ("photo", self.url)])
        self.assertEqual(report["proofs"]["positions"][0]["attachments"], 1)
        product = self.cold_product()
        head, = product["heads"]
        self.assertEqual(head["current"]["raw_amount"], 100)
        self.assertNotEqual(head["current"]["observation_id"], self.initial.observation_id)
        self.assertEqual(head["current"], head["last_good"])
        self.assertGreater(head["current"]["observed_at"], self.initial.observed_at)
        self.assertEqual(product["history"], [self.initial.payload(), head["current"]])
        self.assertEqual(product["refresh_attempts"][-1]["observation_id"], head["current"]["observation_id"])
        self.assertTrue(all("card_operation" not in entry for entry in product["refresh_attempts"]))
        cold = CatalogueStore(self.store.path)
        with patch("engine.config.CACHE_DIR", self.fixture.root), catalogue_scope(cold):
            candidate, = price_candidates(project_product(cold, self.identity, self.fixture.pos))
            self.assertEqual(candidate.price_with_vat, 100)
            self.assertEqual(candidate.catalogue_observed_at, head["current"]["observed_at"])
            self.assertTrue(proof_ready(candidate, self.fixture.pos))

    def test_proof_job_respects_older_ordinary_capture_pending(self):
        """Block both scheduled entry points while the exact ordinary card claim is pending."""
        self.assertTrue(self.store.card_operation(
            self.identity.key, "shop.test", self.url, operation_id=uuid.uuid4().hex,
        )["allowed"])
        before = self.cold_product()

        def no_evidence(*args, **kwargs):
            """Return no facts if a regression navigates despite the pre-upgrade claim."""
            return None, None

        for photo_capture in (None, no_evidence):
            with self.subTest(proof_job=photo_capture is not None):
                report, calls = self.run_refresh_cli(photo_capture, price_capture=no_evidence)
                self.assertEqual(calls, [])
                self.assertEqual(self.cold_product(), before)
                self.assertEqual(report["prices"][0]["reason"], "refresh_prior_operation_unknown")
                if photo_capture is not None:
                    self.assertEqual(report["proofs"]["positions"][0]["failures"][0]["reason"],
                                     "refresh_prior_operation_unknown")
                self.assert_initial_price()

    def test_scheduled_refresh_resumes_after_native_ordinary_resolution(self):
        """Resume this card only after its ordinary observation is published and acknowledged."""
        operation = uuid.uuid4().hex
        self.assertTrue(self.store.card_operation(
            self.identity.key, "shop.test", self.url, operation_id=operation,
        )["allowed"])
        self.assertTrue(self.store.card_operation(
            self.identity.key, "shop.test", self.url.replace("id=7", "id=99"),
            operation_id=uuid.uuid4().hex,
        )["allowed"])
        snapshot, offer = self.fixture.capture(price=100)
        observed = test_catalogue_producer.publish_snapshot(
            self.store, self.identity, self.fixture.pos, snapshot, offer=offer,
            image_store=self.fixture.images, observation_id=operation,
        )
        self.assertTrue(self.store.card_operation(
            self.identity.key, "shop.test", self.url, operation_id=operation,
            resolve=True, evidence={"basis": "observation"},
        )["allowed"])

        def reprice(*args, **kwargs):
            """Read a fresh valid price once the exact ordinary claim is resolved."""
            return self.fixture.capture(price=120)

        report, calls = self.run_refresh_cli(price_capture=reprice)
        self.assertEqual(calls, [("price", self.url)])
        self.assertEqual(report["prices"][0]["outcome"], "observed")
        self.assertEqual(self.projected_prices(), [120])
        product = self.cold_product()
        head, = product["heads"]
        self.assertEqual(head["current"], head["last_good"])
        self.assertGreater(head["current"]["observed_at"], observed.observed_at)
        self.assertEqual(product["history"], [self.initial.payload(), observed.payload(), head["current"]])
        scheduled = [item for item in product["refresh_attempts"] if "recorded_refresh" in item]
        pending, settled = scheduled
        self.assertEqual(pending["recorded_refresh"]["state"], "pending")
        self.assertEqual(settled["recorded_refresh"]["state"], "settled")
        self.assertEqual(settled["observation_id"], head["current"]["observation_id"])
