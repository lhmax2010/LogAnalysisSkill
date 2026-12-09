"""Read-only ticks with durable evaluation identities and bounded retries."""
import re
import shutil
import signal
import threading
import uuid
import time
from vd_cosmos_core.analysis_projection import active_tasks, next_candidate, prepare_available, task_counts
from vd_cosmos_core.commands import command_context
from vd_cosmos_core.errors import FlowError
from vd_cosmos_core.files import atomic_write, digest, json_bytes, load_json
from vd_cosmos_core.journal import fingerprint, monitoring_fields, monitor_todos, todo_key, write_todos, write_inbox
from vd_cosmos_core.locks import OperationLock
from vd_cosmos_core.observation import stopped
from vd_cosmos_core.state import EventStore, append_retry
from vd_cosmos_core.versions import build_key, evaluation
from vd_cosmos_core.receipts import logs_valid
from vd_cosmos_core.submit_projection import apply as apply_binding, bound_request
from vd_cosmos_core.stability import seconds
from vd_cosmos_watch.api import observe
from vd_cosmos_fetch.api import fetch_logs


def load_artifact(config, artifact):
    path = config.output(artifact['path'])
    if digest(path.read_bytes()) != artifact['sha256']:
        raise FlowError(6, 'workflow_artifact_digest_mismatch')
    return load_json(path)


def projection(config, store, key):
    state = {'phase': '构建中', 'observation': None, 'logs': None, 'todos': [], 'completed_evaluation': None}
    latest = {}
    for event in store.events(key):
        payload = event['payload']
        if payload.get('phase') == '停止推进':
            state['stopped_basis'] = payload.get('content_fingerprint')
        if payload.get('resolved_stopped_basis'):
            state['stopped_basis'] = None
        if event['kind'] == 'workflow_result' and payload.get('phase') == '结果已拉取' and not payload.get('exit_code'):
            if state.get('completed_evaluation') != payload.get('evaluation'):
                state['completed_at'] = event['created_at']
            state['completed_evaluation'] = payload.get('evaluation')
            state['phase'] = '结果已拉取'
        if event['kind'] == 'bind' and payload.get('previous_build') == key:
            state['superseded'] = True
        if event['kind'] == 'round_abandoned':
            state['abandoned'] = True
        if event['kind'] not in {'workflow_result', 'observation_recorded', 'observation_failed'}:
            continue
        if (event['kind'] == 'workflow_result' and payload.get('step') == 'observe') or event['command'] == 'watch.observe':
            latest['observation'] = payload
        if (payload.get('step') == 'logs' or event['command'] == 'fetch.logs') and not payload.get('exit_code'):
            latest['logs'] = payload
    for field, payload in latest.items():
        try:
            state[field] = load_artifact(config, payload['artifact'])
        except (FlowError, OSError, KeyError, ValueError):
            state['phase'] = '构建中'
            state['todos'].append({'reason': 'artifact_unavailable', 'arch': field,
                                   'basis_version': payload.get('artifact', {}).get('sha256', payload.get('attempt'))})
    state['superseded'] = any(e['payload'].get('previous_build') == key for e in store.events(kinds=['bind']))
    observation = state['observation']
    # A stopped observation stays stopped until a fresh tick verifies recovery.
    if (observation or {}).get('binding_input_check') != '绑定不一致':
        observation = apply_binding(config, store, key, observation)
    elif not any(todo.get('difference') for todo in observation.get('todos', [])
                 if todo['reason'] == 'binding_inputs_mismatch'):
        # Older artifacts omitted the difference. Add it if it can still be
        # reconstructed without changing the recorded stopped phase.
        prior = {**observation, 'todos': [todo for todo in observation.get('todos', [])
                                         if todo['reason'] != 'binding_inputs_mismatch']}
        checked = apply_binding(config, store, key, prior)
        if checked.get('binding_input_check') == '绑定不一致':
            observation = checked
    state['observation'] = observation
    state['result_caution'] = (observation or {}).get('result_caution')
    if observation and stopped(observation):
        state['phase'] = '停止推进'
    elif not ready(observation) or not logs_valid(config, state['logs'], observation):
        state['phase'] = '构建中'
    if state['phase'] == '结果已拉取':
        state['analysis'] = active_tasks(config, store, key, state['logs'])
    return state


def ready(observation):
    return (observation and not observation.get('observation_failed') and observation.get('report_state') == '完整'
            and observation.get('header_consistency') == '一致' and not stopped(observation))


