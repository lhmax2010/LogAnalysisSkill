"""Regression tests for live-analysis follow-up, using synthetic task data."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import test_batch3a1 as fixtures
from test_batch3a2_package import BUILD, KEY, PackageFixture
from test_batch3a2_result import result_fixture
from test_batch3a28 import option_plan
from vd_cosmos_core.analysis_result import accept_result, patch_layout, validate
from vd_cosmos_core.errors import FlowError
from vd_cosmos_core.files import json_bytes
from vd_cosmos_core.state import EventStore
from vd_cosmos_core.task_package import checked_task
from vd_fix_analyze.snapshot import snapshot


class SchemaTests(PackageFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.task = self.prepare()
        self.inputs, self.ids = checked_task(self.config, self.task)
        self.result = result_fixture(self.task)

    def check(self):
        validate(self.result, self.task, self.inputs, self.ids)

    def test_schema_error_paths_limits_and_duplicate_type(self):
        alternatives = [option_plan('clang_option', 'Option idea.')] * 2
        self.result['proposals']['alternatives'] = alternatives
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details,
                         {'path': '/proposals/alternatives/1/type', 'rule': 'duplicate_type'})
        alternatives.extend(alternatives)
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details, {'path': '/proposals/alternatives', 'rule': 'too_many:3'})
        alternatives.clear()
        self.result['proposals']['root_cause'] = 'unexpected data ' * 200
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details, {'path': '/proposals/root_cause', 'rule': 'too_long:2048'})

    def test_invalid_values_are_not_reflected(self):
        unknown = 'fixture label ' * 10
        self.result['provenance'][unknown] = unknown
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details, {'path': '/provenance', 'rule': 'unexpected_key'})
        self.assertNotIn(unknown, str(caught.exception.as_dict()))
        del self.result['provenance'][unknown]
        del self.result['provenance']['model']
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details, {'path': '/provenance/model', 'rule': 'missing_key'})
        self.result['outcome'] = []
        with self.assertRaises(FlowError) as caught:
            self.check()
        self.assertEqual(caught.exception.details, {'path': '/outcome', 'rule': 'bad_enum'})

    def test_provenance_placeholders_refused_and_unknown_valid(self):
        for key in ('model', 'analyst_version'):
            for placeholder in ('<MODEL>', 'TODO', '${VERSION}'):
                with self.subTest(key=key, placeholder=placeholder):
                    self.result['provenance'][key] = placeholder
                    with self.assertRaisesRegex(FlowError, 'analysis_provenance_placeholder') as caught:
                        self.check()
                    self.assertEqual(caught.exception.details, {'path': '/provenance/' + key, 'rule': 'placeholder'})
            self.result['provenance'][key] = 'unknown'
            self.check()

    def test_generic_warning_prose_and_named_flags(self):
        self.inputs['build.log'] = b'fixture.cc:2:1: error: example [-Werror,-Wnontrivial-memcall]\n'
        alternative = option_plan('clang_option', '不允许在各包加 -Wno-error= 类绕过')
        self.result['proposals']['alternatives'] = [alternative]
        self.check()
        alternative['summary'] += ' -Werror -Wno-error -Werror= -Wall -Wextra -Wno-everything'
        self.check()
        alternative['summary'] = 'Use -Wno-error=non-trivial-memcall'
        with self.assertRaisesRegex(FlowError, 'analysis_option_flag_unknown'):
            self.check()
        alternative['summary'] = 'Use -Wno-error=nontrivial-memcall'
        self.check()

    def test_cli_validates_scratch_copy_with_useful_details_without_journaling(self):
        result = self.result
        result['proposals']['alternatives'] = [option_plan('clang_option', 'Fixture.')] * 2
        live = self.root / self.task['directory'] / 'outputs/result.json'
        live.write_bytes(json_bytes(self.result | {'proposals': self.result['proposals'] | {'alternatives': []}}))
        before = live.read_bytes()
        script = Path(__file__).resolve().parents[2] / 'vd-fix-analyze/scripts/run.py'
        with EventStore(self.root) as store, tempfile.TemporaryDirectory() as directory:
            head = store.head()
            broken = Path(directory) / 'broken.json'
            broken.write_bytes(json_bytes(result))
            command = [sys.executable, str(script), 'validate-result', '--config', str(self.root / 'config.json'),
                       '--round', BUILD, '--task', self.task['task_id'], '--attempt', str(self.task['attempt'])]
            outcome = subprocess.run([*command, '--result-file', str(broken)], capture_output=True, text=True)
            self.assertEqual(outcome.returncode, 4, outcome.stderr)
            self.assertEqual(json.loads(outcome.stdout)['details'],
                             {'path': '/proposals/alternatives/1/type', 'rule': 'duplicate_type'})
            outcome = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(outcome.returncode, 0, outcome.stdout)
            command[2] = 'accept'
            outcome = subprocess.run([*command, '--result-file', str(broken)], capture_output=True, text=True)
            self.assertEqual(outcome.returncode, 2)
            self.assertEqual(store.head(), head)
        self.assertEqual(live.read_bytes(), before)
        live.write_bytes(json_bytes(result))
        with self.assertRaises(FlowError) as caught:
            accept_result(self.config, BUILD, self.task['task_id'], self.task['attempt'])
        self.assertEqual(caught.exception.details, {'path': '/proposals/alternatives/1/type', 'rule': 'duplicate_type'})

    def test_comparison_keeps_column_alignment_and_full_escaped_root_cause(self):
        cause = 'Fixture | **cause**\n' * 80 + '<em>last detail</em>'
        self.result['provenance'].update(analyst_type='manual', analyst_version='2.1.0', model='unknown')
        self.result['proposals'].update(root_cause=cause, owner_pending='Wait | next [check]')
        target = self.root / self.task['directory'] / 'outputs/result.json'
        target.write_bytes(json_bytes(self.result))
        accept_result(self.config, BUILD, self.task['task_id'], self.task['attempt'])
        report = (self.root / 'rounds' / BUILD / 'reports/analysis-comparison.md').read_text()
        header, divider, row = [line for line in report.splitlines() if line.startswith('| ')]
        values = dict(zip(header.split(' | '), row.split(' | ')))
        self.assertEqual(len(header.split('|')), len(row.split('|')))
        self.assertEqual(values['根因类别'], '未分类')
        self.assertEqual(values['分析者版本'], '2.1.0')
        self.assertEqual(values['模型'], 'unknown')
        self.assertEqual(values['owner 待决项'], 'Wait &#124; next &#91;check&#93;')
        self.assertNotIn('Fixture', row)
        self.assertEqual(report.count('Fixture | **cause**'), 80)
        self.assertIn('&lt;em&gt;last detail&lt;/em&gt;', report)

    def test_schema_template_is_pinned_by_task_copy(self):
        from unittest.mock import patch
        from vd_cosmos_core import task_package
        local = self.root / 'templates'
        local.mkdir()
        skill = local / 'SKILL.md'
        skill.write_bytes(task_package.SKILL_FILE.read_bytes())
        skill.with_name('RESULT-SCHEMA.md').write_text('New fixture template')
        original = self.inputs['result-schema.md']
        with patch.object(task_package, 'SKILL_FILE', skill):
            self.assertEqual(checked_task(self.config, self.task)[0]['result-schema.md'], original)
            retry = self.prepare(force_new=True)
            self.assertEqual(checked_task(self.config, retry)[0]['result-schema.md'], original)
            other_build = '3' * 64
            with EventStore(self.root) as store:
                for entry in store.events(BUILD, kinds=['observation_recorded', 'snapshot_completed']):
                    payload = {**entry['payload'], 'build': other_build}
                    self.register(entry['kind'], entry['command'], payload)
            new_task = task_package.prepare(self.config, other_build, '10', self.item['path'])
            self.assertEqual(new_task['package'], KEY)
            self.assertEqual(checked_task(self.config, new_task)[0]['result-schema.md'], b'New fixture template')

    def test_patch_mapping_uses_recorded_cross_branch_root_and_refuses_foreign_depot(self):
        package = self.task['package']
        depot = '//example/base/example/src/literal%40name.h'
        name = 'source/001'
        task = {**self.task, 'editable_sources': {name: {'path': depot}}}
        spec = {'edits': [{'file': name, 'old': 'example', 'new': 'updated'}]}
        raw = {name: b'example', 'snapshot-manifest.json': json_bytes({'package_root': '//example/base/example'})}
        wire, sources, mapping = patch_layout(spec, task, raw)
        self.assertEqual(wire['edits'][0]['file'], 'src/literal@name.h')
        self.assertEqual(sources, {'src/literal@name.h': b'example'})
        self.assertEqual(mapping['src/literal@name.h']['depot_path'], depot)
        raw['snapshot-manifest.json'] = json_bytes({})
        self.assertNotEqual(package['path'], '//example/base/example')
        with self.assertRaisesRegex(FlowError, 'analysis_patch_path_outside_package'):
            patch_layout(spec, task, raw)


class MacroSourcesTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.Snapshot3a1Tests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def test_local_macro_and_instantiation_notes_are_registered_with_line_checks(self):
        f = self.f
        f.package['shelve'] = False
        f.package['cl'] = '100'
        f.fixture['files'] = {
            f.root + '/' + path: {'@100': f.item(content, 2)}
            for path, content in [('src/template.h', b'EXPAND(x);\n'), ('src/impl.h', b'#define EXPAND(x) x\n'),
                                  ('src/entry.cc', b'expand<int>();\n'), ('src/unchecked.h', b'#define OTHER 1\n')]
        }
        log = (
            b'[  12s] /x/rpmbuild/BUILD/pkg/src/template.h:1:1: error: fixture\n'
            b'[  12s] 1 | EXPAND(x);\n[  12s]   | ^\n'
            b"[  12s] /x/rpmbuild/BUILD/pkg/src/impl.h:1:1: note: expanded from macro 'EXPAND'\n"
            b'[  12s] 1 | #define EXPAND(x) x\n[  12s]   | ^\n'
            b"[  12s] /x/rpmbuild/BUILD/pkg/src/entry.cc:1:1: note: in instantiation of 'expand<int>'\n"
            b'[  12s] 1 | expand<int>();\n[  12s]   | ^\n'
            b"[  12s] /x/rpmbuild/BUILD/pkg/src/unchecked.h:1:1: note: expanded from macro 'OTHER'\n"
            b"[  12s] /usr/include/foreign.h:2:1: note: expanded from macro 'FOREIGN'\n"
        )
        result = snapshot(f.config, f.adapter(), f.package, {}, log, 'macro-fixture', build_id='10')
        files = {entry['depotFile']: entry for entry in result['files']}
        self.assertEqual(result['mode'], '可分析')
        self.assertEqual([entry['depotFile'].removeprefix(f.root) for entry in result['files']],
                         ['/src/template.h', '/src/impl.h', '/src/entry.cc', '/src/unchecked.h'])
        for path in ('src/impl.h', 'src/entry.cc'):
            self.assertTrue(files[f.root + '/' + path]['edits_eligible'])
            self.assertEqual(files[f.root + '/' + path]['diagnostic_line_match'], '源码行一致')
        self.assertFalse(files[f.root + '/src/unchecked.h']['edits_eligible'])
        f.config.raw['analyzer']['snapshot_max_files'] = 1
        limited = snapshot(f.config, f.adapter(), f.package, {}, log, 'macro-limited', build_id='10')
        self.assertEqual([entry['depotFile'] for entry in limited['files']], [f.root + '/src/template.h'])
