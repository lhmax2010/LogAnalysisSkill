"""Whitelisted, immutable build-variable inputs. Full HTML never reaches disk."""
import re
from urllib.parse import urlsplit, urlunsplit
from .defaults import VARIABLES
from .errors import FlowError
from .export import check_content
from .files import atomic_write, digest, json_bytes, load_json
from .observation import detail_state
from .report import normalize
from .variable_pages import parse as parse_variables, remember
from .versions import build_key


def escape_depot_chars(path):
    return path.translate(str.maketrans({'@': '%40', '#': '%23', '%': '%25', '*': '%2A'}))


def package_root(path):
    path = path.strip()
    if path.endswith('/...'):
        path = path[:-4]
    if not path.startswith('//') or any(x in {'.', '..'} for x in path[2:].split('/')) or '...' in path:
        raise FlowError(4, 'invalid_package_root')
    return path.rstrip('/')


def validate_root(root, minimum):
    if (not root.startswith('//') or len([p for p in root[2:].split('/') if p]) < minimum
            or any(x in root for x in ('...', '*', '%%', '@', '#', '\0', '\r', '\n'))
            or any(p in {'.', '..'} for p in root[2:].split('/'))):
        raise FlowError(4, 'invalid_package_root')
    return root


def package_key(path, markers):
    return '/' + '/'.join(p for p in package_root(path).split('/') if p and p not in markers)


def parse_list(text, markers, *, shelved=False):
    entries = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        match = re.fullmatch(r'(//.+)@' + ('=?' if shelved else '') + r'([0-9]+)', line)
        if not match:
            raise mismatch('invalid_line', line_number=number)
        path, cl = match.groups()
        key = package_key(path, markers)
        if key in entries:
            raise mismatch('duplicate_package_key', package_key=key, line_number=number)
        entries[key] = {'package_key': key, 'path': path, 'root': package_root(path),
                        'cl': cl, 'shelve': shelved, 'line_number': number, 'raw': line,
                        'notation': '@=' if '@=' in line else '@'}
    if not entries and not shelved:
        raise mismatch('empty_base_list')
    return entries


def mismatch(kind, **details):
    return FlowError(4, 'build_inputs_report_mismatch', todo={'reason': 'build_inputs_report_mismatch',
        'message': '构建输入与报告不符', 'difference': kind, **details})


def compare_lists(base_text, shelve_text, reports, markers, *, arch_base_text=None, implicit_packages=None):
    base = parse_list(base_text, markers)
    bases = {arch: parse_list(text, markers) for arch, text in (arch_base_text or {}).items()}
    shelves = parse_list(shelve_text, markers, shelved=True) if shelve_text is not None else None
    rows, expected, implicit_rows, used_base = {}, {}, [], set()
    for arch, report in reports.items():
        arch_base = bases.get(arch, base)
        allowed = set((implicit_packages or {}).get(arch, []))
        seen, absent = set(), []
        for row in report.get('input_rows', []):
            key = package_key(row['path'], markers)
            path, cl, shelve = row['path'], str(row['cl']), bool(row['shelve'])
            value = (path, cl, shelve)
            identity = (arch if arch in bases else None, key)
            if key in seen or (identity in rows and rows[identity] != value):
                raise mismatch('report_duplicate_or_ambiguous', arch=arch, package_key=key)
            seen.add(key)
            rows[identity] = value
            if key not in arch_base:
                if key in allowed and not shelve:
                    implicit_rows.append({'package_key': key, 'path': path, 'cl': cl, 'arch': arch})
                else:
                    absent.append(key)
                continue
            if arch not in bases:
                used_base.add(key)
            if not shelve and (arch_base[key]['path'], arch_base[key]['cl']) != (path, cl):
                raise mismatch('non_shelve_row_differs', arch=arch, package_key=key)
            if shelve:
                expected.setdefault((key, path, cl), arch)
        if absent:
            raise mismatch('missing_base_package', arch=arch, package_key=absent[0], missing=absent[:20])
    if not rows:
        raise mismatch('report_inputs_missing')
    if shelves is not None:
        actual = {(key, e['path'], e['cl']) for key, e in shelves.items()}
        missing, extra = sorted(expected.keys() - actual), sorted(actual - expected.keys())
        if missing or extra:
            first = (missing or extra)[0]
            raise mismatch('shelve_list_differs', package_key=first[0], arch=expected.get(first),
                           missing=missing[:20], extra=extra[:20])
    return {'base': base, 'shelve': shelves, 'extra_base_packages': sorted(set(base)-used_base),
            'implicit_rows': implicit_rows, 'shelve_list_verified': shelves is not None,
            'note': '逐项核对通过' if shelves is not None else '人工绑定 base、未取得原始 shelve 清单'}


