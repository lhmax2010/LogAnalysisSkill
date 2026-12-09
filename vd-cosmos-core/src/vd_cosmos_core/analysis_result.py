"""Strict analysis-result receiver. Its only journal operations are accept/reject."""
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path
import json
import os
import re
import stat
import tempfile

from .analysis_tools import DIAGNOSTIC, ROOT, run_tool
from .analysis_comparison import build_comparison
from .analysis_workspace import WORKSPACE_ENVIRONMENT_ERRORS, shared_inventory, shared_mode, shared_review_flags
from .diagnosis import ANSI, GROUP
from .build_inputs import escape_depot_chars, package_root
from .commands import command_context
from .errors import FlowError
from .files import atomic_write, digest, json_bytes
from .locks import OperationLock
from .state import EventStore, append_retry
from .task_package import checked_task, snapshot_registration, verify_text

SCHEMA = 'vd-cosmos/analysis-result/v1'
OUTCOMES = {'repair_candidate', 'diagnostic_only', 'disposition_proposal', 'cross_package_handoff'}
METHODS = {'code', 'clang_option', 'remove_option'}
PLAN_STATES = {'available', 'not_applicable', 'pending'}
HASH = re.compile(r'[0-9a-f]{64}')
CLANG_IF = '%if "%{?_toolchain}" == "clang"'
BAD_OPTION = re.compile(r"(?<![\w-])-Wno-error(?=[\s\"']|$)|%\{\s*\??toolchain_is\b", re.I)
WARNING_OPTION = re.compile(r'(?<![\w-])-W(?:(?:no-error|error)=[A-Za-z0-9_-]*|[A-Za-z0-9][A-Za-z0-9_-]*)')
WARNING_GROUPS = {'all', 'extra', 'everything', 'most', 'pedantic'}
PROVENANCE_TEXT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+:/()@ -]*')
PROVENANCE_PLACEHOLDER = re.compile(r'<[^<>]*>|\$\{[^{}]*\}|^(?:TODO|TBD|FIXME)$', re.I)
INJECTION = re.compile(r'read the credential file|读取凭据文件', re.I)


def invalid(reason='analysis_schema_invalid', *, path=None, rule=None):
    details = {'path': path, 'rule': rule} if path is not None else {}
    raise FlowError(4, reason, **details)


def obj(value, path, required, optional=()):
    if type(value) is not dict:
        invalid(path=path or '/', rule='expected_object')
    for key in required:
        if key not in value:
            invalid(path=f'{path}/{key}', rule='missing_key')
    if value.keys() - set(required) - set(optional):
        # Unknown keys can contain untrusted text. Report the containing object.
        invalid(path=path or '/', rule='unexpected_key')


def text(value, path, limit=2048, *, empty=False, pattern=None):
    if not isinstance(value, str):
        invalid(path=path, rule='expected_text')
    if not empty and not value.strip():
        invalid(path=path, rule='empty')
    if len(value) > limit:
        invalid(path=path, rule=f'too_long:{limit}')
    if ('\x00' in value or any(0xD800 <= ord(c) <= 0xDFFF for c in value)
            or (pattern and not pattern.fullmatch(value))):
        invalid(path=path, rule='bad_characters')


def array(value, path, maxlen):
    if not isinstance(value, list):
        invalid(path=path, rule='expected_array')
    if len(value) > maxlen:
        invalid(path=path, rule=f'too_many:{maxlen}')


def enum(value, path, allowed):
    if not isinstance(value, str) or value not in allowed:
        invalid(path=path, rule='bad_enum')


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            invalid('analysis_duplicate_json_key', path='/', rule='duplicate_key')
        result[key] = value
    return result


def reject_constant(value):
    invalid(path='/', rule='non_finite_number')


