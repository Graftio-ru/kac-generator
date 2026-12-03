"""One recorded-price operation under existing RUNNER dispatch authority."""
from __future__ import annotations

import math
from queue import Empty, Queue
import sqlite3
import threading
import time
from typing import TYPE_CHECKING

from .runner_protocol import CATALOGUE_PRICE_REFRESH
from .search.failure_policy import ResearchControlError
from .search.session import SearchBudgetExceeded, research_session

if TYPE_CHECKING:
    from .runner_executor import NativeResearchRunner
    from .search.catalogue import CatalogueStore


# Upper bound on waiting for CONTROL while holding the native catalogue writer.
_PUBLICATION_CONFIRM_SECONDS = 1.0


class PriceRefreshExecutionError(ValueError):
    """Stable internal refusal, without exposing catalogue or transport details."""


class _PriceRefreshLease:
    """Serialize renewals and latch cancellation or loss for the owning native run."""

    def __init__(self, runner: NativeResearchRunner, claim: dict):
        """Use the immutable claim deadline with a local monotonic cutoff."""
        self.runner = runner
        self.job = claim["job_id"]
        self.token = claim["lease_token"]
        self.fence = claim["fence"]
        self.deadline = claim["deadline"]
        self.monotonic_deadline = time.monotonic() + (self.deadline - runner.clock())
        self.halt = threading.Event()
        self.cancelled = threading.Event()
        self.lost = threading.Event()
        self.lock = threading.Lock()
        self.sequence = 0
        self.lease_cutoffs: tuple[float, float] | None = None
        self.wake = threading.Event()
        self.publication_checks: Queue[threading.Event] = Queue()

    def action(self, action: str, **fields):
        """Use the unchanged machine transport and this job's original fencing identity."""
        return self.runner.client.action(self.job, action, self.token, self.fence, **fields)

    def lease_remaining(self) -> float:
        """Use the shorter of the acknowledged lease and the outer job deadline."""
        now = self.runner.clock()
        monotonic_now = time.monotonic()
        remaining = min(self.deadline - now, self.monotonic_deadline - monotonic_now)
        cutoffs = self.lease_cutoffs
        if cutoffs is None:
            return remaining
        wall, monotonic = cutoffs
        return min(remaining, wall - now, monotonic - monotonic_now)

    def stopped(self) -> bool:
        """Only local stop state is read inside supplier or SQLite critical sections."""
        return self.lost.is_set() or self.cancelled.is_set() or self.lease_remaining() <= 0

    def checkpoint(self) -> None:
        """Persist the exact running marker before native work and before heartbeat starts."""
        self.sequence += 1
        snapshot = dict(job_id=self.job, command=CATALOGUE_PRICE_REFRESH, status="running",
                        price_refresh_checkpoint=True)
        proof = self.action("checkpoint", sequence=self.sequence, public_snapshot=snapshot,
                            renew_lease=False)
        if (type(proof) is not dict or proof.get("persisted") is not True
                or type(proof.get("cancel_requested")) is not bool):
            raise PriceRefreshExecutionError("runner_price_refresh_checkpoint_unconfirmed")
        if proof["cancel_requested"]:
            self.cancelled.set()

    def renew(self) -> None:
        """Confirm exact live authority and refuse malformed replies without replay."""
        with self.lock:
            try:
                if self.lost.is_set() or self.lease_remaining() <= 0:
                    raise PriceRefreshExecutionError("runner_price_refresh_lease_lost")
                self.sequence += 1
                sent = time.monotonic()
                reply = self.action("heartbeat", sequence=self.sequence)
                if (type(reply) is not dict or reply.get("owned") is not True
                        or type(reply.get("cancel_requested")) is not bool
                        or type(reply.get("deadline")) not in (int, float)
                        or reply["deadline"] != self.deadline
                        or type(reply.get("lease_until")) not in (int, float)
                        or type(reply.get("lease_remaining")) not in (int, float)
                        or not math.isfinite(reply["lease_until"])
                        or not math.isfinite(reply["lease_remaining"])
                        or reply["lease_until"] > self.deadline
                        or reply["lease_remaining"] <= 0):
                    raise PriceRefreshExecutionError("runner_price_refresh_heartbeat_unconfirmed")
                # Start the server-granted duration at request send, charging all transport time.
                cutoff = sent + reply["lease_remaining"]
                if (self.lost.is_set() or self.lease_remaining() <= 0
                        or time.monotonic() >= cutoff or self.runner.clock() >= reply["lease_until"]):
                    raise PriceRefreshExecutionError("runner_price_refresh_lease_lost")
                self.lease_cutoffs = (reply["lease_until"], cutoff)
                if reply["cancel_requested"]:
                    self.cancelled.set()
            except Exception:
                self.lost.set()
                raise

    def confirm_operation(self) -> None:
        """Recheck the fence adjacent to capture or publication, outside SQLite writes."""
        if not self.stopped():
            try:
                self.renew()
            except Exception:
                raise SearchBudgetExceeded("Recorded price refresh ownership is no longer confirmed") from None
        if self.stopped():
            raise SearchBudgetExceeded("Recorded price refresh stopped")

    def confirm_locked_publication(self) -> None:
        """Require a fresh acknowledgement after BEGIN IMMEDIATE, with a hard wait bound."""
        if self.stopped():
            raise SearchBudgetExceeded("Recorded price refresh stopped")
        # Native SQLite writer -> await heartbeat -> separate CONTROL transaction.
        # CONTROL heartbeat never takes the native writer. Transport may outlast this wait.
        confirmed = threading.Event()
        limit = time.monotonic() + min(_PUBLICATION_CONFIRM_SECONDS, self.lease_remaining())
        self.publication_checks.put_nowait(confirmed)
        self.wake.set()
        if not confirmed.wait(limit - time.monotonic()) or time.monotonic() >= limit:
            self.lost.set()
        if self.stopped():
            raise SearchBudgetExceeded("Recorded price refresh publication authority unconfirmed")

    def heartbeat(self) -> None:
        """Renew periodically and service after-lock checks with a new round trip."""
        while not self.halt.is_set():
            self.wake.wait(self.runner.heartbeat_seconds)
            self.wake.clear()
            if self.halt.is_set():
                return
            try:
                confirmed = self.publication_checks.get_nowait()
            except Empty:
                confirmed = None
            try:
                self.renew()
            except Exception:
                self.lost.set()
                return
            finally:
                if confirmed is not None:
                    confirmed.set()

    def join(self, worker: threading.Thread) -> None:
        """Confirm the renewer has ended before final acknowledgement or drain proof."""
        self.halt.set()
        self.wake.set()
        worker.join(timeout=12)
        if worker.is_alive():
            raise PriceRefreshExecutionError("runner_price_refresh_heartbeat_not_drained")


