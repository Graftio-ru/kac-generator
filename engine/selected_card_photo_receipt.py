"""Closed public receipt and localized workbook text for a point photo command."""

from enum import Enum
from math import isfinite
import re

from .runner_protocol import SELECTED_CARD_PHOTO, digest
from .search.catalogue import safe_deferred_check

_EXPLICIT_REASONS = {
    'selected_card_authority_expired': 'Истёк срок разрешения на новый захват выбранной карточки',
    'selected_card_authority_refused': 'Разрешение на новый захват выбранной карточки не подтверждено',
    'selected_card_pending_changed': 'Список открытых операций выбранной карточки изменился',
}

REASONS = {
    'awaiting_admission': 'Ожидает проверки выбранной карточки',
    'transport_outcome_unknown': 'Результат операции неизвестен',
    'selected_card_stale': 'Выбранное наблюдение или версия каталога изменились',
    'selected_card_unqualified': 'Исходная цена или связь с выбранным товаром не подтверждена',
    'card_pending_unknown': 'Предыдущая операция карточки остаётся открытой',
    'catalogue_admission_refused': 'Каталог не предоставил право на проверку карточки',
    'supplier_method_requires_configuration': 'Для выбранной карточки требуется подтверждённый браузерный способ',
    'supplier_method_control_unavailable': 'Способ получения карточки не подтверждён системой управления',
    'supplier_cooldown': 'Допуск поставщика отложен',
    'supplier_probe_in_progress': 'Поставщик уже проверяется',
    'selected_card_cancelled': 'Проверка выбранной карточки остановлена',
    'selected_card_owner_lost': 'Право на проверку выбранной карточки утрачено',
    'selected_card_transport_failed': 'Получение выбранной карточки прервано',
    'selected_card_publication_refused': 'Новое собственное наблюдение не подтверждено каталогом',
    'selected_card_photo_unconfirmed': 'Совместная привязка текущей цены и снимка не подтверждена',
    'selected_card_processing_failed': 'Проверка карточки прервана, результат неизвестен',
    'selected_card_observed': 'Подтверждены текущая цена и снимок выбранной карточки',
    **_EXPLICIT_REASONS,
}

_TRANSPORT_CHECKS = {
    'selected_document_binding_differs': ('browser_guard', False),
    'selected_document_guard_unavailable': ('browser_guard', False),
    'selected_document_method_unavailable': ('browser_guard', False),
    'selected_document_navigation_failed': ('browser_navigation', None),
    'selected_document_navigation_timeout': ('browser_navigation', None),
    'selected_document_navigation_guard_blocked': ('browser_navigation', None),
    'selected_document_network_connection_closed': ('browser_navigation', None),
    'selected_document_network_connection_reset': ('browser_navigation', None),
    'selected_document_network_connection_refused': ('browser_navigation', None),
    'selected_document_network_name_not_resolved': ('browser_navigation', None),
    'selected_document_not_confirmed': ('browser_document', None),
}


class PhotoCheckCode(str, Enum):
    """Closed checks that can explain the existing unconfirmed-photo outcome."""

    FRAME_INPUT_MISSING = 'photo_frame_input_missing'
    FRAME_BINDING_UNVERIFIED = 'photo_frame_binding_unverified'
    NATIVE_SOURCE_UNQUALIFIED = 'photo_native_source_unqualified'
    NATIVE_RENDERED_SOURCE_MISSING = 'photo_native_rendered_source_missing'
    NATIVE_IMAGE_NOT_CAPTURED = 'photo_native_image_not_captured'
    CAPTURE_RESULT_MISSING = 'photo_capture_result_missing'
    CAPTURE_TRANSPORT_UNCONFIRMED = 'photo_capture_transport_unconfirmed'
    CURRENT_OFFER_UNVERIFIED = 'photo_current_offer_unverified'
    CURRENT_PROOF_UNVERIFIED = 'photo_current_proof_unverified'


# These checks report the failing predicate only. For example, a missing
# capture result does not identify a browser, price or screenshot failure.
_PHOTO_CHECKS = {
    PhotoCheckCode.FRAME_INPUT_MISSING: ('fresh_frame', None, 'Отсутствуют данные кадра для проверки снимка'),
    PhotoCheckCode.FRAME_BINDING_UNVERIFIED: ('fresh_frame', None, 'Снимок не связан со свежим кадром'),
    PhotoCheckCode.NATIVE_SOURCE_UNQUALIFIED: ('native_publication', None, 'Наблюдение не удовлетворяет условиям записи'),
    PhotoCheckCode.NATIVE_RENDERED_SOURCE_MISSING: ('native_publication', None, 'Источник кадра отсутствует перед записью'),
    PhotoCheckCode.NATIVE_IMAGE_NOT_CAPTURED: ('native_publication', None, 'Снимок не получил статус сохранённого'),
    PhotoCheckCode.CAPTURE_RESULT_MISSING: ('capture_return', None, 'Получение карточки не вернуло наблюдение'),
    PhotoCheckCode.CAPTURE_TRANSPORT_UNCONFIRMED: ('capture_return', False, 'Вход в штатную навигацию не подтверждён'),
    PhotoCheckCode.CURRENT_OFFER_UNVERIFIED: ('current_offer', None, 'Сохранённое предложение не прошло повторный отбор'),
    PhotoCheckCode.CURRENT_PROOF_UNVERIFIED: ('current_offer', None, 'Доказательство сохранённого предложения не прошло проверку'),
}


