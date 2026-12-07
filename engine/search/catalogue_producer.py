"""Publish owned source captures; refresh never discovers a new supplier URL."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, TYPE_CHECKING
from concurrent.futures import CancelledError

from .catalogue import ProductIdentity, SourceObservation, ImageEvidence, ScheduledRefreshAttempt
from .failure_policy import ResearchControlError

if TYPE_CHECKING:
    from ..models import PriceOffer, SpecPosition
    from .card_batch import CardSnapshot
    from .catalogue import Acquisition, CatalogueStore, RecordedRefresh
    from .catalogue_images import CatalogueImageStore

_PUBLICATION_REASONS = {
    'catalogue_seller_binding_invalid': 'Происхождение реквизитов продавца не связано с текущим источником',
    'catalogue_operation_id_invalid': 'Идентификатор серверной операции публикации некорректен',
    'catalogue_snapshot_changed': 'Сохранённый снимок исходных данных изменён',
    'catalogue_owner_unconfirmed': 'Независимый основной товар не подтверждён',
    'catalogue_article_conflict': 'Артикулы одного поколения источника противоречат друг другу',
    'catalogue_generation_mismatch': 'Предложение относится к другому поколению источника',
    'catalogue_quote_evidence_missing': 'Подтверждение цены отсутствует; независимая строка покупки не установлена',
    'catalogue_source_binding_invalid': 'Привязка исходных данных основного товара не подтверждена',
    'catalogue_source_amount_unobserved': 'Цена не наблюдается в сохранённом источнике',
    'catalogue_purchase_price_conflict': 'Выбрана другая ценовая ветка вместо текущего основного предложения',
    'catalogue_purchase_unit_conflict': 'Единица предложения противоречит напечатанной единице продажи',
}

class CataloguePublicationError(ValueError):
    """Safe producer cause, never raw supplier/SDK exception text."""
    def __init__(self, code):
        if code not in _PUBLICATION_REASONS:
            raise ValueError('Unknown publication code')
        self.code = code
        super().__init__(_PUBLICATION_REASONS[code])
    def diagnostic(self):
        return dict(code=self.code,reason=_PUBLICATION_REASONS[self.code],
                    failure_source='catalogue_producer',failure_scope='card',failure_cause='source_binding')


def _image(facts, observation_id, url, stamp, image_store):
    from ..review_context import context_valid
    context = facts.get('context_capture_evidence') or {}
    reference = facts.get('screenshot_context') or ''
    error = facts.get('context_capture_review_reason') or 'native_capture_missing'
    if reference and context:
        try:
            root = image_store.root.resolve()
            path = Path(reference)
            path = path if path.is_absolute() else root/path
            if path.is_symlink() or path.resolve().parent != root or path.stat().st_size > image_store.max_bytes:
                raise ValueError('unowned_capture')
            data = path.read_bytes()
            if not context_valid(context, str(path), url, data):
                raise ValueError('capture_binding_invalid')
            retained = image_store.retain(data, observation_id=observation_id, url=url,
                observed_at=stamp, captured_at=context['captured_at'])
            # Filename is a storage locator; source pixels/hash/date stay intact.
            filename = Path(retained['local_path']).name
            context = dict(context, filename=filename)
            return ImageEvidence(observation_id, url, stamp, 'captured',
                sha256=retained['sha256'], local_path=filename, size=retained['size'],
                bucket=retained['bucket'], key=retained['key'], captured_at=context['captured_at'],
                error=retained['error'], context_evidence=context)
        except (ResearchControlError, CancelledError):
            raise
        except (OSError, KeyError, TypeError, ValueError):
            error = 'capture_binding_invalid'
    return ImageEvidence(observation_id, url, stamp, 'missing', error=error[:2048])

def _interpret(text, raw):
    from ..source_quote import _pricing_terms, selected_price_context, firm_price_role_reason
    from ..price_capture import visible_prices
    currency = 'RUB' if re.search(r'₽|\bруб(?:лей|ля|ль|\.)?\b|\bRUB\b', text, re.I) else 'unknown'
    vat = ('excluded' if re.search(r'без\s+НДС|НДС\s+не\s+включ', text, re.I) else
           'included' if re.search(r'с\s+НДС|НДС\s+включ', text, re.I) else 'unknown')
    availability = 'unknown' # Source purchase scope is selected after interpretation.
    values = list(dict.fromkeys(visible_prices(text)))
    if raw is None:
        raw = values[0] if len(values) == 1 else None
    if raw is not None and (type(raw) not in (int,float) or not math.isfinite(raw) or raw <= 0
        or not any(math.isclose(raw,v,rel_tol=1e-8,abs_tol=.005) for v in values)):
        raise CataloguePublicationError('catalogue_source_amount_unobserved')
    price_text, unit_text = selected_price_context(text, raw) if raw is not None else ('','')
    terms = _pricing_terms(text, raw) if raw is not None else text
    review = firm_price_role_reason(price_text, unit_text, terms)
    if re.search(r'клуб|по\s+карт[еы]|при\s+(?:покупк|заказ)|оптов|от\s+\d+\s*(?:шт|м)',unit_text+' '+price_text+' '+terms,re.I):
        review = 'conditional_purchase_price'
    return raw, currency, vat, availability, terms, bool(review)

def _bound_main_facts(facts, image_store, *, allow_full_url=False):
    """Read the exact, untruncated frame, with full-URL support only for diagnostics."""
    reference=(facts.get('main_facts') or {}).get('ref','')
    if not re.fullmatch(r'main_facts/[a-f0-9]{32}\.json',reference):raise CataloguePublicationError('catalogue_source_binding_invalid')
    root=image_store.root.resolve();folder=image_store.root/'main_facts';path=folder/Path(reference).name
    try:
        if folder.is_symlink() or folder.resolve()!=root/'main_facts' or path.is_symlink() or path.resolve().parent!=root/'main_facts' or path.stat().st_size>1024*1024:raise ValueError('unowned_frame')
        raw=path.read_bytes();owned=json.loads(raw)
        if (hashlib.sha256(raw).hexdigest()!=facts['main_facts']['sha256']
            or owned.get('version')!=1 or owned.get('role')!='main_card_facts'
            or not owned.get('owner_bound') or owned.get('owner_truncated')
            or any(owned.get(k)!=facts.get(v) for k,v in [('purchase_text','purchase_text'),('owner_text','text'),('main_title','main_title'),('article','page_article'),('observed_at','captured_at')])
            or facts['main_facts'].get('observed_at')!=facts['captured_at']):raise ValueError('frame_changed')
        from .product_identity import canonical_card_url
        actual = canonical_card_url(facts['url'])
        requested = canonical_card_url(facts.get('requested_url', facts['url']))
        seen = canonical_card_url(owned.get('document_url')), canonical_card_url(owned.get('requested_url'))
        legacy = actual.split('?')[0], requested.split('?')[0]
        if seen != legacy and not (allow_full_url and actual and requested and seen == (actual, requested)):
            raise ValueError('frame_url_changed')
        return owned
    except (OSError,KeyError,TypeError,ValueError):raise CataloguePublicationError('catalogue_source_binding_invalid') from None


def _bound_purchase(facts, image_store):
    """Reparse the immutable producer frame, never caller/model price fields."""
    from ..source_quote import owned_purchase_facts
    if not facts.get('purchase_text'):
        return None
    return owned_purchase_facts(_bound_main_facts(facts, image_store)['purchase_text'])


def _quote_only_notice(facts, image_store):
    """Verify an optional report notice without weakening current owned-price checks."""
    from ..source_quote import owned_price_on_request
    if not facts.get('main_facts'):
        return False
    try:
        frame = _bound_main_facts(facts, image_store, allow_full_url=True)
    except CataloguePublicationError:
        # Diagnostic proof is optional and cannot change source or price admission.
        return False
    return owned_price_on_request(frame['owner_text'], frame['main_title'], frame['purchase_text'])

def publish_facts(store, identity, position, facts, *, image_store, offer=None, acquisition=None, verified_owner=False, observation_id=None, source_review=None):
    """Persist owned observations, including conditional raw cash without a purchase unit."""
    from ..source_quote import primary_text,verified_owned_text
    from .catalogue_projection import _identity_reason
    from .product_identity import canonical_card_url, card_host
    from ..price_capture import _sale_lot
    from .session import bounded_timeout
    from .owned_purchase_row import CONDITIONAL_BASE_REVIEW, from_facts
    bounded_timeout(1)
    point = _POINT_PHOTO_PUBLICATION.get()
    if point is not None and point.validate_facts is not None:
        if not verified_owner:
            raise CataloguePublicationError('catalogue_owner_unconfirmed')
        point.validate_facts(facts)
    conditional_base = None
    if type(source_review) is dict and source_review.get('code')==CONDITIONAL_BASE_REVIEW:
        conditional_base = _conditional_snapshot_price(position,facts)
        if (conditional_base is None or acquisition is None or not verified_owner or offer is not None
                or source_review!=conditional_base.diagnostic()):
            raise CataloguePublicationError('catalogue_source_binding_invalid')
    url = canonical_card_url(facts['url'])
    stamp = facts['captured_at']
    source=facts.get('http_source') or facts.get('rendered_source')
    if source and str(source.get('ref','')).startswith('http_cards/'):
        from .http_card import http_primary_source,read_source
        retained=read_source(source,allow_rendered=True)
        if retained and retained[0].get('role')=='http_primary_dom':
            source=http_primary_source(source);facts=dict(facts,http_source=source)
    try:text=verified_owned_text(facts['text'],source,url=url,observed_at=stamp) if source and conditional_base is None else primary_text(facts['text'])
    except (ValueError,TypeError,KeyError,OSError):raise CataloguePublicationError('catalogue_source_binding_invalid') from None
    row=from_facts(facts)
    purchase=None if row and row.get('version')==2 else _bound_purchase(facts,image_store)
    raw = offer.listed_price_with_vat if offer is not None else None
    # Quote-only wording is scoped to the main product, so unrelated cards in
    # a wider rendered owner cannot supply its numeric price.
    quote_only = (verified_owner and raw is None and not row
                  and conditional_base is None
                  and (purchase is None or purchase['raw_amount'] is None)
                  and _quote_only_notice(facts, image_store))
    if row:
        from ..price_capture import _unit
        if offer is not None and (raw is not None and raw!=row['raw_amount'] or _unit(offer.price_unit)!=_unit(row['sale_unit'])):
            raise CataloguePublicationError('catalogue_purchase_row_conflict')
        raw=row['raw_amount']
    if conditional_base is not None:
        if row is not None:
            raise CataloguePublicationError('catalogue_source_binding_invalid')
        raw,currency,vat,availability,terms,conditional = (
            conditional_base.amount,'RUB','unknown','unknown',conditional_base.terms,True
        )
        sale='unknown'
    elif purchase is not None:
        from ..price_capture import _unit
        if offer is not None:
            if raw is not None and (purchase['raw_amount'] is None or not math.isclose(raw,purchase['raw_amount'],rel_tol=1e-8,abs_tol=.005)):raise CataloguePublicationError('catalogue_purchase_price_conflict')
            placeholder=not purchase['sale_unit'] and offer.price_unit in ('','не указана') and offer.unit_review_required
            if offer.price_unit and not placeholder and _unit(offer.price_unit)!=_unit(purchase['sale_unit']):raise CataloguePublicationError('catalogue_purchase_unit_conflict')
        raw, currency, vat, availability, terms, conditional = _interpret(facts['purchase_text'],purchase['raw_amount'])
        if purchase['raw_amount'] is None:raw=None
        conditional=conditional or bool(purchase['reason'])
        sale=purchase['sale_unit']
    else:
        raw, currency, vat, availability, terms, conditional = _interpret('' if quote_only else text, raw)
        sale = offer.price_unit if offer is not None else facts.get('sale_unit','')
    if row and row.get('version')==2:
        # Full immutable owner text stays in source_text; only the selected
        # current quote's verified role scope supplies pricing conditions.
        raw,currency,vat,availability,terms,conditional=_interpret(row['price_text']+'\n'+row['terms_text'],row['raw_amount'])
        sale=row['sale_unit']
    if facts.get('rendered_source') and conditional_base is None:
        from .http_card import read_source
        source=facts['rendered_source'];retained=read_source(source,allow_rendered=True)
        if (not retained or retained[0].get('role')!='rendered_primary_dom'
            or retained[0]['observed_at']!=stamp or retained[1]['text']!=text
            or source.get('main_facts')!=facts.get('main_facts')):raise CataloguePublicationError('catalogue_source_binding_invalid')
        if facts.get('context_capture_evidence') or facts.get('screenshot_context'):
            from .http_card import rendered_photo_valid
            if not rendered_photo_valid(source,facts.get('context_capture_evidence') or {},facts.get('screenshot_context') or ''):
                facts=dict(facts,screenshot_context='',context_capture_evidence={},context_capture_review_reason='Текущий снимок не связан с сохранёнными сведениями карточки')
    if not sale and raw is not None and purchase is None:
        from ..source_quote import selected_price_context
        unit_text = selected_price_context(text,raw)[1]
        denominations = set(re.findall(r'(?:/|\bза(?=\s|\d|$)\s*)\s*((?:\d+(?:[.,]\d+)?\s*)?(?:шт|м|упаковк[ау]|компл))\b', unit_text,re.I))
        if len(denominations) == 1:
            sale = denominations.pop().strip()
            sale = re.sub(r'^1\s+','',sale)
    if source_review is not None and not sale and purchase is None:
        from ..source_quote import labelled_sale_units
        labelled = labelled_sale_units(text)
        if len(labelled) == 1:
            sale = labelled[0]
    if row:
        sale=row['sale_unit']
    sale = sale or 'unknown'
    lot = _sale_lot(sale)
    package = facts.get('package_quantity') if conditional_base is None else None
    state = 'review' if conditional or vat=='excluded' or currency=='unknown' or sale=='unknown' else 'observed'
    if raw is None:
        state = 'unpriced'
    if observation_id is not None and (type(observation_id) is not str or not re.fullmatch(r"[0-9a-f]{32}",observation_id)):
        raise CataloguePublicationError("catalogue_operation_id_invalid")
    oid = observation_id or uuid.uuid4().hex
    from ..requisites.supplier import captured_seller_evidence, seller_evidence_requisites, seller_evidence_reason
    try:
        seller_evidence = captured_seller_evidence(facts, offer.requisites.seller_source if offer is not None else None)
    except ValueError as error:
        if conditional_base is None:
            raise
        raise CataloguePublicationError('catalogue_seller_binding_invalid') from error
    if conditional_base is not None and (not seller_evidence or seller_evidence_reason(seller_evidence)):
        raise CataloguePublicationError('catalogue_seller_binding_invalid')
    if offer is not None and offer.seller_evidence is not None and offer.seller_evidence != seller_evidence:
        raise CataloguePublicationError('catalogue_seller_binding_invalid')
    seller = seller_evidence_requisites(seller_evidence, offer.requisites if offer is not None else None)
    values = dict(observation_id=oid,identity=identity,supplier_host=facts.get('supplier_host') or card_host(url),
        requested_url=facts.get('requested_url',url),url=url,observed_at=stamp,issuer=facts.get('issuer','supplier_rendered'),
        title=facts['main_title'],manufacturer_code=facts.get('page_article',''),source_text=text,
        source_sha256=hashlib.sha256(text.encode()).hexdigest(),raw_amount=raw,currency=currency,vat=vat,
        sale_unit=sale,lot_quantity=lot[0] if lot else None,package_quantity=package,
        purchase_terms=terms,availability=availability,state=state,
        seller_name=seller.name, seller_inn=seller.inn, seller_evidence=seller_evidence,
        image=_image(facts,oid,url,stamp,image_store),validation_version='catalogue-native-v1',purchase_row=row)
    from .product_identity import native_request_role, _NATIVE_MODEL_INTENT
    if verified_owner and native_request_role(position)=='model':
        from .catalogue import identity_for_position
        expected=store.lookup(identity_for_position(position))
        # Background context is independently installed from this same issuer.
        inherited=any(h['current']['validation_version']==_NATIVE_MODEL_INTENT and h['current']['identity']==identity.payload() for h in (store.lookup(identity) or {}).get('heads',[]))
        if ((expected and expected['product_id']==identity.key) or inherited) and identity.kind=='model' and identity.code==position.type_mark and identity.descriptor==(position.full_name or position.name):
            values['validation_version']=_NATIVE_MODEL_INTENT
    from .product_identity import _NATIVE_ARTICLE_INTENT, _NATIVE_REQUEST_CONTEXT
    if verified_owner and identity.kind=='article':
        binding=_NATIVE_REQUEST_CONTEXT.get()
        if binding and binding.get('article')==identity.code:
            from .catalogue import validate_native_request_contract
            original_contract=binding.get('contract')
            contract=original_contract or dict(version='native-source-constraints-v1',identity_sha256=identity.key,
                issuer=values['issuer'],reader='native_pdf',**{k:binding[k] for k in ('model','article','mark','name','requested')})
            contract={**contract,'issuer':values['issuer']}
            from .product_identity import alternative_policy
            policy=alternative_policy(position)
            if policy['sha256']:
                contract={**contract,'version':'native-source-constraints-v2','alternative_articles':policy['alternative_articles'],'alternative_names':policy['alternative_names'],'alternatives_policy_sha256':policy['sha256']}
            values['native_request_contract']=validate_native_request_contract(contract,identity,values['issuer'])
            values['validation_version']=_NATIVE_ARTICLE_INTENT
    from .purchase_preview import derive_unit_basis,has_preview_sequence
    cash=offer.source_quote_evidence or {} if offer is not None else None
    basis=derive_unit_basis(values,cash) if conditional_base is None else None
    if basis is not None:
        values.update(unit_basis=basis,sale_unit=basis['sale_unit'],lot_quantity=1,package_quantity=None)
        if not conditional and currency=='RUB' and vat!='excluded':values['state']='observed'
    elif has_preview_sequence(text):
        values['unit_basis_reason']='preview_selected_cash_missing' if not cash else 'preview_cash_or_roles_unconfirmed'
    proof=(offer.source_quote_evidence or {}).get('factory_unit_proof') if offer is not None else None
    if proof is not None:
        from .factory_reference import verify_proof,validate_observation_proof,FactoryEvidenceError
        try:proof=verify_proof(proof,position);validate_observation_proof(proof,{**values,'identity':identity.payload()})
        except (FactoryEvidenceError,OSError,ValueError,KeyError):raise CataloguePublicationError('catalogue_source_binding_invalid') from None
        values['unit_equivalence']=proof
    from .primary_availability import scoped_availability
    if conditional_base is None:
        values['availability']=scoped_availability(text,raw,owner_bound=verified_owner,unit_basis=basis)
    from ..price_capture import _unit
    from .purchase_preview import valid_unit_basis
    if (verified_owner and facts.get('main_facts') and basis is not None and valid_unit_basis(values,basis)
        and {_unit(values['sale_unit']),_unit(position.unit)}=={'шт','м'}):
        source=_primary_characteristics_reference(facts,image_store.root,values)
        if source is not None:values['primary_source']=source
    identity_reason=_identity_reason(dict(values,identity=identity.payload()),position)
    if identity_reason:
        if not verified_owner:
            raise CataloguePublicationError('catalogue_owner_unconfirmed')
        values['state']='review' if identity_reason=='Производитель основного товара не подтверждён' else 'identity_conflict'
    if source_review is not None:
        if not verified_owner or offer is not None or raw is None or identity_reason:
            raise CataloguePublicationError('catalogue_owner_unconfirmed')
        values['state'] = 'review'
    if offer is not None:
        values.update(region_status=offer.region_status or 'unknown',region_evidence=offer.region_evidence,
                      in_moscow_region=offer.in_moscow_region)
    observation = SourceObservation(**values)
    from .catalogue_projection import _facts
    from ..requisites.supplier import valid_inn
    from ..region_policy import region_status
    _, reason = _facts(observation.payload(),position)
    found = source_review is None and not reason and not seller_evidence_reason(seller_evidence) and bool(observation.seller_name) and valid_inn(observation.seller_inn) and region_status(values)!='incompatible'
    # A report notice cannot substitute for price, identity or source verification.
    price_on_request = bool(quote_only and not identity_reason and observation.state == 'unpriced')
    bounded_timeout(1) # Cancellation after capture/upload forbids publication.
    review = {'source_review': source_review} if source_review is not None else {}
    if point is not None:
        expected_head, confirm_locked = point.guard(observation, found, facts.get('rendered_source'))
        review.update(expected_head=expected_head, confirm_point_locked=confirm_locked)
    store.append_observation(identity.key,observation,acquisition=acquisition,
                             coverage_status='found' if found else 'review',price_on_request=price_on_request, **review)
    if store.resolve_observation(identity.key,observation.observation_id) is None:
        from .catalogue import CatalogueConflict
        raise CatalogueConflict('Capture publication was not admitted')
    return observation

def _primary_characteristics_reference(facts,root,values):
    """Persist only independently owned characteristics, never financial admission."""
    try:
        from .http_card import read_primary_characteristics_source
        from .catalogue import validate_primary_source
        locator=facts['main_facts'];reference=locator['ref']
        if type(reference)is not str or not re.fullmatch(r'main_facts/[a-f0-9]{32}\.json',reference):return None
        root=Path(root).resolve();folder=root/'main_facts';path=folder/Path(reference).name
        if folder.is_symlink() or path.is_symlink() or path.resolve().parent!=root/'main_facts' or path.stat().st_size>1024*1024:return None
        with path.open('rb')as file:raw=file.read(1024*1024+1)
        if len(raw)>1024*1024 or hashlib.sha256(raw).hexdigest()!=locator['sha256']:return None
        frame=json.loads(raw);source={**frame['rendered_source'],'main_facts':dict(locator)};validate_primary_source(source)
        retained=read_primary_characteristics_source(source,expected_code=values['manufacturer_code'])
        if not retained:return None
        record,owned=retained
        if (record['url']!=values['url'] or record['observed_at']!=values['observed_at'] or locator['observed_at']!=values['observed_at']
            or owned['title']!=values['title'] or owned['text']!=values['source_text']):return None
        return source
    except (OSError,ValueError,TypeError,KeyError,RecursionError):return None

def _validated_snapshot_facts(position,snapshot,image_store):
    from .product_identity import valid_identity
    if hashlib.sha256(snapshot.payload.encode()).hexdigest() != snapshot.sha256:
        raise CataloguePublicationError('catalogue_snapshot_changed')
    from .owned_purchase_row import validate_snapshot
    facts = validate_snapshot(snapshot)
    proof = facts.get('identity_evidence') or {}
    if (not valid_identity(proof,expected_mark=position.type_mark,expected_name=position.name,request_position=position,source_text=facts.get('text',''))
        or proof.get('main_title') != facts.get('main_title')):
        raise CataloguePublicationError('catalogue_owner_unconfirmed')
    actual_article = proof.get('main_article') or ''
    legacy_article = facts.get('page_article') or ''
    if legacy_article and legacy_article != actual_article:
        raise CataloguePublicationError('catalogue_article_conflict')
    if not legacy_article and actual_article:
        # Backfill only independently owned SAME-epoch article, never expected SKU.
        source = facts.get('main_facts') or {}
        reference = source.get('ref','')
        if not re.fullmatch(r'main_facts/[a-f0-9]{32}\.json',reference):
            raise CataloguePublicationError('catalogue_source_binding_invalid')
        owned_root = image_store.root.resolve()
        folder = image_store.root/'main_facts'
        path = folder/Path(reference).name
        try:
            if (folder.is_symlink() or folder.resolve() != owned_root/'main_facts'
                or path.is_symlink() or path.resolve().parent != owned_root/'main_facts'
                or path.stat().st_size>1024*1024):
                raise CataloguePublicationError('catalogue_source_binding_invalid')
            raw = path.read_bytes()
            owned = json.loads(raw)
            from .product_identity import canonical_card_url
            from urllib.parse import urlsplit,urlunsplit
            base=lambda u:urlunsplit((*urlsplit(canonical_card_url(u))[:3],'',''))
            if (path.is_symlink() or path.resolve().parent != owned_root/'main_facts'
                or len(raw)>1024*1024 or hashlib.sha256(raw).hexdigest()!=source.get('sha256')
                or owned.get('version')!=1 or owned.get('role')!='main_card_facts'
                or not owned.get('owner_bound') or owned.get('owner_truncated')
                or owned.get('article')!=actual_article or owned.get('main_title')!=facts['main_title']
                or owned.get('owner_text')!=facts['text']
                or owned.get('observed_at')!=facts['captured_at']
                or source.get('observed_at')!=facts['captured_at']
                or proof.get('observed_at')!=facts['captured_at']
                or proof.get('canonical_url')!=canonical_card_url(facts['url'])
                or proof.get('source_url')!=canonical_card_url(facts['requested_url'])
                or base(owned.get('document_url'))!=base(facts['url'])
                or base(owned.get('requested_url'))!=base(facts['requested_url'])):
                raise CataloguePublicationError('catalogue_source_binding_invalid')
        except (OSError,KeyError,TypeError,ValueError) as error:
            if isinstance(error,CataloguePublicationError):raise
            raise CataloguePublicationError('catalogue_source_binding_invalid') from None
        facts = dict(facts,page_article=actual_article)
    return facts

def _publication_offer(
    facts: dict[str, object], offer: PriceOffer | None, image_store: CatalogueImageStore,
) -> PriceOffer | None:
    """Separate a bound quote from independently observed raw purchase facts.

    A nonempty quote must match this source generation. An absent quote never
    authorizes caller financial fields: retain only facts independently rederived from
    the owned purchase row or legacy purchase frame. Refuse contradictory raw
    amount/unit fields instead of silently discarding a bad caller's offer.
    Missing both proofs is distinct from evidence of another generation.
    """
    if offer is None:
        return None
    evidence = offer.source_quote_evidence or {}
    if evidence:
        if (evidence.get('observed_at') != facts['captured_at']
                or evidence.get('url') != facts['url']
                or evidence.get('title') != facts['main_title']):
            raise CataloguePublicationError('catalogue_generation_mismatch')
        return offer

    from .owned_purchase_row import from_facts
    from ..price_capture import _unit

    row = from_facts(facts)
    purchase = row if row and row.get('version') == 2 else _bound_purchase(facts, image_store)
    if purchase is None:
        raise CataloguePublicationError('catalogue_quote_evidence_missing')
    raw_amount = purchase['raw_amount']
    listed_amount = offer.listed_price_with_vat
    if listed_amount is not None and (raw_amount is None or not math.isclose(
            listed_amount, raw_amount, rel_tol=1e-8, abs_tol=.005)):
        raise CataloguePublicationError('catalogue_purchase_price_conflict')
    placeholder = (not purchase['sale_unit']
                   and offer.price_unit in ('', 'не указана')
                   and offer.unit_review_required)
    if (offer.price_unit and not placeholder
            and _unit(offer.price_unit) != _unit(purchase['sale_unit'])):
        raise CataloguePublicationError('catalogue_purchase_unit_conflict')
    # Do not carry normalized-price or financial-proof fields into this branch.
    # publish_facts derives the raw observation again from the immutable source.
    return None


def _owned_firm_card_price(facts, image_store):
    """Resolve one ordinary positive RUB price from the verified main owner, without conversion."""
    from ..source_quote import primary_text, verified_owned_text
    from .owned_purchase_row import from_facts

    source = facts.get('http_source') or facts.get('rendered_source')
    if not source:
        return None
    try:
        text = verified_owned_text(facts['text'], source, url=facts['url'], observed_at=facts['captured_at'])
        row = from_facts(facts)
        purchase = None if row and row.get('version') == 2 else _bound_purchase(facts, image_store)
        if purchase is not None and (purchase['reason'] or purchase['raw_amount'] is None):
            return None
        amount, currency, _, _, _, conditional = _interpret(text, None)
        # A detached recommendation, conditional amount, or conflicting price
        # cannot establish financial authority over the card's main product.
        if (amount is None or currency != 'RUB' or conditional or primary_text(text) != text
                or _quote_only_notice(facts, image_store)
                or (row and row['raw_amount'] != amount)
                or (purchase is not None and purchase['raw_amount'] != amount)):
            return None
    except (CataloguePublicationError, OSError, KeyError, TypeError, ValueError):
        return None
    return amount


def _native_source_price(position, snapshot, *, image_store):
    """Verify the captured product and immutable source before using an independent fallback."""
    try:
        facts = _validated_snapshot_facts(position, snapshot, image_store)
    except (CataloguePublicationError, OSError, KeyError, TypeError, ValueError):
        return None
    return _owned_firm_card_price(facts, image_store)


def _conditional_snapshot_price(position, facts):
    """Require the actual owned manufacturer article to match the requested article."""
    from .catalogue import identity_for_position
    from .owned_purchase_row import conditional_base_price
    identity=identity_for_position(position)
    if identity.kind!='article' or not facts.get('page_article'):
        return None
    if identity.code.casefold()!=facts['page_article'].casefold():
        return None
    return conditional_base_price(facts)


def _native_review_or_firm_price(position, snapshot, *, image_store):
    """Return a review-only base proof or the existing firm-price fallback."""
    try:
        facts=_validated_snapshot_facts(position,snapshot,image_store)
    except (CataloguePublicationError,OSError,KeyError,TypeError,ValueError):
        return None
    return _conditional_snapshot_price(position,facts) or _owned_firm_card_price(facts,image_store)


def _recorded_review_or_firm_price(position, snapshot, *, refresh: RecordedRefresh, image_store):
    """Confirm the fresh retained card before model extraction, leaving conditional cash for review."""
    from ..source_quote import verified_owned_text
    from .catalogue import RecordedRefreshRefused
    from .product_identity import canonical_card_url

    facts = _validated_snapshot_facts(position, snapshot, image_store)
    proof = facts['identity_evidence']
    requested = canonical_card_url(refresh.url)
    actual = canonical_card_url(facts['url'])
    if (canonical_card_url(facts['requested_url']) != requested
            or proof.get('source_url') != requested or proof.get('canonical_url') != actual
            or proof.get('host') != refresh.host or proof.get('observed_at') != facts['captured_at']):
        raise CataloguePublicationError('catalogue_source_binding_invalid')
    if facts['captured_at'] < refresh.attempted_at:
        raise RecordedRefreshRefused('refresh_stale_observation')
    source = facts.get('http_source') or facts.get('rendered_source')
    try:
        verified_owned_text(facts['text'], source, url=facts['url'], observed_at=facts['captured_at'])
    except (OSError, KeyError, TypeError, ValueError):
        raise CataloguePublicationError('catalogue_source_binding_invalid') from None
    if _conditional_snapshot_price(position, facts) is not None:
        raise RecordedRefreshRefused('refresh_conditional_price_review')
    return _owned_firm_card_price(facts, image_store)


def _explicit_conditional_price(store, identity, observation_id, position, snapshot, *, image_store):
    """Recheck the spent action and durable owned link, then return conditional evidence only."""
    from .known_capture_intent import require_owned_observation_link

    require_owned_observation_link(store,identity.key,observation_id)
    try:
        facts = _validated_snapshot_facts(position,snapshot,image_store)
    except (CataloguePublicationError,OSError,KeyError,TypeError,ValueError):
        return None
    return _conditional_snapshot_price(position,facts)


def publish_snapshot(
    store: CatalogueStore, identity: ProductIdentity, position: SpecPosition,
    snapshot: CardSnapshot, *, image_store: CatalogueImageStore,
    offer: PriceOffer | None = None, acquisition: Acquisition | None = None,
    supplier_host: str | None = None, observation_id: str | None = None,
    source_review: dict | None = None,
) -> SourceObservation:
    """Validate a captured source and persist its facts with an optional bound quote.

    Source, identity and seller validation remain mandatory for raw observations.
    Quote absence discards caller financial fields; independently derived facts
    remain subject to native projection. Present conflicting quote evidence fails
    before any observation is appended. A local invalid model reply or an unconfirmed conversion may retain
    verified raw evidence as review only and keeps any existing source head.
    A conditional-base diagnostic requires fresh native verification of the archived proof.
    """
    facts = _validated_snapshot_facts(position, snapshot, image_store)
    if source_review is not None:
        from .owned_purchase_row import CONDITIONAL_BASE_REVIEW
        if (type(source_review) is not dict or source_review.get('code')!=CONDITIONAL_BASE_REVIEW) and _owned_firm_card_price(facts,image_store) is None:
            raise CataloguePublicationError('catalogue_source_binding_invalid')
    proof = facts.get('identity_evidence') or {}
    if 'purchase_row_v2' not in facts:
        facts = dict(facts, issuer='supplier_http' if proof.get('provenance') == 'http_main_product'
                     else 'supplier_rendered')
    if supplier_host is not None:
        facts['supplier_host'] = supplier_host
    offer = _publication_offer(facts, offer, image_store)
    if offer is not None and 'purchase_row_v2' not in facts:
        from ..price_capture import _unit
        evidence = offer.source_quote_evidence
        facts = dict(facts, package_quantity=evidence.get('quantity')
                     if _unit(offer.price_unit) == 'уп' else None)
    return publish_facts(store, identity, position, facts, image_store=image_store,
                         offer=offer, acquisition=acquisition, verified_owner=True,
                         observation_id=observation_id,source_review=source_review)

def _neutral_facts(record, requested_url, root):
    """Verify the existing immutable main-facts file, not a diagnostic string."""
    coherent, source = record['coherent'], record['source']
    if not coherent['owner_bound'] or coherent.get('owner_truncated'):
        raise CataloguePublicationError('catalogue_owner_unconfirmed')
    reference = source['ref']
    if not re.fullmatch(r'main_facts/[a-f0-9]{32}\.json',reference):
        raise CataloguePublicationError('catalogue_source_binding_invalid')
    owned_root = root.resolve()
    folder = root/'main_facts'
    path = folder/Path(reference).name
    if (folder.is_symlink() or folder.resolve() != owned_root/'main_facts'
        or path.is_symlink() or path.resolve().parent != owned_root/'main_facts'
        or path.stat().st_size>1024*1024):
        raise CataloguePublicationError('catalogue_source_binding_invalid')
    raw = path.read_bytes()
    stored = json.loads(raw)
    if (stored.get('version')!=1 or stored.get('role')!='main_card_facts'
        or hashlib.sha256(raw).hexdigest()!=source['sha256']
        or source.get('observed_at')!=coherent['observed_at']
        or any(stored.get(k)!=coherent.get(k) for k in ('main_title','article','owner_text','purchase_text','observed_at','owner_bound'))):
        raise CataloguePublicationError('catalogue_source_binding_invalid')
    observer = record['identity_observation']
    from .product_identity import canonical_card_url
    from urllib.parse import urlsplit,urlunsplit
    base=lambda u:urlunsplit((*urlsplit(canonical_card_url(u))[:3],'',''))
    if (not canonical_card_url(coherent['document_url'])
        or observer.get('canonical_url')!=canonical_card_url(coherent['document_url'])
        or observer.get('observed_at')!=coherent['observed_at']
        or canonical_card_url(record.get('requested_url'))!=canonical_card_url(requested_url)
        or base(stored.get('document_url'))!=base(coherent['document_url'])
        or base(stored.get('requested_url'))!=base(requested_url)
        or observer['main_title']!=coherent['main_title'] or observer['main_article']!=coherent['article']):
        raise CataloguePublicationError('catalogue_source_binding_invalid')
    return dict(**({'seller_reference_snapshot':record['seller_reference_snapshot']} if record.get('seller_reference_snapshot') is not None else {}),
        url=coherent['document_url'],requested_url=requested_url,text=coherent['owner_text'],
        main_title=coherent['main_title'],page_article=coherent['article'],captured_at=coherent['observed_at'],purchase_text=coherent.get('purchase_text',''),main_facts=source,
        screenshot_context=record.get('screenshot_context',''),context_capture_evidence=record.get('context_capture_evidence') or {},
        context_capture_review_reason=record.get('context_capture_review_reason') or 'native_pre_admission_capture_missing')

_NATIVE_SOURCE_PRICE: ContextVar[Literal['ordinary', 'recorded'] | None] = ContextVar(
    'catalogue_native_source_price', default=None,
)


@dataclass(frozen=True)
class _PointPhotoPublication:
    """Carry the exact point URL and checks for pre-image facts and the fenced native append."""

    url: str
    guard: Callable[[SourceObservation, bool, dict | None], tuple[str, Callable[[], None]]]
    validate_facts: Callable[[dict], None] | None


_POINT_PHOTO_PUBLICATION: ContextVar[_PointPhotoPublication | None] = ContextVar(
    'catalogue_point_photo_publication', default=None,
)


@contextmanager
def point_photo_publication(
    url: str, guard: Callable[[SourceObservation, bool, dict | None], tuple[str, Callable[[], None]]],
    *, validate_facts: Callable[[dict], None] | None = None,
):
    """Scope point-only capture checks and optionally reject fresh facts before retaining the image."""
    token = _POINT_PHOTO_PUBLICATION.set(_PointPhotoPublication(url, guard, validate_facts))
    try:
        yield
    finally:
        _POINT_PHOTO_PUBLICATION.reset(token)


def require_point_card_url(actual, requested):
    """Keep redirects outside explicit point mode's exact source before accepting frame or photo."""
    point = _POINT_PHOTO_PUBLICATION.get()
    if point is not None and (actual != point.url or requested != point.url):
        raise CataloguePublicationError('catalogue_source_binding_invalid')


