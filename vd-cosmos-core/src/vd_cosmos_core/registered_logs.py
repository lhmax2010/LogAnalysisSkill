"""Read existing observation and log registrations without changing them."""
import json

from .errors import FlowError
from .task_package import checked_file
from .files import digest, json_bytes, load_json
from .receipts import logs_valid, report_digests


def is_log_event(event):
    return event['command'] == 'fetch.logs' or event['payload'].get('step') == 'logs'


def registrations(store, key=None, *, include_stopped=False):
    for event in reversed(store.events(key, kinds=['observation_recorded', 'workflow_result'])):
        payload = event['payload']
        log = is_log_event(event)
        observation = event['command'] == 'watch.observe' or (
            event['kind'] == 'workflow_result' and payload.get('step') == 'observe')
        if (not payload.get('artifact') or (payload.get('exit_code')
                and not (include_stopped and observation and payload['exit_code'] == 3))):
            continue
        if log or observation:
            yield event


def latest_workflow_logs(config, store, key, observation):
    """Return the single current workflow receipt for this exact, settled build."""
    if (observation.get('exit_code') or observation.get('binding_input_check') != '一致'
            or observation.get('header_consistency') != '一致' or observation.get('report_state') != '完整'
            or observation.get('observation_failed') or observation.get('result_state') != '失败'
            or observation.get('effective_execution_state') != '已结束'
            or (observation.get('effective_terminal_basis') or {}).get('kind') not in {'trusted_terminal', 'manual_terminal'}
            or digest(json_bytes(observation.get('build_ref'))) != key):
        return None
    for event in registrations(store, key):
        if event['kind'] != 'workflow_result' or event['payload'].get('step') != 'logs':
            continue
        try:
            original, receipt = read_registration(config, event)
            items = receipt['logs']
            identities = [package_identity(item['key']) for item in items]
            if (original.get('build_ref') != observation.get('build_ref')
                    or original.get('effective_terminal_basis') != observation['effective_terminal_basis']
                    or report_digests(original['reports']) != report_digests(observation['reports'])
                    or len(identities) != len(set(identities)) or set(identities) != set(failed_packages(observation))
                    or not identities or not logs_valid(config, receipt, observation)):
                return None
            for item in items:
                metadata = load_json(config.output(item['path'] + '.json'))
                if any(metadata.get(field) != item[field] for field in ('sha256', 'size', 'key', 'binding', 'final')):
                    return None
            return receipt
        except (FlowError, KeyError, TypeError, ValueError, OSError):
            return None
    return None


def read_registration(config, event):
    try:
        data = json.loads(checked_file(config, event['payload']['artifact']))
        return (data['observation'], data) if is_log_event(event) else (data, None)
    except (FlowError, KeyError, OSError, ValueError, TypeError):
        raise FlowError(4, 'analysis_verifier_latest_log_registration_invalid') from None


def failed_packages(observation):
    return {package_identity(p['key']): p for report in observation['reports'].values()
            for p in report.get('packages', []) if p['category'] in {'build_error', 'export_error'}}


def package_identity(key):
    return tuple(key[field] for field in ('name', 'arch', 'path'))
