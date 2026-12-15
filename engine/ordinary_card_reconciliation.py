"""Read-only reconciliation of one CONTROL-bound ordinary card reservation.

This is historical evidence, never new acquisition or price qualification. Only
CONTROL dispatch storage changes; worker catalogue access uses a read transaction.
"""
import hashlib
import json
import re
import sqlite3
import stat
from pathlib import Path
from contextlib import contextmanager, closing

KIND = 'ordinary_card_reconciliation'
OUTCOMES = frozenset({'observation_present', 'proven_presend', 'no_observation', 'journal_mismatch', 'evidence_unavailable'})


def validate_selection(value: object) -> dict:
    """Validate a closed, server-derived selector without accepting caller authority."""
    from .runner_protocol import ProtocolError, report_card_url
    fields = {'version', 'job_id', 'fence', 'position_index', 'position_number',
              'generation', 'product_id', 'operation_id', 'host', 'url', 'url_sha256'}
    if type(value) is not dict or set(value) != fields:
        raise ProtocolError('ordinary_card_selection_invalid')
    for key, size in (('job_id', 12), ('operation_id', 32), ('product_id', 64), ('url_sha256', 64)):
        if type(value[key]) is not str or re.fullmatch('[a-f0-9]{%d}' % size, value[key]) is None:
            raise ProtocolError('ordinary_card_selection_invalid')
    if (type(value['version']) is not int or value['version'] != 1
            or any(type(value[key]) is not int or value[key] < minimum for key, minimum in
                   (('fence', 1), ('generation', 1), ('position_index', 0)))
            or type(value['position_number']) is not int
            or type(value['host']) is not str or re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', value['host']) is None
            or type(value['url']) is not str or report_card_url(value['url'], value['host']) != value['url']
            or hashlib.sha256(value['url'].encode()).hexdigest() != value['url_sha256']):
        raise ProtocolError('ordinary_card_selection_invalid')
    return value


def validate_result(value: object, selection: dict) -> dict:
    """Reject foreign or open-ended worker receipts before durable CONTROL publication."""
    from .runner_protocol import ProtocolError
    if (type(value) is not dict or set(value) != {'origin_job_id', 'operation_id', 'outcome', 'observation_id'}
            or value['origin_job_id'] != selection['job_id'] or value['operation_id'] != selection['operation_id']
            or type(value['outcome']) is not str or value['outcome'] not in OUTCOMES
            or value['observation_id'] != (selection['operation_id'] if value['outcome'] == 'observation_present' else None)):
        raise ProtocolError('ordinary_card_result_invalid')
    return value


def _origin_cards(db: sqlite3.Connection, origin: str, actor: str) -> list[dict]:
    """Read only the owner's exact sealed ordinary snapshot, never a latest-job search."""
    from .runner_control import DispatchError
    from .runner_protocol import command, ordinary_card_checkpoints
    row = db.execute('SELECT * FROM dispatch WHERE id=? AND actor=?', (origin, actor)).fetchone()
    if row is None:
        raise DispatchError('ordinary_card_not_found')
    envelope = command(json.loads(row['input']))
    if envelope['kind'] != 'research' or envelope['payload'].get('acquisition_mode') != 'missing_data':
        raise DispatchError('ordinary_card_origin_invalid')
    if row['state'] not in {'done', 'error', 'cancelled', 'uncertain'}:
        raise DispatchError('ordinary_card_origin_active')
    snapshot = json.loads(row['snapshot']) if row['snapshot'] else {}
    return [validate_selection(item) for item in ordinary_card_checkpoints(snapshot, envelope, row['fence'])
            if item['url'] is not None]


def request_key(selection: dict, actor: str) -> str:
    """Bind one durable request identity to the original actor, job and operation."""
    from .runner_protocol import digest
    return 'ordinary-reconcile-' + digest([actor, selection['job_id'], selection['operation_id']])


def _view(db: sqlite3.Connection, selection: dict, actor: str) -> dict:
    """Project only safe selectors and the exact same-key dispatch's validated receipt."""
    from .runner_protocol import command, digest
    from .runner_control import DispatchError
    view = {key: selection[key] for key in ('operation_id', 'position_number', 'position_index', 'host', 'url')}
    view.update(origin_job_id=selection['job_id'], status='not_requested', job_id=None, result=None)
    row = db.execute('SELECT * FROM dispatch WHERE request_key=?', (request_key(selection, actor),)).fetchone()
    if row is None:
        return view
    expected = {'version': 1, 'kind': KIND, 'payload': selection}
    if row['actor'] != actor or command(json.loads(row['input'])) != expected or row['request_sha'] != digest(expected):
        raise DispatchError('ordinary_card_request_conflict')
    status = {'queued': 'queued', 'claimed': 'running', 'started': 'running', 'done': 'done',
              'error': 'error', 'cancelled': 'error', 'uncertain': 'uncertain'}[row['state']]
    view.update(status=status, job_id=row['id'])
    if status == 'done':
        snapshot = json.loads(row['snapshot']) if row['snapshot'] else {}
        if snapshot.get('job_id') != row['id'] or snapshot.get('command') != KIND or snapshot.get('status') != 'done':
            raise DispatchError('ordinary_card_saved_result_invalid')
        view['result'] = validate_result(snapshot.get('result'), selection)
    return view