def require_point_capture(snapshot):
    """Recheck the captured URL before parsing only for a scoped one-card capture."""
    if _POINT_PHOTO_PUBLICATION.get() is not None:
        captured = snapshot.facts()
        require_point_card_url(captured['url'], captured['requested_url'])


@contextmanager
def native_source_price_scope(*, recorded: bool = False):
    """Use owned-price extraction for ordinary acquisition or fenced recorded-price work."""
    token = _NATIVE_SOURCE_PRICE.set('recorded' if recorded else 'ordinary')
    try:
        yield
    finally:
        _NATIVE_SOURCE_PRICE.reset(token)


def capture_and_publish(store,identity,position,url,*,browser,image_store,capture=None,acquisition=None,supplier_host=None,observation_id=None,photo_only=False):
    """Run the selected card producer and publish only evidence owned by this acquisition."""
    from . import agent
    from .card_attachments import capture_current
    if observation_id is not None and (type(observation_id) is not str or not re.fullmatch(r"[0-9a-f]{32}",observation_id)):
        raise CataloguePublicationError("catalogue_operation_id_invalid")
    from .product_identity import _resolved_model_role, _original_native_model_role, _NATIVE_MODEL_INTENT, _NATIVE_ARTICLE_INTENT, native_request_role, request_alternatives_scope
    from .catalogue import identity_for_position
    if native_request_role(position) in {'article','model'} and (position.source_evidence or {}).get('reader')=='native_pdf':
        expected=store.lookup(identity_for_position(position))
        if not expected or expected['product_id']!=identity.key:
            raise CataloguePublicationError('catalogue_source_binding_invalid')
    product=store.lookup(identity)
    current=next((h['current'] for h in (product or {}).get('heads',[]) if h['url']==url and h['current']['identity']==identity.payload() and h['current']['validation_version'] in {_NATIVE_MODEL_INTENT,_NATIVE_ARTICLE_INTENT}),{})
    from .factory_reference import request_scope
    with request_alternatives_scope(position), _resolved_model_role(current,identity), _original_native_model_role(store,identity,position),request_scope(position):
        return _capture_and_publish_owned(store,identity,position,url,browser=browser,image_store=image_store,capture=capture,acquisition=acquisition,supplier_host=supplier_host,observation_id=observation_id,photo_only=photo_only)