def photo_check(code: str, request_sent: bool | None) -> dict[str, str] | None:
    """Construct only a closed stage consistent with the recorded transport boundary."""
    witness = _PHOTO_CHECKS.get(code)
    if witness is None or request_sent is not witness[1]:
        return None
    return {'stage': witness[0], 'code': code}


def transport_check(code: str, request_sent: bool | None, *, navigation: dict | None = None) -> dict | None:
    """Expose only witnessed browser boundaries consistent with this operation's send state."""
    witnessed = _TRANSPORT_CHECKS.get(code)
    if witnessed is None or request_sent is not witnessed[1]:
        return None
    value = {'stage': witnessed[0], 'code': code}
    if navigation is None:
        return value
    if witnessed[0] != 'browser_navigation' or not valid_navigation_facts(navigation, code):
        return None
    return dict(value, **navigation)


def valid_navigation_facts(facts: dict, code: str) -> bool:
    """Validate the closed fact set and reject incompatible evidence or classification."""
    if type(facts) is not dict or set(facts) != {
            'capture','first_response','status','initial_admission','causal_guard'}:
        return False
    capture, first, status = (facts[key] for key in ('capture','first_response','status'))
    admit, guard = (facts[key] for key in ('initial_admission','causal_guard'))
    if (capture not in ('bound','incomplete','unavailable') or first not in ('observed','not_observed','unknown')
            or admit not in ('acknowledged','unknown') or guard not in ('blocked','unknown')
            or (first == 'unknown') != (capture != 'bound')
            or capture == 'unavailable' and admit != 'unknown'
            or capture == 'bound' and admit != 'acknowledged'):
        return False
    if first == 'observed':
        if type(status) is not int or not 100 <= status <= 599:
            return False
    elif status is not None:
        return False
    from .search.failure_policy import NAVIGATION_REDIRECT_STATUS
    return ((guard == 'blocked') == (code == 'selected_document_navigation_guard_blocked')
            and (guard != 'blocked' or (admit == 'acknowledged'
                 and (first == 'unknown' or first == 'observed' and status in NAVIGATION_REDIRECT_STATUS)))
            and (first != 'not_observed' or code.startswith('selected_document_network_')))


def explicit_authority_receipt(selection: dict) -> dict | None:
    """Expose the exact grant and child plus a bounded digest of the approved parent set."""
    authority = selection.get('authorization')
    if authority is None:
        return None
    target, = authority['captures']
    parents = target['parent_pending_ids']
    return dict(grant_id=authority['grant_id'], operation_id=target['new_operation_id'],
                parent_count=len(parents), parent_pending_sha256=digest(parents))


def receipt_text(receipt: dict) -> str:
    """Render the same safe reason and durable identifiers into both native workbooks."""
    operation = receipt['operation_id'] or 'не выделена'
    sent = {False: 'не отправлен', None: 'неизвестно'}[receipt['request_sent']]
    if receipt['reason_code'] == 'selected_card_observed':
        sent = 'есть текущее наблюдение'
    text = (f"{REASONS[receipt['reason_code']]} ({receipt['reason_code']}). "
            f"Задание {receipt['job_id']}, операция {operation}, запрос: {sent}.")
    if 'explicit_authority' in receipt:
        grant = receipt['explicit_authority']
        text += (f" Разрешение {grant['grant_id']}, новая операция {grant['operation_id']}, "
                 f"открытые операции {grant['parent_count']}, SHA-256 {grant['parent_pending_sha256']}.")
    if 'transport_check' in receipt:
        diagnostic = receipt['transport_check']
        text += f" Этап: {diagnostic['stage']}, причина: {diagnostic['code']}."
        if 'capture' in diagnostic:
            text += (f" Первый документ — полнота: {diagnostic['capture']},"
                     f" первый ответ: {diagnostic['first_response']}, допуск: {diagnostic['initial_admission']},"
                     f" блокировка: {diagnostic['causal_guard']}")
            if diagnostic['status'] is not None:
                text += f" (HTTP {diagnostic['status']})"
            text += '.'
    if 'photo_check' in receipt:
        diagnostic = receipt['photo_check']
        description = _PHOTO_CHECKS[diagnostic['code']][2]
        text += f" {description} ({diagnostic['stage']}, {diagnostic['code']})."
    if 'supplier_check' in receipt:
        check = receipt['supplier_check']
        if check['failure_code']:
            text += f" Предыдущая причина: {check['failure_code']}."
        if check['retry_at'] is not None:
            from datetime import UTC, datetime

            # Supplier admission can represent a finite UTC timestamp beyond datetime's range.
            try:
                retry = datetime.fromtimestamp(check['retry_at'], tz=UTC).isoformat(timespec='seconds')
            except (ValueError, OverflowError, OSError):
                return text
            text += f' Следующий допуск не ранее {retry}.'
    return text