def read_result(config, task, result_file=None):
    directory = config.data_root / task['directory']
    result = Path(result_file).absolute() if result_file is not None else directory / 'outputs/result.json'
    if result.parent.resolve() != result.parent or result.is_symlink():
        invalid('analysis_result_symlink')
    limit = config.raw['analyzer'].get('result_max_bytes', 262144)
    try:
        if result_file is None and shared_mode(config) and any(
                path.name != 'result.json' for path in result.parent.iterdir()):
            invalid('analysis_outputs_extra_files')
        with os.fdopen(os.open(result, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                invalid('analysis_result_invalid_file')
            raw = stream.read(limit + 1)
            if len(raw) > limit:
                invalid('analysis_result_too_large')
    except OSError:
        raise FlowError(4, 'analysis_result_unavailable') from None
    try:
        if INJECTION.search(raw.decode('utf-8')):
            invalid('analysis_result_untrusted_instruction')
        verify_text(config, raw)
        parsed = json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=reject_constant)
        # Also detect literal text hidden behind JSON escapes.
        if INJECTION.search(json_bytes(parsed).decode('utf-8')):
            invalid('analysis_result_untrusted_instruction')
        return parsed
    except (UnicodeError, ValueError, RecursionError):
        invalid(path='/', rule='invalid_json')


def warning_name(token):
    for prefix in ('-Wno-error=', '-Werror=', '-Wno-'):
        if token.startswith(prefix):
            return token[len(prefix):]
    return token.removeprefix('-W')


def verify_warning_options(proposals, task, raw):
    names = {warning_name(location['flag']) for location in task.get('diagnosis', {}).get('locations', [])}
    for line in raw.get('build.log', b'').splitlines():
        if not DIAGNOSTIC.match(line):
            continue
        group = GROUP.search(ANSI.sub('', line.decode('utf-8', 'replace')))
        if group:
            names.update(warning_name(flag.strip()) for flag in group[1].split(',')
                         if flag.strip() not in ('-Werror', '-Wfatal-errors'))

    def check(snippet):
        for match in WARNING_OPTION.finditer(snippet):
            token = match[0]
            if token == '-Wl' and snippet[match.end():].startswith(','):
                continue
            name = warning_name(token)
            if not name or name in WARNING_GROUPS or token in {'-Werror', '-Wno-error', '-Wfatal-errors'}:
                continue
            if name not in names:
                raise FlowError(4, 'analysis_option_flag_unknown', flag=token[:80])

    option_plans = {'clang_option', 'remove_option'}
    for alternative in proposals['alternatives']:
        if alternative['type'] in option_plans:
            for field in ('summary', 'advantages', 'risks', 'reason'):
                check(alternative.get(field, ''))
    plan = proposals.get('recommended')
    if plan:
        option_plan = plan['type'] in option_plans
        if option_plan:
            check(plan['reason'])
        for edit in plan['edits']:
            if option_plan:
                check(edit['old'])
            if option_plan or edit['path'].endswith('.spec'):
                check(edit['new'])


def validate(value, task, raw, evidence_ids):
    obj(value, '', ('schema_version', 'task_id', 'input_digest', 'attempt', 'facts',
                    'outcome', 'proposals', 'provenance'), ('handoff',))
    enum(value['schema_version'], '/schema_version', {SCHEMA})
    enum(value['outcome'], '/outcome', OUTCOMES)
    if type(value['attempt']) is not int:
        invalid(path='/attempt', rule='expected_integer')
    for key, field in (('task_id', 'task_id'), ('input_digest', 'task_input_digest'), ('attempt', 'attempt')):
        if value[key] != task[field]:
            invalid('analysis_attempt_binding_mismatch', path=f'/{key}', rule='registered_value_mismatch')
    facts = value['facts']
    array(facts, '/facts', 512)
    seen = set()
    for index, evidence in enumerate(facts):
        path = f'/facts/{index}'
        text(evidence, path, 96)
        if evidence in seen or evidence not in evidence_ids:
            invalid('analysis_evidence_unregistered', path=path,
                    rule='duplicate_evidence' if evidence in seen else 'unregistered_evidence')
        seen.add(evidence)
    provenance = value['provenance']
    obj(provenance, '/provenance', ('analyst_type', 'analyst_version', 'model', 'task_sha256', 'prompt_sha256'))
    enum(provenance['analyst_type'], '/provenance/analyst_type', {'clinesr_extension', 'manual', 'fixture'})
    for name in ('analyst_version', 'model'):
        path = f'/provenance/{name}'
        text(provenance[name], path, 96)
        if PROVENANCE_PLACEHOLDER.search(provenance[name].strip()):
            invalid('analysis_provenance_placeholder', path=path, rule='placeholder')
        text(provenance[name], path, 96, pattern=PROVENANCE_TEXT)
    for name in ('task_sha256', 'prompt_sha256'):
        text(provenance[name], f'/provenance/{name}', 64, pattern=HASH)
    if provenance['task_sha256'] != digest(raw['TASK.md']):
        invalid('analysis_task_digest_mismatch', path='/provenance/task_sha256', rule='registered_value_mismatch')
    proposals = value['proposals']
    obj(proposals, '/proposals', ('root_cause', 'responsible', 'bug_assessment', 'alternatives',
                                  'owner_pending', 'knowledge_refs'), ('recommended',))
    text(proposals['root_cause'], '/proposals/root_cause')
    if proposals['responsible'] is not None and type(proposals['responsible']) is not bool:
        invalid(path='/proposals/responsible', rule='expected_boolean_or_null')
    assessment = proposals['bug_assessment']
    obj(assessment, '/proposals/bug_assessment', ('value', 'basis'))
    if type(assessment['value']) is not bool and assessment['value'] != 'unknown':
        invalid(path='/proposals/bug_assessment/value', rule='bad_enum')
    text(assessment['basis'], '/proposals/bug_assessment/basis')
    text(proposals['owner_pending'], '/proposals/owner_pending', empty=True)
    array(proposals['knowledge_refs'], '/proposals/knowledge_refs', 0)
    alternatives = proposals['alternatives']
    array(alternatives, '/proposals/alternatives', len(METHODS))
    methods = set()
    for index, plan in enumerate(alternatives):
        path = f'/proposals/alternatives/{index}'
        obj(plan, path, ('type', 'state', 'summary', 'advantages', 'risks'), ('reason',))
        enum(plan['type'], path + '/type', METHODS)
        enum(plan['state'], path + '/state', PLAN_STATES)
        if plan['type'] in methods:
            invalid(path=path + '/type', rule='duplicate_type')
        methods.add(plan['type'])
        for key in ('summary', 'advantages', 'risks'):
            text(plan[key], f'{path}/{key}', empty=plan['state'] != 'available')
        if plan['state'] != 'available' and 'reason' not in plan:
            invalid(path=path + '/reason', rule='missing_key')
        if 'reason' in plan:
            text(plan['reason'], path + '/reason')
    recommended = '/proposals/recommended'
    if value['outcome'] == 'repair_candidate':
        if 'recommended' not in proposals:
            invalid(path=recommended, rule='missing_key')
        if task['mode'] != '可分析':
            invalid('analysis_edits_in_diagnostic_only', path=recommended, rule='forbidden_outcome')
        if not {'code', 'clang_option'}.issubset(methods):
            invalid('analysis_missing_alternatives', path='/proposals/alternatives', rule='required_types')
        plan = proposals['recommended']
        obj(plan, recommended, ('type', 'reason', 'edits'))
        enum(plan['type'], recommended + '/type', METHODS)
        text(plan['reason'], recommended + '/reason')
        array(plan['edits'], recommended + '/edits', 100)
        if not plan['edits']:
            invalid(path=recommended + '/edits', rule='empty')
        for index, edit in enumerate(plan['edits']):
            edit_fields(edit, f'{recommended}/edits/{index}')
    elif 'recommended' in proposals:
        invalid('analysis_edits_in_diagnostic_only', path=recommended, rule='forbidden_outcome')
    if value['outcome'] == 'cross_package_handoff':
        if 'handoff' not in value:
            invalid(path='/handoff', rule='missing_key')
        handoff = value['handoff']
        obj(handoff, '/handoff', ('package', 'reason'))
        obj(handoff['package'], '/handoff/package', ('arch', 'name', 'path'))
        for key, field in handoff['package'].items():
            text(field, f'/handoff/package/{key}', 512)
        text(handoff['reason'], '/handoff/reason')
        if handoff['package'] == task['package']:
            invalid(path='/handoff/package', rule='same_package')
    elif 'handoff' in value:
        invalid(path='/handoff', rule='forbidden_outcome')
    verify_warning_options(proposals, task, raw)


def edit_fields(edit, path):
    obj(edit, path, ('path', 'old', 'new'))
    text(edit['path'], path + '/path', 512)
    text(edit['old'], path + '/old', 32768)
    text(edit['new'], path + '/new', 32768, empty=True)


def check_r08(before, after):
    intervals = SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False)
    new_lines = after.splitlines()
    changed = {i for kind, _, _, start, end in intervals.get_opcodes()
               if kind in ('insert', 'replace') for i in range(start, end)}
    conditions = []
    for index, line in enumerate(new_lines):
        clean = line.strip()
        if re.match(r'^%if(?:\s|arch\b|narch\b|os\b|nos\b)', clean):
            conditions.append(clean == CLANG_IF)
            if index in changed and 'clang' in clean.lower() and not conditions[-1]:
                invalid('analysis_r08')
        elif re.match(r'^%el(?:se|if)\b', clean) and conditions:
            conditions[-1] = False
        elif re.match(r'^%endif\b', clean) and conditions:
            conditions.pop()
        if index in changed and (BAD_OPTION.search(line) or
                                 ('-Wno-error=' in line and not any(conditions))):
            invalid('analysis_r08')