def _capture_and_publish_owned(store,identity,position,url,*,browser,image_store,capture=None,acquisition=None,supplier_host=None,observation_id=None,photo_only=False):
    """Apply ordinary source policy or conditional-only review under a spent explicit action."""
    from . import agent
    from .card_attachments import OwnedArticleConflict, capture_current
    from .known_capture_intent import active_intent
    records=[]
    if type(photo_only) is not bool:raise ValueError('Explicit photo publication mode required')
    native_source_price = _NATIVE_SOURCE_PRICE.get()
    if native_source_price == 'recorded':
        from .catalogue import _RECORDED_REFRESH
        reservation = _RECORDED_REFRESH.get()
        if (photo_only or capture is None or acquisition is not None
                or reservation is None or reservation[0] is not store
                or (reservation[1].product_id, reservation[1].url, reservation[1].operation_id)
                != (identity.key, url, observation_id)):
            raise ValueError('Recorded source-price mode needs its exact maintenance reservation')
    elif native_source_price and (photo_only or capture is None or acquisition is None):
        raise ValueError('Owned source-price mode needs an ordinary acquisition')
    source_review = []
    if photo_only:
        if capture is not None:raise ValueError('Photo publication requires native capture')
        from .card_attachments import CaptureFinancialOutcome,CaptureFinancialResult
        outcomes=[]
        parent=agent._CARD_DIAGNOSTICS.get()
        with agent.capture_card_diagnostics() as diagnostics:
            snapshot,offer=capture_current(browser,position,url,neutral_sink=records.append,
                extract=False,financial_outcome=outcomes.append)
        if parent is not None:parent.extend(diagnostics)
        if snapshot is not None:
            if len(outcomes)!=1 or not isinstance(outcomes[0],CaptureFinancialResult):
                raise CataloguePublicationError('catalogue_source_binding_invalid')
            outcome=outcomes[0]
            if outcome.outcome is CaptureFinancialOutcome.INSUFFICIENT:
                _validated_snapshot_facts(position,snapshot,image_store)
                return None
            if outcome.outcome not in (CaptureFinancialOutcome.ACCEPTED,CaptureFinancialOutcome.REJECTED):
                raise CataloguePublicationError('catalogue_source_binding_invalid')
            if outcome.raw_rejection is not None:
                # Normalization failure is not proof that the supplier changed
                # its source quotation. Compare only independently observed raw
                # facts; never copy saved financial fields onto this frame.
                from .financial_outcome import RawFinancialRejection
                if not isinstance(outcome.raw_rejection,RawFinancialRejection):
                    raise CataloguePublicationError('catalogue_source_binding_invalid')
                raw=outcome.raw_rejection.fields;facts=_validated_snapshot_facts(position,snapshot,image_store)
                product=store.lookup(identity)
                current=next((h['current'] for h in (product or {}).get('heads',[]) if h['url']==url),None)
                if current is None:return None
                from ..source_quote import primary_text,verified_owned_text
                source=facts.get('http_source') or facts.get('rendered_source')
                if source and str(source.get('ref','')).startswith('http_cards/'):
                    from .http_card import http_primary_source,read_source
                    retained=read_source(source,allow_rendered=True)
                    if retained and retained[0].get('role')=='http_primary_dom':source=http_primary_source(source)
                text=verified_owned_text(facts['text'],source,url=facts['url'],observed_at=facts['captured_at']) if source else primary_text(facts['text'])
                amount,currency,vat,availability,terms,conditional=_interpret(text,raw['listed_price_with_vat'])
                from ..price_capture import _sale_lot,_unit
                same_amount=current['raw_amount'] is not None and current['raw_amount']==amount
                old_lot=_sale_lot(current['sale_unit']);new_lot=_sale_lot(raw['price_unit'])
                old_unit=(old_lot[0],old_lot[1]) if old_lot else (1,_unit(current['sale_unit']))
                new_unit=(new_lot[0],new_lot[1]) if new_lot else (1,_unit(raw['price_unit']))
                same_unit=old_unit==new_unit
                known_currency=currency!='unknown' and current['currency']!='unknown'
                changed_vat=vat!='unknown' and current['vat']!='unknown' and vat!=current['vat']
                if same_amount and same_unit and not changed_vat and not conditional and (not known_currency or currency==current['currency']):return None
        else:
            # Neutral packets precede admission. Only explicit native source
            # contradiction may supersede a saved price; absence is no evidence.
            contradictions={'article_mismatch','product_mismatch','price_on_request',
                            'out_of_stock','minimum_price','minimum_order'}
            if not any(d.get('code') in contradictions for d in diagnostics):return None
    else:
        from functools import partial
        options = {}
        if native_source_price == 'recorded':
            options.update(source_price=partial(_recorded_review_or_firm_price, position, refresh=reservation[1],
                                                image_store=image_store),
                           on_source_review=source_review.append)
        elif native_source_price:
            options.update(source_price=partial(_native_review_or_firm_price, position, image_store=image_store),
                           on_source_review=source_review.append)
        elif capture is not None and acquisition is not None and active_intent() is not None:
            options.update(conditional_price=partial(_explicit_conditional_price,store,identity,
                observation_id,position,image_store=image_store),on_source_review=source_review.append)
        try:
            snapshot,offer=(capture or capture_current)(browser,position,url,neutral_sink=records.append,**options)
        except OwnedArticleConflict:
            if not native_source_price:
                raise
            # The retained foreign main product is diagnostic evidence only.
            return None
    if snapshot is not None:
        review = {'source_review': source_review[0]} if source_review else {}
        return publish_snapshot(store,identity,position,snapshot,image_store=image_store,offer=offer,acquisition=acquisition,supplier_host=supplier_host,observation_id=observation_id,**review)
    if records:
        facts=_neutral_facts(records[-1],url,agent.CACHE_DIR)
        if supplier_host is not None:
            facts['supplier_host']=supplier_host
        return publish_facts(store,identity,position,facts,image_store=image_store,acquisition=acquisition,verified_owner=True,observation_id=observation_id)
    return None

