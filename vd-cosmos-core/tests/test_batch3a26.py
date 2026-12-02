"""Synthetic tool-managed build, from binding recovery to offline C acceptance."""
from copy import deepcopy
import io
import json
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from test_batch3a11b1 import B1Case, EXTERNAL, HUMAN
from vd_cosmos_core import submit_model
from vd_cosmos_core.build_inputs import freeze
from vd_cosmos_core.config import load_config
from vd_cosmos_core.files import atomic_write, json_bytes
from vd_cosmos_core.http_reader import HTTPReportReader
from vd_cosmos_core.state import EventStore
from vd_cosmos_core.submit_projection import apply
from vd_cosmos_core.versions import build_key
from vd_cosmos_core.verify_b3a2 import main as verify_cli, verify
from vd_cosmos_workflow.api import loop, projection, status, tick
from vd_fix_analyze.real_inputs import prepare_real_inputs

BUILD = '900001'
HUB = '700001'
BASE = '//fixture/tree/packages/application'
IMPLICIT = tuple(f'/fixture/tree/host-tools/extra-{i}' for i in range(3))
FAILURE = {'name': 'application', 'arch': 'armv7l', 'path': BASE}
TERMINAL = {'kind': 'trusted_terminal', 'epoch': 'fixture-start'}


def row(path, cl='100', shelve=False):
    return {'path': path + '/...', 'cl': cl, 'shelve': shelve}


class BoundReader:
    def __init__(self, config):
        self.config = config
        self.build_ref = HTTPReportReader(config, BUILD).build_ref
        self.downloads = 0
        self.observation = {
            'build_ref': self.build_ref.to_dict(), 'report_state': '完整', 'header_consistency': '一致',
            'result_state': '失败', 'observation_failed': False, 'terminal_prerequisite_met': True,
            'effective_terminal_basis': TERMINAL, 'effective_execution_state': '已结束', 'exit_code': 0, 'todos': [],
            'reports': {
                'armv7l': {'settled': True, 'settled_basis': 'trusted_terminal', 'headers': {},
                           'evidence': {'sha256': 'fixture-arm-report'}, 'input_rows': [row(BASE)],
                           'packages': [{'key': FAILURE, 'category': 'build_error'}]},
                'x86_64': {'settled': True, 'settled_basis': 'trusted_terminal', 'headers': {},
                           'evidence': {'sha256': 'fixture-x86-report'},
                           'input_rows': [row(BASE), *(row('/' + key) for key in IMPLICIT)], 'packages': []},
            },
        }

    def observe(self, ref):
        return deepcopy(self.observation)

    def expected_digest(self):
        return 'fixture-expected'

    def require(self, capability):
        assert capability == 'fetch_log'

    def fetch_log(self, ref, arch, package):
        self.downloads += 1
        artifact = atomic_write(self.config.data_root, 'fixture.log', b'fixture.c:1:2: error: local test\n')
        receipt = {**artifact, 'key': package['key'], 'final': True,
                   'binding': {'report_sha256': self.observation['reports'][arch]['evidence']['sha256'],
                               'terminal_basis': TERMINAL, 'settled_basis': 'trusted_terminal',
                               'max_log_bytes': self.config.raw['fetch']['max_log_bytes']}}
        atomic_write(self.config.data_root, 'fixture.log.json', json_bytes(receipt))
        return receipt


