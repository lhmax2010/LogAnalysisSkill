"""Deduplicated, versioned read-side inbox and live monitoring."""
from .dates import parse_datetime
from datetime import datetime, timezone
import json
import os
from .backends import timestamp
from .errors import FlowError
from .files import atomic_write, digest, json_bytes
from .state import append_retry


def sorted_body(value):
    if isinstance(value, dict):
        return {k: sorted_body(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((sorted_body(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False))
    return value


P4_LISTING_MESSAGE = '源文件列表达到配置的文件数上限，清单不完整，快照失败。该包等待可用快照后才能生成分析任务。'


def later_binding_checks(config, store, binding_todos):
    """Project resolutions for both current and pre-B3a2.8 observations."""
    if not binding_todos:
        return {}
    first_by_build = {}
    for event in binding_todos:
        first_by_build.setdefault(event['payload']['build'], event['id'])
    resolved = {}
    for build, first in first_by_build.items():
        for entry in store.events(build, after=first, kinds=['workflow_result']):
            payload = entry['payload']
            if payload.get('step') != 'observe' or payload.get('exit_code'):
                continue
            checked = payload
            if 'binding_input_check' not in checked and payload.get('artifact'):
                try:
                    from .task_package import checked_file
                    checked = json.loads(checked_file(config, payload['artifact']))
                except (FlowError, OSError, ValueError, KeyError, TypeError):
                    continue
            if checked.get('binding_input_check') == '一致' and checked.get('request_id'):
                resolved[build, checked['request_id']] = entry['id']
    return resolved


def write_inbox(store, config):
    closed = {e['payload'].get('todo_key') for e in store.events(kinds=['inbox_closed'])}
    ordinary, analysis, pending = [], {}, {}
    opened = store.events(kinds=['inbox_opened'])
    binding_todos = [event for event in opened if event['payload']['todo']['reason'] == 'binding_inputs_mismatch']
    bindings = later_binding_checks(config, store, binding_todos)
    decisions = {e['payload']['decision_digest'] for e in store.events(kinds=['analysis_input_redacted'])}
    latest = {(e['payload']['build'], e['payload']['package_sha256']): e['payload']['basis']
              for e in store.events(kinds=['analysis_input_blocked'])}
    prepared = {(e['payload']['build'], digest(json_bytes(e['payload']['package']))): e
                for e in store.events(kinds=['analysis_prepared'])} if latest else {}
    for event in opened:
        payload = event['payload']
        todo = payload['todo']
        if todo['reason'] == 'analysis_tasks_ready':
            analysis[payload['build']] = payload
        elif todo['reason'] == 'analysis_pending':
            pending[payload['build']] = payload
        elif payload.get('todo_key') not in closed:
            if todo['reason'] == 'binding_inputs_mismatch' and bindings.get(
                    (payload['build'], todo.get('request_id')), 0) > event['id']:
                continue
            if todo['reason'] == 'p4_listing_limit' and not todo.get('message'):
                todo = {**todo, 'message': P4_LISTING_MESSAGE}
            if todo['reason'] == 'analysis_input_credential_pattern' and 'decision_digest' in todo:
                identity = (payload['build'], todo['package_sha256'])
                if latest.get(identity) != todo['basis']:
                    continue
                registered = prepared.get(identity)
                if registered and registered['id'] > event['id']:
                    task = registered['payload']
                    if (task['final_log']['sha256'] != todo['basis']['final_log']
                            or task['snapshot']['sha256'] != todo['basis']['snapshot']):
                        continue
                if todo['decision_digest'] in decisions:
                    todo = {**todo, 'reason': 'analysis_input_redacted'}
            ordinary.append(todo)
    ordinary.extend(p['todo'] for p in [*analysis.values(), *pending.values()]
                    if p['todo']['count'] and p.get('todo_key') not in closed)
    lines = ['# 待办', ''] + ['- ' + json.dumps(todo, ensure_ascii=False) for todo in ordinary]
    return atomic_write(config.data_root, 'inbox.md', ('\n'.join(lines) + '\n').encode())


def todo_key(build_key, todo):
    identity = {'build': build_key, 'arch': todo.get('arch'), 'reason': todo['reason'],
                'basis_version': todo.get('basis_version', 'unversioned')}
    return digest(json_bytes(identity))


def write_todos(store, context, expected, build_key, todos, config, *, retry=False, heartbeat_retry=False):
    seen = {e['payload'].get('todo_key') for e in store.events(build_key, kinds=['inbox_opened'])}
    for original in todos:
        todo = sorted_body(original)
        key = todo_key(build_key, todo)
        if key not in seen:
            expected = append_retry(store, context, 'inbox_opened', {'todo_key': key, 'todo': todo, 'build': build_key}, expected, retry=retry, heartbeat_retry=heartbeat_retry)
            seen.add(key)
    write_inbox(store, config)
    return expected


def fingerprint(observation):
    return digest(json_bytes({a: r.get('evidence', {}).get('sha256') for a, r in observation.get('reports', {}).items()}))


def monitoring_fields(data):
    execution = data.get('execution_evidence', {})
    binding_fields = {field: data[field] for field in ('binding_input_check', 'request_id') if field in data}
    return {'content_fingerprint': fingerprint(data), 'observed_at': data.get('observed_at'),
            'detail_failed': bool(execution.get('detail_attempted') and execution.get('state') == '未知'),
            **binding_fields}


def failure_run(events, field):
    consecutive = []
    for event in reversed(events):
        if not field(event['payload']):
            break
        consecutive.append(event)
    return consecutive


def monitor_todos(config, store, build_key, data, *, step='observe'):
    todos = list(data.get('todos', []))
    outcomes = [e for e in store.events(build_key, kinds=['observation_recorded', 'observation_failed', 'workflow_result'])
                if e['payload'].get('step') == step or e['command'] == ('watch.observe' if step == 'observe' else 'fetch.logs')]
    failed = failure_run(outcomes, lambda p: p.get('exit_code') in {4, 5})
    if len(failed) >= 3:
        todos.append({'reason': 'three_consecutive_observation_failures' if step == 'observe' else 'log_download_unavailable',
                      'basis_version': failed[-1]['id']})
    if step == 'observe':
        execution = data.get('execution_evidence', {})
        todos = [t for t in todos if t['reason'] != 'detail_page_unavailable']
        if execution.get('failure_count', 0) >= 3:
            todos.append({'reason': 'detail_page_unavailable', 'basis_version': execution['failure_started_at']})
        reports = data.get('reports', {})
        ordered = [e for e in outcomes if e['payload'].get('observed_at')]
        if ordered and data.get('observed_at'):
            age = timestamp(data['observed_at']) - timestamp(ordered[0]['payload']['observed_at'])
            limit = config.raw['poll'].get('expected_hours', 24) * 5400
            for arch, report in reports.items():
                since = report.get('unpublished_since')
                if since and any(r.get('settled') for r in reports.values()) and timestamp(data['observed_at']) - timestamp(since) >= config.raw['poll']['arch_lag_s']:
                    todos.append({'reason': 'architecture_lag', 'arch': arch, 'basis_version': since})
                since = report.get('unsettled_since')
                continuous = report.get('continuous', {})
                recent_change = continuous.get('first_seen_at')
                if (since and report.get('change_count', 0) >= 2 and recent_change
                        and timestamp(data['observed_at']) - timestamp(since) > limit
                        and timestamp(data['observed_at']) - timestamp(recent_change) < config.raw['poll']['settle_s']):
                    todos.append({'reason': 'report_continuously_changing', 'arch': arch, 'basis_version': since})
            if age > limit and all(r.get('report_state') == '未发布' for r in reports.values()):
                todos.append({'reason': 'expected_observation_duration_exceeded', 'basis_version': ordered[0]['id']})
        published = [r for r in reports.values() if r.get('continuous')]
        if (published and data.get('effective_execution_state') in {'运行', '排队'}
                and all(timestamp(r['continuous']['last_seen_at']) - timestamp(r['continuous']['first_seen_at']) >= config.raw['poll']['settle_s'] for r in published)):
            from datetime import timedelta
            for report in published:
                try:
                    start = parse_datetime(report['headers']['start_time'])
                    if start.tzinfo is None:
                        start = start.replace(tzinfo=timezone(timedelta(hours=9)))
                    if timestamp(data['observed_at']) - start.timestamp() > config.raw['poll'].get('expected_hours', 24) * 5400:
                        todos.append({'reason': 'running_but_stable', 'basis_version': fingerprint(data),
                                      'message': '可信来源仍为运行/排队；核实后可 confirm-terminal --override-running 或放弃本轮'})
                        break
                except (KeyError, ValueError, TypeError):
                    todos.append({'reason': 'report_start_time_invalid',
                                  'basis_version': digest(json_bytes(report.get('headers', {}))),
                                  'message': '报告开始时间无法解析，无法判定运行停滞'})
    stats = os.statvfs(config.data_root)
    available = stats.f_bavail * stats.f_frsize
    if available < config.raw.get('budget', {}).get('disk_warning_bytes', 0):
        todos.append({'reason': 'disk_low', 'free_bytes': available,
                      'basis_version': datetime.now(timezone.utc).date().isoformat()})
    return todos