def _refresh_diagnostic(diagnostics: list[dict], url: str) -> tuple[str, str]:
    """Use only allowlisted outcomes attached to this exact requested supplier URL."""
    transport_causes = {
        'network_timeout', 'network_error', 'http_forbidden', 'http_rate_limited',
        'http_unavailable', 'bot_protection',
    }
    for item in reversed(diagnostics):
        if item.get('url') != url:
            continue
        cause = item.get('failure_cause')
        if cause in transport_causes:
            return 'network_error', 'supplier_card_' + cause
        if item.get('code') in {'captcha', 'bot_protection'}:
            return 'network_error', 'supplier_card_bot_protection'
        if item.get('code') in {'article_mismatch', 'product_mismatch', 'product_unconfirmed'}:
            return 'parse_error', 'refresh_identity_unconfirmed'
        if item.get('code') == 'out_of_stock':
            return 'parse_error', 'refresh_out_of_stock'
    return 'parse_error', 'no_new_owned_facts'


def _recorded_control_failure(error: BaseException) -> tuple[str, str]:
    """Classify a stopped refresh without publishing provider details or exception messages."""
    from ..llm import LLMAccountError, LLMUnavailable, ModelOutputInvalid
    from .failure_policy import ResearchInternalFailure
    from .session import SearchBudgetExceeded

    if isinstance(error, LLMAccountError):
        return 'account_error', 'llm_account_error'
    if isinstance(error, LLMUnavailable):
        return 'unknown', 'llm_provider_unavailable'
    if isinstance(error, ModelOutputInvalid):
        return 'parse_error', 'model_output_invalid'
    if isinstance(error, ResearchInternalFailure):
        return 'unknown', 'research_internal_error'
    if isinstance(error, (SearchBudgetExceeded, CancelledError)):
        return 'cancelled', 'refresh_cancelled_or_budget'
    return 'unknown', 'research_control_failure'