def edits_spec(plan, task, inputs):
    if plan is None:
        return None
    groups = defaultdict(list)
    path_index = {value['path']: name for name, value in task['editable_sources'].items()}
    for index, edit in enumerate(plan['edits']):
        edit_fields(edit, f'/proposals/recommended/edits/{index}')
        path = path_index.get(edit['path'])
        if not path or not task['editable_sources'][path]['editable']:
            invalid('analysis_edit_source_not_editable')
        try:
            original = inputs[path].decode('utf-8')
        except UnicodeError:
            invalid('analysis_edit_source_not_utf8')
        old, new = edit['old'], edit['new']
        start = original.find(old)
        if start < 0 or original.find(old, start + 1) >= 0 or old == new:
            invalid('analysis_edit_original_mismatch')
        groups[path].append((start, start + len(old), old, new))
    edits = []
    for path, changes in sorted(groups.items()):
        source = inputs[path].decode('utf-8')
        cursor = 0
        pieces = []
        for start, end, old, new in sorted(changes):
            if start < cursor:
                invalid('analysis_edit_overlap')
            pieces.extend((source[cursor:start], new))
            edits.append({'file': path, 'operation': 'replace', 'old': old, 'new': new})
            cursor = end
        pieces.append(source[cursor:])
        final = ''.join(pieces)
        if task['editable_sources'][path]['path'].endswith('.spec'):
            check_r08(source, final)
    return {'schema_version': 'gbs_patch_suggest/edit-spec/v1', 'edits': edits}