class BindingRecoveryTests(B1Case):
    def setUp(self):
        super().setUp()
        self.config.raw['poll']['interval_s'] = .001
        self.reader = BoundReader(self.config)
        self.key = build_key(self.reader)
        self.form_data = {**self.form(), 'PACKAGE_LIST': BASE + '/...@100\n'}

    def bind(self, form=None):
        # Historical and first-release test rows may predate a usable x86 override.
        request = submit_model.create_request(self.config, EXTERNAL, self.form_data, 'fixture rehearsal')
        return submit_model.mutate(self.config, request['request_id'], request['version'], HUMAN,
                                   {'hub_id': HUB, 'binding': {'build_id': BUILD}, 'status': 'accepted',
                                    'form': self.form_data if form is None else form,
                                    'submit_reason': 'fixture actual submission'})

    def checked(self):
        with EventStore(self.config.data_root) as store:
            return apply(self.config, store, self.key, self.reader.observe(self.reader.build_ref))

    def mismatch(self, kind, key=None, arch=None):
        observation = self.checked()
        self.assertEqual(observation['binding_input_check'], '绑定不一致')
        todo, = observation['todos']
        self.assertEqual(todo['reason'], 'binding_inputs_mismatch')
        self.assertEqual(todo['difference']['kind'], kind)
        if key:
            self.assertEqual(todo['difference']['package_key'], key)
        if arch:
            self.assertEqual(todo['difference']['arch'], arch)
        return todo['difference']

    def test_implicit_rows_only_when_listed_for_their_architecture(self):
        self.bind()
        difference = self.mismatch('missing_base_package', IMPLICIT[0], 'x86_64')
        self.assertEqual(difference['missing'], list(IMPLICIT))
        self.config.raw['cosmos']['implicit_packages'] = {'armv7l': list(IMPLICIT)}
        self.mismatch('missing_base_package', IMPLICIT[0], 'x86_64')
        self.config.raw['cosmos']['implicit_packages'] = {'x86_64': list(IMPLICIT)}
        observation = self.checked()
        self.assertEqual(observation['binding_input_check'], '一致')
        self.assertEqual(observation['implicit_rows'],
                         [{'package_key': key, 'path': '/' + key + '/...', 'cl': '100', 'arch': 'x86_64'}
                          for key in IMPLICIT])

    def test_listed_key_still_checks_cl_when_present_in_request(self):
        form = dict(self.form_data, PACKAGE_LIST=self.form_data['PACKAGE_LIST'] + '/' + IMPLICIT[0] + '/...@101\n')
        self.bind(form)
        self.config.raw['cosmos']['implicit_packages'] = {'x86_64': list(IMPLICIT)}
        self.mismatch('non_shelve_row_differs', IMPLICIT[0], 'x86_64')

    def test_nonempty_x86_override_is_independent_and_implicit_shelve_refused(self):
        self.bind({**self.form_data, 'PACKAGE_LIST (x86 arch)': BASE + '/...@200\n'})
        self.config.raw['cosmos']['implicit_packages'] = {'x86_64': list(IMPLICIT)}
        rows = self.reader.observation['reports']['x86_64']['input_rows']
        rows[0]['cl'] = '200'
        self.assertEqual(self.checked()['binding_input_check'], '一致')
        rows[1]['shelve'] = True
        self.mismatch('missing_base_package', IMPLICIT[0], 'x86_64')

    def test_missing_form_field_and_capped_difference(self):
        request = self.bind({key: value for key, value in self.form_data.items() if key != 'SHELVE_LIST'})
        self.assertEqual(self.mismatch('form_field_missing')['field'], 'SHELVE_LIST')
        submit_model.mutate(self.config, request['request_id'], request['version'], HUMAN, {'form': self.form_data})
        self.reader.observation['reports']['x86_64']['input_rows'] += [
            row(f'//fixture/tree/missing-{i}') for i in range(30)]
        difference = self.mismatch('missing_base_package', IMPLICIT[0], 'x86_64')
        self.assertEqual(len(difference['missing']), 20)

    def test_implicit_config_rejects_bad_shape(self):
        for invalid in ([], {'unknown': []}, {'x86_64': '/fixture/path'},
                        {'x86_64': ['//fixture/path']}, {'x86_64': ['/fixture//path']},
                        {'x86_64': [42]}, {'x86_64': ['/fixture/path', '/fixture/path']}):
            with self.subTest(invalid=invalid):
                raw = json.loads(self.path.read_text())
                raw['cosmos']['implicit_packages'] = invalid
                self.path.write_text(json.dumps(raw))
                self.fails(2, load_config, self.path)

    def test_stopped_workflow_recovers_and_c_reuses_registered_logs_and_snapshots(self):
        self.bind()
        factory = lambda: self.reader
        first = tick(self.config, factory)
        self.assertEqual((first['phase'], first['exit_code']), ('停止推进', 3))
        stopped = status(self.config, self.reader)
        self.assertEqual(stopped['phase'], '停止推进')
        self.assertEqual(stopped['todos'][0]['difference']['package_key'], IMPLICIT[0])
        self.assertEqual((stopped['request_reason'], stopped['submit_reason']),
                         ('fixture rehearsal', 'fixture actual submission'))

        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(verify_cli(['--verified-commit', '0' * 40, '--config', str(self.path),
                                         '--build', BUILD]), 6)
        failure = json.loads(stdout.getvalue())
        self.assertEqual(failure['error'], 'analysis_verifier_final_logs_required')
        next_command = failure['details']['next_command']
        self.assertIn('vd-cosmos-workflow/scripts/run.py loop', next_command)
        self.assertIn('--build-id ' + BUILD, next_command)
        self.assertNotIn('prepare-inputs', next_command)

        detail = Mock()
        detail.detail.return_value = {'build_id': BUILD, 'hub_id': HUB, 'identity': 'strong',
                                       'conflict': False, 'ended': True}
        prepare = lambda: prepare_real_inputs(self.config, BUILD, HUB, reader_factory=factory,
                                              detail_reader=lambda _: detail)
        self.config.raw['cosmos']['implicit_packages'] = {'x86_64': list(IMPLICIT)}
        blocked = self.fails(6, prepare)
        self.assertEqual(blocked.reason, 'prepare_inputs_workflow_final_logs_required')
        self.assertEqual(self.reader.downloads, 0)
        self.assertEqual(status(self.config, self.reader)['phase'], '停止推进')

        result = loop(self.config, factory, max_ticks=3)
        self.assertEqual([entry['action'] for entry in result['tick_results']], ['observe', 'logs', 'notify'])
        self.assertEqual(result['phase'], '结果已拉取')
        self.assertEqual(self.reader.downloads, 1)
        with EventStore(self.config.data_root) as store:
            state = projection(self.config, store, self.key)
            self.assertIsNone(state['stopped_basis'])
            self.assertEqual(len(state['observation']['implicit_rows']), 3)
        self.assertFalse(any(t['reason'] == 'binding_inputs_mismatch' for t in status(self.config, self.reader)['todos']))

        def fake_lists(reader):
            values = {'PACKAGE_LIST': self.form_data['PACKAGE_LIST'], 'SHELVE_LIST': ''}
            return freeze(reader.config, self.key, values, reader.observation['reports'], source='variables_page')

        def fake_snapshot(config, adapter, package, *args, **kwargs):
            return {'package': package['key'], 'mode': '仅诊断', 'notices': [], 'files': []}

        wrong_basis = {'kind': 'trusted_terminal', 'epoch': 'changed-fixture-epoch'}
        with patch.dict(self.reader.observation, effective_terminal_basis=wrong_basis):
            self.assertEqual(self.fails(6, prepare).reason, 'prepare_inputs_workflow_final_logs_required')
        with patch('vd_cosmos_core.build_inputs.fetch_build_inputs', side_effect=fake_lists), \
             patch('vd_fix_analyze.api.P4Adapter'), patch('vd_fix_analyze.api.snapshot', side_effect=fake_snapshot):
            prepared = prepare()
        self.assertTrue(prepared['logs_reused'])
        self.assertEqual(prepared['packages'][0]['status'], 'registered')
        self.assertEqual(self.reader.downloads, 1)
        tasks = tick(self.config, factory)
        self.assertEqual(tasks['action'], 'analyze')
        self.assertEqual(tasks['analysis_tasks']['pending'], 1)
        workspace = self.root / 'c-fixture'
        workspace.mkdir()
        self.assertEqual(verify(self.config, BUILD, workspace)['verdict'], 'PASS')