@dataclass
class ScheduledRefreshPass:
    """Track a frozen scheduled pass and hard authority for its per-card settlements."""

    cards: tuple[tuple[dict, dict], ...]
    job_id: str
    confirm_hard: Callable[[], None]
    check_hard: Callable[[], None]
    soft_cutoff: Callable[[BaseException], bool]
    retry_deferred: int
    checked: int = 0
    observed: int = 0
    changed: int = 0
    unchanged: int = 0
    comparison_unknown: int = 0
    skipped: int = 0
    interrupted: int = 0

    def settle(self, observation: SourceObservation | None, current: dict, coverage: dict) -> None:
        """Count normal settlement and compare acknowledged source terms with the starting head."""
        self.checked += 1
        if observation is None:
            return
        self.observed += 1
        comparison = _compare_refresh_price(observation, current, coverage)
        if comparison is None:
            self.comparison_unknown += 1
        elif comparison:
            self.changed += 1
        else:
            self.unchanged += 1

    def receipt(self) -> dict[str, int]:
        """Publish the existing pass totals and any overdue work outside this pass."""
        planned = len(self.cards)
        progress = dict(planned=planned, checked=self.checked, changed=self.changed, unchanged=self.unchanged,
                        comparison_unknown=self.comparison_unknown, skipped=self.skipped, interrupted=self.interrupted,
                        not_reached=planned-self.checked-self.skipped-self.interrupted)
        if self.retry_deferred:
            progress["retry_deferred"] = self.retry_deferred
        return progress


