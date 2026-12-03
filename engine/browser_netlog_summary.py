"""Reduce one private Chromium NetLog to a closed, transport-only receipt."""
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

MAX_BYTES = 8 * 1024 * 1024
MAX_EVENTS = 30000
MAX_WINDOW_MS = 30000
PHASE_EVENTS = {
    'dns': {'HOST_RESOLVER_MANAGER_REQUEST'},
    'tcp': {'TCP_CONNECT'},
    'tls': {'SSL_CONNECT'},
}
LINKS = {
    'HTTP_STREAM_JOB_CONTROLLER_BOUND', 'HTTP_STREAM_REQUEST_STARTED_JOB',
    'HTTP_STREAM_JOB', 'HTTP_STREAM_REQUEST_BOUND_TO_JOB', 'HTTP_STREAM_JOB_BOUND_TO_REQUEST',
    'SOCKET_POOL_BOUND_TO_CONNECT_JOB', 'SOCKET_POOL_BOUND_TO_SOCKET',
    'TRANSPORT_CONNECT_JOB_CONNECT_ATTEMPT', 'CONNECT_JOB_SET_SOCKET', 'SOCKET_ALIVE',
}
HEADERS = {'HTTP_TRANSACTION_READ_RESPONSE_HEADERS'}
REDIRECT = {'URL_REQUEST_REDIRECTED', 'URL_REQUEST_FAKE_RESPONSE_HEADERS_CREATED'}
OUTCOMES = {'timeout', 'stopped', 'committed', 'failed'}
STAGES = {'unknown', 'dns', 'tcp', 'tls', 'waiting_headers', 'headers'}
STATES = {'unknown', 'pending', 'completed', 'failed'}
ROUTES = {'unknown', 'direct', 'proxy'}
REASONS = {'none', 'no_unique_request', 'clock_unverified', 'invalid_trace', 'ambiguous_chain',
           'proxy_scope', 'reused', 'unbound_phase', 'name_not_resolved', 'connection_refused',
           'connection_timeout', 'tls_protocol', 'other_net_error'}
NET_ERRORS = {-105: 'name_not_resolved', -102: 'connection_refused',
              -118: 'connection_timeout', -7: 'connection_timeout', -107: 'tls_protocol'}
FIELDS = {'version', 'outcome', 'route', 'stage', 'state', 'reason', 'elapsed_ms'}


@dataclass(frozen=True)
class Event:
    """One validated event. Its private parameters never leave this module as output."""
    time_ms: int
    name: str
    source: int
    phase: int
    params: dict


def receipt(outcome, elapsed, *, route='unknown', stage='unknown', state='unknown', reason='none'):
    """Construct an allowlisted result for standard output and durable capture."""
    value = dict(version=1, outcome=outcome, route=route, stage=stage, state=state,
                 reason=reason, elapsed_ms=elapsed)
    validate(value)
    return value


def validate(value):
    """Reject unknown keys, non-enum values, invalid stage/state pairs and unbounded timing."""
    if (type(value) is not dict or set(value) != FIELDS or type(value['version']) is not int
            or value['version'] != 1 or type(value['elapsed_ms']) is not int
            or not 0 <= value['elapsed_ms'] <= MAX_WINDOW_MS):
        raise ValueError('invalid_summary')
    for key, choices in (('outcome',OUTCOMES), ('route',ROUTES), ('stage',STAGES),
                         ('state',STATES), ('reason',REASONS)):
        if type(value[key]) is not str or value[key] not in choices:
            raise ValueError('invalid_summary')
    if ((value['stage'] == 'unknown') != (value['state'] == 'unknown')
            or value['stage'] == 'headers' and value['state'] != 'completed'
            or value['stage'] == 'waiting_headers' and value['state'] != 'pending'
            or value['route'] != 'direct' and value['stage'] in PHASE_EVENTS):
        raise ValueError('invalid_summary')
    return value


