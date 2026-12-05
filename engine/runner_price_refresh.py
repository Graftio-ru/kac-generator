"""One recorded-price operation under existing RUNNER dispatch authority."""
from __future__ import annotations

import math
from queue import Empty, Queue
import sqlite3
import threading
import time
from typing import Literal, TYPE_CHECKING

from .runner_protocol import CATALOGUE_PRICE_REFRESH, PriceRefreshTarget
from .search.failure_policy import ResearchControlError
from .search.session import SearchBudgetExceeded, bounded_timeout, deadline_scope, research_session

if TYPE_CHECKING:
    from .runner_executor import NativeResearchRunner
    from .search.catalogue import CatalogueStore, RecordedRefresh


# Upper bound on waiting for CONTROL while holding the native catalogue writer.
_PUBLICATION_CONFIRM_SECONDS = 1.0
# Leave time for native settlement and close, heartbeat join, renewal and complete.
# The reserve does not change the CONTROL deadline or promise transport acknowledgement.
_CANARY_FINALIZATION_SECONDS = 90
_SCHEDULED_FINALIZATION_SECONDS = 90
# The existing native supplier capture has a 30-second budget.
_CANARY_MIN_CAPTURE_SECONDS = 30


class PriceRefreshExecutionError(ValueError):
    """Stable internal refusal, without exposing catalogue or transport details."""


class _CanaryBudgetExpired(SearchBudgetExceeded):
    """Known work-budget stop within a still-fenced execution."""


class _ScheduledBudgetExpired(SearchBudgetExceeded):
    """Scheduled work expired while the hard CONTROL deadline remains in force."""


def _check_scheduled_budget() -> None:
    """Recognize the scheduled work cutoff without relabeling cancellation or model failure."""
    try:
        bounded_timeout(0)
    except SearchBudgetExceeded as error:
        if getattr(error, "_budget_observation", {}).get("cause") == "deadline_expired":
            raise _ScheduledBudgetExpired("Recorded price refresh work budget ended") from error
        raise


def _is_scheduled_budget_expiration(error: BaseException) -> bool:
    """Distinguish an enclosing scheduled cutoff from nested timeouts and hard stops."""
    if not isinstance(error, _ScheduledBudgetExpired) and (
        not isinstance(error, SearchBudgetExceeded)
        or getattr(error, "_budget_observation", {}).get("cause") != "deadline_expired"
    ):
        return False
    try:
        _check_scheduled_budget()
    except _ScheduledBudgetExpired:
        return True
    except ResearchControlError:
        return False
    return False


def _check_canary_budget(*, minimum: float = 0) -> None:
    """Refuse exhausted work budget without misclassifying cancellation or ownership loss."""
    try:
        bounded_timeout(0, minimum=minimum)
    except SearchBudgetExceeded as error:
        if getattr(error, "_budget_observation", {}).get("cause") in {"deadline_expired", "below_minimum"}:
            raise _CanaryBudgetExpired("Recorded price canary work budget ended") from error
        raise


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

    def checkpoint(self, *, nomination: dict | None = None) -> None:
        """Save the running marker or exact canary nomination before admitting supplier work."""
        snapshot = dict(job_id=self.job, command=CATALOGUE_PRICE_REFRESH, status="running",
                        price_refresh_checkpoint=True)
        if nomination is not None:
            snapshot["canary"] = dict(nomination, state="nominated")
        with self.lock:
            self.sequence += 1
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
        self.require_live()

    def require_live(self) -> None:
        """Check the latched hard fence without renewing or consulting the soft clock."""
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