def variable_names(config):
    return set(VARIABLES)|{prefix+'_'+arch for arch in config.raw['cosmos']['archs'] for prefix in ('PACKAGE_LIST','SHELVE_LIST')}


def compare_arch_lists(values,reports,markers, *, implicit_packages=None):
    total=parse_list(values['PACKAGE_LIST'],markers)
    architecture={};union=set()
    for arch,report in reports.items():
        base_name='PACKAGE_LIST_'+arch;shelve_name='SHELVE_LIST_'+arch;fallback=[]
        if base_name not in values:base_name='PACKAGE_LIST';fallback.append('PACKAGE_LIST')
        if shelve_name not in values:shelve_name='SHELVE_LIST';fallback.append('SHELVE_LIST')
        shelf_text=values.get(shelve_name)
        if shelve_name=='SHELVE_LIST' and shelf_text is not None:
            # The total fallback may include rows for other architectures.
            keys={package_key(row['path'],markers) for row in report.get('input_rows',[])}
            shelf_text='\n'.join(e['raw'] for k,e in parse_list(shelf_text,markers,shelved=True).items() if k in keys)
        compared=compare_lists(values[base_name],shelf_text,{arch:report},markers, implicit_packages=implicit_packages)
        union.update((key,entry['path'],entry['cl']) for key,entry in compared['base'].items())
        architecture[arch]={**compared,'base_variable':base_name,'shelve_variable':shelve_name,
            'fallback':fallback,'fallback_note':'回退到总清单' if fallback else None}
    if any('SHELVE_LIST' in v['fallback'] for v in architecture.values()) and values.get('SHELVE_LIST') is not None:
        known={package_key(row['path'],markers) for report in reports.values() for row in report.get('input_rows',[])}
        extra=set(parse_list(values['SHELVE_LIST'],markers,shelved=True))-known
        if extra:raise mismatch('shelve_list_differs',extra=sorted(extra))
    missing=sorted((key,entry['path'],entry['cl']) for key,entry in total.items() if (key,entry['path'],entry['cl']) not in union)
    if missing:raise mismatch('total_package_not_in_arch_lists',missing=missing)
    # Total lists remain immutable submitted inputs, not merged architecture lists.
    return {'base':total,'shelve':parse_list(values['SHELVE_LIST'],markers,shelved=True) if values.get('SHELVE_LIST') is not None else None,
            'architectures':architecture,'extra_base_packages':sorted(set(total)-{package_key(row['path'],markers) for report in reports.values() for row in report.get('input_rows',[])}),
            'shelve_list_verified':all(v['shelve_list_verified'] for v in architecture.values()),
            'note':'按架构清单逐项核对通过'}


def for_arch(lists,arch):
    if lists is None:return None
    if 'architectures' not in lists:return lists  # Historical manually-bound manifests.
    if arch not in lists['architectures']:raise mismatch('architecture_list_missing',arch=arch)
    return {**lists,**lists['architectures'][arch]}


def sanitize_repositories(value):
    changed = False
    def strip(match):
        nonlocal changed
        parsed = urlsplit(match[0])
        if parsed.username is None and parsed.password is None:
            return match[0]
        changed = True
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit('@', 1)[-1], parsed.path, parsed.query, parsed.fragment))
    return re.sub(r'[A-Za-z][A-Za-z0-9+.-]*://[^\s]+', strip, value), changed


