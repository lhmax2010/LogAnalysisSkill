"""Shared workspace inventory, option validation, and obsolete-todo projection."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from test_batch3a2_package import BUILD, KEY, PackageFixture
from test_batch3a2_result import result_fixture
from vd_cosmos_core.analysis_projection import active_tasks
from vd_cosmos_core.analysis_result import accept_result, invalidated, validate, validate_result
from vd_cosmos_core.commands import command_context
from vd_cosmos_core.errors import FlowError
from vd_cosmos_core.files import atomic_write, json_bytes
from vd_cosmos_core.journal import write_todos, write_inbox
from vd_cosmos_core.state import EventStore
from vd_cosmos_core.task_package import checked_task
from vd_cosmos_workflow import api as workflow


def option_plan(kind, summary):
    return {'type': kind, 'state': 'available', 'summary': summary,
            'advantages': 'Local fixture.', 'risks': 'Local fixture.'}


class Workspace28Tests(PackageFixture, unittest.TestCase):
    def hook_workspace(self):
        round_dir = self.root / 'tasks' / BUILD
        extra = round_dir / '.cline/skills/fixture-sensitive-helper'
        extra.mkdir(parents=True)
        content = extra / 'SKILL.md'
        content.write_text('fixture-content-must-not-be-read')
        memory = round_dir / '.fixture-hook-data'
        memory.mkdir()
        (memory / 'memory.txt').write_text('fixture-memory-must-not-be-read')
        return content

    def set_shared(self):
        self.config.raw['analyzer'].update(workspace_mode='shared', shared_workspace={
            'sensitive_skill_patterns': ['^fixture-sensitive-']})

    def output(self, task):
        return self.root / task['directory'] / 'outputs/result.json'

    def accept(self, task):
        return accept_result(self.config, BUILD, task['task_id'], task['attempt'])

    def assert_refused(self, reason, task):
        with self.assertRaisesRegex(FlowError, reason):
            self.accept(task)

    def test_shared_records_prepare_and_accept_metadata_and_flags_without_opening_other_files(self):
        self.set_shared()
        extra = self.hook_workspace()
        memory = extra.parents[3] / '.fixture-hook-data/memory.txt'
        original_open = Path.open

        def checked_open(path, *args, **kwargs):
            if path in (extra, memory):
                self.fail('opened a team workspace file')
            return original_open(path, *args, **kwargs)

        with patch.object(Path, 'open', checked_open):
            task = self.prepare()
            self.assertEqual(task['skill']['audit']['other_skill_count'], 1)
            result = result_fixture(task)
            result['provenance'].update(analyst_type='manual', analyst_version='unknown', model='unknown')
            self.output(task).write_bytes(json_bytes(result))
            extra.with_name('another.txt').write_text('fixture-extra')
            with EventStore(self.root) as store:
                head = store.head()
            self.assertTrue(validate_result(self.config, BUILD, task['task_id'], task['attempt'])['validated'])
            with EventStore(self.root) as store:
                self.assertEqual(store.head(), head)
            accepted = self.accept(task)
        self.assertEqual(accepted['workspace'], 'shared workspace: 1 other skills present')
        self.assertEqual(accepted['review_flags'], ['sensitive_skill_present:fixture-sensitive-helper'])
        with EventStore(self.root) as store:
            event, = store.events(BUILD, kinds=['analysis_received'])
            body = store.events(BUILD)
            view = active_tasks(self.config, store, BUILD, {'logs': [self.item]})
        self.assertEqual(view['shared_workspaces'][0]['summary'], accepted['workspace'])
        inventory = event['payload']['workspace_inventory']
        other = next(skill for skill in inventory['skills'] if skill['name'] == extra.parent.name)
        self.assertEqual(other.keys(), {'name', 'file_count', 'manifest_sha256'})
        self.assertEqual(other['file_count'], 2)
        self.assertRegex(other['manifest_sha256'], '^[0-9a-f]{64}$')
        self.assertIn({'name': '.fixture-hook-data', 'type': 'directory'}, inventory['top_level'])
        self.assertNotIn('fixture-content-must-not-be-read', str(body))
        self.assertNotIn('fixture-memory-must-not-be-read', str(body))
        report = Path(event['payload']['comparison']['path']).read_text()
        self.assertIn('shared workspace: 1 other skills present', report)
        self.assertIn('| unknown | unknown |', report)

    def test_shared_modified_pinned_skill_remains_permanent_input_failure(self):
        self.set_shared()
        task = self.prepare()
        self.hook_workspace()
        self.output(task).write_bytes(json_bytes(result_fixture(task)))
        pinned = Path(task['skill']['path'])
        pinned.chmod(0o644)
        pinned.write_bytes(b'changed fixture pinned skill')
        pinned.chmod(0o444)
        self.assert_refused('analysis_workspace_skill_changed', task)
        with EventStore(self.root) as store:
            self.assertTrue(invalidated(store, task))

    def test_shared_extra_input_file_is_permanent_but_extra_output_is_repairable(self):
        self.set_shared()
        task = self.prepare()
        result = self.output(task)
        result.write_bytes(json_bytes(result_fixture(task)))
        extra_output = result.with_name('fixture-notes.txt')
        extra_output.touch()
        self.assert_refused('analysis_outputs_extra_files', task)
        with EventStore(self.root) as store:
            self.assertFalse(invalidated(store, task))
        extra_output.unlink()
        inputs = result.parent.parent / 'inputs'
        inputs.chmod(0o755)
        extra_input = inputs / 'fixture-unknown.txt'
        extra_input.touch()
        extra_input.chmod(0o444)
        inputs.chmod(0o555)
        self.assert_refused('task_inputs_changed', task)
        with EventStore(self.root) as store:
            self.assertTrue(invalidated(store, task))

    def test_isolated_hook_failure_keeps_task_pending_and_never_rebuilds(self):
        task = self.prepare()
        extra = self.hook_workspace()
        self.output(task).write_bytes(json_bytes(result_fixture(task)))
        self.assert_refused('analysis_workspace_extra_skill', task)
        with EventStore(self.root) as store:
            self.assertFalse(invalidated(store, task))
            view = active_tasks(self.config, store, BUILD, {'logs': [self.item]})
        self.assertEqual(view['pending'][0]['workspace_blocked'], 'analysis_workspace_extra_skill')
        self.assertFalse(view['missing'])
        observation = {'report_state': '完整', 'header_consistency': '一致', 'reports': {},
                       'result_state': '失败', 'evaluation': 'fixture-evaluation'}
        state = {'phase': '结果已拉取', 'observation': observation, 'analysis': view, 'logs': {'logs': [self.item]},
                 'todos': [], 'completed_evaluation': 'fixture-evaluation', 'completed_at': 1}
        with patch.object(workflow, 'build_key', return_value=BUILD), \
             patch.object(workflow, 'projection', return_value=state), \
             patch.object(workflow, 'observe', return_value=observation), \
             patch.object(workflow, 'evaluation', return_value='fixture-evaluation'), \
             patch.object(workflow, 'logs_valid', return_value=True), \
             patch.object(workflow, 'prepare_available') as rebuild:
            tick = workflow.tick(self.config, lambda: object())
            self.assertEqual(tick['analysis_tasks']['pending'], 1)
            self.assertEqual(tick['workspace_blocked'][0]['task_id'], task['task_id'])
            rebuild.assert_not_called()
        extra.unlink()
        extra.parent.rmdir()
        self.assertEqual(self.accept(task)['outcome'], 'diagnostic_only')


class Warning28Tests(PackageFixture, unittest.TestCase):
    def evidence(self):
        task = self.prepare()
        raw, ids = checked_task(self.config, task)
        raw['build.log'] = (b'[  12s] example.c:3:4: error: fixture diagnostic [-Werror,-Wnontrivial-memcall]\n'
                            b'clang -Wnon-trivial-memcall -c example.c\n')
        return task, raw, ids

    def test_alternative_typo_rejected_and_warning_spellings_normalized(self):
        task, raw, ids = self.evidence()
        result = result_fixture(task)
        result['proposals']['alternatives'] = [option_plan('clang_option', 'Try -Wno-error=non-trivial-memcall.')]
        with self.assertRaisesRegex(FlowError, 'analysis_option_flag_unknown') as refused:
            validate(result, task, raw, ids)
        self.assertEqual(refused.exception.details, {'flag': '-Wno-error=non-trivial-memcall'})
        for option in ('-Wnontrivial-memcall', '-Wno-nontrivial-memcall',
                       '-Wno-error=nontrivial-memcall', '-Werror=nontrivial-memcall'):
            with self.subTest(option=option):
                result['proposals']['alternatives'] = [option_plan('remove_option', 'Refer to ' + option)]
                validate(result, task, raw, ids)

    def test_spec_new_text_checked_even_in_code_recommendation(self):
        task, raw, ids = self.evidence()
        result = result_fixture(task)
        result['outcome'] = 'repair_candidate'
        result['proposals']['alternatives'] = [option_plan(kind, 'Fixture review.') for kind in ('code', 'clang_option')]
        edit = {'path': '//fixture/example.spec', 'old': 'CFLAGS=',
                'new': 'CFLAGS=-Werror=non-trivial-memcall'}
        result['proposals']['recommended'] = {'type': 'code', 'reason': 'Fixture edit.', 'edits': [edit]}
        with self.assertRaisesRegex(FlowError, 'analysis_option_flag_unknown'):
            validate(result, task, raw, ids)
        edit['new'] = 'CFLAGS=-Werror=unused-variable'
        validate(result, task, raw, ids)


class Inbox28Tests(PackageFixture, unittest.TestCase):
    def test_stale_binding_and_pending_count_closed_and_p4_message_visible(self):
        with EventStore(self.root) as store:
            ctx = command_context('workflow.tick')
            write_todos(store, ctx, store.head(), BUILD, [
                {'reason': 'binding_inputs_mismatch', 'request_id': 'old-fixture', 'basis_version': 'b1'},
                {'reason': 'binding_inputs_mismatch', 'request_id': 'different-fixture', 'basis_version': 'b2'},
                {'reason': 'analysis_pending', 'count': 7, 'basis_version': 'p1'},
                {'reason': 'p4_listing_limit', 'basis_version': 'p4'},
            ], self.config)
            artifact = atomic_write(self.root, 'fixture-observe.json',
                                    json_bytes({'binding_input_check': '一致', 'request_id': 'old-fixture'}))
            store.append(ctx, 'workflow_result', {'build': BUILD, 'step': 'observe', 'artifact': artifact}, store.head())
            write_todos(store, ctx, store.head(), BUILD, [
                {'reason': 'analysis_pending', 'count': 16, 'basis_version': 'p2'},
            ], self.config)
            view = Path(write_inbox(store, self.config)['path']).read_text()
        self.assertNotIn('old-fixture', view)
        self.assertIn('different-fixture', view)
        self.assertNotIn('"count": 7', view)
        self.assertIn('"count": 16', view)
        self.assertIn('快照失败', view)