def _compare_refresh_price(observation: SourceObservation, current: dict, coverage: dict) -> bool | None:
    """Compare native raw quotes or proved quote-only transitions, with no price conversion."""
    from ..source_quote import _sale_unit, bound_price_on_request_url
    from .product_identity import canonical_card_url

    old_amount, amount = current['raw_amount'], observation.raw_amount
    if old_amount is None:
        bound_url = bound_price_on_request_url(coverage)
        if (not bound_url or bound_url != canonical_card_url(current['url'])
                or coverage.get('observation_id') != current['observation_id']):
            return None
        return amount is not None
    if amount is None:
        # A recorded refresh can replace a priced head with an unpriced head
        # only after the native CAS confirms the exact quote-only change.
        return True
    old_unit, unit = _sale_unit(current['sale_unit']), _sale_unit(observation.sale_unit)
    if (current['currency'] == 'unknown' or observation.currency == 'unknown'
            or old_unit in {'', 'unknown', 'неизвестно'} or unit in {'', 'unknown', 'неизвестно'}):
        return None
    if (old_amount, current['currency'], old_unit) != (amount, observation.currency, unit):
        return True
    for field in ('lot_quantity', 'package_quantity'):
        old, new = current.get(field), getattr(observation, field)
        if old != new:
            return True if old is not None and new is not None else None
    return False


