"""Join live final logs with immutable task, snapshot, and result registrations."""
import re

from .analysis_credentials import BLOCKED, active_findings, basis, record_block, todo
from .analysis_result import invalidated, processing_state
from .analysis_workspace import WORKSPACE_ENVIRONMENT_ERRORS
from .commands import Category, CommandContext
from .journal import write_inbox
from .locks import OperationLock
from .receipts import logs_valid
from .registered_logs import is_log_event, read_registration, registrations
from .state import EventStore, append_retry
from .submit_terminal import ancestors_allowed, available
from .diagnosis import version_source
from .errors import FlowError
from .files import digest, json_bytes
from .task_package import build_task, checked_task, snapshot_registration


def current_findings(config, store, build, log):
    try:
        artifact, _ = snapshot_registration(config, store, build, log['key'], log['sha256'])
    except FlowError as error:
        if error.reason in {'registered_snapshot_required', 'snapshot_input_mismatch'}:
            return {}
        raise
    return active_findings(store, build, log['key'], basis(config, log, artifact))


def active_tasks(config, store, build, logs):
    prepared = {}
    for e in store.events(build, kinds=['analysis_prepared']):
        row = e['payload']
        prepared[digest(json_bytes(row['package']))] = row
    accepted_events = [e['payload'] for e in store.events(build, kinds=['analysis_received'])
                       if not e['payload']['fixture']]
    accepted = {(e['task_id'], e['attempt']) for e in accepted_events}
    pending, received, missing, expired, blocked, decisions, workspace_blocked = [], [], [], [], [], [], []
    has_findings = bool(store.events(build, kinds=['analysis_input_blocked']))
    for log in logs['logs']:
        pkg = log['key']
        if has_findings:
            findings = current_findings(config, store, build, log)
            waiting = [todo(finding) for kind, finding in findings.values() if kind == 'analysis_input_blocked']
            decisions.extend(todo(finding, decided=True) for kind, finding in findings.values()
                             if kind == 'analysis_input_redacted')
            if waiting:
                blocked.extend(waiting)
                continue
        row = prepared.get(digest(json_bytes(pkg)))
        if row and row['final_log']['sha256'] != log['sha256']:
            expired.append({'task_id': row['task_id'], 'attempt': row['attempt'], 'state': '输入已过期'})
        if not row or not row.get('skill') or row['final_log']['sha256'] != log['sha256']:
            missing.append(log)
            continue
        if invalidated(store, row) or processing_state(config, store, row) != '有效':
            missing.append(log)
            continue
        ident = {'task_id': row['task_id'], 'attempt': row['attempt'], 'directory': row['directory']}
        try:
            checked_task(config, row)
        except FlowError as error:
            if error.reason not in WORKSPACE_ENVIRONMENT_ERRORS:
                missing.append(log)
                continue
            ident['workspace_blocked'] = error.reason
            workspace_blocked.append({**ident, 'package': pkg})
        (received if (row['task_id'], row['attempt']) in accepted else pending).append(ident)
    current = {(row['task_id'], row['attempt']) for row in received}
    linked = {(row['task_id'], row['attempt']) for row in (*pending, *received)}
    handoffs = []
    for e in accepted_events:
        target = e.get('handoff_target')
        if not target or (e['task_id'], e['attempt']) not in current:
            continue
        row = prepared.get(digest(json_bytes(target)))
        task = {'task_id': row['task_id'], 'attempt': row['attempt']} if row and (
            row['task_id'], row['attempt']) in linked else None
        handoffs.append({'from': e['task_id'], 'package': target, 'target': task})
    state = '任务包已生成' if pending else '分析结果已接收' if received and not missing and not blocked else '等待任务包'
    shared_workspaces = [
        {'task_id': e['task_id'], 'attempt': e['attempt'], 'package': e['package'],
         'summary': e['workspace_inventory']['summary'], 'review_flags': e.get('review_flags', [])}
        for e in accepted_events if (e['task_id'], e['attempt']) in current and 'workspace_inventory' in e]
    return {'pending': pending, 'received': received, 'missing': missing, 'expired': expired,
            'handoffs': handoffs, 'blocked': blocked, 'redactions': decisions, 'state': state,
            'workspace_blocked': workspace_blocked, 'shared_workspaces': shared_workspaces}


