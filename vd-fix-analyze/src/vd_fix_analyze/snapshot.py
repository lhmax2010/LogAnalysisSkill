"""Deterministic source snapshots and provenance; never modifies a P4 workspace."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import posixpath
import re
import subprocess
import sys
from urllib.parse import urlsplit
from vd_cosmos_core.build_inputs import package_root, package_key
from vd_cosmos_core.errors import FlowError
from vd_cosmos_core.dates import parse_datetime
from vd_cosmos_core.p4 import depot_path
from .source_check import diagnostics, compare_source, clang_display, normalized_lines
from vd_cosmos_core.files import atomic_write, digest, json_bytes

RELIABLE = {'版本确定（报告行）', '版本确定（base 清单）', '原样叠加', '已合并'}

def classify_path(path, name, log=''):
    if not path.startswith('/'):
        return {'kind': '无法定位（相对路径）', 'relative': None}
    if '\0' in path or '..' in path.split('/'):
        return {'kind': '外部路径', 'relative': None}
    buildroot = re.search(r'/BUILDROOT/([^/]+)/(.+)$', path)
    if buildroot:
        own = set(re.findall(r'(?:RPM_BUILD_ROOT=|\+ cd\s+)[\x22\x27]?([^\s\x22\x27]*/BUILDROOT/[^/\s\x22\x27]+)', log))
        root = path[:path.index('/BUILDROOT/')] + '/BUILDROOT/' + buildroot[1]
        inferred = not own
        belongs = root in own if own else buildroot[1].casefold().startswith(name.casefold())
        return {'kind': '本包已安装文件' if belongs else '外部依赖', 'relative': buildroot[2] if belongs else None, 'inferred': inferred}
    match = re.search(r'/rpmbuild/BUILD/[^/]+/(.+)$', path)
    if match and not match[1].startswith('/'):
        return {'kind': '源码', 'relative': match[1]}
    return {'kind': '外部依赖', 'relative': None}


def generated(relative):
    return bool(re.search(r'(^|/)(?:build|_build|obj-[^/]+)(/|$)', relative) or
                re.fullmatch(r'config\.h|.+\.pb\.h|moc_.+|.+\.tab\.[ch]', posixpath.basename(relative)))


def locate(classification, root, inventory):
    relative = classification.get('relative')
    if relative is None:
        return None, classification['kind']
    target = root + '/' + depot_path('//' + relative)[2:]
    if classification['kind'] == '源码' and target in inventory:
        return target, '直接定位'
    if classification['kind'] == '源码' and generated(relative):
        return None, '生成文件'
    parts = depot_path('//' + relative)[2:].split('/')
    if len(parts) < 3:
        return None, '无法定位'
    suffix = '/' + '/'.join(parts[-3:])
    candidates = [p for p in inventory if p.startswith(root + '/') and p.endswith(suffix)]
    return (candidates[0], '回退候选') if len(candidates) == 1 else (None, '无法定位')


def merge(config, folder, current, ancestor, shelf):
    inputs = [atomic_write(config.data_root, folder + '/' + n, v) for n, v in
              [('current', current), ('ancestor', ancestor), ('shelved', shelf)]]
    try:
        process = subprocess.run(['git', 'merge-file', '-p', '--', *[i['path'] for i in inputs]],
            cwd=config.data_root, capture_output=True, timeout=config.raw['snapshot']['merge_timeout_s'])
    except (OSError, subprocess.TimeoutExpired):
        return {'kind': '工具错误', 'content': None, 'inputs': inputs}
    code = process.returncode
    return {'kind': '无冲突' if code == 0 else '内容冲突' if 1 <= code <= 127 else '工具错误',
            'content': process.stdout if code == 0 else None, 'returncode': code, 'inputs': inputs}


def after_start(update, start, server_date):
    match = re.search(r'([+-][0-9]{4})', server_date)
    if not match:
        raise FlowError(5, 'p4_server_timezone_missing')
    tz = datetime.strptime(match[1], '%z').tzinfo
    def date(value):
        if str(value).isdigit():
            return datetime.fromtimestamp(int(value), tz)
        value = value.replace('/', '-')
        stamp = parse_datetime(value)
        return stamp.replace(tzinfo=tz) if stamp.tzinfo is None else stamp
    return date(update) >= date(start).replace(second=0, microsecond=0)


def notice(build_id, name, path, scl, base_rev, current_rev, result):
    return f'[shelve 已自动合并] 构建 {build_id} 包 {name} 文件 {path}：shelve {scl} 基于 #{base_rev}，本轮为 #{current_rev}，结果：{result}'


def archive_sources(adapter, inventory, root, revision, limit):
    archives = {p for p in inventory if posixpath.dirname(p) == root and re.search(r'\.(?:tar\.[^/]+|tgz|zip)$', p)}
    if not archives:
        return []
    matched = set()
    for path in inventory:
        if not path.endswith('.spec'):
            continue
        size = adapter.file_size(path, revision, encoded=True)
        if size is None or size > limit:
            continue
        spec = adapter.print_file(path, revision, encoded=True).decode('utf-8', errors='replace')
        macros = {m[1].lower(): m[2].strip() for m in re.finditer(r'(?im)^(Name|Version):\s*(.+)$', spec)}
        for match in re.finditer(r'(?im)^Source[0-9]*:\s*(.+)$', spec):
            source = match[1].strip()
            for name, value in macros.items():
                source = source.replace('%{' + name + '}', value)
            if '%{' in source:
                matched.update(archives)
            elif root + '/' + posixpath.basename(urlsplit(source).path) in archives:
                matched.add(root + '/' + posixpath.basename(urlsplit(source).path))
    return sorted(matched)


def snapshot(config, adapter, package, headers, log, folder, *, build_id, lists=None, input_confirmations=(), log_metadata=None, notice_seen=()):
    adapter.login_status()
    info = adapter.info()
    started = datetime.now(timezone.utc)
    row_root = package_root(package['key']['path'])
    shelved, scl = package['shelve'], str(package['cl'])
    key = package_key(row_root, config.raw['cosmos']['branch_markers'])
    from vd_cosmos_core.build_inputs import for_arch
    lists = for_arch(lists, package['key']['arch'])
    base = lists.get('base', {}).get(key) if lists else None
    root = base['root'] if shelved and base else row_root
    revision = '@' + (base['cl'] if shelved and base else scl)
    if shelved and not base:
        points = [scl, *(log_metadata or {}).get('known_sync_cls', [])]
        if not all(str(point).isdigit() for point in points):
            raise FlowError(4, 'invalid_known_sync_cl')
        revision = '@' + str(min(int(point) for point in points))
    inventory = {r['depotFile']: r for r in adapter.list_files(root, revision)}
    desc = adapter.describe(scl) if shelved else None
    change = adapter.change(scl) if desc and not desc['historical_missing'] else None
    history_lost = bool(desc and desc['historical_missing'])
    if change and change['category'] == 'ok' and desc['digest'] not in input_confirmations:
        history_lost |= after_start(change['records'][0]['shelveUpdate'], headers['start_time'], info['serverDate'])
    row_root, root = depot_path(row_root), depot_path(root)
    own = {f['depotFile']: f for f in (desc or {}).get('files', []) if f['depotFile'].startswith(row_root + '/')}
    foreign = [f['depotFile'] for f in (desc or {}).get('files', []) if f['depotFile'] not in own]
    cross = shelved and base and row_root != root
    affected = {root + p[len(row_root):]: f for p, f in own.items()}
    candidates = diagnostics(log, config.raw['analyzer'], include_context=True)
    if not candidates:
        adapter.login_status(require_minimum=False)
        return {'mode': '仅诊断', 'reason': '未取得错误位置', 'package': package['key'],
                'files': [], 'notices': [], 'task_notice_interface': [], 'locations': [],
                'known_effect': '读取 shelve 会更新 shelveAccess'}
    available = set(inventory) | set(affected)
    selected, locations = [], []
    log_text = '\n'.join(normalized_lines(log, config.raw['analyzer']['log_line_prefix_regex']))
    tab_matches = re.findall(r'-ftabstop=([0-9]+)', log_text)
    tabstop = int(tab_matches[-1]) if tab_matches and int(tab_matches[-1]) > 0 else config.raw['analyzer']['clang_tabstop']
    for diagnostic in candidates:
        classification = classify_path(diagnostic['path'], package['key']['name'], log_text)
        path, location = locate(classification, root, available)
        if diagnostic.get('expansion_context') and (classification['kind'] != '源码' or location != '直接定位'):
            continue
        locations.append({'diagnostic': diagnostic, 'classification': classification, 'depotFile': path, 'location': location})
        if path and path not in selected and len(selected) < config.raw['analyzer']['snapshot_max_files']:
            selected.append(path)
    scripts = {'CMakeLists.txt', 'Makefile', 'meson.build', 'configure.ac'}
    for path in sorted(inventory):
        if path.endswith('.spec') or (posixpath.dirname(path) == root and posixpath.basename(path) in scripts):
            if path not in selected:
                selected.append(path)
    result, notices, total = [], [], 0
    contents = {}
    primary = locations[0]['depotFile']
    diagnostic_only = primary is None
    if primary is None and locations[0]['classification']['kind'] == '源码':
        archives = archive_sources(adapter, inventory, root, revision, config.raw['analyzer']['snapshot_max_file_bytes'])
        if archives:
            locations[0]['location'] = '源码在压缩包内'
    for index, path in enumerate(selected):
        record = inventory.get(path)
        file = affected.get(path)
        entry = {'depotFile': path, 'rev': record.get('rev') if record else None,
                 'type': (record or file or {}).get('type'), 'snapshot_provenance': '版本确定（报告行）',
                 'diagnostic_line_match': '未核对', 'content': None}
        content, merged, merge_inputs = None, False, []
        if record and record['action'] in {'purge', 'archive'}:
            entry.update(snapshot_provenance='历史输入不可还原', unavailable_reason=record['action'], edits_eligible=False)
            result.append(entry)
            diagnostic_only |= path == primary
            continue
        estimates = [adapter.file_size(path, revision, encoded=True)] if record else []
        if file and file.get('fileSize') is not None:
            estimates.append(int(file['fileSize']))
        if any(size is not None and size > config.raw['analyzer']['snapshot_max_file_bytes'] for size in estimates):
            entry.update(unavailable_reason='超过大小上限', snapshot_provenance='尚未取得内容', edits_eligible=False)
            result.append(entry)
            diagnostic_only |= path == primary
            continue
        provenance = '版本确定（base 清单）' if shelved else '版本确定（报告行）'
        if shelved and base and not file:
            entry['basis'] = 'vd_practice'
            entry['basis_scope'] = {k: headers.get(k) for k in ('profile', 'build_conf')}
            upper = (log_metadata or {}).get('Last-Modified')
            if upper and record:
                try:
                    end = parsedate_to_datetime(upper) if ',' in upper else parse_datetime(upper)
                    offset = re.search(r'[+-][0-9]{4}', info['serverDate'])
                    if not offset:
                        raise FlowError(5, 'p4_server_timezone_missing')
                    server_tz = datetime.strptime(offset[0], '%z').tzinfo
                    end = end.replace(tzinfo=server_tz) if end.tzinfo is None else end.astimezone(server_tz)
                    version = '@' + (end + timedelta(seconds=config.raw['snapshot']['clock_margin_s'])).strftime('%Y/%m/%d:%H:%M:%S')
                    later = adapter.files(path, version, encoded=True)
                    entry['basis_versions'] = [record['rev'], later['records'][0].get('rev') if later['category'] == 'ok' else None]
                    if later['category'] == 'ok' and later['records'][0]['rev'] == record['rev']:
                        entry['basis'] = 'list_cl_equals_build_time'
                except (ValueError, TypeError):
                    entry['basis_note'] = '日志时间无法解析，未证明版本相同'
            if entry['basis'] == 'vd_practice':
                entry['basis_note'] = '依据 VD 线做法'
        if shelved and not base:
            metadata = log_metadata or {}
            upper = metadata.get('Last-Modified') or metadata.get('first_failure_observed_at')
            if upper:
                try:
                    end = parsedate_to_datetime(upper) if ',' in upper else parse_datetime(upper)
                    offset = re.search(r'[+-][0-9]{4}', info['serverDate'])
                    if not offset:
                        raise FlowError(5, 'p4_server_timezone_missing')
                    server_tz = datetime.strptime(offset[0], '%z').tzinfo
                    end = end.replace(tzinfo=server_tz) if end.tzinfo is None else end.astimezone(server_tz)
                    end += timedelta(seconds=config.raw['snapshot']['clock_margin_s'])
                    version = '@' + end.strftime('%Y/%m/%d:%H:%M:%S')
                    latter = adapter.files(path, version, encoded=True)
                    same = latter['category'] == 'ok' and record and latter['records'][0]['rev'] == record['rev']
                    provenance = '区间内一致' if same else '版本不确定'
                    entry['candidate_interval'] = [revision, version]
                    entry['candidate_revisions'] = [record.get('rev') if record else None,
                        latter['records'][0].get('rev') if latter['category'] == 'ok' else None]
                except (ValueError, TypeError):
                    provenance = '版本不确定'
            else:
                provenance = '版本不确定'
        if history_lost:
            provenance = '历史输入不可还原'
        if file:
            if history_lost:
                provenance = '历史输入不可还原'
            elif cross:
                provenance = '跨分支 shelve，来源无法核实'
            elif not base:
                provenance = 'shelve 基础版本无法比对'
            else:
                action = file['action']
                current_rev = int(record['rev']) if record else None
                base_rev = int(file['rev'])
                equal = current_rev == base_rev
                if action in {'add', 'move/add'}:
                    equal = record is None
                if action.startswith('move/'):
                    partner = file.get('movedFile')
                    other = own.get(partner)
                    old = file if action == 'move/delete' else other
                    new = file if action == 'move/add' else other
                    equal = bool(old and new and old['action'] == 'move/delete' and new['action'] == 'move/add'
                        and old['depotFile'] in inventory and int(inventory[old['depotFile']]['rev']) == int(old['rev'])
                        and new['depotFile'] not in inventory)
                if equal:
                    provenance = '原样叠加'
                    if action in {'delete', 'move/delete'}:
                        entry['deleted'] = True
                    else:
                        raw = adapter.print_file(file['depotFile'], '@=' + scl, encoded=True)
                        if hashlib.md5(raw).hexdigest().casefold() != file['digest'].casefold():
                            raise FlowError(5, 'shelve_print_digest_mismatch')
                        content = adapter.print_file(file['depotFile'], '@=' + scl, keywords=True, encoded=True)
                elif action == 'edit' and current_rev is not None and base_rev < current_rev and file['type'].split('+')[0] in {'text', 'unicode', 'utf8', 'utf16'}:
                    current = adapter.print_file(path, revision, encoded=True)
                    ancestor_size = adapter.file_size(path, '#' + str(base_rev), encoded=True)
                    if ancestor_size is None or ancestor_size > config.raw['analyzer']['snapshot_max_file_bytes']:
                        raise FlowError(5, 'merge_input_size_limit')
                    ancestor = adapter.print_file(path, '#' + str(base_rev), encoded=True)
                    raw = adapter.print_file(file['depotFile'], '@=' + scl, encoded=True)
                    if hashlib.md5(raw).hexdigest().casefold() != file['digest'].casefold():
                        raise FlowError(5, 'shelve_print_digest_mismatch')
                    if any(len(v) > config.raw['analyzer']['snapshot_max_file_bytes'] for v in (current, ancestor, raw)):
                        raise FlowError(5, 'merge_input_size_limit')
                    combined = merge(config, folder + '/merge-' + str(index), current, ancestor, raw)
                    merge_inputs = combined['inputs']
                    content, merged = combined['content'], combined['kind'] == '无冲突'
                    provenance = '已合并' if merged else '合并失败'
                    entry.update(merge_returncode=combined.get('returncode'), merge_result=combined['kind'], keywords='关键字未展开', merge_inputs=merge_inputs)
                else:
                    provenance = 'shelve 基础版本超前' if action == 'edit' and current_rev is not None and base_rev > current_rev else '合并失败'
        if content is None and record and not entry.get('deleted') and not entry.get('unavailable_reason'):
            content = adapter.print_file(path, revision, keywords=True, encoded=True)
        entry['snapshot_provenance'] = provenance
        if file and provenance != '原样叠加':
            outcome = entry.get('merge_result', provenance)
            code = entry.get('merge_returncode')
            if code is not None and 1 <= code <= 127:
                outcome = f'内容冲突：冲突 {code} 处' + ('（达到计数上限）' if code == 127 else '')
            message = notice(build_id, package['key']['name'], path, scl, file['rev'], entry['rev'], outcome)
            identity = digest(json_bytes({'build': build_id, 'package': package['key'], 'path': path,
                'inputs': [i['sha256'] for i in merge_inputs] or [desc.get('digest'), digest(content or b'')]}))
            notices.append({'reason': 'snapshot_notice', 'basis_version': identity, 'hint': True, 'message': message})
            if identity not in notice_seen:
                print(message, file=sys.stderr)
        if content is not None:
            entry['sha256'] = digest(content)
            entry['size'] = len(content)
            if entry['type'] and entry['type'].split('+')[0] == 'symlink':
                entry['symlink_target'] = content.decode('utf-8', errors='replace')
                entry['unavailable_reason'] = 'symlink 仅记目标'
            elif len(content) > config.raw['analyzer']['snapshot_max_file_bytes'] or total+len(content) > config.raw['analyzer']['snapshot_max_total_bytes']:
                entry['unavailable_reason'] = '超过大小上限'
            else:
                entry['content'] = atomic_write(config.data_root, folder + '/files/' + str(index), content)
                total += len(content)
                contents[path] = (content, merged)
        if path == primary and (not entry['content'] or provenance not in RELIABLE):
            diagnostic_only = True
        entry['edits_eligible'] = bool(entry['content'] and provenance in RELIABLE)
        result.append(entry)
    candidate_contents = contents
    for location in locations:
        diagnostic = location['diagnostic']
        diagnostic['canonical_path'] = location['depotFile'] or diagnostic['path']
        normalized = []
        for candidate in diagnostic['candidate_paths']:
            candidate_path, _ = locate(classify_path(candidate, package['key']['name'], log_text), root, available)
            normalized.append(candidate_path or candidate)
        diagnostic['candidate_paths'] = sorted(set(normalized))
    for entry in result:
        path = entry['depotFile']
        if path not in contents:
            continue
        content, merged = contents[path]
        matches, context_matches = [], []
        for location in locations:
            if location['depotFile'] != path:
                continue
            verdict = compare_source(content, location['diagnostic'], merged=merged, tabstop=tabstop,
                candidates=candidate_contents, max_candidates=config.raw['analyzer']['ambiguity_candidates_max'])
            location['diagnostic_line_match'] = verdict
            destination = context_matches if location['diagnostic'].get('expansion_context') else matches
            destination.append(verdict)
        entry['diagnostic_line_match'] = next((v for v in ('不一致', '无法核对', '源码行一致')
                                               if v in matches + context_matches), '未核对')
        if context_matches and not all(v == '源码行一致' for v in context_matches):
            entry['edits_eligible'] = False
        if {'不一致', '无法核对'}.intersection(matches):
            entry['edits_eligible'] = False
            diagnostic_only = True
        if entry.get('basis') == 'vd_practice' and entry['diagnostic_line_match'] == '不一致':
            entry['basis_review'] = '待复核'
            notices.append({'reason': 'vd_practice_review_required', 'basis_version': entry['sha256'],
                            'package': package['key'], 'depotFile': path, 'scope': entry['basis_scope']})
    if shelved and adapter.describe(scl) != desc:
        raise FlowError(5, 'shelve_changed_during_snapshot')
    remaining = adapter.login_status(require_minimum=False)
    if remaining < 2 * (datetime.now(timezone.utc)-started).total_seconds():
        notices.append({'reason': 'p4_ticket_low_after_snapshot', 'basis_version': digest(json_bytes(package)), 'hint': True})
    return {'mode': '仅诊断' if diagnostic_only else '可分析', 'files': result, 'locations': locations,
            'package': package['key'], 'package_root': root, 'notices': notices, 'cross_package_files': foreign,
            'shelve_digest': (desc or {}).get('digest'), 'cross_branch': bool(cross), 'historical_input_unrecoverable': history_lost,
            'task_notice_interface': notices, 'round_report_rows': [n.get('message') for n in notices],
            'known_effect': '读取 shelve 会更新 shelveAccess', 'p4_audit': adapter.audit}