class _CanaryRun:
    """Bind one CONTROL nomination to the native attempt without exposing supplier data."""

    def __init__(self, lease: _PriceRefreshLease, target: PriceRefreshTarget | None, *, network_diagnostic: bool = False):
        """Track the immutable opt-in target and the one nominated operation for this run."""
        self.lease = lease
        self.target = target.copy() if target is not None else None
        from .browser_network_diagnostic import NetworkDiagnostic
        self.network_diagnostic = NetworkDiagnostic() if network_diagnostic else None
        self.target_not_current = False
        self.refresh: RecordedRefresh | None = None
        self.nomination: dict[str, str] = {}
        self.adapter: Literal["not_called", "unconfirmed", "returned"] = "not_called"

    def nominate(self, refresh: RecordedRefresh) -> None:
        """Persist opaque references under this job's fence before catalogue admission."""
        if self.refresh is not None:
            raise PriceRefreshExecutionError("runner_price_refresh_duplicate_nomination")
        _check_canary_budget()
        nomination = dict(product_id=refresh.product_id, operation_id=refresh.operation_id,
                          starting_observation_id=refresh.current_id)
        if self.target is not None:
            if (refresh.product_id != self.target["product_id"]
                    or refresh.current_id != self.target["starting_observation_id"]):
                raise PriceRefreshExecutionError("runner_price_refresh_target_changed")
            self.lease.checkpoint(nomination=dict(nomination, target=self.target))
        else:
            self.lease.checkpoint(nomination=nomination)
        self.refresh = refresh
        self.nomination = nomination

    def receipt(self, store: CatalogueStore, prices: list[dict], failure: BaseException | None) -> dict:
        """Join terminal status to an exact settled event, or report a witnessed skip."""
        from .search.failure_policy import RECORDED_CAPTURE_FAILURE_REASON, SUPPLIER_TIMEOUT_REASON

        soft_stop = isinstance(failure, _CanaryBudgetExpired)
        result = dict(self.nomination, adapter=self.adapter, soft_stop=soft_stop)
        if self.target is not None:
            result["target"] = self.target
        refresh = self.refresh
        if refresh is not None:
            result["observation_id"] = refresh.current_id
            attempt = store.read_recorded_refresh_attempt(refresh)
            if attempt is not None:
                if (attempt["recorded_refresh"]["state"] != "settled"
                        or (attempt["outcome"] == "observed" and self.adapter != "returned")):
                    raise PriceRefreshExecutionError("runner_price_refresh_native_outcome_uncertain")
                if attempt["reason"] == SUPPLIER_TIMEOUT_REASON:
                    result["reason"] = SUPPLIER_TIMEOUT_REASON
                    details = attempt.get("supplier_timeout")
                    if details is not None and details["job_id"] == self.lease.job:
                        result["supplier_timeout"] = details
                if attempt["reason"] == RECORDED_CAPTURE_FAILURE_REASON:
                    details = attempt.get("capture_failure")
                    if details is not None and details["job_id"] == self.lease.job:
                        result.update(reason=RECORDED_CAPTURE_FAILURE_REASON, capture_failure=details)
                return dict(result, state="settled", admitted=True, outcome=attempt["outcome"],
                            attempt_id=attempt["catalogue_attempt_id"],
                            observation_id=attempt["observation_id"] or refresh.current_id)

        if self.adapter != "not_called" or any(row["outcome"] != "unknown" for row in prices):
            raise PriceRefreshExecutionError("runner_price_refresh_native_outcome_uncertain")
        outcome = "work_budget" if soft_stop else "stopped" if failure is not None else "empty"
        if self.target_not_current:
            outcome = "refresh_target_not_current"
        if prices:
            # The producer's admission refusals use stable codes, never supplier diagnostics.
            reason = prices[0]["reason"]
            if reason not in {"refresh_head_changed", "refresh_prior_operation_unknown",
                              "refresh_operation_already_recorded"}:
                raise PriceRefreshExecutionError("runner_price_refresh_native_outcome_uncertain")
            outcome = reason
        return dict(result, state="skipped", admitted=False, outcome=outcome)


def _model_failure_receipt(error: BaseException, job: str) -> dict | None:
    """Expose only allowlisted diagnostic codes and HTTP metadata from the owning job."""
    from .llm import LLMUnavailable, ModelOutputInvalid
    from .search.card_batch import RecordedCardModelUnavailable

    if isinstance(error, RecordedCardModelUnavailable):
        return {"type": "recorded_card_model_unavailable"}
    if not isinstance(error, (LLMUnavailable, ModelOutputInvalid)):
        return None
    diagnostic = error.diagnostic()
    kind = diagnostic.get("code")
    if type(kind) is not str or kind not in {"llm_unavailable", "llm_operation_failed", "llm_insufficient_balance",
                    "llm_auth_error", "model_output_invalid", "card_extraction_model_invalid"}:
        return None
    result = {"type": kind}
    status = diagnostic.get("http_status")
    if type(status) is int and 400 <= status <= 599:
        result["http_status"] = status
        details = diagnostic.get("cloudru_http_error")
        if type(details) is dict and details.get("job_id") == job and details.get("http_status") == status:
            from .cloudru import _ERROR_CODES, _ERROR_TYPES

            for field, permitted in (("provider_code", _ERROR_CODES), ("provider_type", _ERROR_TYPES)):
                value = details.get(field)
                if type(value) is str and value in permitted:
                    result[field] = value
    return result


