"""One explicitly selected native price-and-photo operation under runner ownership."""

from dataclasses import dataclass
from contextlib import nullcontext
from time import time
from typing import Callable
from uuid import uuid4

from . import supplier_methods
from .browser import SelectedDocumentRefused, selected_browser_document
from .browser_transport_trace import owned_trace_scope
from .equipment_output_policy import is_graftio_equipment
from .llm import job_request_limits
from .offer_selection import offer_is_comparable
from .schemas import PositionIn
from .selected_card_photo_receipt import PhotoCheckCode, explicit_authority_receipt, photo_check, transport_check
from .search.catalogue import CatalogueConflict, SourceObservation, identity_for_position, safe_deferred_check
from .search.catalogue_producer import CataloguePublicationError, capture_and_publish, point_photo_publication
from .search.catalogue_projection import catalogue_scope, project_product
from .search.failure_policy import ResearchControlError, supplier_card_transport_diagnostic
from .search.http_card import captured_manufacturer_article, rendered_photo_valid
from .search.known_capture_intent import KnownCaptureRefused, active_intent, is_point_capture
from .search.selected_proofs import proof_ready
from .search.session import (
    PersistentSupplierHealth, SupplierDeferred, bounded_timeout, research_deadline,
    research_session, supplier_transport,
)
from .source_review import review_pending

class PointRefused(Exception):
    """Stop one selected-card request without widening its scope or retrying."""


class PointPhotoUnconfirmed(PointRefused):
    """Retain the exact failed check under the existing coarse photo refusal."""

    def __init__(self, check: PhotoCheckCode):
        """Mark one reached refusal predicate without retaining supplier data."""
        super().__init__('selected_card_photo_unconfirmed')
        self.check = check


class PointCheckpointFailed(Exception):
    """A missing CONTROL acknowledgement cannot authorize further native work."""


class PointCancelled(PointRefused):
    """CONTROL acknowledged cancellation under the current claim and fence."""


@dataclass(frozen=True)
class PointDependencies:
    """Inject ordinary native services without giving the point command discovery or extraction access."""

    store: object
    browser_factory: Callable
    image_store: Callable
    publish: Callable
    confirm: Callable
    confirm_locked: Callable
    offer_dict: Callable


