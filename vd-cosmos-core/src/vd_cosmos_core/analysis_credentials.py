"""Package-scoped credential findings and digest-bound redaction of task copies."""
import re

from .errors import FlowError
from .export import check_content
from .files import digest, json_bytes
from .journal import write_todos
from .state import append_retry

BLOCKED = 'analysis_input_credential_pattern'
PRIVATE_KEY_START = re.compile(rb'-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----', re.I)


def basis(config, item, snapshot):
    return {'final_log': item['sha256'], 'snapshot': snapshot['sha256'],
            'patterns': digest(json_bytes(config.raw['prepush']['credential_patterns']))}


def active_findings(store, build, package, identity):
    kinds = ['analysis_input_blocked', 'analysis_input_redacted']
    chosen = {}
    package_digest = digest(json_bytes(package))
    for event in store.events(build, kinds=kinds):
        payload = event['payload']
        if payload['package_sha256'] == package_digest and payload['basis'] == identity:
            chosen[payload['decision_digest']] = (event['kind'], payload)
    return chosen


def line_ranges(config, raw):
    checks = check_content(raw.decode('utf-8', 'replace').encode(), config, line_spans=True)
    lines = raw.split(b'\n')
    maximum = len(lines) - int(raw.endswith(b'\n'))
    grouped = {}
    for hit in checks['credential_hits']:
        start, end = min(hit['line'], maximum), min(hit['end_line'], maximum)
        # Some configurations detect only the opening marker. Never retain
        # the rest of a detected key block, including an unterminated one.
        for line in range(start, end + 1):
            key = PRIVATE_KEY_START.search(lines[line - 1])
            if key:
                closing = b'-----END ' + key[1].upper() + b'-----'
                end = max(end, next((n for n in range(line + 1, maximum + 1)
                                     if closing in lines[n - 1].upper()), maximum))
        grouped.setdefault(hit['pattern_index'], set()).add((start, end))
    return {pattern: sorted(ranges) for pattern, ranges in grouped.items()}


def showing(ranges):
    display = []
    for pattern, pairs in sorted(ranges.items()):
        lines, last_seen = [], 0
        for start, end in pairs:
            first = max(start, last_seen + 1)
            lines.extend(range(first, min(end + 1, first + 21 - len(lines))))
            last_seen = max(last_seen, end)
            if len(lines) > 20:
                break
        display.append({'pattern_index': pattern, 'lines': lines[:20], 'truncated': len(lines) > 20})
    return display


def redact(raw, ranges):
    lines = raw.split(b'\n')
    patterns = {}
    for pattern, spans in ranges.items():
        for start, end in spans:
            for line in range(start, end + 1):
                patterns.setdefault(line, set()).add(pattern)
    for line, indices in patterns.items():
        numbers = ', '.join(str(index) for index in sorted(indices))
        trailing_cr = b'\r' if lines[line - 1].endswith(b'\r') else b''
        lines[line - 1] = f'[line removed: matched credential pattern {numbers}]'.encode() + trailing_cr
    return b'\n'.join(lines)


def safe_label(config, value):
    return value if check_content(value.encode(), config)['allowed'] else '[withheld]'


def guard(config, store, build, package, category, identity, inputs, redactions, *, depots=None, redactable=True):
    hits = {name: line_ranges(config, raw) for name, raw in inputs.items()}
    hits = {name: ranges for name, ranges in hits.items() if ranges}
    if not hits:
        return
    reports = []
    for name, ranges in hits.items():
        row = {'input': name, 'sha256': digest(inputs[name]), 'hits': showing(ranges)}
        if depots and name in depots:
            row['depot_file'] = safe_label(config, depots[name])
        reports.append(row)
    decision = digest(json_bytes({'package': package, 'category': category, 'basis': identity,
                                  'inputs': reports, 'ranges': hits}))
    finding = {'package': {key: safe_label(config, value) for key, value in package.items()},
               'package_sha256': digest(json_bytes(package)), 'category': category, 'basis': identity,
               'decision_digest': decision, 'inputs': reports, 'redactable': redactable}
    events = active_findings(store, build, package, identity)
    if not redactable or events.get(decision, (None,))[0] != 'analysis_input_redacted':
        raise FlowError(4, BLOCKED, finding=finding)
    copies = {name: redact(inputs[name], ranges) for name, ranges in hits.items()}
    if any(line_ranges(config, raw) for raw in copies.values()):
        raise FlowError(4, BLOCKED, finding={**finding, 'redactable': False,
                                            'decision_digest': digest(json_bytes([decision, 'residual']))})
    inputs.update(copies)
    redactions.append({'decision_digest': decision, 'inputs': reports})


def todo(finding, *, decided=False):
    return {**finding, 'reason': 'analysis_input_redacted' if decided else BLOCKED,
            'basis_version': finding['decision_digest']}


def record_block(config, store, context, build, finding):
    head = store.head()
    if not any(e['payload']['decision_digest'] == finding['decision_digest']
               for e in store.events(build, kinds=['analysis_input_blocked'])):
        head = append_retry(store, context, 'analysis_input_blocked', {'build': build, **finding},
                            head, retry=True, heartbeat_retry=True)
    write_todos(store, context, head, build, [todo(finding)], config, retry=True, heartbeat_retry=True)