def _refresh_prices(runner: NativeResearchRunner, store: CatalogueStore, lease: _PriceRefreshLease,
                    *, canary: _CanaryRun | None, scheduled: bool):
    """Run one frozen scheduled or ordinary pass and require confirmed browser cleanup."""
    from .llm import LLMRequestGuard
    from .search.card_attachments import collect_current
    from .search.catalogue import enter_scheduled_refresh_adapter
    from .search.catalogue_producer import ScheduledRefreshPass, native_source_price_scope, refresh_recorded

    model_guard = LLMRequestGuard(diagnostic_job_id=lease.job)
    soft_deadline = None
    scheduled_pass = None
    if canary:
        soft_deadline = lease.monotonic_deadline - _CANARY_FINALIZATION_SECONDS
    elif scheduled:
        soft_deadline = lease.monotonic_deadline - _SCHEDULED_FINALIZATION_SECONDS

    def capture(browser, position, url, **fields):
        """Check authority and witness scheduled entry directly at the supplier adapter."""
        if canary:
            _check_canary_budget(minimum=_CANARY_MIN_CAPTURE_SECONDS)
        elif scheduled:
            _check_scheduled_budget()
        lease.confirm_operation()
        if canary:
            _check_canary_budget(minimum=_CANARY_MIN_CAPTURE_SECONDS)
            canary.adapter = "unconfirmed"
        elif scheduled:
            _check_scheduled_budget()
            enter_scheduled_refresh_adapter(store, lease.job, url)
        quote = collect_current(browser, position, url, **fields)
        if canary:
            canary.adapter = "returned"
        return quote

    def confirm_publication() -> None:
        """Stop late bounded evidence before publication or its CONTROL round trip."""
        if canary:
            _check_canary_budget()
        elif scheduled:
            _check_scheduled_budget()
        lease.confirm_operation()

    def check_hard_settlement() -> None:
        """Refuse cursor progress after a global model stop, cancellation, or hard fence loss."""
        model_guard.check()
        lease.require_live()

    with research_session(deadline=lease.monotonic_deadline, cancelled=lease.stopped,
                          llm_guard=model_guard):
        try:
            lease.confirm_operation()
            if canary:
                with deadline_scope(soft_deadline):
                    _check_canary_budget(minimum=_CANARY_MIN_CAPTURE_SECONDS)
            elif scheduled:
                selection = store.scheduled_refresh_selection()
                scheduled_pass = ScheduledRefreshPass(
                    selection.cards, lease.job, lease.confirm_operation,
                    check_hard_settlement, _is_scheduled_budget_expiration,
                    retry_deferred=selection.retry_deferred,
                )
                if not scheduled_pass.cards:
                    return [], None, scheduled_pass
                with deadline_scope(soft_deadline):
                    _check_scheduled_budget()
        except SearchBudgetExceeded as error:
            return [], error, scheduled_pass
        if not canary and not scheduled and not any(product["heads"] for product in store.all_snapshot()["products"].values()):
            return [], None, None
        selected_canary = None
        if canary is not None and canary.target is not None:
            selected_canary = store.current_recorded_product(canary.target["product_id"],
                                                            canary.target["starting_observation_id"])
            if selected_canary is None:
                canary.target_not_current = True
                return [], None, None
        browser = runner.native._browser_factory()
        if canary is not None and canary.network_diagnostic is not None:
            browser.network_diagnostic = canary.network_diagnostic
        prices = []
        failure = None
        try:
            with browser as active_browser, deadline_scope(soft_deadline):
                try:
                    with native_source_price_scope(recorded=True):
                        prices = refresh_recorded(
                            store, browser=active_browser, image_store=runner.native._catalogue_image_store(),
                            capture=capture, confirm_control=confirm_publication,
                            confirm_locked=lease.confirm_locked_publication,
                            nominate_canary=canary.nominate if canary is not None else None,
                            timeout_job_id=lease.job if canary is not None else None,
                            selected_canary=selected_canary,
                            scheduled_pass=scheduled_pass,
                        )
                except Exception as error:
                    failure = error
                    # A nested transport can report budget expiry itself. Classify
                    # it as the canary cutoff only if the enclosing work scope expired.
                    if (canary and isinstance(error, SearchBudgetExceeded)
                            and not isinstance(error, _CanaryBudgetExpired)
                            and getattr(error, "_budget_observation", {}).get("cause") == "deadline_expired"):
                        _check_canary_budget()
                    if (scheduled and isinstance(error, SearchBudgetExceeded)
                            and not isinstance(error, _ScheduledBudgetExpired)
                            and getattr(error, "_budget_observation", {}).get("cause") == "deadline_expired"):
                        _check_scheduled_budget()
        except ResearchControlError as error:
            # Browser exit runs after restoring the hard scope; still require confirmed closure.
            failure = error if isinstance(error, (_CanaryBudgetExpired, _ScheduledBudgetExpired)) else failure or error
        if browser.shutdown_confirmed is not True:
            raise PriceRefreshExecutionError("runner_price_refresh_browser_not_drained")
        return prices, failure, scheduled_pass