def _settle_refresh_without_price(
    store: CatalogueStore, refresh: RecordedRefresh, outcome: str, reason: str, *,
    scheduled: ScheduledRefreshAttempt | None, supplier_timeout: dict | None = None,
    capture_failure: dict | None = None,
) -> None:
    """Finish the native attempt, falling back only on a proved stop before cursor commit."""
    try:
        store.record_refresh_attempt(
            refresh.product_id, refresh.host, refresh.url, attempted_at=refresh.attempted_at,
            outcome=outcome, reason=reason, recorded_refresh=refresh, supplier_timeout=supplier_timeout,
            capture_failure=capture_failure, scheduled=scheduled,
        )
    except ResearchControlError as stop:
        if scheduled is None:
            raise
        # A failed hard check exits before BEGIN or rolls back the transaction.
        # Close its v1 reservation without writing a position or publishing a price.
        scheduled.settlement_revision = None
        stopped_outcome, stopped_reason = _recorded_control_failure(stop)
        store.record_refresh_attempt(
            refresh.product_id, refresh.host, refresh.url, attempted_at=refresh.attempted_at,
            outcome=stopped_outcome, reason=stopped_reason, recorded_refresh=refresh,
        )
        raise


def _refresh_recorded_card(store: CatalogueStore, identity: ProductIdentity, position: SpecPosition,
                           refresh: RecordedRefresh, *, browser, image_store: CatalogueImageStore,
                           capture=None, photo_only: bool = False,
                           confirm_control: Callable[[], None] | None = None,
                           confirm_locked: Callable[[], None] | None = None,
                           timeout_job_id: str | None = None,
                           scheduled_pass: ScheduledRefreshPass | None = None,
                           scheduled: ScheduledRefreshAttempt | None = None) -> tuple[dict, SourceObservation | None]:
    """Run one reservation and classify scheduled interruption before native settlement."""
    from . import agent
    from .catalogue import CatalogueStoreError, RecordedRefreshRefused, recorded_refresh_scope
    from .failure_policy import (
        RECORDED_CAPTURE_FAILURE_REASON, SUPPLIER_TIMEOUT_REASON, recorded_capture_failure_payload,
        recorded_capture_failure_scope, recorded_supplier_timeout_scope,
        supplier_card_transport_diagnostic, supplier_timeout_payload,
    )
    from .session import bounded_timeout

    bounded_timeout(1)
    reason = store.begin_recorded_refresh(refresh)
    if reason:
        if scheduled_pass is not None:
            scheduled_pass.skipped += 1
        return dict(product_id=refresh.product_id, url=refresh.url, outcome='unknown', reason=reason), None

    # A store error leaves the claim unresolved unless the terminal transaction
    # committed. Neither case may lead to another capture in this invocation.
    observation = None
    supplier_timeout = capture_failure = None
    with (recorded_supplier_timeout_scope(timeout_job_id, refresh.operation_id, refresh.host, refresh.url)
          as timeout_binding, recorded_capture_failure_scope(timeout_binding),
          agent.capture_card_diagnostics() as diagnostics):
        try:
            with recorded_refresh_scope(store, refresh, confirm_control=confirm_control,
                                        confirm_locked=confirm_locked, scheduled=scheduled):
                observation = capture_and_publish(
                    store, identity, position, refresh.url, browser=browser, image_store=image_store,
                    capture=capture, supplier_host=refresh.host, observation_id=refresh.operation_id,
                    photo_only=photo_only,
                )
        except CatalogueStoreError:
            raise
        except (ResearchControlError, CancelledError) as error:
            outcome, reason = _recorded_control_failure(error)
            progress = None
            if scheduled_pass is not None and scheduled is not None:
                scheduled_pass.interrupted += 1
                # The earlier price transaction may have rolled back after writing both rows.
                scheduled.settlement_revision = None
                if scheduled.entered_adapter and scheduled_pass.soft_cutoff(error):
                    scheduled.soft_cutoff = True
                    progress = scheduled
            _settle_refresh_without_price(store, refresh, outcome, reason, scheduled=progress)
            raise
        except RecordedRefreshRefused as error:
            outcome, reason = 'parse_error', str(error)
            # A native protection or mismatch diagnostic is more specific than
            # the storage refusal for an otherwise inconclusive neutral frame.
            if reason == 'no_new_owned_facts':
                outcome, reason = _refresh_diagnostic(diagnostics, refresh.url)
        except CataloguePublicationError as error:
            outcome, reason = _refresh_diagnostic(diagnostics, refresh.url)
            if reason == 'no_new_owned_facts':
                outcome, reason = 'parse_error', error.code
        except Exception as error:
            transport = supplier_card_transport_diagnostic(error, refresh.host)
            if transport is not None:
                outcome, reason = 'network_error', transport['code']
                if reason == SUPPLIER_TIMEOUT_REASON:
                    supplier_timeout = supplier_timeout_payload(error, timeout_binding)
            else:
                outcome, reason = _refresh_diagnostic(diagnostics, refresh.url)
                if reason == 'no_new_owned_facts':
                    outcome, reason = 'unknown', RECORDED_CAPTURE_FAILURE_REASON
                    capture_failure = recorded_capture_failure_payload(error, timeout_binding)
        else:
            outcome, reason = ('observed', '') if observation else _refresh_diagnostic(diagnostics, refresh.url)

    if observation is None:
        progress = (scheduled if scheduled is not None and scheduled.entered_adapter
                    and outcome in {'parse_error', 'network_error', 'unknown'} else None)
        try:
            _settle_refresh_without_price(
                store, refresh, outcome, reason, scheduled=progress,
                supplier_timeout=supplier_timeout, capture_failure=capture_failure,
            )
        except ResearchControlError:
            if scheduled_pass is not None:
                scheduled_pass.interrupted += 1
            raise
    return dict(product_id=refresh.product_id, url=refresh.url, outcome=outcome, reason=reason,
                image_status=observation.image.status if observation else 'unchanged',
                image_storage=observation.image.error if observation else '',
                observation_id=observation.observation_id if observation else None), observation