def clean_unfinished(config, store, key):
    events = store.events(key, kinds=['workflow_intent', 'workflow_result'])
    completed = {e['operation_id'] for e in events if e['kind'] == 'workflow_result'}
    for event in events:
        attempt = event['payload'].get('attempt', '')
        if event['kind'] != 'workflow_intent' or event['operation_id'] in completed or not re.fullmatch('[0-9a-f]{32}', attempt):
            continue
        raw = config.data_root / f'rounds/{key}/attempt-{attempt}'
        if raw.is_symlink():
            continue
        path = config.output(raw)
        if path.is_dir():
            shutil.rmtree(path)


def tick(config, reader_factory, *, expected_event=None, after_intent=None, after_action=None, loop_driven=False):
    reader = reader_factory()
    key = build_key(reader)
    context = command_context('workflow.tick')
    retry = loop_driven and expected_event is None
    with OperationLock(config.data_root, 'round', key), EventStore(config.data_root) as store:
        expected = store.head() if expected_event is None else expected_event
        if expected_event is not None and expected != store.head():
            raise FlowError(6, 'stale_head')
        clean_unfinished(config, store, key)
        state = projection(config, store, key)
        previous = state['observation']
        if state.get('superseded'):
            return {'phase': state['phase'], 'exit_code': 0, 'last_event_id': store.head(), 'action': 'none', 'next_round_bound': True}
        if state.get('abandoned'):
            return {'phase': '已作废', 'exit_code': 0, 'last_event_id': store.head(), 'action': 'none'}
        step = 'observe'
        analysis = state.get('analysis')
        candidate = next_candidate(config, store, key, state, analysis) if analysis else None
        if candidate:
            step = 'analyze'
        if ready(previous) and not state['todos'] and state['phase'] != '结果已拉取':
            step = 'logs'
            if logs_valid(config, state['logs'], previous) and state['logs'].get('evaluation') == evaluation(reader, previous):
                step = 'notify'
        # Changed baseline/config requires a fresh observation even with cached
        # complete pages. Projection cannot promote a stale evaluation.
        if previous and previous.get('evaluation') != evaluation(reader, previous):
            step = 'observe'
        attempt = uuid.uuid4().hex
        current = append_retry(store, context, 'workflow_intent', {'build': key, 'step': step, 'attempt': attempt},
                               expected, operation_id=attempt, retry=retry, heartbeat_retry=expected_event is None)
        if after_intent:
            after_intent()
        try:
            if step == 'observe':
                data = apply_binding(config, store, key, observe(reader))
            elif step == 'logs':
                fresh = apply_binding(config, store, key, observe(reader))
                if not ready(fresh) or fingerprint(fresh) != fingerprint(previous):
                    step, data = 'observe', fresh
                else:
                    data = fetch_logs(reader, fresh)
                    data['evaluation'] = evaluation(reader, fresh)
            elif step == 'analyze':
                analysis = prepare_available(config, store, context, key, reader.build_ref.run_id, state, analysis, candidate)
                data = {'exit_code': 0, 'analysis_phase': analysis['state'], 'tasks': task_counts(analysis),
                        'analysis_blocked': analysis['blocked'], 'analysis_redactions': analysis['redactions']}
                current = store.head()
            else:
                count = len(state['logs']['logs'])
                data = {'exit_code': 0, 'failed_package_count': count,
                        'todos': [{'reason': 'analysis_pending', 'count': count,
                                   'basis_version': digest(json_bytes({'reports': fingerprint(previous), 'count': count})),
                                   'message': f'有 {count} 个失败包待分析'}]}
        except FlowError as error:
            if step == 'analyze' and expected_event is None:
                current = store.head()
            data = {'exit_code': error.code, 'error': error.reason,
                    'todos': [error.details['todo']] if error.details.get('todo') else []}
            if error.details.get('request_evidence'):
                data['request_evidence'] = error.details['request_evidence']
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            data = {'exit_code': 5, 'error': 'workflow_action_failed', 'todos': []}
        binding_recovered = False
        if step == 'observe':
            data['evaluation'] = evaluation(reader, data)
            binding_recovered = ((previous or {}).get('binding_input_check') == '绑定不一致'
                                 and data.get('binding_input_check') == '一致' and not stopped(data))
            if state.get('stopped_basis') and data.get('reports') and all(r.get('settled') for r in data['reports'].values()) and state['stopped_basis'] != fingerprint(data):
                data.setdefault('todos', []).append({'reason': 'report_basis_changed', 'basis_version': fingerprint(data),
                    'message': '此前待办所依据的报告已变化，已重新判定'})
        code = data.get('exit_code', 0)
        phase = ('结果已拉取' if step == 'analyze' or (step == 'notify' and not code) else
                 '停止推进' if step == 'observe' and stopped(data) else
                 '报告已完整' if step in {'logs', 'notify'} or ready(data) else '构建中')
        if step == 'observe' and ready(data) and logs_valid(config, state['logs'], data) and state['completed_evaluation'] == evaluation(reader, data):
            phase = '结果已拉取'
        artifact = atomic_write(config.data_root, f'rounds/{key}/attempt-{attempt}/workflow-{step}.json', json_bytes(data))
        payload = {'build': key, 'step': step, 'attempt': attempt, 'phase': phase,
                   'exit_code': code, 'artifact': artifact}
        if step == 'observe':
            payload.update(monitoring_fields(data))
            payload['resolved_stopped_basis'] = binding_recovered or (
                not stopped(data) and any(t['reason'] == 'report_basis_changed' for t in data.get('todos', [])))
            if phase == '结果已拉取':
                payload['evaluation'] = evaluation(reader, data)
        if step in {'notify', 'analyze'}:
            payload['evaluation'] = evaluation(reader, previous)
            if not code and step == 'notify':
                current = write_todos(store, context, current, key, data['todos'], config, retry=retry, heartbeat_retry=expected_event is None)
        if phase == '结果已拉取' and analysis is None:
            analysis = active_tasks(config, store, key, state['logs'])
        if analysis and phase == '结果已拉取':
            handoffs = [{'reason': 'analysis_handoff_pending', 'package': row['package'],
                         'basis_version': digest(json_bytes(row)), 'message': '转交目标无已登记任务，待人工检查'}
                        for row in analysis['handoffs'] if row['target'] is None]
            if handoffs:
                current = write_todos(store, context, current, key, handoffs, config,
                                      retry=retry, heartbeat_retry=expected_event is None)
            previous_count = list(store.events(key, kinds=['inbox_opened']))
            old = next((e['payload']['todo'] for e in reversed(previous_count)
                        if e['payload']['todo']['reason'] == 'analysis_tasks_ready'), None)
            ids = [(r['task_id'], r['attempt']) for r in analysis['pending']]
            basis = digest(json_bytes(ids))
            if (ids or old) and (not old or old['basis_version'] != basis):
                current = write_todos(store, context, current, key, [{
                    'reason': 'analysis_tasks_ready', 'count': len(ids), 'basis_version': basis,
                    'message': f'有 {len(ids)} 个任务待分析'}],
                    config, retry=retry, heartbeat_retry=expected_event is None)

        if after_action:
            after_action(step)
        current = append_retry(store, context, 'workflow_result', payload, current, operation_id=attempt, retry=retry, heartbeat_retry=expected_event is None)
        todos = monitor_todos(config, store, key, data, step=step) + state['todos']
        current = write_todos(store, context, current, key, todos, config, retry=retry, heartbeat_retry=expected_event is None)
        analysis_fields = {}
        if analysis and phase == '结果已拉取':
            analysis_fields = {'analysis_phase': analysis['state'], 'analysis_tasks': task_counts(analysis),
                               'analysis_handoffs': analysis['handoffs'],
                               'workspace_blocked': analysis['workspace_blocked'],
                               'analysis_shared_workspaces': analysis['shared_workspaces'],
                               'analysis_blocked': analysis['blocked'], 'analysis_redactions': analysis['redactions'],
                               'analysis_candidates_remaining': bool(next_candidate(
                                   config, store, key, {**state, 'observation': data if step == 'observe' else previous},
                                   analysis))}
        return {'phase': phase, 'action': step, 'exit_code': code, 'last_event_id': current, 'artifact': artifact,
                **analysis_fields, 'terminal_basis': (data if step == 'observe' else previous or {}).get('effective_terminal_basis'),
                'watch_started_at': state.get('completed_at') if state.get('completed_evaluation') == evaluation(reader, data if step == 'observe' else previous or {}) else store.events(key, kinds=['workflow_result'], latest=True)[0]['created_at']}