def execute_price_refresh(runner: NativeResearchRunner, claim: dict, *, canary: bool,
                          target: PriceRefreshTarget | None = None, network_diagnostic: bool = False,
                          scheduled: bool = False) -> dict:
    """Execute the validated private mode under the original fenced dispatch authority."""
    if (type(scheduled) is not bool or (scheduled and (canary or target is not None))
            or type(network_diagnostic) is not bool or (network_diagnostic and (not canary or target is None))):
        raise PriceRefreshExecutionError("runner_price_refresh_payload_invalid")
    deadline = claim["deadline"]
    if type(deadline) not in (float, int) or not math.isfinite(deadline) or deadline <= runner.clock():
        raise PriceRefreshExecutionError("runner_price_refresh_deadline_invalid")
    lease = _PriceRefreshLease(runner, claim)
    canary_run = _CanaryRun(lease, target, network_diagnostic=network_diagnostic) if canary else None
    job = lease.job
    with sqlite3.connect(runner.path) as db:
        try:
            db.execute("INSERT INTO executions VALUES(?,?,'begin_pending',?,NULL)",
                       (job, claim["input_sha256"], job))
        except sqlite3.IntegrityError:
            raise PriceRefreshExecutionError("runner_execution_already_attempted") from None

    native_drained = heartbeat_joined = False
    receipt = None
    try:
        begin = lease.action("begin")
        if (type(begin) is not dict or begin.get("started") is not True
                or type(begin.get("deadline")) not in (int, float) or begin["deadline"] != deadline
                or begin.get("input_sha256") != claim["input_sha256"]):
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
            prices, failure, scheduled_pass = _refresh_prices(runner, store, lease, canary=canary_run, scheduled=scheduled)
            native_drained = True
            if store.has_pending_recorded_refresh():
                raise PriceRefreshExecutionError("runner_price_refresh_native_outcome_uncertain")
            if canary_run is not None and (failure is None or isinstance(failure, ResearchControlError)):
                receipt = canary_run.receipt(store, prices, failure)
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
        if scheduled_pass is not None:
            recorded = scheduled_pass.checked + scheduled_pass.skipped
            snapshot.update(refresh_progress=scheduled_pass.receipt(), recorded_cards=recorded,
                            observed_cards=scheduled_pass.observed,
                            partial=(failure is not None or scheduled_pass.observed != recorded
                                     or scheduled_pass.retry_deferred > 0))
        if receipt is not None:
            snapshot["canary"] = receipt
            snapshot["recorded_cards"] = int(receipt["admitted"])
            snapshot["observed_cards"] = int(receipt["outcome"] == "observed")
        if (canary_run is not None and canary_run.network_diagnostic is not None
                and receipt is not None and receipt["state"] == "settled" and receipt["admitted"] is True):
            diagnostic = canary_run.network_diagnostic.result(job, canary_run.nomination['operation_id'])
            if diagnostic is not None:
                snapshot['network_diagnostic'] = diagnostic
        if failure is not None and status == "error":
            if isinstance(failure, _CanaryBudgetExpired):
                snapshot["error_code"] = "runner_price_refresh_canary_budget"
            elif isinstance(failure, _ScheduledBudgetExpired):
                snapshot["error_code"] = "runner_price_refresh_work_budget"
            else:
                snapshot["error_code"] = "runner_price_refresh_stopped"
            model_failure = _model_failure_receipt(failure, job)
            if model_failure is not None:
                snapshot["model_failure"] = model_failure
        ack = lease.action("complete", manifest=[], public_snapshot=snapshot, outcome=status)
        # CONTROL can observe a cancellation between final renewal and complete.
        states = {status, "cancelled"} if status == "done" or isinstance(failure, _ScheduledBudgetExpired) else {status}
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