def _refresh_prices(runner: NativeResearchRunner, store: CatalogueStore, lease: _PriceRefreshLease):
    """Exit the browser and research scopes before returning known native outcomes."""
    from .llm import LLMRequestGuard
    from .search.card_attachments import collect_current
    from .search.catalogue_producer import refresh_recorded

    def capture(browser, position, url, **fields):
        """Check exact ownership after producer lookups and immediately before supplier I/O."""
        lease.confirm_operation()
        return collect_current(browser, position, url, **fields)

    with research_session(deadline=lease.monotonic_deadline, cancelled=lease.stopped,
                          llm_guard=LLMRequestGuard(diagnostic_job_id=lease.job)):
        try:
            lease.confirm_operation()
        except SearchBudgetExceeded as error:
            return [], error
        if not any(product["heads"] for product in store.all_snapshot()["products"].values()):
            return [], None
        browser = runner.native._browser_factory()
        prices = []
        failure = None
        try:
            with browser as active_browser:
                try:
                    prices = refresh_recorded(
                        store, browser=active_browser, image_store=runner.native._catalogue_image_store(),
                        capture=capture, confirm_control=lease.confirm_operation,
                        confirm_locked=lease.confirm_locked_publication,
                    )
                except Exception as error:
                    failure = error
        except ResearchControlError as error:
            # A control stop in cookie persistence may leave confirmed resource closure.
            failure = failure or error
        if browser.shutdown_confirmed is not True:
            raise PriceRefreshExecutionError("runner_price_refresh_browser_not_drained")
        return prices, failure


def execute_price_refresh(runner: NativeResearchRunner, claim: dict) -> dict:
    """Execute one sealed service claim; only confirmed drain can relax power blocking."""
    deadline = claim["deadline"]
    if type(deadline) not in (float, int) or not math.isfinite(deadline) or deadline <= runner.clock():
        raise PriceRefreshExecutionError("runner_price_refresh_deadline_invalid")
    lease = _PriceRefreshLease(runner, claim)
    job = lease.job
    with sqlite3.connect(runner.path) as db:
        try:
            db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",
                       (job, claim["input_sha256"], job))
        except sqlite3.IntegrityError:
            raise PriceRefreshExecutionError("runner_execution_already_attempted") from None

    native_drained = heartbeat_joined = False
    try:
        begin = lease.action("begin")
        if (type(begin) is not dict or begin.get("started") is not True
                or type(begin.get("deadline")) not in (int, float) or begin["deadline"] != deadline):
            raise PriceRefreshExecutionError("runner_price_refresh_begin_unconfirmed")
        runner._state(job, "started")
        lease.checkpoint()

        worker = threading.Thread(target=lease.heartbeat, name=f"price-refresh-heartbeat-{job}", daemon=True)
        worker.start()
        try:
            store = runner.native._catalogue_store()
            if store.has_pending_recorded_refresh():
                # This executor cannot attest to an older or out-of-queue reservation.
                raise PriceRefreshExecutionError("runner_price_refresh_prior_work_uncertain")
            prices, failure = _refresh_prices(runner, store, lease)
            native_drained = True
            if store.has_pending_recorded_refresh():
                raise PriceRefreshExecutionError("runner_price_refresh_native_outcome_uncertain")
        finally:
            lease.join(worker)
            heartbeat_joined = True

        lease.renew()
        if failure is not None and not isinstance(failure, ResearchControlError):
            raise failure
        if lease.cancelled.is_set():
            status = "cancelled"
        elif failure is not None:
            status = "error"
        else:
            status = "done"
        observed = sum(row["outcome"] == "observed" for row in prices)
        snapshot = dict(job_id=job, command=CATALOGUE_PRICE_REFRESH, status=status,
                        recorded_cards=len(prices), observed_cards=observed,
                        partial=failure is not None or observed != len(prices))
        if failure is not None and status == "error":
            snapshot["error_code"] = "runner_price_refresh_stopped"
        ack = lease.action("complete", manifest=[], public_snapshot=snapshot, outcome=status)
        # CONTROL can observe a cancellation between final renewal and complete.
        states = {status, "cancelled"} if status == "done" else {status}
        if (type(ack) is not dict or ack.get("acknowledged") is not True
                or not isinstance(ack.get("state"), str) or ack["state"] not in states):
            raise PriceRefreshExecutionError("runner_result_unacknowledged")
        runner._state(job, "acknowledged", ack)
        return ack
    except BaseException:
        runner._state(job, "uncertain")
        if native_drained and heartbeat_joined:
            try:
                lease.action("work-drained")
            except Exception:
                # Only a persisted CONTROL drain receipt changes power eligibility.
                pass
        raise