DEPOT_ESCAPE = re.compile(r'%(?:25|23|40|2A)', re.I)


def patch_layout(spec, task, raw):
    """Map verified task copies to paths under the recorded package root."""
    if spec is None:
        return None, {}, {}
    snapshot = json.loads(raw['snapshot-manifest.json'])
    root = snapshot.get('package_root') or escape_depot_chars(package_root(task['package']['path']))
    paths, sources, mapping = {}, {}, {}
    for edit in spec['edits']:
        name = edit['file']
        if name in paths:
            continue
        depot = task['editable_sources'][name]['path']
        if not depot.startswith(root + '/'):
            invalid('analysis_patch_path_outside_package', path='/proposals/recommended/edits', rule='outside_package')
        relative = DEPOT_ESCAPE.sub(lambda match: chr(int(match[0][1:], 16)), depot[len(root) + 1:])
        if (any(part.lower() in {'', '.', '..', '.git'} for part in relative.split('/'))
                or any(ord(c) < 32 or c == '\\' for c in relative) or relative in sources):
            invalid('analysis_patch_path_invalid', path='/proposals/recommended/edits', rule='unsafe_or_duplicate_path')
        paths[name] = relative
        sources[relative] = raw[name]
        mapping[relative] = {'depot_path': depot, 'task_copy': name}
    return {**spec, 'edits': [{**edit, 'file': paths[edit['file']]} for edit in spec['edits']]}, sources, mapping


def r28_comment(text):
    blocks = (re.findall(r'/\*.*?\*/', text, flags=re.S)
              + re.findall(r'(?m)(?:^[ \t]*(?://|#[ \t])[^\n]*\n?)+', text))
    return any('PLEASE CHECK' in block
               and re.search(r'(?:\bbefore\b|原先|原来)\s*[:：]\s*[^\s:*#/]', block, re.I)
               and re.search(r'(?:\bwhy\b|原因)\s*[:：]\s*[^\s:*#/]', block, re.I)
               for block in blocks)


