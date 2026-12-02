"""Scripted protocol and pure gate checks. Browser request counts live in B2c."""
import copy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from test_batch3a11b2a import CTX,REC,Processes
from test_batch3a11b1 import B1Case
from helpers import REPO
from vd_cosmos_core import submit_once as once, submit_sessions as sessions, submit_flow as flow, submit_model as model
from vd_cosmos_core.submit_browser_contract import SEED,structure,readback,multipart,verify_parts,accepted_location
from vd_cosmos_core.submit_gate import Gate,pattern
from vd_cosmos_core.submit_config import PROPERTIES
from vd_cosmos_core.state import EventStore
from vd_cosmos_core.errors import FlowError
from vd_cosmos_submit.browser_scripts import arguments
from vd_cosmos_submit.playwright_driver import settings,environment

class FakeDriver:
    def __init__(self,case,status='accepted'):
        self.case=case;self.status=status;self.closed=False;self.clicks=0;self.bad_last=False;self.reads=0
        self.snap={'target':case.config.raw['submit']['target_config'],'hidden':'id1_hf_0','controls':[]}
        for seed in SEED:
            c=dict(seed,value=case.form()[seed['label']])
            self.snap['controls'].append(c)
    def open(self,expose,confirm):expose()
    def snapshot(self):
        self.reads+=1;s=copy.deepcopy(self.snap)
        if self.bad_last and self.reads>=3:s['controls'][0]['value']='changed'
        return s
    def fill(self,i,value):self.snap['controls'][i]['value']=value
    def serialize_check(self,*a,**kw):return {'verified':False,'reason':'fixture_encoding_pending'}
    def records(self):return []
    def release(self,*args):
        with EventStore(self.case.config.data_root) as store:self.case.assertEqual(len(store.events(kinds=['click_intent'])),1)
        self.clicks+=1
        if self.status=='crash':raise RuntimeError('fixture')
        return self.status
    def close(self):self.closed=True

