"""Exercise private source retention with native capture and local S3 boundaries."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from .search.acquisition_source_archive import (
    CaptureSourceArchive, MAX_ATTEMPTS_PER_INVOCATION, valid_receipt, verified_members,
)
from .search.card_batch import CardSnapshot
from .search.product_identity import card_host
from .search import http_card


def _hash(raw):
    """Hash exact fixture bytes as the source readers do."""
    return hashlib.sha256(raw).hexdigest()


class LocalBucket:
    """Keep immutable objects available after the fixture runner is removed."""

    def __init__(self, *, fail=False, lose_ack=False):
        """Simulate a refusal before writing or an acknowledgement lost after storing."""
        self.fail = fail
        self.lose_ack = lose_ack
        self.objects = {}
        self.writes = 0
        self.reads = 0

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch, Metadata):
        """Enforce conditional writes and save only already captured bytes."""
        self.writes += 1
        assert IfNoneMatch == "*" and ContentType == "application/json"
        assert Metadata == {"sha256": _hash(Body)} and (Bucket, Key) not in self.objects
        if self.fail:
            raise ConnectionError("private response")
        self.objects[Bucket, Key] = Body
        if self.lose_ack:
            raise TimeoutError("private response")
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_object(self, *, Bucket, Key):
        """Read only the object requested by the verified private binding."""
        self.reads += 1
        raw = self.objects[Bucket, Key]
        return {"ContentLength": len(raw), "Body": BytesIO(raw),
                "ResponseMetadata": {"HTTPStatusCode": 200}}


class CaptureSourceArchiveTests(unittest.TestCase):
    """Test HTTP and rendered references, storage refusal and native report delivery."""

    def setUp(self):
        """Create separate disposable directories for runner and retained objects."""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "runner-cache"
        self.cache.mkdir()
        from . import config
        from .search import whitelist

        cache_binding = patch.object(config, "CACHE_DIR", self.cache)
        cache_binding.start()
        self.addCleanup(cache_binding.stop)
        directory = self.root / "suppliers.md"
        supplier_binding = patch.object(whitelist, "SUPPLIERS_FILE", directory)
        supplier_binding.start()
        self.addCleanup(supplier_binding.stop)
        self.bucket = LocalBucket()
        self.archive = CaptureSourceArchive(self.cache, self.bucket, "fixture")
        self.job = "a" * 12
        self.operation = "b" * 32

    def captured(self, url, *, rendered, position=None, quote_only=False, raw_only=False):
        """Record immutable main-card evidence, optionally with a raw, unqualified price."""
        from httpx import Request, Response
        from .search.product_identity import rendered_identity

        code = position.type_mark if position else "ABC123"
        title = "Изделие " + code
        body = f"<main><h1>{title}</h1><p>Артикул: {code}</p><p>Уточнить стоимость</p></main>"
        text = f"{title}\nАртикул: {code}\nУточнить стоимость"
        if quote_only:
            notice = "Стоимость продукции рассчитывается индивидуально. Чтобы узнать окончательную цену, необходимо оставить заявку."
            heading = f"{title} цена за единицу:"
            unrelated = "Другие товары категории"
            text += f"\n{heading}\n{notice}\n{unrelated}\nОт 178 руб./шт"
            body = body.replace("</main>", f"<h2>{heading}</h2><p>{notice}</p><h2>{unrelated}</h2>"
                                "<p>От 178 руб./шт</p></main>")
        if raw_only:
            text += "\n3 450 ₽\n1 шт. на сумму 3 450 ₽"
            body = body.replace("</main>", "<p>3 450 ₽</p><p>1 шт. на сумму 3 450 ₽</p></main>")
        frame = dict(document_url=url, main_title=title, article=code, owner_text=text, purchase_text="",
                     owner_bound=True, owner_truncated=False, observed_at=time.time())
        with patch.object(http_card, "CACHE_DIR", self.cache):
            if rendered:
                owner = http_card.save_rendered_dom(body, frame, url)
                record = dict(frame, version=1, role="main_card_facts", rendered_source=owner, requested_url=url)
                path = self.cache / "main_facts" / ("c" * 32 + ".json")
                path.parent.mkdir(exist_ok=True)
                raw = json.dumps(record, ensure_ascii=False).encode()
                path.write_bytes(raw)
                attachment = {"main_facts": dict(ref=str(path.relative_to(self.cache)), sha256=_hash(raw),
                                                  observed_at=frame["observed_at"])}
            else:
                record, owner = http_card.save_response(
                    Response(200, text=body, request=Request("GET", url)), url)
                frame["observed_at"] = record["observed_at"]
                attachment = {"http_source": owner}
        expected = position.name if position else "Изделие"
        host = url.split("/")[2]
        evidence = rendered_identity(url, url, title, code, code, expected, host, observed_at=frame["observed_at"])
        capture = CardSnapshot.create(dict(attachment, url=url, requested_url=url, supplier_host=host,
            captured_at=frame["observed_at"], text=text, title=title, main_title=title, page_article=code,
            expected_name=expected, expected_type_mark=code, expected_unit=position.unit if position else "шт",
            expected_qty=position.qty if position else 1, adapter={}, roll_length=None,
            identity_evidence=evidence, purchase_text="", screenshot_context=""))
        return capture, capture.retain(self.cache)

    def retain(self, archive, operation, reference, *, product_id="c" * 64, supplier_host=None):
        """Reserve one attempt using the same canonical supplier key as acquisition."""
        return archive.retain(self.job, operation, reference, product_id=product_id,
                              supplier_host=supplier_host or card_host(reference["url"]))

    def test_unpriced_rendered_and_http_roundtrip_without_runner_cache(self):
        """Recover exactly the hashed files from both routes after the cache disappears."""
        for index, rendered in enumerate((False, True)):
            with self.subTest(rendered=rendered):
                url = f"https://s{index}.test/card"
                _, reference = self.captured(url, rendered=rendered)
                receipt = self.retain(self.archive, self.operation, reference)
                self.assertTrue(valid_receipt(receipt))
                self.assertEqual(receipt["status"], "stored")
                cold = CaptureSourceArchive(self.root / "no-runner-files", self.bucket, "fixture")
                self.assertFalse(cold.root.exists())
                files = cold.read(self.job, self.operation, reference, receipt)
                expected = 4 if rendered else 3
                self.assertEqual(len(files), expected)
                self.assertEqual(_hash(files[reference["ref"]]), reference["record_sha256"])
                dependencies = set(files) - {reference["ref"]}
                self.assertTrue(any(path.startswith("rendered_cards/" if rendered else "http_cards/")
                                    for path in dependencies))
                with self.assertRaises(KeyError):
                    cold.read(self.job, "d" * 32, reference, receipt)

    def test_cold_seller_replay_preserves_frozen_presence_and_absence(self):
        """Rebuild only the native pointer and preserve the original capture-time directory decision."""
        from . import config
        from .requisites.supplier import captured_seller_evidence
        from .search import whitelist

        directory = whitelist.SUPPLIERS_FILE
        directory.write_text("| Fixture Seller | 123 | 7610131367 | https://s0.test |\n")
        for index, (host, status, native) in enumerate((
                ("s0.test", "frozen_present", "reference_accepted"),
                ("missing.test", "frozen_absent", "unknown"))):
            with self.subTest(status=status):
                capture, reference = self.captured(f"https://{host}/card", rendered=True)
                operation = str(index) * 32
                receipt = self.retain(self.archive, operation, reference)
                self.assertEqual(receipt["status"], "stored")
                facts = capture.facts()
                claim = facts["seller_reference_snapshot"]
                index_path = whitelist.seller_reference_context_path(facts["url"], facts["captured_at"])
                original_index = (self.cache / index_path).read_bytes()
                cold_root = self.root / ("cold-" + status)
                cold = CaptureSourceArchive(cold_root, self.bucket, "fixture")
                replay = cold.read_for_replay(self.job, operation, reference, receipt)
                self.assertFalse(cold_root.exists())
                self.assertEqual(replay.seller_reference_status, status)
                self.assertEqual(replay.files[index_path], original_index)
                self.assertEqual(replay.files[claim["ref"]], (self.cache / claim["ref"]).read_bytes())
                from .search.acquisition_source_archive import _object_key

                key = _object_key(self.job, operation, reference["record_sha256"])
                archived = json.loads(self.bucket.objects[("fixture", key)])["files"]
                self.assertEqual([path for path in archived if path.startswith("seller_references/")],
                                 [claim["ref"]])
                self.assertNotIn(index_path, archived)
                # Only verified members and their derived index are available to the native reader.
                for path, data in replay.files.items():
                    target = cold_root / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                with (patch.object(config, "CACHE_DIR", cold_root),
                      patch.object(whitelist, "seller_reference_for", side_effect=AssertionError("live directory"))):
                    self.assertEqual(captured_seller_evidence(facts)["decision"]["status"], native)

    def test_legacy_archive_read_is_unbound_and_never_accepted_as_new_transfer(self):
        """Preserve old exact bytes and keep newly accepted captures seller-complete."""
        capture, reference = self.captured("https://s0.test/card", rendered=True)
        self.assertEqual(self.retain(self.archive, self.operation, reference)["status"], "stored")
        key, = self.bucket.objects
        payload = json.loads(self.bucket.objects[key])
        self.assertEqual(payload.pop("version"), 2)
        claim = capture.facts()["seller_reference_snapshot"]
        del payload["files"][claim["ref"]]
        old_raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        self.bucket.objects[key] = old_raw
        old_receipt = {"status": "stored", "bytes": len(old_raw), "sha256": _hash(old_raw)}
        cold = CaptureSourceArchive(self.root / "absent-runner", self.bucket, "fixture")
        result = cold.read_for_replay(self.job, self.operation, reference, old_receipt)
        self.assertEqual(result.seller_reference_status, "legacy_unbound")
        self.assertEqual(set(result.files), set(payload["files"]))
        self.assertEqual(self.bucket.objects[key], old_raw)
        with self.assertRaisesRegex(ValueError, "capture_archive_version"):
            verified_members(old_raw, self.job, self.operation, reference, require_current=True)

    def test_new_archive_refuses_missing_or_foreign_seller_before_transport(self):
        """Refuse an invalid record even with a recomputed wrapper and no storage side effects."""
        capture, reference = self.captured("https://s0.test/card", rendered=True)
        facts = capture.facts()
        claim = facts["seller_reference_snapshot"]
        legacy_facts = {name: value for name, value in facts.items() if name != "seller_reference_snapshot"}
        legacy_payload = json.dumps(legacy_facts)
        legacy = CardSnapshot("3" * 32, legacy_payload, _hash(legacy_payload.encode()), None).retain(self.cache)
        self.assertEqual(self.retain(self.archive, self.operation, legacy, product_id="e" * 64),
                         {"status": "incomplete"})
        path = self.cache / claim["ref"]
        original = path.read_bytes()
        path.unlink()
        self.assertEqual(self.retain(self.archive, self.operation, reference), {"status": "incomplete"})
        path.write_bytes(original + b" ")
        self.assertEqual(self.retain(self.archive, self.operation, reference), {"status": "incomplete"})
        path.write_bytes(original)
        self.assertEqual(self.retain(self.archive, self.operation, reference, product_id="d" * 64)["status"], "stored")
        key, = self.bucket.objects
        envelope = json.loads(self.bucket.objects[key])
        snapshot = json.loads(base64.b64decode(envelope["files"][reference["ref"]]))
        record = json.loads(original)
        for replacement in ({**record, "product_url": "https://foreign.test/item"},
                            {**record, "captured_at": record["captured_at"] + 1},
                            {**record, "captured_at": True},
                            {**record, "source": {"name": "unbound"}},
                            b" " * (16 * 1024 + 1), b"not-json", b"[" * 1200 + b"]" * 1200):
            with self.subTest(replacement=type(replacement).__name__):
                record_bytes = replacement if isinstance(replacement, bytes) else json.dumps(replacement).encode()
                record_hash = _hash(record_bytes)
                path = f"seller_references/{record_hash}.json"
                malformed = dict(facts, seller_reference_snapshot={"ref": path, "record_sha256": record_hash})
                payload = json.dumps(malformed)
                snapshot_hash = _hash(payload.encode())
                wrapper = json.dumps(dict(snapshot, payload=payload, sha256=snapshot_hash)).encode()
                changed = dict(reference, record_sha256=_hash(wrapper), snapshot_sha256=snapshot_hash)
                files = dict(envelope["files"])
                del files[claim["ref"]]
                files[path] = base64.b64encode(record_bytes).decode()
                files[changed["ref"]] = base64.b64encode(wrapper).decode()
                raw = json.dumps(dict(envelope, files=files)).encode()
                with self.assertRaises(ValueError):
                    verified_members(raw, self.job, self.operation, changed, require_current=True)

    def test_lost_ack_and_failed_put_never_publish_a_readable_receipt(self):
        """The read boundary refuses both a lost reply and a definite failed write."""
        _, reference = self.captured("https://s0.test/card", rendered=False)
        for lost in (False, True):
            with self.subTest(lost=lost):
                bucket = LocalBucket(fail=not lost, lose_ack=lost)
                archive = CaptureSourceArchive(self.cache, bucket, "fixture")
                receipt = self.retain(archive, self.operation, reference)
                self.assertEqual(receipt, {"status": "unconfirmed"})
                self.assertEqual((bucket.writes, len(bucket.objects)), (1, int(lost)))
                with self.assertRaisesRegex(ValueError, "capture_archive_unconfirmed"):
                    archive.read(self.job, self.operation, reference, receipt)
                self.assertEqual(bucket.reads, 0)

    def test_changed_or_foreign_source_never_passes_hash_validation(self):
        """Reject changed local bytes and a modified object with the original receipt."""
        capture, reference = self.captured("https://s0.test/card", rendered=False)
        for changes in ({"url": "https://other.test/card"}, {"record_sha256": "0" * 64}):
            self.assertEqual(self.retain(self.archive, self.operation, {**reference, **changes},
                                         supplier_host="s0.test"), {"status": "incomplete"})
        self.assertEqual(self.bucket.writes, 0)
        self.assertEqual(self.retain(self.archive, self.operation, reference), {"status": "limit"})
        receipt = self.retain(self.archive, self.operation, reference, product_id="d" * 64)
        key, = self.bucket.objects
        raw = self.bucket.objects[key]
        self.bucket.objects[key] = raw[:-1] + b" "
        with self.assertRaisesRegex(ValueError, "capture_archive_changed"):
            self.archive.read(self.job, self.operation, reference, receipt)
        self.assertEqual(capture.card_id, reference["card_id"])

    def test_archive_budget_is_shared_across_cards_even_after_lost_ack(self):
        """Enforce one shared ceiling across products, including unacknowledged writes."""
        _, reference = self.captured("https://s0.test/card", rendered=False)
        self.bucket.lose_ack = True
        for index in range(MAX_ATTEMPTS_PER_INVOCATION):
            receipt = self.retain(self.archive, f"{index:032x}", reference, product_id=f"{index:064x}")
            self.assertEqual(receipt, {"status": "unconfirmed"})
        ninth = self.retain(self.archive, "e" * 32, reference, product_id="d" * 64)
        self.assertEqual(ninth, {"status": "limit"})
        self.assertEqual(self.bucket.writes, MAX_ATTEMPTS_PER_INVOCATION)

    def test_supplier_aliases_share_a_position_allowance(self):
        """Earlier captures from one supplier leave room for another supplier or product."""
        _, first = self.captured("https://s0.test/first", rendered=False)
        _, alias = self.captured("https://www.s0.test/second", rendered=False)
        _, later = self.captured("https://s1.test/card", rendered=False)
        self.bucket.lose_ack = True
        self.assertEqual(self.retain(self.archive, "1" * 32, first), {"status": "unconfirmed"})
        self.assertEqual(self.retain(self.archive, "2" * 32, alias), {"status": "unconfirmed"})
        for index in range(3, 7):
            self.assertEqual(self.retain(self.archive, f"{index:032x}", first), {"status": "limit"})
        self.bucket.lose_ack = False
        stored = self.retain(self.archive, "7" * 32, later)
        self.assertEqual(stored["status"], "stored")
        files = self.archive.read(self.job, "7" * 32, later, stored)
        self.assertEqual(_hash(files[later["ref"]]), later["record_sha256"])
        self.assertEqual(self.retain(self.archive, "8" * 32, first, product_id="a" * 64)["status"], "stored")
        self.assertEqual(self.bucket.writes, 4)

    def test_concurrent_cards_share_both_limits(self):
        """Contending workers cannot take more than two slots per pair or eight overall."""
        _, reference = self.captured("https://s0.test/card", rendered=False)
        contenders = 18
        start = Barrier(contenders)

        def store_one(index):
            """Attempt three simultaneous archives per product for the same supplier."""
            product_id = f"{index // 3:064x}"
            start.wait(timeout=10)
            result = self.retain(self.archive, f"{index:032x}", reference, product_id=product_id)
            return product_id, result["status"]

        with ThreadPoolExecutor(max_workers=contenders) as workers:
            results = list(workers.map(store_one, range(contenders)))
        stored = [product for product, status in results if status == "stored"]
        self.assertEqual(len(stored), 8)
        self.assertTrue(all(stored.count(product) <= 2 for product in stored))
        self.assertEqual({status for _, status in results}, {"stored", "limit"})
        self.assertEqual(len(self.bucket.objects), 8)

    def test_short_transport_profile_is_opt_in(self):
        """Reuse bucket configuration and refuse SDK retries for archive writes."""
        from .config import Settings
        from .search.catalogue_storage import create_image_store
        from unittest.mock import Mock

        settings = Settings(_env_file=None, s3_bucket="fixture", s3_access_key_id="stub-id",
                            s3_secret_access_key="stub-secret")
        self.assertFalse(settings.s3_capture_source_archive_enabled)
        sdk = Mock(return_value=self.bucket)
        create_image_store(self.cache, settings=settings, client_factory=sdk, capture_archive=True)
        options = sdk.call_args.kwargs
        self.assertEqual(options["config"]["retries"]["total_max_attempts"], 1)
        self.assertEqual((options["config"]["connect_timeout"], options["config"]["read_timeout"]), (2, 3))
        create_image_store(self.cache, settings=settings, client_factory=sdk)
        self.assertEqual(sdk.call_args.kwargs["config"]["retries"]["total_max_attempts"], 3)

    def test_archive_interruption_keeps_local_link_under_original_owner(self):
        """A control loss during optional delivery leaves a reusable local link with no S3 receipt."""
        from .schemas import PositionIn
        from .search.acquisition_card_input import link_input
        from .search.catalogue import CatalogueConflict, CatalogueStore, identity_for_position
        from .search.failure_policy import ResearchControlError

        store = CatalogueStore(self.root / "catalogue.sqlite3")
        position = PositionIn(number=55, name="Изделие", type_mark="ABC123", unit="шт", qty=1).to_result().position
        identity = identity_for_position(position)
        host, url = "s0.test", "https://s0.test/card"
        acquisition = store.acquire_unknown(identity, [host], owner=self.job)
        binding = dict(product_id=identity.key, host=host, url=url, operation_id=self.operation)
        store.card_operation(**binding, acquisition=acquisition,
                             evidence=dict(job_id=self.job, generation=acquisition.generation))
        capture, reference = self.captured(url, rendered=False, position=position)
        with patch.object(self.archive, "retain", side_effect=ResearchControlError("Fixture stop")):
            with self.assertRaises(ResearchControlError):
                link_input(store, acquisition, binding, self.job, self.cache, position, capture,
                           reference, archive=self.archive)
        pending = store.pending_acquisition_input(acquisition, owner=self.job, host=host, url=url)
        self.assertEqual(pending["evidence"]["captured_input"], reference)
        self.assertEqual(pending["evidence"]["capture_archive"], {"status": "pending"})
        with self.assertRaises(CatalogueConflict):
            store.record_card_archive(**binding, reference={**reference, "card_id": "0" * 32},
                                      acquisition=acquisition, owner=self.job, receipt={"status": "unconfirmed"})
        self.assertEqual(store.pending_acquisition_input(acquisition, owner=self.job, host=host, url=url), pending)

    def native_job_archive(self, *, refuse_report, via_control=False, stall_transfer=False, quote_only=False, raw_only=False):
        """Exercise capture, snapshot and report publication, optionally refusing its artifact ACK."""
        from openpyxl import load_workbook
        from . import app
        from .runner_control import RunnerControl
        from .runner_capture_transfer import ControlCaptureSpool
        from .runner_executor import DirectControl, NativeResearchRunner
        from .runner_protocol import digest
        from .schemas import PositionIn
        from .search.acquisition_source_intent import components
        from .search import agent, card_batch
        from .supplier_methods import bind_remote
        from .test_catalogue_unknown import CatalogueUnknownTests

        fixture = CatalogueUnknownTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.hosts = ["s0.test"]
        settings = app.settings
        fixture.stack.enter_context(patch.object(settings, "runner_role", "executor"))
        fixture.stack.enter_context(patch.object(settings, "s3_capture_source_archive_enabled", True))
        fixture.stack.enter_context(patch.object(app, "CACHE_DIR", self.cache))
        fixture.stack.enter_context(patch.object(agent, "CACHE_DIR", self.cache))
        fixture.stack.enter_context(patch.object(http_card, "CACHE_DIR", self.cache))
        fixture.stack.enter_context(patch.object(settings, "s3_capture_source_archive_via_control", via_control))
        if quote_only or raw_only:
            from .search.catalogue_images import CatalogueImageStore

            fixture.stack.enter_context(patch.object(app, "_catalogue_image_store", return_value=CatalogueImageStore(self.cache)))
        if not via_control:
            fixture.stack.enter_context(patch("engine.search.acquisition_source_archive.configured_archive",
                                              return_value=self.archive))
        position = PositionIn(number=55, name="Изделие", type_mark="ABC123", unit="шт", qty=1)

        def capture(_browser, url, *_args, **_kwargs):
            """Supply the immutable supplier capture without a proved normalized price."""
            return self.captured(url, rendered=True, position=position,
                                 quote_only=quote_only, raw_only=raw_only)[0]

        def extract(snapshots):
            """Return the deterministic fixture model observation, without any price."""
            return {item.card_id: (dict(product_title="Изделие ABC123", matches_requested_product=True), None)
                    for item in snapshots}

        seal = digest(components(Path(app.__file__).parent))
        now = [time.time()]
        control = RunnerControl(self.root / "control", seal, clock=lambda: now[0])
        with control.lifecycle_fence("fixture", "start", "archive-test") as grant:
            grant.publish_intent("fixture")
            control.reconcile_lifecycle(grant, "running")
        job = control.enqueue({"positions": [position.model_dump(mode="json")], "acquisition_mode": "missing_data"},
                              "test-capture-archive-1", "fixture")
        claim = control.claim("fixture", seal)
        client = DirectControl(control)
        holder = ControlCaptureSpool(control.root / "capture-spool")
        if via_control:
            from threading import Event

            handed_off = Event()
            blocked = Event()
            release = Event()
            self.addCleanup(release.set)

            def synchronized_artifact(*args):
                """Schedule the simulated handoff before report submission without touching production."""
                self.assertTrue(handed_off.wait(3))
                return control.put_artifact(*args)

            if not stall_transfer:
                fixture.stack.enter_context(patch.object(client, "put_artifact", side_effect=synchronized_artifact))

            def send(job, token, fence, operation, reference, raw):
                """Use real durable acceptance without sockets in the native fixture."""
                if stall_transfer:
                    blocked.set()
                    release.wait(10)
                    raise TimeoutError("fixture transport without confirmation")
                receipt = holder.accept(control, job, token, fence, operation, reference, _hash(raw), raw)
                handed_off.set()
                return receipt

            fixture.stack.enter_context(patch.object(client, "put_capture_source", side_effect=send, create=True))
        runner = NativeResearchRunner(self.root / "executor", client, app, clock=lambda: now[0],
                                      heartbeat_seconds=0.03 if refuse_report else 5)
        self.addCleanup(bind_remote, None)

        def refuse_artifact(*_args):
            """Fail report delivery only after CONTROL has saved the archived-source receipt."""
            until = time.monotonic() + 4
            while time.monotonic() < until:
                rows = control.public(job)["rows"]
                if rows and rows[0]:
                    evidence = [item.get("card_operation", {}).get("evidence", {})
                                for item in rows[0].get("catalogue_refresh_attempts", [])]
                    if any(item.get("capture_archive", {}).get("status") == "stored" for item in evidence):
                        now[0] += 31
                        raise RuntimeError("Fixture report delivery refused")
                time.sleep(0.01)
            self.fail("CONTROL did not receive the source receipt before report delivery")

        with (patch("engine.search.search_engine.search_on_sites", side_effect=fixture.search),
              patch.object(agent, "_capture_card", side_effect=capture),
              patch.object(card_batch, "extract_batch", side_effect=extract)):
            if refuse_report:
                with (patch.object(client, "put_artifact", side_effect=refuse_artifact),
                      self.assertRaisesRegex(RuntimeError, "Fixture report delivery refused")):
                    runner.execute(claim, seal)
            else:
                result = runner.execute(claim, seal)
                self.assertEqual(result["state"], "done")
        cold_control = RunnerControl(self.root / "control", seal, clock=lambda: now[0])
        snapshot = cold_control.public(job)
        row = snapshot["rows"][0]
        self.assertEqual(row["found"], 0)
        self.assertFalse(row["offers"])
        if quote_only:
            candidate = row["candidates"][0]
            self.assertIsNone(candidate["listed_price_with_vat"])
            current_check = next(check for check in row["source_checks"] if check["host"] == "s0.test")
            self.assertEqual(current_check["code"], "price_on_request")
        if raw_only:
            candidate = row["candidates"][0]
            self.assertEqual(candidate["listed_price_with_vat"], 3450)
            self.assertEqual(candidate["price_unit"], "unknown")
            self.assertTrue(candidate["unit_review_required"])
        capture_attempts = [item["card_operation"] for item in row["catalogue_refresh_attempts"]
                            if "capture_archive" in item.get("card_operation", {}).get("evidence", {})]
        expected_status = "transfer_unconfirmed" if via_control else "stored"
        self.assertEqual([item["evidence"]["capture_archive"]["status"] for item in capture_attempts],
                         ["pending", expected_status])
        attempt = capture_attempts[-1]
        evidence = attempt["evidence"]
        self.assertEqual(evidence["job_id"], job)
        cold = CaptureSourceArchive(self.root / "no-runner-files", self.bucket, "fixture")
        operation = attempt["operation_id"]
        receipt = evidence["capture_archive"]
        if stall_transfer:
            self.assertTrue(blocked.is_set())
            self.assertFalse(release.is_set())
            self.assertFalse(handed_off.is_set())
            self.assertEqual(cold_control.capture_source_status(job, operation), {"status": "not_accepted"})
            release.set()
        elif via_control:
            from shutil import rmtree

            self.assertEqual(cold_control.capture_source_status(job, operation)["status"], "accepted")
            self.assertFalse(self.bucket.objects)
            rmtree(self.cache)
            from fastapi.testclient import TestClient

            self.bucket.lose_ack = True
            with (patch.object(app, "_remote_control", return_value=True),
                  patch.object(app, "_runner_store", return_value=cold_control),
                  patch("engine.search.acquisition_source_archive.configured_archive_writer", return_value=cold),
                  TestClient(app.app) as control_http):
                self.assertEqual(control_http.get("/healthz").status_code, 200)
                until = time.monotonic() + 3
                uploaded = cold_control.capture_source_status(job, operation)
                while uploaded["status"] != "stored" and time.monotonic() < until:
                    time.sleep(0.01)
                    uploaded = cold_control.capture_source_status(job, operation)
            receipt = {"status": uploaded["status"], "sha256": uploaded["sha256"], "bytes": uploaded["size"]}
        if not stall_transfer:
            files = cold.read(job, operation, evidence["captured_input"], receipt)
            self.assertEqual(len(files), 4)
            self.assertNotIn(base64.b64encode(next(iter(files.values()))).decode(), json.dumps(snapshot))
        reports = {entry["name"]: cold_control.artifact(job, entry["sha256"])[0].read_bytes()
                   for entry in snapshot["downloads"]}
        if refuse_report:
            self.assertEqual(reports, {})
            self.assertEqual(snapshot["dispatch_state"], "uncertain")
            return
        self.assertEqual(set(reports), {"supplier-research-summary.xlsx", "supplier-research-package.zip"})
        with ZipFile(BytesIO(reports["supplier-research-package.zip"])) as archive:
            self.assertIsNone(archive.testzip())
            nested = archive.read("supplier-research-summary.xlsx")
        for raw in (reports["supplier-research-summary.xlsx"], nested):
            book = load_workbook(BytesIO(raw), read_only=True)
            try:
                self.assertIn("Предложения", book.sheetnames)
                if quote_only:
                    matrix = book["Позиции × сайты"]
                    row = next(values for values in matrix.values if values[3] == "s0.test")
                    self.assertEqual(row[5], "На карточке цена по запросу")
                    self.assertIsNone(row[6])
                    self.assertEqual(row[8], "Нет")
                    self.assertEqual(row[9], "https://s0.test/card?variant=one")
                    self.assertIn("по запросу", row[11])
                    self.assertTrue(row[13])
                if raw_only:
                    terms = list(book["Предложения"].values)
                    priced = next(values for values in terms if values[8] == "https://s0.test/card?variant=one")
                    self.assertEqual(priced[12], 3450)
                    self.assertEqual(priced[7], "Не подтверждена")
                    self.assertEqual(priced[16], "Нет")
                    self.assertIsNone(priced[18])
                    self.assertNotIn(" = ", priced[20])
            finally:
                book.close()

    def test_native_job_archive_survives_normal_report_publication(self):
        """Ordinary report and archive paths both deliver through their existing roles."""
        self.native_job_archive(refuse_report=False)

    def test_native_job_archive_is_readable_after_report_failure(self):
        """The confirmed source outlives a later report failure and released runner."""
        self.native_job_archive(refuse_report=True)


    def test_native_report_and_control_archive_survive_runner_shutdown(self):
        """Open the real native XLSX and ZIP after cold CONTROL reconciles a lost S3 ACK."""
        self.native_job_archive(refuse_report=False, via_control=True)


    def test_control_route_fences_private_sources_and_recovers_spool(self):
        """Exercise the guarded ASGI path, restart cleanup, refusal and immutable recovery."""
        from fastapi.testclient import TestClient
        from pydantic import SecretStr
        from . import app, config
        from .runner_control import RunnerControl
        from .runner_capture_transfer import ControlCaptureSpool
        from .server_auth import ServerAuthMiddleware, policy_from_settings
        from .test_runner_dispatch378 import BOT, HUMAN, MACHINE, PASS, password_hash

        control = RunnerControl(self.root / "control", "a" * 64)
        with control.lifecycle_fence("fixture", "start", "test-archive-route") as grant:
            grant.publish_intent("fixture")
            control.reconcile_lifecycle(grant, "running")
        job = control.enqueue({"positions": [{"number":1,"name":"Fixture","type_mark":"ABC123",
                                              "qty":1,"unit":"шт"}],
                               "acquisition_mode":"missing_data"}, "capture-route-test-safe", "fixture")
        claim = control.claim("fixture", "a" * 64)
        control.begin(job, claim["lease_token"], claim["fence"])
        from .search import whitelist

        whitelist.SUPPLIERS_FILE.write_text("| Fixture Seller | 123 | 7610131367 | https://s0.test |\n")
        capture, reference = self.captured("https://s0.test/карточка", rendered=True)
        receipt = self.archive.retain(job, self.operation, reference,
                                      product_id="fixture-product", supplier_host="s0.test")
        self.assertEqual(receipt["status"], "stored")
        raw = next(iter(self.bucket.objects.values()))
        self.bucket.objects.clear()
        spool = ControlCaptureSpool(control.root / "capture-spool")
        spool.recover(control)
        settings = config.Settings.model_construct(
            deployment_mode="server", execution_mode="remote", runner_role="control",
            server_username="ivan", server_password_hash=SecretStr(password_hash(PASS)),
            server_public_origin="https://estimator.test", runner_username="runner",
            runner_password_hash=SecretStr(password_hash(MACHINE)))
        headers = {**BOT, "X-Runner-Lease": claim["lease_token"], "X-Runner-Fence": str(claim["fence"]),
                   "X-Capture-Reference": json.dumps(reference, ensure_ascii=True), "X-Capture-SHA256": _hash(raw)}
        path = f"/runner/v1/jobs/{job}/capture-sources/{self.operation}"
        wrapped = ServerAuthMiddleware(app.app, policy_from_settings(settings))
        with (patch.object(app, "_remote_control", return_value=True),
              patch.object(app, "_runner_store", return_value=control),
              patch.object(app.app.state, "capture_spool", spool, create=True),
              TestClient(wrapped, base_url="https://estimator.test") as client):
            # The CONTROL lifespan sets a new state. Inject this test writer only.
            app.app.state.capture_spool = spool
            self.assertEqual(client.put(path, content=raw, headers={**headers, **HUMAN}).status_code, 401)
            self.assertEqual(client.put(path, content=raw, headers={**headers, "X-Runner-Fence":"0"}).status_code, 409)
            self.assertEqual(client.put(path, content=raw+b"x", headers=headers).status_code, 422)
            envelope = json.loads(raw)
            seller, = [name for name in envelope["files"] if name.startswith("seller_references/")]
            missing = dict(envelope, files={name: data for name, data in envelope["files"].items() if name != seller})
            legacy = {key: value for key, value in missing.items() if key != "version"}
            extra = dict(envelope, files=dict(envelope["files"], **{f"seller_references/{'d' * 64}.json": "e30="}))
            for invalid in (missing, legacy, extra):
                wire = json.dumps(invalid).encode()
                self.assertEqual(client.put(path, content=wire,
                                            headers={**headers, "X-Capture-SHA256": _hash(wire)}).status_code, 422)
            self.assertEqual(control.capture_source_status(job, self.operation), {"status": "not_accepted"})
            self.assertFalse(list(spool.root.glob("*.blob")))
            self.assertEqual(client.put(path, content=raw, headers=headers).json(),
                             {"accepted": True, "sha256": _hash(raw)})
            self.assertEqual(client.put(path, content=raw, headers=headers).status_code, 200)
            self.assertEqual(client.get(path, headers=BOT).json()["status"], "accepted")
            status_path = f"/research/{job}/capture-sources/{self.operation}"
            self.assertEqual(client.get(status_path, headers=BOT).status_code, 401)
            self.assertEqual(client.get(status_path, headers=HUMAN).json()["status"], "accepted")
        self.assertEqual(len(list(spool.root.glob("*.blob"))), 1)
        orphan = spool.root / "capture-orphan.blob"
        orphan.write_bytes(b"unacknowledged")
        cold = ControlCaptureSpool(spool.root)
        cold.recover(control)
        self.assertFalse(orphan.exists())
        self.bucket.fail = True
        self.assertTrue(cold.upload_one(control, self.bucket, "fixture", now=lambda: 2))
        self.assertEqual(control.capture_source_status(job, self.operation)["status"], "s3_unconfirmed")
        self.assertEqual(len(list(spool.root.glob("*.blob"))), 1)
        self.assertFalse(cold.upload_one(control, self.bucket, "fixture", now=lambda: 3))
        self.bucket.fail = False
        self.assertTrue(cold.upload_one(control, self.bucket, "fixture", now=lambda: 63))
        uploaded = control.capture_source_status(job, self.operation)
        self.assertEqual(uploaded["status"], "stored")
        self.assertEqual(list(spool.root.glob("*.blob")), [])

        from .requisites.supplier import captured_seller_evidence

        offline_root = self.root / "no-runner"
        readonly = CaptureSourceArchive(offline_root, self.bucket, "fixture")
        stored = {"status": "stored", "bytes": uploaded["size"], "sha256": uploaded["sha256"]}
        replay = readonly.read_for_replay(job, self.operation, reference, stored)
        self.assertFalse(offline_root.exists())
        self.assertEqual(replay.seller_reference_status, "frozen_present")
        for name, data in replay.files.items():
            path = offline_root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        with patch.object(config, "CACHE_DIR", offline_root):
            self.assertEqual(captured_seller_evidence(capture.facts())["decision"]["status"], "reference_accepted")

        missing_operation = "c" * 32
        self.assertEqual(control.capture_source_status(job, missing_operation), {"status": "not_accepted"})

        from .runner_control import DispatchError

        missing_blob = json.dumps({**json.loads(raw), "operation": missing_operation}).encode()
        args = (control, job, claim["lease_token"], claim["fence"], missing_operation, reference,
                _hash(missing_blob), missing_blob)
        cold.accept(*args)
        pending = tuple(spool.root.glob("*.blob"))
        self.assertEqual(len(pending), 1)
        pending[0].unlink()
        self.assertTrue(cold.upload_one(control, self.bucket, "fixture", now=lambda: 64))
        self.assertEqual(control.capture_source_status(job, missing_operation)["status"], "spool_irrecoverable")
        with self.assertRaisesRegex(DispatchError, "runner_capture_spool_lost"):
            cold.accept(*args)
        self.assertEqual(list(spool.root.glob("*.blob")), [])


    def test_native_report_does_not_wait_for_capture_sender(self):
        """Publish both native reports while the separate sender remains blocked."""
        self.native_job_archive(refuse_report=False, via_control=True, stall_transfer=True)


    def test_optional_spool_start_failure_does_not_block_control(self):
        """Keep CONTROL available if the optional local spool cannot open."""
        from fastapi.testclient import TestClient
        from . import app

        with (patch.object(app.settings, "s3_capture_source_archive_via_control", True),
              patch.object(app, "_remote_control", return_value=True),
              patch.object(app, "_start_capture_spool", side_effect=OSError("fixture spool unavailable")),
              TestClient(app.app) as client):
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertIsNone(app.app.state.capture_spool)


    def test_quote_only_frame_does_not_expand_financial_url_binding(self):
        """Permit exact query-bearing frames for the notice, without qualifying a price."""
        from .search.catalogue_images import CatalogueImageStore
        from .search.catalogue_producer import CataloguePublicationError, _bound_purchase, _quote_only_notice

        url = "https://s0.test/card?variant=one"
        capture, _ = self.captured(url, rendered=True, quote_only=True)
        facts = capture.facts()
        images = CatalogueImageStore(self.cache)
        self.assertTrue(_quote_only_notice(facts, images))

        frame_path = self.cache / facts["main_facts"]["ref"]
        frame = json.loads(frame_path.read_bytes())
        panel = "Текущая цена 100 руб.\nЕдиница измерения: шт"
        frame["purchase_text"] = facts["purchase_text"] = panel
        exact = json.dumps(frame).encode()
        frame_path.write_bytes(exact)
        facts["main_facts"]["sha256"] = _hash(exact)
        with self.assertRaisesRegex(CataloguePublicationError, "Привязка исходных данных"):
            _bound_purchase(facts, images)

        frame.update(document_url=url.split("?")[0], requested_url=url.split("?")[0])
        legacy = json.dumps(frame).encode()
        frame_path.write_bytes(legacy)
        facts["main_facts"]["sha256"] = _hash(legacy)
        self.assertEqual(_bound_purchase(facts, images)["raw_amount"], 100)
        self.assertFalse(_quote_only_notice(facts, images))

    def test_native_archived_quote_only_card_reaches_both_reports(self):
        """Keep the original archived card and honest site status through native terminal delivery."""
        self.native_job_archive(refuse_report=False, via_control=True, quote_only=True)


    def test_native_archived_raw_amount_without_owned_unit_is_review_only(self):
        """Keep verified raw cash in native XLSX/ZIP without selection or conversion."""
        self.native_job_archive(refuse_report=False, via_control=True, raw_only=True)