def parse_events(raw):
    """Decode only bounded Chromium event and phase tables. Refuse an incomplete JSON file."""
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('trace_size')
    data = json.loads(raw)
    constants = data['constants']
    names = {code:name for name,code in constants['logEventTypes'].items()}
    phases = constants['logEventPhase']
    if phases != {'PHASE_BEGIN':1, 'PHASE_END':2, 'PHASE_NONE':0} or len(data['events']) > MAX_EVENTS:
        raise ValueError('trace_schema')
    events = []
    for item in data['events']:
        raw_time = item['time']
        source = item['source']['id']
        phase = item['phase']
        params = item.get('params',{})
        if (type(raw_time) is not str or len(raw_time) > 16 or not raw_time.isascii()
                or not raw_time.isdecimal() or type(source) is not int or source <= 0
                or type(phase) is not int or phase not in (0,1,2) or type(params) is not dict):
            raise ValueError('trace_event')
        events.append(Event(int(raw_time),names[item['type']],source,phase,params))
    return events


def linked_sources(events, root):
    """Follow only known native dependencies, never broad attachment by event order."""
    graph = defaultdict(set)
    for event in events:
        if event.name not in LINKS:
            continue
        dep = event.params.get('source_dependency')
        if type(dep) is dict and type(dep.get('id')) is int and dep['id'] > 0:
            graph[event.source].add(dep['id'])
            graph[dep['id']].add(event.source)
    found = {root}
    pending = [root]
    while pending:
        unseen = graph[pending.pop()] - found
        found.update(unseen)
        pending.extend(unseen)
        if len(found) > 96:
            raise ValueError('trace_graph')
    return found


def pool_sources(events, bound):
    """Before a socket binds, accept only one group requester and its sole non-backup job."""
    requests = [e for e in events if e.name == 'TCP_CLIENT_SOCKET_POOL_REQUESTED_SOCKET'
                and e.source in bound]
    if not requests:
        return bound, False
    if len(requests) != 1 or type(requests[0].params.get('group_id')) is not str:
        return bound, True
    request = requests[0]
    group = request.params['group_id']
    group_requests = [e for e in events if e.name == request.name and e.params.get('group_id') == group]
    jobs = [e for e in events if e.name == 'SOCKET_POOL_CONNECT_JOB_CREATED' and e.params.get('group_id') == group]
    if len(group_requests) != 1 or len(jobs) > 1:
        return bound, True
    if not jobs:
        return bound, False
    job, = jobs
    if job.time_ms < request.time_ms or job.params.get('backup_job') is not False:
        return bound, True
    return bound | linked_sources(events,job.source), False


def route_for(events, bound):
    """Keep proxy hops separate from any assertion about the origin connection."""
    values = {e.params['proxy_chain'] for e in events if e.source in bound
              and e.name == 'HTTP_STREAM_JOB_CONTROLLER_PROXY_SERVER_RESOLVED'
              and type(e.params.get('proxy_chain')) is str}
    if values == {'[direct://]'}:
        return 'direct'
    if len(values) == 1 and next(iter(values)).startswith(('[http://','[https://','[socks4://','[socks5://','[quic://')):
        return 'proxy'
    return 'unknown'


def phase_state(events, names):
    """Use actual BEGIN/END pairs; an open or conflicting interval never implies success."""
    opened = {}
    result = []
    relevant_sources = {(e.source,e.name) for e in events if e.name in names and e.phase == 1}
    if len(relevant_sources) > 1:
        raise ValueError('ambiguous_interval')
    for e in events:
        if e.name not in names:
            continue
        pair = (e.source,e.name)
        if e.phase == 1:
            if pair in opened:
                raise ValueError('ambiguous_interval')
            opened[pair] = e
        elif e.phase == 2 and pair in opened:
            start = opened.pop(pair)
            if e.time_ms < start.time_ms:
                raise ValueError('ambiguous_interval')
            code = e.params.get('net_error',0)
            if type(code) is not int or code > 0:
                raise ValueError('invalid_net_error')
            result.append((e.time_ms, 'failed' if code else 'completed', NET_ERRORS.get(code,'other_net_error') if code else 'none'))
    result.extend((e.time_ms,'pending','none') for e in opened.values())
    if not result:
        return None
    if len({pair[1:] for pair in result}) > 1:
        raise ValueError('ambiguous_interval')
    return max(result)[1:]


