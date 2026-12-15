"""Native acquisition scopes for CONTROL progress and model-stop receipt transfer.

This is not recovery authority. A lost process or ambiguous acknowledgement has
no receipt. Only the active reserved card scope can observe a new native append;
source timestamps never determine ordering against the shared model stop.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import copy
import hashlib
import json
import logging
from typing import Callable, Iterator, Protocol, TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from ..llm import LLMRequestGuard
    from ..schemas import PositionIn
    from .catalogue import Acquisition, CatalogueStore


class CardOperation(TypedDict):
    """The native reserved-card identity, never an input/model authority."""
    product_id: str
    operation_id: str
    host: str
    url: str

class CardCheckpoint(Protocol):
    """A runner-owned callback that publishes or clears an exact native reservation."""

    def __call__(self, operation: CardOperation, index: int, generation: int, *, pending: bool) -> None:
        """Publish the admission before I/O, or retire it after native settlement."""


_ACTIVE: ContextVar[tuple | None] = ContextVar('owned_observation_commit', default=None)
_CARD_CHECKPOINT: ContextVar[CardCheckpoint | None] = ContextVar('owned_card_checkpoint', default=None)
_MAX_RECEIPTS = 4096


@contextmanager
def ordinary_card_checkpoint_scope(callback: CardCheckpoint | None) -> Iterator[None]:
    """Share the missing-data executor's fenced progress callback with native workers."""
    token = _CARD_CHECKPOINT.set(callback)
    try:
        yield
    finally:
        _CARD_CHECKPOINT.reset(token)


def ordinary_card_checkpoint() -> CardCheckpoint | None:
    """Return the current executor callback without extending authority to other entry points."""
    return _CARD_CHECKPOINT.get()


def material(value: dict) -> str:
    """Commit to the exact already-validated immutable native observation payload."""
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class Receipt:
    """Private process acknowledgement; contains no new financial or write authority."""
    product: str
    operation: str
    generation: int
    host: str
    url: str
    payload_sha256: str


def acknowledged_append(function: Callable[..., bool]) -> Callable[..., bool]:
    """Observe True only after the actual append transaction returns with commit acknowledged."""
    @wraps(function)
    def append(store, product_id, observation, *, acquisition=None, coverage_status=None,
               price_on_request=False, source_review=None, expected_head=None, confirm_point_locked=None):
        """Preserve every native return/error; optional receipt failure never changes capture."""
        result=function(store,product_id,observation,acquisition=acquisition,coverage_status=coverage_status,
                        price_on_request=price_on_request,source_review=source_review,
                        expected_head=expected_head,confirm_point_locked=confirm_point_locked)
        active=_ACTIVE.get()
        if result is True and active is not None:
            collector,expected_store,admission,operation=active
            try:
                payload=observation.payload()
                if (store is expected_store and acquisition == admission
                        and product_id == admission.product_id == operation['product_id']
                        and observation.observation_id == operation['operation_id']
                        and observation.supplier_host == operation['host']
                        and operation['url'] in {payload['url'],payload['requested_url']}):
                    collector.acknowledge(Receipt(product_id,observation.observation_id,admission.generation,
                        observation.supplier_host,operation['url'],material(payload)))
            except Exception:
                collector.refused('commit_ack_unconfirmed')  # Never replace the native primary result.
        return result
    return append