class B2bTests(B1Case):
    def setup_flow(self):
        r=model.create_request(self.config,CTX,self.form(),'fixture');s=sessions.start(self.config,r,CTX,Processes());return r,s,FakeDriver(self)
    def test_rehearsal_never_clicks_and_closes_profile(self):
        r,s,d=self.setup_flow();result=flow.execute(self.config,r,s,CTX,d,lambda _:r['digest'][:12],self.reader,rehearse=True)
        self.assertTrue(result['rehearsed']);self.assertEqual(d.clicks,0);self.assertTrue(d.closed)
        with EventStore(self.config.data_root) as store:self.assertFalse(store.events(kinds=['click_intent']))
    def test_recorder_receipts_before_and_after_fill_are_digest_only(self):
        from vd_cosmos_core.files import digest

        for refused in (False, True):
            with self.subTest(refused=refused):
                r, s, driver = self.setup_flow()
                driver.snap['ks_palette'] = {'choices': [{'text': 'fixture-option-private', 'value': '1'}],
                                             'selection': [], 'recorder': 'fixture-before'}
                fill = driver.fill

                def fill_with_recorder(index, value):
                    fill(index, value)
                    driver.snap['ks_palette']['recorder'] = 'fixture-after'

                driver.fill = fill_with_recorder
                seen = []

                def confirm(payload):
                    seen.append(payload)
                    return r['digest'][:12]

                with patch.object(driver, 'serialize_check', return_value={'verified': True, 'ks_encoding': 'ids'},
                                  side_effect=FlowError(4, 'ks_mapping_unregistered') if refused else None):
                    if refused:
                        result = self.fails(4, flow.execute, self.config, r, s, CTX, driver, confirm,
                                            self.reader, rehearse=True).details
                        self.assertEqual(seen, [])
                    else:
                        rehearsal = flow.execute(self.config, r, s, CTX, driver, confirm, self.reader, rehearse=True)
                        result = rehearsal['evidence']
                        self.assertEqual(seen[0]['serialization'], result)
                        self.assertNotIn('fixture-option-private', str(seen))
                self.assertEqual(result['ks_recorder'],
                                 {stage: {'length': len(value), 'sha256': digest(value)}
                                  for stage, value in [('before', b'fixture-before'), ('after', b'fixture-after')]})
                self.assertNotIn('fixture-before', str(result))
                self.assertNotIn('fixture-after', str(result))

    def test_browser_result_keeps_account_evidence_after_a_later_failure(self):
        from vd_cosmos_submit.playwright_driver import Driver
        evidence={'matched':True,'element':{'tag':'a','id':'logout','class':''},
                  'container':{'tag':'nav','id':'profile','class':''},'container_text':'fixture-user Sign Out'}
        for failed in (False,True):
            driver=Driver(self.config,{})
            def operation(*args,**kwargs):
                driver.gate.records.append({'account_check':evidence})
                if failed:raise FlowError(5,'form_unrecognized')
                return {'exit_code':0}
            with patch.object(flow,'execute',side_effect=operation):
                args=(SimpleNamespace(rehearse=True),{},CTX,lambda _:None,self.reader)
                if failed:
                    result=self.fails(5,driver.operate,*args).details
                else:
                    result=driver.operate(*args)
            self.assertEqual(result['account_check'],evidence)
    def test_form_extra_control_wrong_target_and_sensitive_form_rejected(self):
        r,s,d=self.setup_flow()
        for snap in (dict(d.snap,target='other'),dict(d.snap,password_present=True),dict(d.snap,controls=d.snap['controls'][:-1])):self.fails(4 if snap.get('password_present') else 5,structure,self.config,snap)
        self.fails(4,arguments,'snapshot',target='x',selector='input')
    def test_confirmation_refusal_and_last_readback_change_never_click(self):
        r,s,d=self.setup_flow()
        error=self.fails(3,flow.execute,self.config,r,s,CTX,d,lambda _:'wrong',self.reader,rehearse=True)
        self.assertEqual(error.reason,'digest_confirmation_required')
        self.assertEqual(error.details['todo']['expected'],r['digest'][:12])
        self.assertTrue(d.closed)
    def test_intent_rechecks_version_session_duplicate_and_foreign_exposure(self):
        r,s,d=self.setup_flow();sessions.expose(self.config,s,CTX)
        changed=model.mutate(self.config,r['request_id'],r['version'],CTX,{'reason':'change'},kind='submit_outcome')
        self.fails(6,flow.intent,self.config,r,s,CTX,None,{})
        flow.intent(self.config,changed,s,CTX,None,{})
        self.fails(6,flow.intent,self.config,model.read(self.config,r['request_id']),s,CTX,None,{})
    def test_real_outcome_preserves_reused_request_reason_and_digest(self):
        r, session, driver = self.setup_flow()
        reused = model.create_request(self.config, CTX, self.form(), 'fixture real submit reason')
        self.assertEqual(reused['request_id'], r['request_id'])
        self.config.raw['submit']['property_map_confirmed'] = True
        with patch('vd_cosmos_core.submit_flow.wire_values', return_value={}):
            result = flow.execute(self.config, reused, session, CTX, driver, lambda _: r['digest'][:12],
                                  self.reader, rehearse=False, submit_reason='fixture real submit reason')
        self.assertEqual(result['status'], 'accepted')
        saved = model.read(self.config, r['request_id'])
        self.assertEqual((saved['reason'], saved['submit_reason'], saved['digest']),
                         ('fixture', 'fixture real submit reason', r['digest']))
        with EventStore(self.config.data_root) as store:
            outcomes = store.events(kinds=['submit_outcome'])
        self.assertEqual(outcomes[-1]['payload']['changes']['submit_reason'], 'fixture real submit reason')

    def test_result_crash_is_uncertain_no_second_click(self):
        r,s,d=self.setup_flow();d.status='crash';self.config.raw['submit']['property_map_confirmed']=True
        with patch('vd_cosmos_core.submit_flow.wire_values',return_value={}):
            with self.assertRaises(RuntimeError):flow.execute(self.config,r,s,CTX,d,lambda _:r['digest'][:12],self.reader,rehearse=False)
        self.assertEqual(model.read(self.config,r['request_id'])['status'],'uncertain');self.assertTrue(d.closed);self.assertEqual(d.clicks,1)
        self.fails(6,model.create_request,self.config,CTX,self.form(),'again')
    def test_accepted_records_mapping_task_and_final_readback_blocks_change(self):
        r,s,d=self.setup_flow();self.config.raw['submit']['property_map_confirmed']=True;d.bad_last=True
        self.fails(5,flow.execute,self.config,r,s,CTX,d,lambda _:r['digest'][:12],self.reader,rehearse=False);self.assertEqual(d.clicks,0)
        s=sessions.start(self.config,r,CTX,Processes());d=FakeDriver(self)
        with patch('vd_cosmos_core.submit_flow.wire_values',return_value={}):result=flow.execute(self.config,r,s,CTX,d,lambda _:r['digest'][:12],self.reader,rehearse=False)
        self.assertEqual(result['status'],'accepted');self.assertTrue(model.read(self.config,r['request_id'])['mapping_pending'])
    def test_second_process_profile_lock_never_starts_session(self):
        import subprocess,sys,os
        code="from vd_cosmos_core.config import load_config;from vd_cosmos_core.submit_sessions import target_lock;from vd_cosmos_core.errors import FlowError;import sys;\ntry:\n with target_lock(load_config(sys.argv[1])): sys.exit(0)\nexcept FlowError as e: sys.exit(e.code)"
        with sessions.target_lock(self.config):
            child=subprocess.run([sys.executable,'-c',code,str(self.path)],capture_output=True,text=True,timeout=10)
        self.assertEqual(child.returncode,6,child.stderr)
        with EventStore(self.config.data_root) as store:self.assertFalse(store.events(kinds=['submit_session_started']))
    def test_password_autofill_flag_and_rehearsal_never_arms(self):
        r,s,d=self.setup_flow();self.fails(4,structure,self.config,dict(d.snap,password_autofill=True))
        gate=Gate(self.config,rehearse=True);gate.recording=False;self.fails(4,gate.arm,{},'hf',intent_recorded=True)
    def test_fixed_script_registered_digest_and_exception_redaction(self):
        from vd_cosmos_submit import browser_scripts
        from vd_cosmos_submit.playwright_driver import Driver
        from hashlib import sha256
        self.assertEqual(sha256(browser_scripts.SCRIPT.encode()).hexdigest(),browser_scripts.DIGEST)
        args = browser_scripts.arguments('scroll_run', target='root/PRODUCT/fixture/RELEASE')
        self.assertEqual(args['operation'], 'scroll_run')
        self.fails(4, browser_scripts.arguments, 'scroll_run', target='root/PRODUCT/fixture/RELEASE', selector='button')
        r,s,d=self.setup_flow();driver=Driver(self.config,s)
        with patch('vd_cosmos_submit.playwright_driver.submit_flow.execute',side_effect=RuntimeError('synthetic auth parameter')):
            try:driver.operate(SimpleNamespace(rehearse=True),r,CTX,lambda _:None,self.reader)
            except FlowError as e:self.assertEqual(e.reason,'browser_operation_failed');self.assertNotIn('synthetic',str(e.as_dict()))
            else:self.fail('exception escaped')
    def test_browser_settings_env_and_static_negatives(self):
        self.config.raw['submit']['browser_executable']='/bin/true'
        with patch.dict('os.environ',{'DEBUG':'fixture','PWDEBUG':'fixture','DISPLAY':':9'}):
            env=environment(self.config,self.root);self.assertNotIn('DEBUG',env);self.assertNotIn('PWDEBUG',env);self.assertEqual(env['DISPLAY'],':9')
        for key in ('trace','record_har_path','record_video_dir'):
            self.config.raw['submit'][key]='enabled';self.fails(4,settings,self.config,headless=True);del self.config.raw['submit'][key]
        spec=importlib.util.spec_from_file_location('boundary',REPO/'vd-cosmos-core/scripts/check_submit_boundary.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
        for code in ('page.screenshot()','page.evaluate(source)','context.cookies()','context.new_cdp_session(page)','launch(record_har_path="file")'):
            with self.assertRaises(ValueError):mod.validate(code)
    def test_network_observation_is_allowed_only_in_the_adapter(self):
        spec = importlib.util.spec_from_file_location('boundary', REPO/'vd-cosmos-core/scripts/check_submit_boundary.py')
        boundary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(boundary)
        observation = "self._cdp.send('Network.enable', {'maxPostDataSize': 0})"
        boundary.validate(observation, adapter=True)
        self.assertEqual({method for method in boundary.CDP if method.startswith('Network.')}, {'Network.enable'})
        with self.assertRaises(ValueError):
            boundary.validate(observation)
        with self.assertRaises(ValueError):
            boundary.validate("self._cdp.send('Network.getResponseBody')", adapter=True)

    def test_browser_window_boundary_allows_only_literal_normal_restores(self):
        spec = importlib.util.spec_from_file_location('boundary', REPO/'vd-cosmos-core/scripts/check_submit_boundary.py')
        boundary = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(boundary)
        boundary.validate("self._cdp.send('Browser.getWindowForTarget')", adapter=True)
        restore = "self._cdp.send('Browser.setWindowBounds', {'windowId': info['windowId'], 'bounds': {'windowState': 'normal'}})"
        boundary.validate(restore, adapter=True)
        for script in (
            restore.replace("'normal'", "'minimized'"),
            restore.replace("'normal'", "state"),
            restore.replace("'windowState': 'normal'", "'windowState': 'normal', 'width': 300"),
            "self._defer(self._cdp, 'send', 'Browser.setWindowBounds', args)",
        ):
            with self.subTest(script=script), self.assertRaises(ValueError):
                boundary.validate(script, adapter=True)
        with self.assertRaises(ValueError):
            boundary.validate(restore)

    def test_manual_action_resolution_preserves_history(self):
        r,s,d=self.setup_flow()
        with EventStore(self.config.data_root) as store:store.append(CTX,'manual_action_pending',{'target':model.target(self.config)},store.head(),operation_id=s['operation_id'])
        model.resolve(self.config,REC,session=s['operation_id'],mode='no-manual-action',reason='checked history',checked_at='2026-11-14')
        with EventStore(self.config.data_root) as store:self.assertEqual(len(store.events(kinds=['manual_action_pending'])),1)

class GateTests(B1Case):
    def gate(self,rehearse=True):
        g=Gate(self.config,rehearse=rehearse);g.phase='business';return g
    def test_default_blocks_human_navigation_popups_iframe_ws(self):
        g=self.gate();origin=g.origin
        for kw in ({},{'main_frame':False},{'resource':'WebSocket'},{'resource':'ServiceWorker'}):self.assertFalse(g.request(origin+'/overview/1','GET',**kw))
        self.assertFalse(g.request('https://foreign.example.invalid/path','GET'))
    def test_auth_callback_only_host_path_no_body_or_secret_records(self):
        g=Gate(self.config,rehearse=True);self.config.raw['submit']['auth_paths']=[{'host':'auth.example.invalid','path':'/callback','method':'POST'}]
        self.assertTrue(g.request('https://auth.example.invalid/callback?opaque=value','POST',body=b'NEVER_READ'))
        self.assertEqual(g.records,[]);g.phase='business';self.assertFalse(g.request('https://auth.example.invalid/callback','POST'))
    def test_recording_blocks_even_exact_callbacks_and_submit_fatal(self):
        g=self.gate();url=g.origin+'/wicket/page?1-2.IBehaviorListener.0-form-editor-content-basicProperties-1-property-editor-editor-input'
        self.assertFalse(g.request(url, 'POST', ajax=True))
        self.assertFalse(g.records)
        g.filling = ('form-editor-content-basicProperties-1-property-editor-editor-input', 'field', '')
        self.assertFalse(g.request(url, 'POST', ajax=True))
        self.assertEqual(g.records[-1]['classification'], 'callback_candidate')
        self.assertFalse(g.request(g.origin+'/wicket/page?1-3.IFormSubmitListener-form','POST'));self.assertEqual(g.fatal,'submission_during_recording')
    def test_callback_scope_values_duplicates_and_one_request_budget(self):
        url = self.gate().origin + '/wicket/page?1-2.IBehaviorListener.0-form-field'
        kw = {'content_type': 'application/x-www-form-urlencoded', 'ajax': True}
        for body in (b'field=x&field=x', b'field=y', b'other=x'):
            gate = self.gate()
            gate.recording = False
            gate.s['gate_patterns'] = [pattern(url, 'POST')]
            gate.filling = ('form-field', 'field', 'x')
            self.assertFalse(gate.request(url, 'POST', body=body, **kw))

        gate = self.gate()
        gate.recording = False
        gate.filling = ('form-field', 'field', 'x')
        self.assertTrue(gate.request(url, 'POST', body=b'field=x', **kw))
        self.assertFalse(gate.request(url, 'POST', body=b'field=x', **kw))
        self.assertEqual(gate.fatal, 'unregistered_callback')

    def test_unregistered_callback_is_fatal_in_real_mode(self):
        gate = self.gate(False)
        gate.recording = False
        gate.filling = ('form-editor-content-basicProperties-0-property-editor-editor-wrapper-select',
                        'build_type', '1')
        url = gate.origin + '/wicket/page?1-2.IBehaviorListener.0-' + gate.filling[0]
        self.assertFalse(gate.request(url, 'POST', body=b'build_type=1',
                                      content_type='application/x-www-form-urlencoded', ajax=True))
        self.assertEqual(gate.fatal, 'unregistered_callback')
        self.assertFalse(gate.sent)

    def test_one_intent_token_and_multipart_content_check(self):
        g=self.gate(False);g.recording=False;body=b'--B\r\nContent-Disposition: form-data; name="field"\r\n\r\nx\r\n--B\r\nContent-Disposition: form-data; name="hf"\r\n\r\n\r\n--B--\r\n'
        url=g.origin+'/wicket/page?1-2.IFormSubmitListener-form';kw={'body':body,'content_type':'multipart/form-data; boundary=B'}
        self.assertFalse(g.request(url,'POST',**kw));g.arm({'field':'x'},'hf',intent_recorded=True);self.assertTrue(g.request(url,'POST',**kw));self.assertFalse(g.request(url,'POST',**kw))
        g=self.gate(False);g.recording=False;g.arm({'field':'changed'},'hf',intent_recorded=True);self.assertFalse(g.request(url,'POST',**kw));self.assertEqual(g.fatal,'blocked_before_send')
    def test_multipart_duplicate_file_parts_and_hidden_registration(self):
        body=b'--B\r\nContent-Disposition: form-data; name="x"; filename="f"\r\n\r\nx\r\n--B--\r\n';self.fails(4,multipart,body,'multipart/form-data; boundary=B')
        self.fails(4,verify_parts,self.config,{'x':'v','hf':'changed'},{'x':'v'},'hf')
        self.fails(4,verify_parts,self.config,{'x':'v','hf':'','other':'x'},{'x':'v'},'hf')
    def test_redirect_never_accepts_post_or_wrong_host_and_no_follow_success(self):
        g=self.gate(False);url=g.origin+'/wicket/page?1-2.IFormSubmitListener-form';target='/overview/'+g.s['target_config_id']
        self.assertTrue(accepted_location(self.config,url,target));self.assertFalse(accepted_location(self.config,url,target+'?x=1'));self.assertFalse(accepted_location(self.config,url,'https://foreign.example.invalid'+target))
        self.assertFalse(g.response(url,302,target));self.assertFalse(g.response(url,307,url))