def loop(config, reader_factory, *, max_ticks=None, on_sleep=None, expected_event=None):
    if max_ticks is not None and (type(max_ticks) is not int or max_ticks < 1):
        raise FlowError(2, 'invalid_max_ticks')
    stop = threading.Event()
    old_handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, lambda *_: stop.set())
    results, contention = [], 0
    contention_id, contention_start, completed_start = None, None, None
    starved_written = False
    try:
        with OperationLock(config.data_root, 'loop', 'singleton'):
            while not stop.is_set() and (max_ticks is None or len(results) < max_ticks):
                try:
                    result = tick(config, reader_factory, loop_driven=True, expected_event=expected_event)
                    if expected_event is not None:
                        expected_event = result['last_event_id']
                    contention = 0
                    contention_id, contention_start, starved_written = None, None, False
                except FlowError as error:
                    uncounted = bool(error.details.get('intervening_event'))
                    if (expected_event is not None or error.reason not in {'operation_locked', 'state_busy', 'stale_head'}):
                        raise
                    if contention_id is None:
                        contention_id, contention_start = uuid.uuid4().hex, time.monotonic()
                    if not uncounted:
                        contention += 1
                    result = {'phase': '构建中', 'exit_code': 6, 'action': 'skipped', 'skip_count': contention,
                              'skip_reason': error.reason, 'uncounted': uncounted, 'contention_id': contention_id}
                    starved = uncounted and time.monotonic() - contention_start >= config.raw['loop']['max_uncounted_skip_s']
                    if contention == 3 or (starved and not starved_written):
                        key = build_key(reader_factory())
                        try:
                            with EventStore(config.data_root) as store:
                                write_todos(store, command_context('workflow.loop'), store.head(), key,
                                    [{'reason': 'loop_contention' if contention == 3 else 'loop_starved',
                                      'basis_version': contention_id, 'cause': error.reason}], config, retry=True)
                            starved_written |= starved
                        except FlowError as failure:
                            raise FlowError(6, failure.reason, contention_reason=error.reason, contention_id=contention_id) from None
                results.append(result)
                if result['phase'] == '已作废' or result.get('next_round_bound') or contention == 3:
                    break
                if result['exit_code'] not in {0, 3, 5} and result['action'] != 'skipped':
                    break
                if max_ticks is not None and len(results) == max_ticks:
                    break
                if result['phase'] == '结果已拉取' and result.get('terminal_basis'):
                    completed_start = seconds(result['watch_started_at']) if result.get('watch_started_at') else completed_start or time.time()
                    if (not result.get('analysis_candidates_remaining')
                            and time.time() - completed_start >= config.raw['poll']['post_terminal_watch_s']):
                        break
                else:
                    completed_start = None
                if on_sleep:
                    on_sleep()
                interval = config.raw['poll']['stopped_interval_s'] if result['phase'] in {'停止推进', '结果已拉取'} else config.raw['poll']['interval_s']
                if result.get('analysis_candidates_remaining'):
                    interval = config.raw['poll']['interval_s']
                if result.get('uncounted'):
                    interval = config.raw['poll']['retry_after_event_s']
                stop.wait(interval)
    finally:
        for sig, previous in old_handlers.items():
            signal.signal(sig, previous)
    final = results[-1] if results else {'exit_code': 0, 'phase': '构建中'}
    return {**final, 'ticks': len(results), 'interrupted': stop.is_set(), 'tick_results': results}