def require_receipt(envelope: dict, snapshot: dict, job: str, *, terminal: bool = False) -> dict | None:
    """Bind the one validated row to its queued input, operation, and acknowledged checkpoint."""
    row = snapshot.get('rows', [])
    if not terminal and row in ([], [None]):
        return None
    if type(row) is not list or len(row) != 1 or type(row[0]) is not dict:
        raise ValueError('selected_card_receipt_row_invalid')
    row = row[0]
    target = envelope['payload']
    value = row.get(SELECTED_CARD_PHOTO)
    required = {'job_id','operation_id','product_id','starting_observation_id','expected_revision',
                'url','reason_code','request_sent'}
    if (type(value) is not dict or not required <= value.keys()
            or value.keys() - required - {'observation','supplier_check','transport_check','explicit_authority','photo_check'}
            or snapshot.get('job_id') != job or snapshot.get('business_complete') is not False
            or snapshot.get('partial') is not True or row.get('index') != 0
            or row.get('number') != target['positions'][0]['number']
            or value['job_id'] != job or value['starting_observation_id'] != target['observation_id']
            or any(value[key] != target[key] for key in ('url','product_id','expected_revision'))
            or type(value['reason_code']) is not str or value['reason_code'] not in REASONS
            or value['request_sent'] is not None and value['request_sent'] is not False):
        raise ValueError('selected_card_receipt_invalid')
    operation = value['operation_id']
    if (operation is None and value['request_sent'] is not False or operation is not None and
            (type(operation) is not str or re.fullmatch('[a-f0-9]{32}', operation) is None)):
        raise ValueError('selected_card_operation_invalid')
    approved = explicit_authority_receipt(target)
    if approved is None:
        if 'explicit_authority' in value or value['reason_code'] in _EXPLICIT_REASONS:
            raise ValueError('selected_card_receipt_authority_invalid')
    else:
        authority = value.get('explicit_authority')
        if (type(authority) is not dict or authority != approved or type(authority['parent_count']) is not int
                or operation not in (None, approved['operation_id'])):
            raise ValueError('selected_card_receipt_authority_invalid')
    offers, candidates = row.get('offers'), row.get('candidates')
    if value['reason_code'] == 'selected_card_observed':
        observation = value.get('observation')
        if (operation is None or value['request_sent'] is not None or type(observation) is not dict
                or set(observation) != {'observation_id','amount','sale_unit','source_sha256','image_sha256'}
                or observation['observation_id'] != operation
                or type(observation['amount']) not in (int,float) or not isfinite(observation['amount'])
                or observation['amount'] <= 0 or type(observation['sale_unit']) is not str
                or not observation['sale_unit'] or len(observation['sale_unit']) > 64
                or any(type(observation[key]) is not str or re.fullmatch('[a-f0-9]{64}', observation[key]) is None
                       for key in ('source_sha256','image_sha256'))
                or type(offers) is not list or len(offers) != 1 or offers != candidates):
            raise ValueError('selected_card_observation_invalid')
        quote = offers[0]
        image = quote.get('catalogue_image') if type(quote) is dict else None
        if (type(quote) is not dict or quote.get('url') != target['url']
                or quote.get('catalogue_ref') != dict(product_id=target['product_id'], observation_id=operation)
                or quote.get('catalogue_source_sha256') != observation['source_sha256']
                or quote.get('listed_price_with_vat') != observation['amount']
                or quote.get('price_unit') != observation['sale_unit']
                or type(image) is not dict or image.get('sha256') != observation['image_sha256']):
            raise ValueError('selected_card_offer_invalid')
    elif 'observation' in value or offers != [] or candidates != []:
        raise ValueError('selected_card_refusal_contains_offer')
    if 'supplier_check' in value:
        from .search.product_identity import card_host

        check = safe_deferred_check(value['supplier_check'], card_host(target['url']))
        if (operation is None or value['request_sent'] is not False
                or value['reason_code'] != check['reason_code']):
            raise ValueError('selected_card_deferral_invalid')
    elif value['reason_code'] in {'supplier_cooldown','supplier_probe_in_progress'}:
        raise ValueError('selected_card_deferral_missing')
    if 'transport_check' in value:
        diagnostic = value['transport_check']
        if (operation is None or value['reason_code'] != 'selected_card_transport_failed'
                or type(diagnostic) is not dict or type(diagnostic.get('code')) is not str):
            raise ValueError('selected_card_transport_check_invalid')
        navigation = {key: fact for key, fact in diagnostic.items() if key not in ('stage','code')}
        if ((navigation and approved is None)
                or diagnostic != transport_check(diagnostic['code'], value['request_sent'],
                                                 navigation=navigation or None)):
            raise ValueError('selected_card_transport_check_invalid')
    if 'photo_check' in value:
        diagnostic = value['photo_check']
        if (operation is None or value['reason_code'] != 'selected_card_photo_unconfirmed'
                or type(diagnostic) is not dict or type(diagnostic.get('code')) is not str
                or diagnostic != photo_check(diagnostic['code'], value['request_sent'])):
            raise ValueError('selected_card_photo_check_invalid')
    return value