def next_candidate(config, store, build, state, view):
    for item in view['missing']:
        try:
            artifact, snapshot = snapshot_registration(config, store, build, item['key'], item['sha256'])
        except FlowError as error:
            if error.reason in {'registered_snapshot_required', 'snapshot_input_mismatch'}:
                continue
            raise
        report = state['observation']['reports'][item['key']['arch']]
        category = next((p['category'] for p in report['packages'] if p['key'] == item['key']), None)
        if category not in {'build_error', 'export_error'}:
            continue
        return item, category, artifact, snapshot
    return None


def prepare_candidate(config, store, build, build_id, state, candidate):
    item, category, artifact, snapshot = candidate
    latest = next((e['payload'] for e in reversed(store.events(build, kinds=['analysis_prepared']))
                   if e['payload']['package'] == item['key']), None)
    build_task(config, store, build, build_id, item, category, artifact, snapshot,
               clang_release=version_source(config, build),
               force_new=bool(latest and invalidated(store, latest)))
    return active_tasks(config, store, build, state['logs'])


def prepare_available(config, store, context, build, build_id, state, analysis, candidate):
    """Skip credential blocks in this tick and prepare at most one usable task."""
    while candidate:
        try:
            return prepare_candidate(config, store, build, build_id, state, candidate)
        except FlowError as error:
            if error.reason != BLOCKED:
                raise
            record_block(config, store, context, build, error.details['finding'])
        analysis = active_tasks(config, store, build, state['logs'])
        candidate = next_candidate(config, store, build, state, analysis)
    return analysis


def task_counts(view):
    counts = {field: len(view[field]) for field in ('pending', 'received', 'missing', 'expired')}
    counts['blocked'] = len({row['package_sha256'] for row in view['blocked']})
    return counts


def redact_credential_hits(config, build, name, arch, confirmation=None):
    if not available():
        raise FlowError(2, 'terminal_required')
    ancestors_allowed()
    if not re.fullmatch(r'[0-9a-f]{64}', build) or not name or not arch:
        raise FlowError(2, 'analysis_redaction_identity_required')
    with OperationLock(config.data_root, 'round', build), EventStore(config.data_root) as store:
        event = next((e for e in registrations(store, build) if is_log_event(e)), None)
        if not event:
            raise FlowError(6, 'registered_final_log_required')
        observation, receipt = read_registration(config, event)
        matches = [log for log in receipt['logs'] if (log['key']['name'], log['key']['arch']) == (name, arch)]
        if len(matches) != 1 or not logs_valid(config, {'logs': matches}, observation):
            raise FlowError(6, 'registered_final_log_required')
        findings = current_findings(config, store, build, matches[0])
        pending = [value for value in findings.values() if value[0] == 'analysis_input_blocked']
        if not pending:
            raise FlowError(6, 'analysis_credential_block_not_current')
        _, finding = pending[-1]
        result = {'inputs': finding['inputs'], 'redactable': finding['redactable']}
        if not finding['redactable']:
            if confirmation is not None:
                raise FlowError(4, 'analysis_credential_input_not_redactable')
            return result
        prefix = finding['decision_digest'][:12]
        result['confirm_prefix'] = prefix
        if confirmation is None:
            return result
        if confirmation != prefix or sum(key.startswith(prefix) for key in findings) != 1:
            raise FlowError(4, 'analysis_redaction_confirmation_mismatch')
        context = CommandContext('analyze.redact-credential-hits', Category.HUMAN, True)
        append_retry(store, context, 'analysis_input_redacted', {**finding, 'build': build},
                     store.head(), retry=True, heartbeat_retry=True)
        write_inbox(store, config)
        return {**result, 'recorded': True}
