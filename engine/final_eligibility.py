"""One final-document boundary: contextual admissibility and three independent sellers."""
from contextlib import contextmanager

from .offer_selection import independent_offers, offer_is_comparable
from .equipment_output_policy import is_graftio_equipment, letter_offers


class CatalogueAcquisitionRequired(ValueError):
    """Mark a native build refusal for requested rows missing from the catalogue."""


class FinalEligibilityRefused(ValueError):
    """Expected native refusal; receipt diagnostics never include exception text."""
    code = 'final_document_not_ready'

    def __init__(self, message, positions):
        super().__init__(message)
        self._positions = []
        self._truncated = len(positions) > 64
        for item in positions[:64]:
            values = tuple(item.get(k) for k in ('position', 'eligible', 'required'))
            if (all(type(v) is int for v in values)
                    and abs(values[0]) < 2**63
                    and 0 <= values[1] < 2**31 and 1 <= values[2] < 2**31):
                self._positions.append(values)
            else:
                self._truncated = True

    def diagnostic(self):
        return {'code': 'final_document_not_ready',
                'positions': [dict(zip(('position', 'eligible', 'required'), values))
                              for values in self._positions],
                'truncated': self._truncated}


def prepare_final_results(results):
    prepared = []
    missing = []
    refusals = []
    for result in results:
        pos = result.position
        from .search.base_db import apply_refresh
        # An open draft may predate a failed refresh; client flags cannot
        # override the newest trusted request-context receipt.
        pool = result.all_offers or result.offers
        catalogue = [o for o in pool if o.catalogue_ref]
        legacy = [o for o in pool if not o.catalogue_ref]
        if legacy:
            # Legacy request receipts must never overwrite an immutable
            # catalogue observation. Mixed requests retain both guarded pools.
            retained = result.model_copy(update={'all_offers': legacy,
                'offers': [o for o in result.offers if not o.catalogue_ref]})
            apply_refresh(pos, retained)
            result.all_offers = list(retained.all_offers or retained.offers) + catalogue
        # Only the existing unique equipment workflow may use its letter price.
        unique_letters = [o for o in result.offers if pos.is_unique and o.from_letter]
        pool = result.all_offers or result.offers
        eligible = independent_offers(pool, pos)
        from .search.selected_proofs import proof_ready
        eligible = [o for o in eligible if not o.catalogue_ref or proof_ready(o,pos)]
        own_equipment = is_graftio_equipment(pos)
        if own_equipment:
            eligible = sorted(letter_offers(pos, pool), key=lambda o: o.price_with_vat)
        elif unique_letters:
            eligible = sorted((o for o in unique_letters
                               if offer_is_comparable(o, pos, require_seller=False)),
                              key=lambda o: o.price_with_vat)
            if not eligible:
                missing.append(f'{pos.number}: нет допустимой цены из письма')
                refusals.append(dict(position=pos.number, eligible=0, required=1))
        elif len(eligible) < 3:
            missing.append(f'{pos.number}: {len(eligible)} из 3 независимых допустимых поставщиков')
            refusals.append(dict(position=pos.number, eligible=len(eligible), required=3))
        prepared.append((result,eligible if unique_letters or own_equipment else eligible[-3:],pool))
    if missing:
        raise FinalEligibilityRefused('Итоговые документы не готовы: '+ '; '.join(missing)+
                         '. Сохраните предварительный отчёт и дополните предложения.', refusals)
    # Do not mutate any row until every row is eligible.
    for result,offers,pool in prepared:
        result.all_offers = list(pool)
        result.offers = offers
    return results


def coverage_notice(product):
    """Coverage is disclosure, never financial authority or absence evidence."""
    if product.get('acquisition_completion'):
        return ''
    return ('Полнота проверки всех источников не подтверждена. Документы формируются только '
            'по проверенным предложениям; ошибки, неопределённые и непроверенные источники '
            'сохранены в сводке. Неизвестные причины не восстановлены.')