def cards(store, origin: str, actor: str, operation: str | None = None, *, enqueue: bool = False) -> dict:
    """List/read exact owned selectors or enqueue once under the same CONTROL lock.

    GET accepts the existing database Path without a CONTROL constructor and
    never expires jobs, queues work or wakes power. POST reuses any existing
    queued, uncertain or terminal identity instead of replaying an unknown result.
    """
    from .runner_control import DispatchError
    from .runner_protocol import digest, identifier
    identifier(origin)
    if operation is not None and (type(operation) is not str or re.fullmatch('[a-f0-9]{32}', operation) is None):
        raise DispatchError('ordinary_card_not_found')
    transaction = store.tx() if enqueue else _read_connection(store if isinstance(store, Path) else store.path)
    with transaction as db:
        selections = _origin_cards(db, origin, actor)
        if operation is None:
            return {'origin_job_id': origin, 'cards': [_view(db, item, actor) for item in selections]}
        selection = next((item for item in selections if item['operation_id'] == operation), None)
        if selection is None:
            raise DispatchError('ordinary_card_not_found')
        view = _view(db, selection, actor)
        if enqueue and view['status'] == 'not_requested':
            envelope = {'version': 1, 'kind': KIND, 'payload': selection}
            store._insert_manual(db, envelope, request_key(selection, actor), actor, digest(envelope), 120)
            view = _view(db, selection, actor)
        return view


def _regular(path: Path) -> None:
    """Refuse symlinks in the entire existing path before SQLite may open a file."""
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError('ordinary_card_catalogue_path_invalid')
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('ordinary_card_catalogue_path_invalid')


@contextmanager
def _read_connection(path: Path):
    """Close a bounded SELECT-only WAL-visible SQLite transaction on every exit.

    Refuse recovery/sidecar creation before connecting and bound virtual-machine
    work so damaged or unexpectedly large indexes cannot monopolize the worker.
    """
    _regular(path)
    with path.open('rb') as source:
        header = source.read(100)
    if len(header) != 100 or not header.startswith(b'SQLite format 3\x00'):
        raise ValueError('ordinary_card_catalogue_invalid')
    if header[18] not in (1, 2) or header[19] not in (1, 2):
        raise ValueError('ordinary_card_catalogue_invalid')
    if Path(str(path) + '-journal').exists() or Path(str(path) + '-journal').is_symlink():
        raise ValueError('ordinary_card_catalogue_journal')
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path) + suffix)
        if header[18] == 2 or header[19] == 2 or sidecar.exists() or sidecar.is_symlink():
            _regular(sidecar)
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        ticks = [0]
        def progress():
            """Interrupt after two million SQLite operations, without wall-clock authority."""
            ticks[0] += 1
            return int(ticks[0] > 2000)
        db.set_progress_handler(progress, 1000)
        db.execute('BEGIN')
        yield db


def read_catalogue(path: Path, selection: dict) -> dict:
    """Read exact journal/observation identity without constructors, writes or qualification.

    A WAL database needs both existing sidecars so read-only SQLite cannot create
    them. Missing evidence stays unknown; absence is never proof of no request.
    """
    validate_selection(selection)
    result = {'origin_job_id': selection['job_id'], 'operation_id': selection['operation_id'],
              'outcome': 'journal_mismatch', 'observation_id': None}
    with _read_connection(path) as db:
        rows = db.execute("""SELECT host,url,attempted_at,CASE WHEN length(CAST(payload AS BLOB))<=131072 THEN payload END AS payload FROM attempts
            WHERE product_id=? AND host=? AND url=? AND json_extract(payload,'$.card_operation.operation_id')=?
            ORDER BY id LIMIT 1025""", (selection['product_id'], selection['host'], selection['url'], selection['operation_id']))
        from .search.catalogue_observation_storage import validate_stored_attempt, decode_stored_observation
        matched = False
        latest = None
        for count, row in enumerate(rows, start=1):
            if count > 1024:
                return result
            if row['payload'] is None or len(row['payload'].encode()) > 131072:
                raise ValueError('ordinary_card_journal_too_large')
            payload = json.loads(row['payload'])
            validate_stored_attempt(payload, row)
            event = payload['card_operation']
            evidence = event['evidence']
            if event['state'] == 'pending':
                if evidence.get('job_id') != selection['job_id'] or evidence.get('generation') != selection['generation']:
                    return result
                matched = True
            elif not matched:
                return result
            latest = event
        if not matched:
            return result
        row = db.execute('SELECT id,product_id,host,url,observed_at,CASE WHEN length(CAST(payload AS BLOB))<=1048576 THEN payload END AS payload FROM observations WHERE id=? AND product_id=? AND host=? AND url=?',
                         (selection['operation_id'], selection['product_id'], selection['host'], selection['url'])).fetchone()
        if row is not None:
            if row['payload'] is None or len(row['payload'].encode()) > 1024 * 1024:
                raise ValueError('ordinary_card_observation_too_large')
            observation = decode_stored_observation(json.loads(row['payload']))
            from .search.catalogue import ProductIdentity
            identity = dict(observation['identity'])
            identity['features'] = tuple(tuple(pair) for pair in identity['features'])
            if (observation['observation_id'] != row['id'] or ProductIdentity(**identity).key != row['product_id']
                    or observation['supplier_host'] != row['host'] or observation['url'] != row['url']
                    or observation['requested_url'] != selection['url'] or observation['observed_at'] != row['observed_at']):
                return result
            result.update(outcome='observation_present', observation_id=selection['operation_id'])
        elif latest['state'] == 'resolved' and latest['evidence'].get('basis') == 'proven_presend':
            from .search.catalogue import definitely_presend
            if definitely_presend(latest['evidence'].get('events', [])):
                result['outcome'] = 'proven_presend'
        else:
            result['outcome'] = 'no_observation'
    return validate_result(result, selection)