def variables(data, config, build_id, page_url):
    source = config.raw['cosmos'].get('status_source')
    strong = bool(source and detail_state(data, source, build_id, page_url).get('identity') == 'strong')
    if not strong and source and urlsplit(page_url).netloc == config.raw['cosmos']['bm_host']:
        # The strict B1 relation parser excludes only the registered Hub Link;
        # all other foreign build links still fail the self-identity check.
        from .bm_pages import detail
        try:
            relation = detail(data, config, str(build_id), summary_required=False)
            strong = bool(relation['hub_id'] and relation['config_id'] == config.raw['cosmos']['bm_config_id'])
        except FlowError:
            pass
    if not strong:
        raise FlowError(5, 'variables_identity_mismatch', todo={'reason': 'bind_base_list_required'})
    values = {name: entry['value'] for name, entry in parse_variables(data, variable_names(config)).items()}
    if not set(VARIABLES) <= set(values):
        raise FlowError(5, 'variables_missing', todo={'reason': 'bind_base_list_required'})
    stripped = []
    for name in ('BASE_REPOS', 'PRODUCT_REPOS'):
        values[name], changed = sanitize_repositories(values[name])
        if changed:
            stripped.append(name)
    for name, value in values.items():
        if not check_content(value.encode(), config)['allowed']:
            raise FlowError(4, 'build_input_credential_blocked', todo={'reason': 'build_input_credential_blocked'})
    remember(config, build_id, page_url, values, variable_names(config))
    return values, {'credentials_removed': stripped, 'note': '已去除凭据' if stripped else None}


def freeze(config, key, values, reports, *, source, note=None):
    markers = config.raw['cosmos']['branch_markers']
    for text in values.values():
        if text is not None and not check_content(text.encode(), config)['allowed']:
            raise FlowError(4, 'build_input_credential_blocked')
    compared = compare_arch_lists(values, reports, markers, implicit_packages=config.raw['cosmos'].get('implicit_packages'))
    for entries in [compared['base'], compared['shelve'] or {}, *[v[k] or {} for v in compared['architectures'].values() for k in ('base','shelve')]]:
        for entry in entries.values():
            try:
                validate_root(entry['root'], config.raw['p4']['min_root_depth'])
            except FlowError:
                raise mismatch('invalid_package_root', line_number=entry['line_number']) from None
    folder = 'rounds/' + key + '/inputs/build-lists'
    identity = {k: digest(v.encode()) for k, v in values.items() if v is not None}
    destination = config.output(folder + '/manifest.json')
    if destination.exists():
        previous = load_json(destination)
        if previous['digests'] != identity:
            raise FlowError(4, 'immutable_build_inputs_changed', todo={'reason': 'immutable_build_inputs_changed'})
        for name, artifact in previous['files'].items():
            path = config.output(artifact['path'])
            if not path.is_file() or digest(path.read_bytes()) != artifact['sha256']:
                raise FlowError(4, 'immutable_input_digest_mismatch')
        return previous
    files = {name: atomic_write(config.data_root, folder + '/' + name + '.txt', value.encode())
             for name, value in values.items() if value is not None}
    result = {'source': source, 'digests': identity, 'files': files, **compared, 'security': note or {}}
    atomic_write(config.data_root, destination, json_bytes(result))
    return result


def fetch_build_inputs(reader):
    observed = reader.observe(reader.build_ref)
    if observed.get('observation_failed') or observed.get('header_consistency') == '不一致':
        raise mismatch('reports_not_available')
    config, build_id = reader.config, reader.build_ref.run_id
    template = config.raw['cosmos'].get('variables_url_template')
    if not template:
        raise FlowError(6, 'variables_url_required')
    url = template.format(build_id=build_id)
    if urlsplit(url).scheme != 'https':
        raise FlowError(4, 'variables_https_required')
    if hasattr(reader, 'manifest'):
        path = reader.manifest.get('variables_page')
        if not path:
            raise FlowError(5, 'fixture_variables_missing')
        from .files import confined
        body = confined(reader.base, path).read_bytes()
    else:
        response = reader.transport.get(url, config.raw['fetch']['max_page_bytes'])
        if response['status'] != 200:
            raise FlowError(5, 'variables_fetch_failed')
        body = response['body']
    values, note = variables(body, config, build_id, url)
    for field, name in [('base', 'BASE_REPOS'), ('product', 'PRODUCT_REPOS'), ('build_conf', 'BUILD_CONF')]:
        if any(normalize(r.get('headers', {}).get(field, '')) != normalize(values[name]) for r in observed['reports'].values()):
            raise mismatch('header_variable_differs', field=field)
    return freeze(config, build_key(reader), values, observed['reports'], source='variables_page', note=note)