class CatalogueBuild:
    """Keep the ordinary build's server-selected observations tied to one native snapshot."""

    def __init__(self, store, snapshot, results, known):
        """Freeze only known market rows after the native final offer selection."""
        self.store = store
        self.snapshot = snapshot
        self.rows = {
            index: (result.position.model_copy(deep=True),
                    tuple(offer.model_copy(deep=True) for offer in result.offers))
            for index, result in enumerate(results)
            if index in known and not result.position.is_unique and not is_graftio_equipment(result.position)
        }

    def _checked_rows(self, db):
        """Recheck the native revision, current heads, proof bytes and selected operation states."""
        from .search.catalogue import CatalogueConflict, identity_for_position
        from .search.catalogue_projection import catalogue_scope
        from .search.selected_proofs import proof_ready
        from .search.session import bounded_timeout

        bounded_timeout(0)
        revision = db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]
        if revision != self.snapshot['revision']:
            raise CatalogueConflict('catalogue_build_revision_changed')
        independently_ready = set()
        with catalogue_scope(self.store, snapshot=self.snapshot):
            for index, (position, offers) in self.rows.items():
                identity = identity_for_position(position)
                product = self.snapshot['products'][identity.key]
                matches = self.store._identity_candidates(db, identity)
                if len(matches) != 1 or matches[0]['id'] != product['product_id']:
                    raise CatalogueConflict('catalogue_build_identity_changed')
                selected = [offer for offer in offers if offer.catalogue_ref]
                confirmed = [
                    self._check_observation(db, product, offer, proof_ready(offer, position))
                    for offer in selected
                ]
                allocation = product.get('acquisition') or {}
                if len(confirmed) == 3 and all(confirmed) and allocation.get('status') in (None, 'done') and not allocation.get('error'):
                    independently_ready.add(index)
        bounded_timeout(0)
        return independently_ready

    @staticmethod
    def _check_observation(db, product, offer, proof):
        """Require one exact current record and never count an unresolved selected capture."""
        from .search.catalogue import CatalogueConflict

        reference = offer.catalogue_ref
        heads = [head for head in product['heads']
                 if head['current']['observation_id'] == reference['observation_id']]
        if not proof or reference['product_id'] != product['product_id'] or len(heads) != 1:
            raise CatalogueConflict('catalogue_build_proof_changed')
        head, = heads
        observation = head['current']
        row = db.execute(
            'SELECT o.revision FROM heads h JOIN observations o ON o.id=h.current_id '
            'WHERE h.product_id=? AND h.host=? AND h.url=? AND h.current_id=?',
            (product['product_id'], head['host'], head['url'], observation['observation_id']),
        ).fetchone()
        if row is None:
            raise CatalogueConflict('catalogue_build_head_changed')
        CatalogueBuild._check_attempts(product, head, row['revision'])
        coverage = product['coverage'].get(head['host'], {})
        return (
            observation['state'] == 'observed' and bool(observation.get('seller_evidence'))
            and coverage.get('status') == 'found' and coverage.get('product_presence') == 'observed'
            and coverage.get('observation_id') == observation['observation_id']
            and coverage.get('observed_at') == observation['observed_at']
        )

    @staticmethod
    def _check_attempts(product, head, observation_revision):
        """Check the selected operation under both its requested and observed card URLs."""
        from .search.catalogue import CatalogueConflict

        identifier = head['current']['observation_id']
        urls = {head['url'], head['current']['requested_url']}
        current = {}
        for attempt in sorted(product['refresh_attempts'], key=lambda item: item['catalogue_attempt_revision']):
            if attempt['host'] != head['host'] or attempt['url'] not in urls:
                continue
            for kind in ('card_operation', 'recorded_refresh'):
                event = attempt.get(kind)
                if event is not None:
                    current[kind, attempt['url'], event['operation_id']] = (event, attempt)
        for (kind, _, operation), (event, attempt) in current.items():
            pending = event['state'] == 'pending'
            if pending and (operation == identifier or attempt['catalogue_attempt_revision'] > observation_revision):
                raise CatalogueConflict('catalogue_build_capture_unsettled')
            if operation != identifier:
                continue
            if kind == 'card_operation' and event['evidence'].get('basis') != 'observation':
                raise CatalogueConflict('catalogue_build_capture_unsettled')
            if kind == 'recorded_refresh' and (attempt['outcome'] != 'observed'
                                               or attempt['observation_id'] != identifier
                                               or attempt['source_url'] != head['url']):
                raise CatalogueConflict('catalogue_build_capture_unsettled')

    def require_rendered_selection(self, results):
        """Refuse if the final builders would receive different catalogue references."""
        from .search.catalogue import CatalogueConflict

        for index, (_, offers) in self.rows.items():
            expected = tuple(offer.catalogue_ref for offer in offers if offer.catalogue_ref)
            actual = tuple(offer.catalogue_ref for offer in results[index].offers if offer.catalogue_ref)
            if actual != expected:
                raise CatalogueConflict('catalogue_build_selection_changed')

    def preflight(self, legacy):
        """Use verified catalogue evidence, retaining the existing gate for other saved rows."""
        if not self.rows:
            return []
        with self.store._connection() as db:
            independently_ready = self._checked_rows(db)
        positions = [None] * (max(self.rows) + 1)
        warnings = []
        from .search.catalogue import identity_for_position

        for index, (position, _) in self.rows.items():
            positions[index] = position
            if index in independently_ready:
                notice = coverage_notice(self.snapshot['products'][identity_for_position(position).key])
                if notice:
                    warnings.append(dict(number=position.number, code='source_coverage_uncertain', reason=notice))
        fallback = self.rows.keys() - independently_ready
        if fallback:
            warnings.extend(legacy(positions, self.snapshot, fallback, self.store))
        return warnings

    @contextmanager
    def publication(self):
        """Hold native writers across the final checked publication; staging stays outside."""
        if not self.rows:
            yield
            return
        with self.store._connection(write=True) as db:
            self._checked_rows(db)
            yield