def refresh_recorded(store: CatalogueStore, *, browser, image_store: CatalogueImageStore, capture=None,
                     confirm_control: Callable[[], None] | None = None,
                     confirm_locked: Callable[[], None] | None = None,
                     nominate_canary: Callable[[RecordedRefresh], None] | None = None,
                     timeout_job_id: str | None = None, selected_canary: dict | None = None,
                     scheduled_pass: ScheduledRefreshPass | None = None):
    """Refresh one source pass, retaining completed scheduled settlements across interruption."""
    from ..models import SpecPosition
    from .catalogue import CatalogueStoreError, RecordedRefresh

    if (timeout_job_id is not None or selected_canary is not None) and nominate_canary is None:
        raise ValueError('Canary inputs need a nomination callback')
    if scheduled_pass is not None and nominate_canary is not None:
        raise ValueError('Scheduled and canary passes are mutually exclusive')
    if scheduled_pass is not None and (confirm_control is None or confirm_locked is None):
        raise ValueError('Scheduled pass requires its publication fence')
    report = []
    if nominate_canary is not None:
        selected = selected_canary if selected_canary is not None else store.first_recorded_product()
        products = (selected,) if selected is not None else ()
    elif scheduled_pass is None:
        products = store.all_snapshot()['products'].values()
    else:
        products = ()
    cards = (scheduled_pass.cards if scheduled_pass is not None else
             ((product, head) for product in products for head in product['heads']))
    for product, head in cards:
        saved = product['identity']
        identity = ProductIdentity(saved['kind'], saved['code'], saved['manufacturer'], saved['descriptor'],
                                   tuple(tuple(value) for value in saved['features']))
        current = head['current']
        reference = head['last_good'] if current['raw_amount'] is None and head['last_good'] else current
        position = SpecPosition(number=1, name=saved['descriptor'] or current['title'],
                                type_mark=saved['code'], unit=reference['sale_unit'], qty=1)
        refresh = RecordedRefresh(product['product_id'], head['host'], head['url'],
                                  current['observation_id'], uuid.uuid4().hex, time.time())
        if nominate_canary is not None:
            nominate_canary(refresh)
        skipped_before = scheduled_pass.skipped if scheduled_pass is not None else 0
        scheduled = None
        if scheduled_pass is not None and confirm_locked is not None:
            scheduled = ScheduledRefreshAttempt(refresh, scheduled_pass.job_id, scheduled_pass.confirm_hard,
                                                confirm_locked, scheduled_pass.check_hard)
        try:
            result, observation = _refresh_recorded_card(
                store, identity, position, refresh, browser=browser, image_store=image_store, capture=capture,
                confirm_control=confirm_control, confirm_locked=confirm_locked,
                timeout_job_id=timeout_job_id, scheduled_pass=scheduled_pass, scheduled=scheduled,
            )
        except CatalogueStoreError:
            if scheduled is not None and store.confirm_scheduled_refresh_settlement(scheduled):
                raise CatalogueStoreError('Scheduled refresh settled but its write acknowledgement was lost') from None
            raise
        # A post-reservation refusal can carry the same reason as an admission skip.
        if scheduled_pass is not None and scheduled_pass.skipped == skipped_before:
            coverage = dict(product['coverage'].get(head['host'], {}), host=head['host'])
            scheduled_pass.settle(observation, current, coverage)
        if scheduled_pass is None:
            report.append(result)
    return report