def status(config, reader=None):
    with EventStore(config.data_root) as store:
        if reader is None:
            return {'last_event_id': store.head()}
        key = build_key(reader)
        state = projection(config, store, key)
        observation = state['observation'] or {}
        analysis = state.get('analysis')
        # Projection has already verified the report, logs and registered task inputs.
        # Code changes can require a new observation for tick without undoing that result.
        current_tasks = analysis and (analysis['pending'] or analysis['received'])
        if (state['phase'] == '结果已拉取' and not current_tasks
                and state['completed_evaluation'] != evaluation(reader, observation)):
            state['phase'] = '构建中'
        todos = state['todos']
        if state['phase'] == '停止推进':
            closed = {event['payload'].get('todo_key') for event in store.events(key, kinds=['inbox_closed'])}
            for todo in monitor_todos(config, store, key, observation):
                if todo_key(key, todo) not in closed:
                    todos.append(todo)
        result = {'phase': state['phase'], 'last_event_id': store.head(), 'todos': todos}
        request = bound_request(config, store, key)
        if request:
            result.update(request_reason=request.get('reason'), submit_reason=request.get('submit_reason'))
        if analysis:
            result.update(analysis_phase=analysis['state'], analysis_tasks=task_counts(analysis),
                          analysis_blocked=analysis['blocked'], analysis_redactions=analysis['redactions'],
                          workspace_blocked=analysis['workspace_blocked'],
                          analysis_shared_workspaces=analysis['shared_workspaces'])
            result['todos'].extend(analysis['blocked'] + analysis['redactions'])
        return result


def inbox(config):
    with EventStore(config.data_root) as store:
        return {'artifact': write_inbox(store, config), 'last_event_id': store.head()}