def require_terminal_research(job,*,local_terminals=None):
    """Read durable lifecycle at both final boundaries; client readiness is irrelevant."""
    from .search.session import bounded_timeout
    bounded_timeout(0)
    from .search.local_terminal import VerifiedLocalTerminal,_ISSUER,REASON
    if type(job) is not dict:raise ValueError('Invalid research lifecycle')
    local_terminals=local_terminals or {}
    def local_row(row):
        proof=local_terminals.get(row.get('catalogue_product_id'))
        return (type(proof) is VerifiedLocalTerminal and proof._issuer is _ISSUER
                and proof.owner==job.get('job_id') and row.get('catalogue_acquisition_error')==proof.error)
    local_error=(job.get('status')=='error' and job.get('error_code')=='catalogue_acquisition_failed'
                 and job.get('error')==REASON and any(local_row(r) for r in job.get('rows',[]) if r))
    if (type(job) is not dict or (job.get('status')!='done' and not local_error)
            or job.get('cancel_requested') or job.get('first_stop') is not None
            or (not local_error and (job.get('error') or job.get('error_code')))
            or any(job.get(k) for k in ('awaiting_provider','awaiting_supplier','awaiting_slice',
                                      'catalogue_awaiting_products'))
            or type(job.get('completed')) is not int or job['completed']!=job.get('total')
            or not job.get('rows') or any(not r or r.get('status') in
                {'pending','running','stale','error'} or r.get('catalogue_acquisition_running')
                or (r.get('catalogue_acquisition_error') and not local_row(r)) for r in job['rows'])):
        raise ValueError('Итоговые документы не готовы: поиск не завершён или остановлен')