class SelectedCardPhotoRun:
    """Capture one exact selected URL and retain a receipt across every admitted phase."""

    def __init__(self, job: str, position: PositionIn, target: dict, dependencies: PointDependencies,
                 *, intent=None):
        """Keep one job's mutable result and the explicitly requested immutable anchor."""
        self.job = job
        self.request = position
        self.position = position.to_result().position
        self.identity = identity_for_position(self.position)
        self.target = target
        self.url = target['url']
        self.product = target['product_id']
        self.start = target['observation_id']
        self.dependencies = dependencies
        self.store = dependencies.store
        self.intent = intent
        self.authority_receipt = explicit_authority_receipt(target)
        self.operation = None
        self.reservation_acknowledged = False
        self.entered_transport = False
        self.admission = None
        self.host = None
        self.grant = None
        self.article = ''
        self.require_fresh_article = False
        self.transport_epoch: float | None = None

    def receipt(self, reason: str, **facts) -> dict:
        """Serialize known no-send versus unproved delivery without exposing raw errors."""
        if self.authority_receipt is not None:
            facts['explicit_authority'] = self.authority_receipt
        return dict(job_id=self.job, operation_id=self.operation, product_id=self.product,
                    starting_observation_id=self.start, expected_revision=self.target['expected_revision'],
                    url=self.url, reason_code=reason,
                    request_sent=None if self.entered_transport or reason=='transport_outcome_unknown' else False,
                    **facts)

    def owns_point_authority(self) -> bool:
        """Match the active private intent and exact CONTROL grant for this native job."""
        return (self.authority_receipt is not None and is_point_capture(self.intent)
                and self.intent is active_intent() and self.intent.job_id == self.job
                and self.intent.value == self.target.get('authorization'))

    def allocate(self):
        """Require one exact comparable catalogue head before acquiring its native product lease."""
        if (self.identity.key != self.product or self.position.is_unique
                or is_graftio_equipment(self.position) or review_pending(self.request)):
            raise PointRefused('selected_card_unqualified')
        view = self.store.read_snapshot([self.identity])
        product = view['products'][self.product]
        if view['revision'] != self.target['expected_revision'] or not product or product.get('identity_ambiguous') or product['product_id'] != self.product:
            raise PointRefused('selected_card_stale')
        head = next((head for head in product['heads'] if head['url'] == self.url
                     and head['current']['observation_id'] == self.start), None)
        if head is None:
            raise PointRefused('selected_card_stale')
        self.host = head['host']
        self.article = head['current']['manufacturer_code'].strip().casefold()
        if not self.article:
            # The native article anchors comparison only. An explicit child
            # also needs its active owned capability from this exact command.
            if self.identity.kind != 'article':
                raise PointRefused('selected_card_unqualified')
            if self.intent is not None or self.authority_receipt is not None:
                if not self.owns_point_authority():
                    raise PointRefused('selected_card_authority_refused')
                self.intent.check()
            self.article = self.identity.code.casefold()
            self.require_fresh_article = True
        with catalogue_scope(self.store, snapshot=product):
            if self.exact_offer(product, self.start) is None:
                raise PointRefused('selected_card_unqualified')
        grant = supplier_methods.selected(self.url)
        if (grant is None or grant['host'] != self.host or grant['method'] != 'browser'):
            raise PointRefused('supplier_method_requires_configuration')
        self.grant = grant
        admission = self.store.acquire_missing(self.identity, tuple(product['coverage']), owner=self.job,
                                               expected_revision=view['revision'], mode='missing_data')
        if not admission.allowed:
            raise PointRefused('selected_card_stale' if admission.reason == 'snapshot_changed'
                               else 'catalogue_admission_refused')
        return admission

    def exact_offer(self, product, observation):
        """Select only the exact comparable native observation under its catalogue scope."""
        result = project_product(self.store, self.identity, self.position, snapshot=product)
        return next((offer for offer in result.all_offers
                     if offer.url == self.url and offer.catalogue_ref.get('observation_id') == observation
                     and offer_is_comparable(offer, self.position)), None)

    def before_transport(self, source, url):
        """Fence the actual one browser navigation; any alternative or repeat is refused."""
        if self.entered_transport or source != 'supplier_navigation' or url != self.url:
            raise PointRefused('selected_card_transport_failed')
        bounded_timeout(0)
        self.dependencies.confirm()
        if not self.store.check_selected_card_head(self.admission, owner=self.job, host=self.host,
                                                   url=self.url, observation_id=self.start):
            raise PointRefused('selected_card_stale')
        if self.intent is not None:
            self.intent.check()
        bounded_timeout(0)
        self.entered_transport = True
        if self.require_fresh_article:
            self.transport_epoch = time()

    def confirm_fresh_article(self, facts: dict) -> None:
        """Require an independently owned manufacturer code on the fresh quote and photo frame.

        The requested identity supplies the comparison only. A missing, foreign
        or unbound observed code stops publication before the image is retained.
        """
        rendered = facts.get('rendered_source')
        observed_at = facts.get('captured_at')
        checked_at = time()
        if (self.transport_epoch is None or type(observed_at) not in (int, float)
                or not self.transport_epoch <= observed_at <= checked_at or facts.get('http_source') or not rendered
                or facts.get('url') != self.url or facts.get('requested_url') != self.url
                or captured_manufacturer_article(facts).strip().casefold() != self.article):
            raise PointRefused('selected_card_publication_refused')
        context = facts.get('context_capture_evidence')
        photo = facts.get('screenshot_context')
        if not context or not photo:
            raise PointPhotoUnconfirmed(PhotoCheckCode.FRAME_INPUT_MISSING)
        if not rendered_photo_valid(rendered, context, photo, latest_observed_at=checked_at):
            raise PointPhotoUnconfirmed(PhotoCheckCode.FRAME_BINDING_UNVERIFIED)

    def before_publication(
        self, observation: SourceObservation, found: bool, rendered_source: dict | None,
    ) -> tuple[str, Callable[[], None]]:
        """Check exact same-card photo and fresh CONTROL ownership before the native write lock."""
        if (not self.entered_transport or observation.observation_id != self.operation
                or observation.requested_url != self.url or observation.url != self.url
                or observation.identity != self.identity or observation.supplier_host != self.host
                or observation.manufacturer_code.strip().casefold() != self.article):
            raise PointRefused('selected_card_publication_refused')
        if not found:
            raise PointPhotoUnconfirmed(PhotoCheckCode.NATIVE_SOURCE_UNQUALIFIED)
        if not rendered_source:
            raise PointPhotoUnconfirmed(PhotoCheckCode.NATIVE_RENDERED_SOURCE_MISSING)
        if observation.image.status != 'captured':
            raise PointPhotoUnconfirmed(PhotoCheckCode.NATIVE_IMAGE_NOT_CAPTURED)
        self.dependencies.confirm()
        return self.start, self.confirm_publication_locked

    def confirm_publication_locked(self):
        """Check the existing after-lock heartbeat and any explicit authorization expiry."""
        self.dependencies.confirm_locked()
        if self.intent is not None:
            self.intent.check()

    def capture(self):
        """Bind the authorized child through reservation, retained input and publication."""
        if self.intent is None:
            operation = uuid4().hex
            target_scope = nullcontext()
        else:
            self.dependencies.confirm()
            operation = self.intent.operation_id(self.url)
            target_scope = self.intent.bind_target(self.store, self.product, self.host, self.url, self.admission)
        with target_scope:
            return self.capture_bound(operation)

    def capture_bound(self, operation):
        """Reserve once, checkpoint before any transport, and publish only the exact child."""
        admitted = self.store.card_operation(
            self.product, self.host, self.url, operation_id=operation, acquisition=self.admission,
            expected_observation_id=self.start,
            evidence=dict(selected_photo_job_id=self.job, generation=self.admission.generation),
            new_intent=self.intent,
        )
        if not admitted['allowed']:
            raise PointRefused(admitted.get('reason') or 'card_pending_unknown')
        self.operation = operation
        self.dependencies.publish(self.receipt('transport_outcome_unknown'))
        self.reservation_acknowledged = True
        self.dependencies.confirm()
        health = PersistentSupplierHealth(hosts=(self.host,))
        with job_request_limits({'cloud': 0, 'search_query': 0, 'search_account': 0}):
            with research_session(health, deadline=research_deadline(), on_transport=self.before_transport):
                with supplier_transport(self.url):
                    supplier_methods.current(self.grant, self.url)
                    bounded_timeout(0)
                    if self.intent is not None:
                        self.intent.check()
                    binding = dict(job_id=self.job, product_id=self.product, operation_id=operation,
                                   generation=self.admission.generation, position_index=0)
                    explicit_diagnostic = self.owns_point_authority()
                    diagnose_goto = self.intent is None or explicit_diagnostic
                    trace_scope = owned_trace_scope(binding) if diagnose_goto else nullcontext()
                    with (trace_scope, selected_browser_document(self.url, diagnose_goto=diagnose_goto,
                                                                 project_goto=explicit_diagnostic),
                          self.dependencies.browser_factory() as browser,
                          point_photo_publication(
                              self.url, self.before_publication,
                              validate_facts=self.confirm_fresh_article if self.require_fresh_article else None,
                          )):
                        observed = capture_and_publish(
                            self.store, self.identity, self.position, self.url, browser=browser,
                            image_store=self.dependencies.image_store(), acquisition=self.admission,
                            supplier_host=self.host, observation_id=operation, photo_only=True,
                        )
        if not self.entered_transport:
            raise PointPhotoUnconfirmed(PhotoCheckCode.CAPTURE_TRANSPORT_UNCONFIRMED)
        if observed is None:
            raise PointPhotoUnconfirmed(PhotoCheckCode.CAPTURE_RESULT_MISSING)
        if observed.observation_id != operation or observed.url != self.url:
            raise PointRefused('selected_card_publication_refused')
        self.store.card_operation(self.product, self.host, self.url, operation_id=operation,
                                  acquisition=self.admission, resolve=True, evidence=dict(basis='observation'))
        product = self.store.lookup(self.identity)
        with catalogue_scope(self.store, snapshot=product):
            offer = self.exact_offer(product, operation)
            if offer is None:
                raise PointPhotoUnconfirmed(PhotoCheckCode.CURRENT_OFFER_UNVERIFIED)
            if not proof_ready(offer, self.position):
                raise PointPhotoUnconfirmed(PhotoCheckCode.CURRENT_PROOF_UNVERIFIED)
            return product, self.dependencies.offer_dict(offer, self.position.type_mark, position=self.position)

    def deferral(self, error):
        """Record a typed no-send only for the existing verified supplier admission refusal."""
        if self.entered_transport or error.admission_url != self.url:
            return self.receipt('selected_card_transport_failed')
        try:
            check = safe_deferred_check(error.check, self.host)
        except (ValueError, TypeError):
            return self.receipt('selected_card_transport_failed')
        value = self.receipt(check['reason_code'], supplier_check=check)
        self.store.record_refresh_attempt(
            self.product, self.host, self.url, attempted_at=time(), outcome='unknown',
            reason='selected_proof_failed: Получение дополнительного снимка отложено поставщиком',
            acquisition=self.admission,
            close_point_presend=self.reservation_acknowledged,
            point_intent=self.intent,
            photo_deferral=dict(job_id=self.job, operation_id=self.operation, stage='supplier_admission',
                                request_sent=False, check=check),
        )
        return value

    def run(self):
        """Publish the exact point result, balancing the native lease even on exceptions."""
        result = None
        product = offer = None
        cancelled_by_control = False
        self.dependencies.publish(self.receipt('awaiting_admission'))
        try:
            bounded_timeout(0)
            if self.intent is not None:
                self.intent.check()
            self.admission = self.allocate()
            product, offer = self.capture()
            result = self.receipt('selected_card_observed', observation=dict(
                observation_id=self.operation, amount=offer['listed_price_with_vat'],
                sale_unit=offer['price_unit'], source_sha256=offer['catalogue_source_sha256'],
                image_sha256=offer['catalogue_image']['sha256'],
            ))
        except PointCancelled as error:
            cancelled_by_control = True
            result = self.receipt(str(error))
        except PointPhotoUnconfirmed as error:
            result = self.receipt(str(error))
            diagnostic = photo_check(error.check.value, result['request_sent'])
            if self.operation is not None and diagnostic is not None:
                result['photo_check'] = diagnostic
        except PointRefused as error:
            result = self.receipt(str(error))
        except KnownCaptureRefused as error:
            reason = {
                'known_capture_expired': 'selected_card_authority_expired',
                'known_capture_parents_changed': 'selected_card_pending_changed',
            }.get(str(error), 'selected_card_authority_refused')
            result = self.receipt(reason)
        except SelectedDocumentRefused as error:
            result = self.receipt('selected_card_transport_failed')
            navigation = error.navigation if self.owns_point_authority() else None
            diagnostic = transport_check(error.code, result['request_sent'], navigation=navigation)
            if diagnostic is not None:
                result['transport_check'] = diagnostic
        except SupplierDeferred as error:
            try:
                result = self.deferral(error)
            except CatalogueConflict:
                result = self.receipt('selected_card_owner_lost')
        except supplier_methods.MethodUnavailable:
            result = self.receipt('supplier_method_requires_configuration')
        except supplier_methods.MethodControlError:
            result = self.receipt('supplier_method_control_unavailable')
        except CatalogueConflict:
            result = self.receipt('selected_card_owner_lost')
        except CataloguePublicationError:
            result = self.receipt('selected_card_publication_refused')
        except ResearchControlError:
            result = self.receipt('selected_card_cancelled')
        except PointCheckpointFailed:
            raise
        except Exception as error:
            reason = ('selected_card_transport_failed' if self.host
                      and supplier_card_transport_diagnostic(error, self.host) else 'selected_card_processing_failed')
            result = self.receipt(reason)
        finally:
            if cancelled_by_control and self.reservation_acknowledged and not self.entered_transport:
                try:
                    self.store.close_cancelled_selected_card(self.admission, self.host, self.url,
                                                             owner=self.job, operation_id=self.operation,
                                                             point_intent=self.intent)
                except CatalogueConflict:
                    result = self.receipt('selected_card_owner_lost')
            if self.admission is not None and not self.store.finish_acquisition(self.admission, owner=self.job):
                result = self.receipt('selected_card_owner_lost')
                product = offer = None
        self.dependencies.publish(result, offer=offer, terminal=True)
        return product