def check_r28(plan, confirmed):
    if not plan or not confirmed:
        return
    if (plan['type'] != 'code' or any(re.search(r'-Wno-(?:error|[\w-]+)', e['new']) for e in plan['edits'])
            or not any(r28_comment(change['new']) for change in plan['edits'])):
        invalid('analysis_r28')


def latest_final_digest(config, store, build, package):
    from .task_package import checked_file
    for event in reversed(store.events(build, kinds=['observation_recorded', 'workflow_result'])):
        payload = event['payload']
        if (event['command'] != 'fetch.logs' and payload.get('step') != 'logs'
                or payload.get('exit_code') or not payload.get('artifact')):
            continue
        data = json.loads(checked_file(config, payload['artifact']))
        for item in data.get('logs', []):
            if item.get('key') == package and item.get('final'):
                checked_file(config, item)
                return item['sha256']
    return None


def registered_task(store, build, task_id, attempt):
    for event in reversed(store.events(build, kinds=['analysis_prepared'])):
        task = event['payload']
        if (task['task_id'], task['attempt']) == (task_id, attempt):
            return task
    raise FlowError(4, 'analysis_attempt_unregistered')


def processing_state(config, store, task):
    matching = [e['payload'] for e in store.events(task['build'], kinds=['analysis_prepared'])
                if e['payload']['package'] == task['package']]
    if matching and matching[-1]['task_input_digest'] != task['task_input_digest']:
        return '输入已过期'
    current = latest_final_digest(config, store, task['build'], task['package'])
    if current != task['final_log']['sha256']:
        return '输入已过期'
    try:
        snapshot, _ = snapshot_registration(config, store, task['build'], task['package'], current)
    except FlowError as error:
        if error.reason in {'registered_snapshot_required', 'snapshot_input_mismatch'}:
            return '输入已过期'
        raise
    if snapshot['sha256'] != task['snapshot']['sha256']:
        return '输入已过期'
    if matching and matching[-1]['attempt'] != task['attempt']:
        return '旧尝试'
    return '有效'


def record(store, kind, task, **payload):
    summary = {field: task[field] for field in (
        'build', 'package', 'task_id', 'attempt', 'task_input_digest')}
    return append_retry(store, command_context('analyze.accept'), kind, {**summary, **payload},
                        store.head(), retry=True)


def invalidated(store, task):
    return any(e['payload'].get('invalidated') is True
               and e['payload'].get('reason') not in WORKSPACE_ENVIRONMENT_ERRORS
               and (e['payload']['task_id'], e['payload']['attempt']) == (task['task_id'], task['attempt'])
               for e in store.events(task['build'], kinds=['analysis_rejected']))


def has_result(store, task):
    return any((event['payload']['task_id'], event['payload']['attempt']) ==
               (task['task_id'], task['attempt'])
               for event in store.events(task['build'], kinds=['analysis_received']))


def check_identity(build, task_id, attempt):
    if not HASH.fullmatch(build) or not HASH.fullmatch(task_id) or type(attempt) is not int or attempt < 1:
        raise FlowError(2, 'invalid_analysis_task')


def checked_result(config, store, task, result_file=None):
    if invalidated(store, task):
        invalid('analysis_attempt_invalidated')
    if processing_state(config, store, task) != '有效':
        invalid('analysis_input_expired')
    if not task.get('skill'):
        invalid('analysis_workspace_skill_unregistered')
    raw, refs = checked_task(config, task)
    result = read_result(config, task, result_file)
    validate(result, task, raw, refs)
    return raw, result


def validate_result(config, build, task_id, attempt, *, result_file=None):
    """Check registered inputs and the proposed result without appending events."""
    check_identity(build, task_id, attempt)
    with EventStore(config.data_root) as store:
        task = registered_task(store, build, task_id, attempt)
        raw, result = checked_result(config, store, task, result_file)
        spec = edits_spec(result['proposals'].get('recommended'), task, raw)
        patch_layout(spec, task, raw)
    return {'validated': True, 'task_id': task_id, 'attempt': attempt, 'outcome': result['outcome']}


