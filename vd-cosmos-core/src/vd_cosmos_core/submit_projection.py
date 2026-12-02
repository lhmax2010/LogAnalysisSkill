"""Expose mapping cautions and input reconciliation to the existing read workflow."""
from .build_inputs import compare_lists
from .errors import FlowError
from .files import digest, json_bytes
from .http_reader import HTTPReportReader
from .submit_model import requests


def managed_request(store, build, hub=None):
    """Include historical bindings and observed Hub IDs in the write-path guard."""
    for request in requests(store.events()).values():
        bindings = [request.get('binding') or {}, *request.get('binding_history', [])]
        if any(str(item.get('build_id')) == build for item in bindings) or (
                hub and str(request.get('hub_id')) == hub):
            return request
    return None


def bound_request(config, store, key):
    for request in requests(store.events()).values():
        binding = request.get('binding')
        if not binding: continue
        ref = HTTPReportReader(config, binding['build_id']).build_ref
        if digest(json_bytes(ref.to_dict())) == key:
            return request
    return None


def apply(config, store, key, observation):
    r = bound_request(config, store, key)
    if not r or not observation: return observation
    observation['request_id'] = r['request_id']
    observation['request_reason'] = r.get('reason')
    observation['submit_reason'] = r.get('submit_reason')
    observation['result_caution'] = r.get('result_caution')
    observation['binding_input_check'] = '待报告完整'
    if observation.get('report_state') != '完整' or observation.get('observation_failed'):
        observation['terminal_prerequisite_met'] = False
        return observation
    form = r.get('form', {})
    # Older registered requests always have the two main lists. The optional
    # x86 override was not persisted by the earliest fixture producers.
    missing = next((field for field in ('PACKAGE_LIST', 'SHELVE_LIST') if field not in form), None)
    difference = {'kind': 'form_field_missing', 'field': missing} if missing else None
    if difference is None:
        cosmos = config.raw['cosmos']
        x86 = form.get('PACKAGE_LIST (x86 arch)', '')
        try:
            checked = compare_lists(form['PACKAGE_LIST'], form['SHELVE_LIST'], observation['reports'],
                                    cosmos['branch_markers'], arch_base_text={'x86_64': x86} if x86.strip() else {},
                                    implicit_packages=cosmos.get('implicit_packages'))
        except FlowError as error:
            todo = error.details.get('todo', {})
            difference = {'kind': todo.get('difference', error.reason)}
            difference.update({name: todo[name] for name in ('package_key', 'arch') if name in todo})
            difference.update({name: todo[name][:20] for name in ('missing', 'extra') if name in todo})
        except KeyError:
            difference = {'kind': 'report_field_missing'}
        else:
            observation.update(binding_input_check='一致', implicit_rows=checked['implicit_rows'])
    if difference is not None:
        observation.update(binding_input_check='绑定不一致', exit_code=3, terminal_prerequisite_met=False)
        observation.setdefault('todos', []).append({'reason': 'binding_inputs_mismatch', 'request_id': r['request_id'],
                                                    'basis_version': r['digest'], 'difference': difference})
    if r.get('result_caution'):
        observation['terminal_prerequisite_met'] = False
    return observation
