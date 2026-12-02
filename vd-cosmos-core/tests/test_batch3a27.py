"""Package credential blocks and human-confirmed copy redaction, with synthetic inputs."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_batch3a11b1 import B1Case
from test_batch3a26 import BoundReader, FAILURE, TERMINAL
from vd_cosmos_core.commands import command_context
from vd_cosmos_core.config import load_config
from vd_cosmos_core.files import atomic_write, digest, json_bytes
from vd_cosmos_core.state import EventStore
from vd_cosmos_core.task_package import build_task, checked_task, verify_text
from vd_cosmos_core.versions import build_key, evaluation
from vd_cosmos_core.analysis_credentials import BLOCKED
from vd_cosmos_workflow import api as workflow
from vd_fix_analyze.cli import main as analysis_cli

MATCHED = b'fixture-header: PRIVATE-FIXTURE-MARKER'
CLEAN = b'/BUILDROOT/example/src/main.c:1:5: error: example test failure\n'


class CredentialWorkflowTests(B1Case):
    def setUp(self):
        super().setUp()
        raw = json.loads(self.path.read_text())
        raw['prepush']['credential_patterns'].append(r'fixture-header\s*:')
        self.pattern_index = len(raw['prepush']['credential_patterns']) - 1
        self.path.write_text(json.dumps(raw))
        self.config = load_config(self.path)
        self.reader = BoundReader(self.config)
        self.key = build_key(self.reader)
        self.keys = [dict(FAILURE, name=f'fixture-pkg-{i}', path=f'//fixture/tree/fixture-pkg-{i}')
                     for i in range(3)]
        self.reader.observation['reports']['armv7l']['packages'] = [
            {'key': key, 'category': 'build_error'} for key in self.keys]
        self.originals = {}
        self.publish([CLEAN + MATCHED + b'\n' + CLEAN, CLEAN, CLEAN])

    def publish(self, logs, *, snapshot_stamp=None, source=None):
        observed = self.reader.observe(self.reader.build_ref)
        observed['evaluation'] = evaluation(self.reader, observed)
        receipts = []
        with EventStore(self.config.data_root) as store:
            for key, raw in zip(self.keys, logs):
                name = key['name']
                original = atomic_write(self.config.data_root, f'registered/{name}-{digest(raw)}.log', raw)
                self.originals[name] = original
                receipts.append({**original, 'key': key, 'final': True,
                                 'binding': {'report_sha256': 'fixture-arm-report', 'terminal_basis': TERMINAL,
                                             'max_log_bytes': self.config.raw['fetch']['max_log_bytes'],
                                             'settled_basis': 'trusted_terminal'}})
                manifest = {'package': key, 'mode': '仅诊断', 'final_log_sha256': original['sha256'],
                            'files': [], 'task_notice_interface': []}
                if snapshot_stamp:
                    manifest['fixture_stamp'] = snapshot_stamp
                if source is not None and name == self.keys[0]['name']:
                    content = atomic_write(self.config.data_root, f'registered/source-{digest(source)}', source)
                    manifest['mode'] = '可分析'
                    manifest['files'] = [{'depotFile': '//fixture/tree/src/example.c', 'content': content,
                                          'sha256': content['sha256'], 'edits_eligible': True}]
                body = json_bytes(manifest)
                artifact = atomic_write(self.config.data_root, f'registered/{name}-{digest(body)}-snapshot.json', body)
                store.append(command_context('analyze.snapshot'), 'snapshot_completed',
                             {'build': self.key, 'package': key, 'artifact': artifact}, store.head())
            ctx = command_context('workflow.tick')
            obs = atomic_write(self.config.data_root, 'registered/observe.json', json_bytes(observed))
            store.append(ctx, 'workflow_result', {'build': self.key, 'step': 'observe', 'artifact': obs}, store.head())
            artifact = atomic_write(self.config.data_root, 'registered/logs.json',
                                    json_bytes({'observation': observed, 'logs': receipts}))
            store.append(ctx, 'workflow_result', {'build': self.key, 'step': 'logs', 'artifact': artifact}, store.head())
            store.append(ctx, 'workflow_result', {'build': self.key, 'step': 'notify',
                         'phase': '结果已拉取', 'evaluation': observed['evaluation']}, store.head())

    def tick(self):
        return workflow.tick(self.config, lambda: self.reader)

    def redaction(self, *args):
        stdout = io.StringIO()
        with patch('vd_cosmos_core.analysis_projection.available', return_value=True), \
             patch('vd_cosmos_core.analysis_projection.ancestors_allowed'), redirect_stdout(stdout):
            code = analysis_cli(['redact-credential-hits', '--config', str(self.path), '--round', self.key,
                                 '--package', self.keys[0]['name'], '--arch', self.keys[0]['arch'], *args])
        self.assertNotIn(MATCHED.decode(), stdout.getvalue())
        return code, json.loads(stdout.getvalue())

    def tasks(self):
        with EventStore(self.config.data_root) as store:
            return [event['payload'] for event in store.events(self.key, kinds=['analysis_prepared'])]

    def test_first_package_is_blocked_and_tick_builds_the_second_then_third(self):
        first = self.tick()
        self.assertEqual((first['phase'], first['exit_code']), ('结果已拉取', 0))
        self.assertEqual(first['analysis_tasks'], {'pending': 1, 'received': 0, 'missing': 1, 'expired': 0, 'blocked': 1})
        self.assertEqual(self.tasks()[0]['package'], self.keys[1])
        self.assertEqual(self.tick()['analysis_tasks']['blocked'], 1)
        self.assertEqual([task['package'] for task in self.tasks()], self.keys[1:])
        view = workflow.status(self.config, self.reader)
        finding, = view['analysis_blocked']
        self.assertEqual(finding['package'], self.keys[0])
        self.assertEqual(finding['category'], 'build_error')
        self.assertEqual(finding['inputs'], [{'input': 'build.log', 'sha256': self.originals[self.keys[0]['name']]['sha256'],
                                            'hits': [{'pattern_index': self.pattern_index, 'lines': [2], 'truncated': False}]}])
        self.assertIn(BLOCKED, (self.config.data_root / 'inbox.md').read_text())
        self.assertNotIn(MATCHED.decode(), json.dumps(first))
        except_original = Path(self.originals[self.keys[0]['name']]['path'])
        for path in self.config.data_root.rglob('*'):
            if path.is_file() and path != except_original:
                self.assertNotIn(MATCHED, path.read_bytes(), str(path))
        with EventStore(self.config.data_root) as store:
            self.assertEqual(len(store.events(self.key, kinds=['analysis_input_blocked'])), 1)

    def test_new_log_and_snapshot_invalidate_old_block(self):
        self.assertEqual(self.tick()['analysis_tasks']['blocked'], 1)
        self.publish([CLEAN, CLEAN, CLEAN])
        self.assertEqual(self.tick()['analysis_tasks']['blocked'], 0)
        self.assertIn(self.keys[0], [task['package'] for task in self.tasks()])
        self.assertNotIn(BLOCKED, self.config.output('inbox.md').read_text())

    def test_preview_wrong_prefix_and_approved_copy_preserve_line_numbers_and_evidence(self):
        self.tick()
        path = Path(self.originals[self.keys[0]['name']]['path'])
        original = path.read_bytes()
        with EventStore(self.config.data_root) as store:
            head = store.head()
        code, preview = self.redaction()
        self.assertEqual(code, 0)
        self.assertEqual(preview['inputs'][0]['hits'][0]['lines'], [2])
        self.assertEqual(self.redaction('--confirm', 'wrong')[0], 4)
        with EventStore(self.config.data_root) as store:
            self.assertEqual(store.head(), head)
        self.assertEqual(self.redaction('--confirm', preview['confirm_prefix'])[0], 0)
        view = workflow.status(self.config, self.reader)
        self.assertFalse(view['analysis_blocked'])
        self.assertEqual(view['analysis_redactions'][0]['reason'], 'analysis_input_redacted')
        self.assertIn('analysis_input_redacted', self.config.output('inbox.md').read_text())
        self.assertEqual(self.tick()['analysis_tasks']['pending'], 2)
        task = next(task for task in self.tasks() if task['package'] == self.keys[0])
        raw, refs = checked_task(self.config, task)
        self.assertTrue(any(ref.startswith('log-') for ref in refs))
        self.assertEqual(raw['build.log'].count(b'\n'), original.count(b'\n'))
        self.assertEqual(raw['build.log'].splitlines()[1],
                         f'[line removed: matched credential pattern {self.pattern_index}]'.encode())
        self.assertEqual(path.read_bytes(), original)
        self.assertIn(b'Matching lines were removed from task copies', raw['TASK.md'])
        self.assertEqual(json.loads(raw['diagnosis.json'])['redactions'][0]['inputs'], preview['inputs'])
        for data in raw.values():
            verify_text(self.config, data)
            self.assertNotIn(MATCHED, data)

    def test_private_key_marker_removes_every_line_and_preserves_crlf(self):
        block = (b'-----BEGIN ' + b'PRIVATE KEY-----\r\n'
                 b'fixture-byte-line-a\r\nfixture-byte-line-b\r\n'
                 b'-----END ' + b'PRIVATE KEY-----\r\n')
        self.publish([block + CLEAN, CLEAN, CLEAN])
        self.tick()
        code, preview = self.redaction()
        self.assertEqual(code, 0)
        self.assertEqual(preview['inputs'][0]['hits'][0]['lines'], [1, 2, 3, 4])
        self.assertEqual(self.redaction('--confirm', preview['confirm_prefix'])[0], 0)
        self.tick()
        task = next(task for task in self.tasks() if task['package'] == self.keys[0])
        raw, _ = checked_task(self.config, task)
        self.assertEqual(raw['build.log'], b'[line removed: matched credential pattern 0]\r\n' * 4 + CLEAN)
        verify_text(self.config, raw['build.log'])

    def test_source_redaction_reports_depot_path_and_caps_lines_without_truncating_removal(self):
        source = (MATCHED + b'\n') * 25 + b'int fixture;\n'
        self.publish([CLEAN, CLEAN, CLEAN], source=source)
        self.tick()
        code, preview = self.redaction()
        self.assertEqual(code, 0)
        finding, = preview['inputs']
        self.assertEqual((finding['input'], finding['depot_file']), ('source/001', '//fixture/tree/src/example.c'))
        self.assertEqual(finding['hits'][0]['lines'], list(range(1, 21)))
        self.assertTrue(finding['hits'][0]['truncated'])
        self.assertEqual(self.redaction('--confirm', preview['confirm_prefix'])[0], 0)
        self.tick()
        task = next(task for task in self.tasks() if task['package'] == self.keys[0])
        raw, _ = checked_task(self.config, task)
        self.assertFalse(task['editable_sources']['source/001']['editable'])
        self.assertEqual(task['editable_sources']['source/001']['sha256'], digest(raw['source/001']))
        self.assertEqual(raw['source/001'].count(b'[line removed'), 25)
        self.assertEqual(self.config.output(f'registered/source-{digest(source)}').read_bytes(), source)
        verify_text(self.config, raw['source/001'])

    def test_snapshot_change_rechecks_the_same_log_and_refuses_stale_prefix(self):
        self.tick()
        old_code, old = self.redaction()
        self.assertEqual(old_code, 0)
        self.publish([CLEAN + MATCHED + b'\n' + CLEAN, CLEAN, CLEAN], snapshot_stamp='second-fixture-manifest')
        self.assertEqual(self.redaction('--confirm', old['confirm_prefix'])[0], 6)
        self.tick()
        new_code, new = self.redaction()
        self.assertEqual(new_code, 0)
        self.assertNotEqual(new['confirm_prefix'], old['confirm_prefix'])
        with EventStore(self.config.data_root) as store:
            self.assertEqual(len(store.events(self.key, kinds=['analysis_input_blocked'])), 2)

    def test_noninteractive_redaction_refused(self):
        stdout = io.StringIO()
        with patch('vd_cosmos_core.analysis_projection.available', return_value=False), redirect_stdout(stdout):
            code = analysis_cli(['redact-credential-hits', '--config', str(self.path), '--round', self.key,
                                 '--package', self.keys[0]['name'], '--arch', self.keys[0]['arch']])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stdout.getvalue())['error'], 'terminal_required')

    def test_derived_context_reports_its_name_and_is_screened_before_rendering(self):
        self.publish([CLEAN, CLEAN, CLEAN])

        def adapter(config, log, package, category):
            return {}, MATCHED + b'\n' if package == self.keys[0] else b''

        def build(*args, **kwargs):
            return build_task(*args, make_adapter=adapter, **kwargs)

        with patch('vd_cosmos_core.analysis_projection.build_task', side_effect=build):
            first = self.tick()
            self.assertEqual(first['analysis_blocked'][0]['inputs'][0]['input'], 'patch-suggest-context')
            code, preview = self.redaction()
            self.assertEqual(code, 0)
            self.assertEqual(self.redaction('--confirm', preview['confirm_prefix'])[0], 0)
            self.tick()
        task = next(task for task in self.tasks() if task['package'] == self.keys[0])
        raw, _ = checked_task(self.config, task)
        self.assertEqual(json.loads(raw['diagnosis.json'])['redactions'][0]['inputs'][0]['input'],
                         'patch-suggest-context')
        self.assertIn(b'[line removed', raw['TASK.md'])
        self.assertNotIn(MATCHED, raw['TASK.md'])

    def test_loop_uses_normal_interval_only_while_candidates_remain(self):
        waits = []
        now = time.time()

        def wait(interval):
            nonlocal now
            waits.append(interval)
            now += interval

        stop = SimpleNamespace(is_set=lambda: False, wait=wait)
        clock = SimpleNamespace(time=lambda: now, monotonic=lambda: now)
        threading = SimpleNamespace(Event=lambda: stop, current_thread=lambda: None, main_thread=object)
        with patch.object(workflow, 'threading', threading), patch.object(workflow, 'time', clock):
            result = workflow.loop(self.config, lambda: self.reader, max_ticks=3)
        self.assertEqual(result['ticks'], 3)
        self.assertEqual(waits, [self.config.raw['poll']['interval_s'], self.config.raw['poll']['stopped_interval_s']])