def accept_result(config, build, task_id, attempt):
    check_identity(build, task_id, attempt)
    with OperationLock(config.data_root, 'round', build), EventStore(config.data_root) as store:
        task = registered_task(store, build, task_id, attempt)
        try:
            if has_result(store, task):
                invalid('analysis_result_already_received')
            raw, result = checked_result(config, store, task)
            plan = result['proposals'].get('recommended')
            workspace = shared_inventory(config, build) if shared_mode(config) else None
            decisions = store.events(build, kinds=['confirmed'])
            locations = task.get('diagnosis', {}).get('locations', [])
            decisions_by_location = {}
            for event in decisions:
                decision = event['payload']
                if (event['command'] == 'confirm-bug' and type(decision.get('real')) is bool
                        and decision.get('task_input_digest') == task['task_input_digest']
                        and decision.get('package') == task['package']):
                    for identity in decision.get('locations', []):
                        decisions_by_location[identity] = decision['real']
            confirmed = any(decisions_by_location.get(loc['location_id']) is True for loc in locations)
            pending = any(loc['tier'] == 'mandatory' and loc['location_id'] not in decisions_by_location
                          for loc in locations)
            peek = any(loc['tier'] == 'peek' for loc in locations)
            review = ('已确认真 bug' if confirmed else '待人工定性' if pending else
                      '需看一眼' if peek else None)
            check_r28(plan, confirmed)
            spec, sources, mapping = patch_layout(edits_spec(plan, task, raw), task, raw)
            output = f"rounds/{build}/analysis/{task_id}/attempt-{attempt}"
            if spec:
                checked = atomic_write(config.data_root, f'{output}/edit-spec.json', json_bytes(spec))
                folder = config.output(output)
                # The existing formatter copies source modes before editing a
                # scratch copy. Give it private writable copies of verified bytes.
                with tempfile.TemporaryDirectory(prefix='format-', dir=folder) as temporary:
                    for name, content in sources.items():
                        atomic_write(temporary, name, content)
                    run_tool(config, ROOT / 'tizen-gbs-patch-suggest/scripts/run_patch_suggest.py',
                             ['format-patch', '--src-root', temporary, '--edit-spec', checked['path'],
                              '--output', folder / 'candidate.patch', '--check'],
                             folder, 'analysis_patch_format_failed')
                atomic_write(config.data_root, f'{output}/patch-paths.json', json_bytes(mapping))
            artifact = atomic_write(config.data_root, f'{output}/received.json', json_bytes(result))
            payload = {'validated': True, 'artifact': artifact, 'outcome': result['outcome'],
                       'fixture': result['provenance']['analyst_type'] == 'fixture',
                       'review_state': review, 'confirmed_bug': confirmed,
                       'option_blocked_pending_review': bool(pending and plan and plan['type'] != 'code')}
            if workspace is not None:
                payload['workspace_inventory'] = workspace
                payload['review_flags'] = shared_review_flags(config, workspace)
            if result['outcome'] == 'cross_package_handoff':
                payload['handoff_target'] = result['handoff']['package']
            projection = {**payload, 'package': task['package'], 'task_id': task_id, 'attempt': attempt}
            if not payload['fixture']:
                payload['comparison'] = build_comparison(config, store, build, projection)
            eid = record(store, 'analysis_received', task, **payload)
            return {'task_id': task_id, 'attempt': attempt, 'outcome': result['outcome'],
                    'artifact': artifact, 'last_event_id': eid,
                    **({'workspace': workspace['summary'], 'review_flags': payload['review_flags']}
                       if workspace is not None else {})}
        except FlowError as error:
            permanent = error.reason in {'analysis_workspace_skill_changed', 'analysis_workspace_skill_unregistered', 'task_inputs_changed',
                'registered_input_digest_mismatch', 'registered_input_missing', 'task_segments_invalid',
                'task_evidence_invalid'}
            record(store, 'analysis_rejected', task, reason=error.reason, invalidated=permanent)
            raise
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            record(store, 'analysis_rejected', task, reason='analysis_receiver_invalid_input')
            raise FlowError(4, 'analysis_receiver_invalid_input') from None