def classify(raw, url, start_ms, cutoff_ms, outcome):
    """Attribute only a unique main URL and events before the caller's monotonic cutoff."""
    elapsed = cutoff_ms-start_ms
    if outcome not in OUTCOMES or type(start_ms) is not int or type(cutoff_ms) is not int or not 0 <= elapsed <= MAX_WINDOW_MS:
        raise ValueError('invalid_navigation_window')
    try:
        events = parse_events(raw)
        target = urlsplit(url)
        if target.scheme not in ('http','https') or not target.hostname or target.username or target.password or target.fragment:
            raise ValueError('invalid_target')
        starts = [e for e in events if e.name == 'URL_REQUEST_START_JOB' and e.phase == 1
                  and e.params.get('url') == url and e.params.get('method') == 'GET']
        if len(starts) != 1:
            return receipt(outcome,elapsed,reason='no_unique_request')
        start, = starts
        if not start_ms <= start.time_ms < cutoff_ms:
            return receipt(outcome,elapsed,reason='clock_unverified')
        events = [e for e in events if start.time_ms <= e.time_ms < cutoff_ms]
        root = start.source
        bound = linked_sources(events,root)
        route = route_for(events,bound)
        owned = [e for e in events if e.source == root]
        if any(e.name in REDIRECT for e in owned) or any(e.name == 'URL_REQUEST_START_JOB' and e.phase == 1 and e.source != root and e.source in bound for e in events):
            return receipt(outcome,elapsed,route=route,reason='ambiguous_chain')
        if any(e.name in HEADERS for e in owned):
            return receipt(outcome,elapsed,route=route,stage='headers',state='completed')
        sent = phase_state(owned,{'HTTP_TRANSACTION_SEND_REQUEST'})
        reading = phase_state(owned,{'HTTP_TRANSACTION_READ_HEADERS'})
        if sent == ('completed','none') and reading == ('pending','none'):
            return receipt(outcome,elapsed,route=route,stage='waiting_headers',state='pending')
        if route == 'proxy':
            return receipt(outcome,elapsed,route=route,reason='proxy_scope')
        if route != 'direct':
            return receipt(outcome,elapsed,route=route,reason='unbound_phase')
        bound, ambiguous = pool_sources(events,bound)
        relevant = [e for e in events if e.source in bound]
        quic_jobs = {e.source for e in relevant if e.name == 'HTTP_STREAM_JOB' and e.phase == 1
                     and e.params.get('using_quic') is True}
        quic_finished = {e.source for e in relevant if e.name == 'HTTP_STREAM_JOB' and e.phase == 2}
        if (ambiguous or quic_jobs - quic_finished
                or any(e.name == 'URL_REQUEST_START_JOB' and e.phase == 1 and e.source != root for e in relevant)
                or any(e.name.startswith(('QUIC_SESSION','HTTP3_')) for e in relevant)):
            return receipt(outcome,elapsed,route=route,reason='ambiguous_chain')
        if any(e.name in {'SOCKET_POOL_REUSED_AN_EXISTING_SOCKET','HTTP2_SESSION_POOL_FOUND_EXISTING_SESSION'} for e in relevant):
            return receipt(outcome,elapsed,route=route,reason='reused')
        for stage in ('tls','tcp','dns'):
            phase = phase_state(relevant,PHASE_EVENTS[stage])
            if phase:
                return receipt(outcome,elapsed,route=route,stage=stage,state=phase[0],reason=phase[1])
        return receipt(outcome,elapsed,route=route,reason='unbound_phase')
    except (ValueError,TypeError,KeyError,AttributeError,RecursionError,OverflowError):
        return receipt(outcome,elapsed,reason='invalid_trace')


def write_summary(value, stream):
    """Emit an allowlisted JSON receipt, with no exception contents or network fields."""
    stream.write(json.dumps(validate(value),sort_keys=True,separators=(',',':'))+'\n')


def read_trace(path):
    """Read at most the accepted byte budget from the caller-owned temporary file."""
    with Path(path).open('rb') as src:
        return src.read(MAX_BYTES+1)


def main():
    """Read one private descriptor through stdin and expose only the classified receipt."""
    try:
        input_bytes = sys.stdin.buffer.read(8193)
        if len(input_bytes) > 8192:
            return 2
        command = json.loads(input_bytes)
        if set(command) != {'path','target','start_ms','cutoff_ms','outcome'}:
            return 2
        summary = classify(read_trace(command['path']), command['target'], command['start_ms'],
                           command['cutoff_ms'],command['outcome'])
    except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError):
        return 2
    write_summary(summary,sys.stdout)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