class CommittedAcquisition:
    """Order acknowledged commits against one existing shared model guard lock."""

    def __init__(self, guard: LLMRequestGuard, job_id: str):
        """Own a bounded process-local set for this exact native job, never a global cache."""
        self.guard=guard
        self.job_id=job_id
        self.receipts: dict[str,Receipt]={}
        self.refusals: set[str]=set()

    def refused(self, code: str) -> None:
        """Keep a bounded finite diagnostic without exposing exceptions or changing the primary stop."""
        if code not in {'commit_ack_unconfirmed','publication_unconfirmed','publication_control_changed','row_authority_invalid'}:
            raise ValueError('Unknown commit-transfer diagnostic')
        if code not in self.refusals:
            self.refusals.add(code)
            try:logging.getLogger(__name__).warning('committed_acquisition_transfer: %s',code)
            except Exception:pass  # A broken optional log sink cannot mask a native capture/model failure.

    @contextmanager
    def capture(self, store: CatalogueStore, admission: Acquisition, operation: CardOperation | None) -> Iterator[None]:
        """Activate only inside the original reserved card callback and restore worker context."""
        if operation is None:
            yield
            return
        token=_ACTIVE.set((self,store,admission,operation.copy()))
        try:yield
        finally:_ACTIVE.reset(token)

    def acknowledge(self, receipt: Receipt) -> None:
        """Stop-first or late acknowledgement is excluded, without locking across any SQLite work."""
        with self.guard.lock:
            if self.guard.failure is None and len(self.receipts)<_MAX_RECEIPTS:
                self.receipts.setdefault(receipt.operation,receipt)

    def rows(self, store: CatalogueStore, positions: list[PositionIn], saved_rows: list[dict | None],
             project: Callable[..., dict | None], hosts: list[str]) -> dict[int, dict]:
        """Project only proven current IDs plus already-published refs, before the frozen checkpoint.

        The drained acquisition may now be failed, but its owner/generation and
        original pending journal must still match. A previous same-card ref may
        be replaced only by the proven own current ID. Other stale/foreign refs
        fail closed. Host checks never inherit mutable current coverage.
        """
        from .catalogue import identity_for_position
        result={}
        grouped: dict[str,list[Receipt]]={}
        for receipt in self.receipts.values():grouped.setdefault(receipt.product,[]).append(receipt)
        for index,position in enumerate(positions):
            identity=identity_for_position(position)
            records=grouped.get(identity.key)
            if not records:continue
            product=store.lookup(identity)
            if not product or product.get('identity_ambiguous') or product.get('acquisition_owner')!=self.job_id:
                continue
            allocation=product.get('acquisition') or {}
            if allocation.get('generation')!=records[0].generation or allocation.get('status') not in {'running','failed','done'}:
                continue
            prior=saved_rows[index] or {}
            previous=prior.get('candidates',[])+prior.get('offers',[])
            refs=[offer.get('catalogue_ref') for offer in previous]
            if any(type(ref) is not dict or ref.get('product_id')!=identity.key for ref in refs):continue
            allowed={ref['observation_id'] for ref in refs}
            current={head['current']['observation_id']:head for head in product['heads']}
            accepted=[]
            for receipt in records:
                head=current.get(receipt.operation)
                if not head or receipt.generation!=allocation['generation']:continue
                payload=head['current']
                journal=[entry.get('card_operation') for entry in product['refresh_attempts']
                         if entry['host']==receipt.host and entry['url']==receipt.url]
                owned=any(type(entry) is dict and entry.get('state')=='pending'
                          and entry.get('operation_id')==receipt.operation
                          and entry.get('evidence')=={'job_id':self.job_id,'generation':receipt.generation}
                          for entry in journal)
                if owned and material(payload)==receipt.payload_sha256:
                    accepted.append(receipt)
            if not accepted:continue
            # A published historical ref may be superseded only by our proven
            # current observation of the exact native product/host/canonical URL.
            # Resolving it supplies source identity only, never price eligibility.
            replacements={(current[r.operation]['host'],current[r.operation]['url']):current[r.operation]['current']
                          for r in accepted}
            stale=False
            for observation_id in allowed-current.keys():
                historical=store.resolve_observation(identity.key,observation_id)
                payload=historical['observation'] if historical is not None else None
                replacement=(replacements.get((payload['supplier_host'],payload['url']))
                             if payload is not None else None)
                if (replacement is None or payload['observed_at']>=replacement['observed_at']):
                    stale=True
                    break
            if stale:continue
            allowed.intersection_update(current)
            allowed.update(receipt.operation for receipt in accepted)
            isolated=copy.deepcopy(product)
            isolated['heads']=[head for oid,head in current.items() if oid in allowed]
            isolated['history']=[]
            own_operations={receipt.operation for receipt in accepted}
            prior_attempts=copy.deepcopy(prior.get('catalogue_refresh_attempts',[]))
            known_attempts={entry.get('catalogue_attempt_id') for entry in prior_attempts}
            prior_attempts.extend(entry for entry in product['refresh_attempts']
                if (entry.get('card_operation') or {}).get('operation_id') in own_operations
                and entry.get('catalogue_attempt_id') not in known_attempts)
            isolated['refresh_attempts']=prior_attempts
            # Coverage is one mutable host-wide record. It cannot authorize or
            # veto immutable own prices, even when its observation ID still matches.
            # Do not import its later diagnostics/checks; keep published checks below.
            isolated['coverage']={host:dict(status='unknown',observed_at=None,reason='',
                product_presence='unknown',observation_id=None) for host in hosts}
            isolated['acquisition_completion']=None
            # Never include an unproven last-good observation behind an accepted source.
            for head in isolated['heads']:
                if head.get('last_good') and head['last_good']['observation_id'] not in allowed:
                    head['last_good']=None
            derived=project(position,store=store,product=isolated,hosts=hosts)
            if derived is None:continue
            checks={check['host']:check for check in prior.get('source_checks',[])}
            derived['source_checks']=list(checks.values())
            derived['diagnostics']=copy.deepcopy(prior.get('diagnostics',[]))
            # Rank all allowed evidence using the native projection. Only its bounded
            # fields are writable; unrelated checks/diagnostics were preserved above.
            result[index]=derived  # Never copy materialized index/revision or unchecked row-patch authority.
        return result

    def publish(self, store: CatalogueStore, positions: list[PositionIn], saved_rows: list[dict | None],
                project: Callable[..., dict | None], hosts: list[str], *, job: dict,
                publish: Callable[[int, dict], object], stopped: Callable[[], bool]) -> None:
        """Transfer only before freeze, with an adjacent stop check and no pre-ACK row mutation."""
        for index,row in self.rows(store,positions,saved_rows,project,hosts).items():
            if {'index','revision'} & row.keys():
                self.refused('row_authority_invalid')
                continue
            if stopped():
                self.refused('publication_control_changed')
                break
            publish(index,row)
            job['rows'][index]=row
