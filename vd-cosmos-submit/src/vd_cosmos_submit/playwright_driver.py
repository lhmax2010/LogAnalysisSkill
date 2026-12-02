"""The only optional Playwright adapter. No public page/context escape hatch."""
# Callback rule: never call a sync Playwright method from a registered callback.
# WebSockets remain unconnected. Other callbacks schedule coroutine work on the
# adapter's existing loop and return immediately; only the main flow may wait.
import asyncio
from dataclasses import dataclass, field
import inspect
import os
import re
from pathlib import Path
import time
from urllib.parse import urlsplit
from vd_cosmos_core.errors import FlowError
from vd_cosmos_core import submit_sessions, submit_flow, submit_model, browser_temp
from vd_cosmos_core.export import check_content
from vd_cosmos_core.submit_gate import Gate, address, request_evidence, static_key
from vd_cosmos_core.submit_browser_contract import accepted_location, multipart_line_endings, wire_values, verify_parts
from vd_cosmos_core.submit_terminal import confirmation_error
from vd_cosmos_core.submit_config import SECRET_NAME
from vd_cosmos_core.files import digest, json_bytes
from .browser_scripts import SCRIPT, DIGEST, arguments


POPUP_SANDBOX = 'sandbox allow-scripts allow-forms allow-same-origin'
POPUP_GUARD = """(() => {
    const opensWindow = target => !["", "_self", "_top", "_parent"].includes((target || "").toLowerCase());
    const baseTarget = () => document.querySelector("base[target]")?.target;
    Object.defineProperty(window, "open", {
        value: () => null, configurable: false, writable: false
    });
    const preventNewWindow = event => {
        const target = event.composedPath().find(node => node instanceof HTMLAnchorElement
            || node instanceof HTMLAreaElement);
        if (target && (opensWindow(target.target || baseTarget())
            || event.ctrlKey || event.metaKey || event.shiftKey || event.button === 1)) {
            event.preventDefault();
        }
    };
    window.addEventListener("click", preventNewWindow, true);
    window.addEventListener("auxclick", preventNewWindow, true);
    window.addEventListener("submit", event => {
        if (opensWindow(event.submitter?.formTarget || event.target.target || baseTarget())) {
            event.preventDefault();
        }
    }, true);
})();"""


def environment(config,profile,temp_dir=None):
    # DEBUG can cause protocol traffic to be printed by the driver itself.
    env={k:v for k,v in os.environ.items() if not any(x in k.upper() for x in ('DEBUG','TRACE','HAR','PLAYWRIGHT','PW_'))}
    env['VD_BROWSER_EXECUTABLE']=config.raw['submit']['browser_executable']
    env['VD_BROWSER_OWNER']=str(os.getpid());env['VD_BROWSER_START']=submit_sessions.Processes().identity(os.getpid())
    if temp_dir is not None:
        env.update(TMPDIR=str(temp_dir), TMP=str(temp_dir), TEMP=str(temp_dir))
    return env


def settings(config,*,headless=False):
    s=config.raw['submit'];exe=Path(s.get('browser_executable',''))
    if not exe.is_file() or not os.access(exe,os.X_OK):raise FlowError(6,'existing_browser_required')
    if not headless and not os.environ.get('DISPLAY'):raise FlowError(6,'display_required')
    if any(s.get(k) for k in ('record_har_path','record_video_dir','trace','tracing','storage_state','debug','screenshots')):raise FlowError(4,'browser_recording_forbidden')
    return exe


def launch_diagnostic(config, error, stage):
    """Pre-navigation errors only; check the whole message before truncation."""
    kind=type(error).__name__
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}',kind):kind='Exception'
    try:
        message=str(error)
        allowed=check_content(message.encode('utf-8'),config)['allowed']
        if not check_content(kind.encode('utf-8'),config)['allowed']:kind='Exception'
        if re.search(r'(?i)(?:password|passwd|token|secret|authorization)\s*[=:]',message):allowed=False
        # Even unregistered query parameters and cookie diagnostics are withheld.
        if re.search(r'(?i)\bcookies?\b|(?:https?|wss?)://[^\s<>]+[?#]|["\'](?:profile|credentials_enable_service)["\']\s*:',message):allowed=False
        detail='\n'.join(line[:600] for line in message.splitlines()[:3]) if allowed else 'detail withheld'
        if not check_content(detail.encode('utf-8'),config)['allowed']:detail='detail withheld'
    except Exception:
        detail='detail withheld'
    return {'exception_type':kind,'stage':stage,'detail':detail}


_MISSING_FETCH_ID = re.compile(r'(?:invalid|unknown) (?:interception|request) ?id\.?', re.I)


def fetch_error(config, command, error):
    """Extract only a safe protocol message from the adapter's exception wrapper."""
    kind = type(error).__name__
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', kind):
        kind = 'Exception'
    protocol = re.fullmatch(r'(?:(?:[A-Za-z_][A-Za-z0-9_.]*)?: )?Protocol error \('
                            + re.escape(command) + r'\): (.+)', str(error))
    if protocol is None:
        return {'error_type': kind, 'error_message': 'protocol message unavailable'}
    message = protocol[1]
    if _MISSING_FETCH_ID.fullmatch(message):
        return {'error_type': kind, 'error_message': message}
    safe = (re.fullmatch(r'[A-Za-z0-9 .,?!()-]+', message)
            and not SECRET_NAME.search(message)
            and not re.search(r'\b(?:headers?|bodies|body|authorization|sso|credentials?)\b', message, re.I))
    if safe:
        try:
            safe = check_content(message.encode('ascii'), config)['allowed']
        except FlowError:
            safe = False
    return {'error_type': kind, 'error_message': message[:120] if safe else 'protocol message withheld'}


def hub_path_shape(evidence):
    """Bounded hub-only URL shape. Drop matrix parameters and opaque segments."""
    def segment_shape(segment):
        segment = segment.partition(';')[0]
        if (not re.fullmatch(r'[A-Za-z0-9._~-]{0,40}', segment) or SECRET_NAME.search(segment)
                or re.fullmatch(r'(?=.*[a-fA-F])[0-9a-fA-F]{16,}', segment)):
            return '<redacted>'
        return re.sub(r'[0-9]+', 'N', segment)

    path = '/'.join(segment_shape(segment) for segment in (evidence['path'] or '').split('/'))
    keys = [re.sub(r'[0-9]+', 'N', key) if not SECRET_NAME.search(key) else '<redacted>'
            for key in evidence['query_keys']]
    return (path + ('?' + '&'.join(keys) if keys else ''))[:80]


@dataclass
class Flight:
    key: tuple
    evidence: dict
    started_at: float
    announced: bool
    generation: int
    fetch_id: str | None = None
    decision: str = 'none'
    loader_id: str | None = None
    network_events_seen: list[str] = field(default_factory=list)
    http_status: int | None = None
    from_cache: bool = False


@dataclass
class DocumentResponse:
    flight: Flight
    after_sample: int
    acknowledged: bool = False


@dataclass
class Pause:
    owner: object
    stage: str
    request_id: object
    shape: dict
    deadline: float
    evidence: dict
    timer: object = None
    task: object = None
    timeline: dict = None
    started: bool = False
    reported: bool = False
    teardown: bool = False
    flight: Flight | None = None
    main_document: bool = False
    document_response: bool = False
    callback_record: dict | None = None


class Driver:
    pause_timeout_s = 10
    quiet_window_s = 1.5
    quiet_timeout_s = 30
    callback_timeout_s = 15
    window_restore_timeout_s = 5

    def __init__(self,config,session,*,headless=False,local_origin=None):
        self.config=config;self.session=session;self.headless=headless;self.local_origin=local_origin
        self._pw=None;self._context=None;self._browser=None;self._targets=None;self._page=None;self._cdp=None;self.gate=None;self._result=None;self._fatal=None;self._submission_id=None
        self._pauses={};self._seen_pauses=set();self._paused_count=0;self._resolved_count=0;self._forced_closed=0;self._gone_before_decision=0
        self._pause_fault=False;self._closing=False;self._tearing_down=False;self._emergency_close=False;self._cancelled_on_close=0
        self._deferred=set();self._pause_timeline=[];self._response_redirects=set()
        self._in_flight={};self._ended_before_start=set();self._network_started=0;self._network_finished=0
        self._loader_id = None
        self._loader_generations = {}
        self._loader_sample = self._loader_sampled = 0
        self._document_generation = 0
        self._document_responses = {}
        self._observed_loader = None
        self._superseded_flights = {}
        self._superseded_requests = []
        self._last_activity=time.monotonic()
        self._fill_callback = None
    def operate(self,args,request,context,confirm,reader_factory):
        self.gate=Gate(self.config,rehearse=args.rehearse,local_origin=self.local_origin)
        try:
            result=submit_flow.execute(self.config,request,self.session,context,self,confirm,reader_factory,rehearse=args.rehearse,
                                       submit_reason=None if args.rehearse else getattr(args, 'reason', None))
            self._check_pause_fault()
            return dict(result,**self._operation_evidence())
        except FlowError as error:
            if error.reason != 'paused_request_unresolved':self._check_pause_fault()
            raise FlowError(error.code,error.reason,**{**error.details,**self._operation_evidence()}) from None
        except Exception:
            self._check_pause_fault()
            raise FlowError(5,'browser_operation_failed',**self._operation_evidence()) from None
    def launch(self,*,rehearse=True):
        settings(self.config,headless=self.headless)
        profile=submit_sessions.profile_path(self.config,self.session)
        profile.mkdir(mode=0o700,parents=True,exist_ok=True);profile.chmod(0o700)
        default=profile/'Default';default.mkdir(mode=0o700,exist_ok=True)
        (default/'Preferences').write_text('{"credentials_enable_service":false,"profile":{"password_manager_enabled":false},"autofill":{"profile_enabled":false,"credit_card_enabled":false}}')
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:raise FlowError(6,'playwright_runtime_missing') from None
        self.gate=self.gate or Gate(self.config,rehearse=rehearse,local_origin=self.local_origin)
        temp_dir=browser_temp.create(profile)
        stage='start'
        try:
            self._pw=sync_playwright().start()
            wrapper=Path(__file__).resolve().parents[2]/'scripts/browser_child.py'
            stage='launch'
            self._browser=self._pw.chromium.launch(executable_path=str(wrapper),headless=self.headless,chromium_sandbox=True,
                env={**environment(self.config,profile,temp_dir),'VD_BROWSER_PROFILE':str(profile)},
                ignore_default_args=['--password-store=basic','--use-mock-keychain'],
                args=['--disable-save-password-bubble','--disable-background-networking','--disable-sync','--disable-default-apps','--disable-quic','--disable-http2','--disable-session-crashed-bubble'])
            self._context=self._browser.new_context(service_workers='block',accept_downloads=False)
            self._context.add_init_script(script=POPUP_GUARD)
            stage='new_page'
            self._page=self._context.pages[0] if self._context.pages else self._context.new_page()
            stage='route'
            self._context.route_web_socket('**/*',self._websocket)
            self._context.on('page',self._new_page)
            stage='cdp'
            self._cdp=self._context.new_cdp_session(self._page)
            tree = self._cdp.send('Page.getFrameTree')
            self._frame = tree['frameTree']['frame']['id']
            self._main_frame = self._page.main_frame
            self._observe_main_loader(0, tree)
            self._page.on('framenavigated', self._main_frame_navigated)
            self._target_id=self._cdp.send('Target.getTargetInfo')['targetInfo']['targetId']
            self._cdp.on('Fetch.requestPaused',self._paused)
            self._cdp.on('Network.requestWillBeSent', self._network_start)
            self._cdp.on('Network.responseReceived', self._network_response)
            self._cdp.on('Network.requestServedFromCache', self._network_cache)
            self._cdp.on('Network.loadingFinished', self._network_end)
            self._cdp.on('Network.loadingFailed', self._network_failed)
            self._cdp.send('Network.enable', {'maxPostDataSize': 0})
            self._targets=self._browser.new_browser_cdp_session()
            self._targets.on('Target.attachedToTarget',self._attached_target)
            self._targets.send('Target.setAutoAttach',{'autoAttach':True,'waitForDebuggerOnStart':True,
                'flatten':True,'filter':[{'type':'page'}]})
            stage='fetch_enable'
            sent_at = time.monotonic()
            self._cdp.send('Fetch.enable',{'patterns':[{'urlPattern':'*','requestStage':'Request'}]})
        except Exception as error:
            details=launch_diagnostic(self.config,error,stage)
            if stage == 'fetch_enable':
                self._pause_timeline.append({'stage': stage, 'command': 'Fetch.enable', 'sent_at': sent_at,
                                             'acked_at': None, **fetch_error(self.config, 'Fetch.enable', error)})
                details.update(self._operation_evidence())
            try:self.close()
            except FlowError:details['cleanup']='unverified; recovery required'
            if stage=='launch' and re.search(r'(?i)sandbox|zygote_host_impl_linux|operation not permitted.*user.?namespace',str(error)):
                raise FlowError(6,'browser_sandbox_unavailable',**details) from None
            raise FlowError(5,'browser_start_failed',**details) from None
    def _defer(self, owner, method, *args, pause=None, continuing=False, on_result=None):
        """One guarded bridge to Playwright's coroutine implementation, no _sync.

        The sync facade has no public non-waiting send. Fail closed if the
        installed adapter lacks this bridge; never fall back to a blocking call.
        """
        coroutine=None
        try:
            if method not in {'close','send'}:raise ValueError()
            impl=owner._impl_obj;function=getattr(impl,method)
            if not inspect.iscoroutinefunction(function) or not impl._loop.is_running():raise ValueError()
            coroutine=function(*args) if pause is None else self._dispatch_pause(pause,function,args,continuing)
            task=impl._loop.create_task(coroutine)
            self._deferred.add(task)
            if pause is None:
                task.add_done_callback(lambda done: self._deferred_done(done, on_result))
            else:
                pause.timeline['decision_at']=time.monotonic()
                pause.task=task
                task.add_done_callback(lambda done:self._pause_done(pause,done))
        except Exception:
            if coroutine is not None:coroutine.close()
            if pause is None:self._fatal='browser_callback_dispatch_failed'
            elif continuing:self._expire_pause(pause)
            else:self._lose_pause(pause)
    def _deferred_done(self, task, on_result=None):
        self._deferred.discard(task)
        if task.cancelled():return
        error = task.exception()
        if self._closing:return
        if error is not None:
            self._fatal = 'browser_callback_dispatch_failed'
        elif on_result is not None:
            try:
                on_result(task.result())
            except (KeyError, TypeError, ValueError):
                self._fatal = 'browser_callback_dispatch_failed'
    def pause_counts(self):
        return {'paused':self._paused_count,'resolved':self._resolved_count,
                'pending':len(self._pauses),'closed_unconfirmed':self._forced_closed,
                'cancelled_on_close':self._cancelled_on_close,
                'gone_before_decision':self._gone_before_decision}
    def _operation_evidence(self):
        details={'pause_counts':self.pause_counts(),'pause_timeline':self._pause_timeline,
                 'superseded_by_navigation': len(self._superseded_requests),
                 'superseded_requests': list(self._superseded_requests)}
        if self.gate is not None:
            if self.gate.request_records:details['request_records']=self.gate.request_records
            for record in reversed(self.gate.records):
                if 'account_check' in record:
                    details['account_check']=record['account_check']
                    break
        return details
    def _check_pause_fault(self):
        if self._pause_fault:
            raise FlowError(4,'paused_request_unresolved',**self._operation_evidence(),
                            gate_records=self.gate.records if self.gate is not None else [])
    def _url_shape(self,url):
        u=urlsplit(url)
        hub=self.gate is not None and self.gate.is_hub(u)
        path='unregistered'
        if hub:
            if u.path in {'/','/dashboard','/signin','/sso-initiate','/sso-login','/wicket/page'}:path=u.path
            elif re.fullmatch(r'/overview/[0-9]+',u.path):path='/overview/<id>'
            elif static_key(u.path) in self.gate.static_keys:path='registered_static'
        return {'scheme':u.scheme if u.scheme in {'http','https'} else 'other','origin':'hub' if hub else 'other',
                'path':path,'has_query':bool(u.query)}
    def _start_flight(self, key, url, method, resource, *, announced):
        shape = self._url_shape(url)
        evidence = request_evidence(url, method, resource, 'none')
        details = {'origin': shape['origin'], 'method': evidence['method'],
                   'resource_type': evidence['resource_type'], 'host_class': 'other'}
        if shape['origin'] == 'hub':
            details.update(host_class='hub', path_shape=hub_path_shape(evidence))
        else:
            details['path'] = 'unregistered'
            host = urlsplit(url).netloc
            if self.gate is not None and any(entry['host'] == host for entry in self.gate.s.get('auth_paths', [])):
                details['host_class'] = 'auth'
        now = time.monotonic()
        flight = Flight(key, details, now, announced, self._flight_generation())
        self._in_flight[key] = flight
        self._network_started += 1
        self._last_activity = now
        return flight

    def _flight_generation(self):
        # A new document can start requests before its commit callback reaches
        # Python. Protect those requests as part of the upcoming generation.
        return self._document_generation + bool(self._document_responses)

    def _finish_flight(self, flight):
        if flight is None or self._in_flight.get(flight.key) is not flight:
            return
        del self._in_flight[flight.key]
        if flight.key[0] == 'network' and not flight.announced:
            self._ended_before_start.add(flight.key)
        self._network_finished += 1
        self._last_activity = time.monotonic()

    def _main_frame_navigated(self, frame):
        if frame != self._main_frame or self._closing:
            return
        # The Playwright event is a wakeup only. Read the committed loader
        # from the page CDP session without calling sync APIs in the callback.
        self._loader_sample += 1
        sample = self._loader_sample
        self._last_activity = time.monotonic()
        self._defer(self._cdp, 'send', 'Page.getFrameTree',
                    on_result=lambda tree: self._observe_main_loader(sample, tree))

    def _observe_main_loader(self, sample, tree):
        if sample < self._loader_sampled:
            return
        self._loader_sampled = sample
        frame = tree['frameTree']['frame']
        loader = frame.get('loaderId')
        if frame['id'] != self._frame or not loader:
            return
        if sample == 0:
            self._loader_id = loader
            self._loader_generations[loader] = self._document_generation
            return
        self._observed_loader = (sample, loader)
        self._commit_document()

    def _commit_document(self):
        if self._observed_loader is None:
            return
        sample, loader = self._observed_loader
        if loader == self._loader_id:
            return
        eligible = [(rid, response) for rid, response in self._document_responses.items()
                    if response.after_sample < sample]
        match = next(((rid, response) for rid, response in reversed(eligible)
                      if response.flight.loader_id == loader), None)
        if match is None and len(eligible) == 1 and eligible[0][1].flight.loader_id is None:
            # Without Network metadata, accept only an unambiguous correlation
            # between a continued top-level response and the subsequent commit.
            match = eligible[0]
        if match is None or not match[1].acknowledged:
            return

        committed_id, response = match
        self._document_generation += 1
        self._loader_id = loader
        self._loader_generations[loader] = self._document_generation
        response.flight.generation = self._document_generation
        for rid in tuple(self._document_responses):
            del self._document_responses[rid]
            if rid == committed_id:
                break
        for flight in tuple(self._in_flight.values()):
            flight.generation = self._loader_generations.get(flight.loader_id, flight.generation)
            self._retire_old_flight(flight)

    def _retire_old_flight(self, flight):
        if flight.generation >= self._document_generation or self._in_flight.get(flight.key) is not flight:
            return
        paused = any(pause.flight is flight for pause in self._pauses.values())
        evidence = self._flight_evidence(flight, time.monotonic(), paused=paused)
        self._superseded_requests.append({**evidence, 'resolution': 'superseded_by_navigation'})
        self._superseded_flights[flight.key] = flight
        self._finish_flight(flight)

    def _network_start(self, event):
        key = ('network', event['requestId'])
        if key in self._ended_before_start:
            self._ended_before_start.remove(key)
            return
        flight = self._in_flight.get(key)
        if flight and ('redirectResponse' not in event or not flight.announced):
            # Fetch may arrive first. Count a network ID once per redirect hop.
            flight.announced = True
        else:
            self._finish_flight(flight)
            request = event['request']
            flight = self._start_flight(key, request['url'], request['method'], event.get('type', 'Other'),
                                        announced=True)
        flight.loader_id = event.get('loaderId') or flight.loader_id
        flight.generation = self._loader_generations.get(flight.loader_id, flight.generation)
        self._network_event(flight, 'requestWillBeSent')
        if self._document_responses:
            self._commit_document()
        self._retire_old_flight(flight)

    @staticmethod
    def _network_event(flight, name):
        if name not in flight.network_events_seen:
            flight.network_events_seen.append(name)

    def _network_end(self, event, name='loadingFinished'):
        flight = self._in_flight.get(('network', event['requestId']))
        if flight is not None:
            self._network_event(flight, name)
            self._finish_flight(flight)

    def _network_failed(self, event):
        self._network_end(event, 'loadingFailed')

    def _network_response(self, event):
        flight = self._in_flight.get(('network', event['requestId']))
        if flight is None:
            return
        response = event['response']
        status = response.get('status')
        if isinstance(status, (int, float)) and 100 <= status <= 599:
            flight.http_status = int(status)
        flight.from_cache |= response.get('fromDiskCache') is True
        self._network_event(flight, 'responseReceived')
        if 'requestServedFromCache' in flight.network_events_seen:
            self._finish_flight(flight)

    def _network_cache(self, event):
        flight = self._in_flight.get(('network', event['requestId']))
        if flight is not None:
            flight.from_cache = True
            self._network_event(flight, 'requestServedFromCache')
            if 'responseReceived' in flight.network_events_seen:
                self._finish_flight(flight)

    def _flight_for_pause(self, event, url, method, resource, response_stage):
        network_id = event.get('networkId')
        fetch_id = event['requestId']
        key = ('network', network_id) if network_id else ('fetch', fetch_id)
        flight = self._in_flight.get(key)
        if not response_stage and flight and event.get('redirectedRequestId') == flight.fetch_id and flight.fetch_id:
            # When the new Fetch pause precedes Network's redirect, retire only the old hop.
            self._finish_flight(flight)
            flight = None
        if flight is None:
            flight = self._superseded_flights.get(key)
        if flight is None:
            flight = self._start_flight(key, url, method, resource, announced=False)
        elif flight.fetch_id is None and self._in_flight.get(key) is flight:
            flight.generation = self._loader_generations.get(flight.loader_id, self._flight_generation())
        flight.fetch_id = fetch_id
        return flight

    def _flight_evidence(self, flight, now, *, paused):
        if not flight.loader_id or flight.loader_id not in self._loader_generations:
            loader = 'unknown'
        else:
            loader = 'current' if flight.loader_id == self._loader_id else 'previous'
        return {**flight.evidence, 'age_s': round(now - flight.started_at, 3),
                'paused': paused, 'decision': flight.decision, 'loader': loader,
                'generation': flight.generation, 'current_generation': self._document_generation,
                'network_id_present': flight.key[0] == 'network',
                'network_events_seen': list(flight.network_events_seen),
                'http_status': flight.http_status, 'from_cache': flight.from_cache}

    def _in_flight_evidence(self, now):
        paused = {id(p.flight) for p in self._pauses.values()}
        return [self._flight_evidence(flight, now, paused=id(flight) in paused)
                for flight in self._in_flight.values()]

    def _begin_pause(self,owner,stage,request_id,url,method='GET',resource='Other'):
        key=(stage,request_id)
        if key in self._seen_pauses:
            return None
        self._seen_pauses.add(key)
        loop=asyncio.get_running_loop()
        try:shape=self._url_shape(url)
        except (TypeError,ValueError):shape={'path':'unrecognized'}
        pause=Pause(owner,stage,request_id,shape,loop.time()+self.pause_timeout_s,
                    request_evidence(url,method,resource,'paused_request_unresolved'),teardown=self._tearing_down)
        label=shape['path']
        if label=='registered_static':
            label=pause.evidence['path']
        pause.timeline={'paused_at':time.monotonic(),'decision_at':None,'sent_at':None,
                        'acked_at':None,'stage':stage,'path':label,'origin':shape.get('origin','other'),
                        'method':pause.evidence['method'],'resource_type':pause.evidence['resource_type']}
        if shape.get('origin') == 'hub' and label == 'unregistered':
            pause.timeline['path_shape'] = hub_path_shape(pause.evidence)
            # Keep the normalized resource path in local evidence only.
            # Exclude URL or matrix delimiters and apply the credential check.
            path = urlsplit(url).path
            if (re.fullmatch(r'/(?:[A-Za-z0-9_.$~+-]+/)*[A-Za-z0-9_.$~+-]+\.(?:js|css|png|gif|svg|woff2?|ttf)', path, re.I)
                    and check_content(path.encode('ascii'), self.config)['allowed']):
                pause.timeline['static_path'] = static_key(path)
        self._pause_timeline.append(pause.timeline)
        self._last_activity=time.monotonic()
        self._paused_count+=1
        self._pauses[key]=pause
        pause.timer=loop.call_at(pause.deadline,self._expire_pause,pause)
        return pause
    async def _dispatch_pause(self,pause,function,args,continuing):
        if continuing:
            if asyncio.get_running_loop().time()>=pause.deadline:
                self._expire_pause(pause)
                return
            if self._pause_fault or self._closing:
                self._fail_pause(pause)
                return
        pause.started=True
        pause.timeline.update(sent_at=time.monotonic(), command=args[0])
        failed = args[0] == 'Fetch.failRequest'
        if pause.flight is not None:
            pause.flight.decision = 'failed' if failed else 'continued'
        document = None
        if pause.document_response and args[0] == 'Fetch.continueResponse':
            document = DocumentResponse(pause.flight, self._loader_sample)
            self._document_responses[pause.request_id] = document
        try:
            await function(*args)
        except (Exception, asyncio.CancelledError) as error:
            if document is not None:
                self._document_responses.pop(pause.request_id, None)
            pause.timeline.update(fetch_error(self.config, args[0], error))
            raise
        pause.timeline['acked_at']=time.monotonic()
        if not failed and pause.callback_record is not None:
            pause.callback_record['classification'] = 'callback_sent'
        if failed and pause.timeline.get('captured_run'):
            pause.timeline['ack_latency_s'] = pause.timeline['acked_at'] - pause.timeline['sent_at']
        if document is not None:
            document.acknowledged = True
            self._commit_document()
        if failed:
            self._finish_flight(pause.flight)
    def _forget_pause(self,pause):
        self._pauses.pop((pause.stage,pause.request_id))
        pause.timer.cancel()
        self._last_activity=time.monotonic()
    def _resolve_pause(self,pause,*,cancelled_on_close=False):
        self._forget_pause(pause)
        self._resolved_count+=1
        if cancelled_on_close:self._cancelled_on_close+=1
    def _pause_done(self,pause,task):
        self._deferred.discard(task)
        error=None if task.cancelled() else task.exception()
        if self._pauses.get((pause.stage,pause.request_id)) is not pause or pause.task is not task:
            return
        if task.cancelled():
            self._lose_pause(pause)
        elif error:
            if pause.teardown and type(error).__name__=='TargetClosedError':
                self._resolve_pause(pause,cancelled_on_close=True)
            elif self._missing_noncritical_pause(pause):
                # Chrome removed this pause. The command did not release it.
                self._response_redirects.discard(pause.request_id)
                self._finish_flight(pause.flight)
                pause.timeline['resolution'] = 'gone_before_decision'
                self._gone_before_decision += 1
                self._resolve_pause(pause)
            else:
                self._lose_pause(pause)
        else:
            self._resolve_pause(pause)
    def _missing_noncritical_pause(self, pause):
        if pause.main_document or pause.request_id == self._submission_id:
            return False
        if self._submission_id is None and self.gate is not None and self.gate.sent:
            return False
        return _MISSING_FETCH_ID.fullmatch(pause.timeline.get('error_message', '')) is not None

    def _report_pause(self,pause):
        self._pause_fault=True
        self._fatal='paused_request_unresolved'
        if not pause.reported and self.gate is not None:
            self.gate.records.append({'reason':'paused_request_unresolved','stage':pause.stage,'url_shape':pause.shape})
            self.gate.request_records.append(pause.evidence)
        pause.reported=True
    def _fail_pause(self,pause):
        self._defer(pause.owner,'send','Fetch.failRequest',{'requestId':pause.request_id,'errorReason':'BlockedByClient'},pause=pause)
    def _expire_pause(self,pause):
        if self._pauses.get((pause.stage,pause.request_id)) is not pause:return
        if pause.task is not None and pause.task.done() and not pause.task.cancelled():
            self._pause_done(pause,pause.task)
            return
        self._report_pause(pause)
        if pause.started or self._emergency_close:
            self._lose_pause(pause)
            return
        if pause.task is not None and pause.task is not asyncio.current_task():pause.task.cancel()
        pause.timer.cancel()
        loop=asyncio.get_running_loop()
        pause.timer=loop.call_later(self.pause_timeout_s,self._lose_pause,pause)
        self._fail_pause(pause)
    def _lose_pause(self,pause):
        if self._pauses.get((pause.stage,pause.request_id)) is not pause:return
        self._report_pause(pause)
        self._forget_pause(pause)
        self._forced_closed+=1
        if pause.task is not None and not pause.task.done() and not pause.task.get_loop().is_closed():pause.task.cancel()
        # An acknowledgement can be lost after delivery. The main flow
        # closes the context rather than issuing another decision on this ID.
        self._emergency_close=True
    def _websocket(self,route):
        # Not connecting is the mock/block operation.
        if self.gate is not None and self.gate.dismissing:
            self.gate.reject_dismissal(route.url,'GET','WebSocket')
    def _new_page(self,page):
        if page!=self._page:self._defer(page,'close')
    def _attached_target(self,event):
        # Related targets are paused before executing page/worker code. Keep
        # them fail-closed, including their initial network request.
        target=event['targetInfo']
        if target['type']=='page' and target['targetId']!=self._target_id:
            self._defer(self._targets,'send','Target.closeTarget',{'targetId':target['targetId']})
    def _paused(self,event):
        rid=event['requestId'];r=event.get('request',{});url=r.get('url','');allow=False;blocked='BlockedByClient'
        response_stage='responseStatusCode' in event or 'responseErrorReason' in event
        resource=event.get('resourceType','Other')
        pause=self._begin_pause(self._cdp,'fetch_response' if response_stage else 'fetch_request',rid,url,r.get('method',''),resource)
        if pause is None:return
        frame_id = event.get('frameId')
        pause.main_document = resource == 'Document' and (not frame_id or frame_id == self._frame)
        try:
            pause.flight = self._flight_for_pause(event, url, r.get('method', ''), resource, response_stage)
            if self._pause_fault or self._closing:
                if self.gate.dismissing and not response_stage:
                    self.gate.record_request(url,r.get('method',''),resource,'gate_closed')
                self._fail_pause(pause);return
            if 'responseErrorReason' in event:
                self._fail_pause(pause);return
            method=r['method']
            previous=event.get('redirectedRequestId')
            if previous and previous not in self._response_redirects and not response_stage:
                if self.gate.dismissing:self.gate.reject_dismissal(url,method,resource)
                self._fail_pause(pause);return
            if previous and not response_stage:self._response_redirects.discard(previous)
            if response_stage:
                status=event['responseStatusCode']
                location=next((x['value'] for x in event.get('responseHeaders',[]) if x['name'].lower()=='location'),'')
                if self.gate.sent and rid==self._submission_id:
                    self._result='accepted' if status==302 and accepted_location(self.config,url,location) else 'uncertain'
                    allow=False
                else:allow=self.gate.response(url,status,location,main_document=event.get('frameId')==self._frame and resource=='Document',method=method,resource=resource)
                if allow and status in {301,302,303,307,308}:self._response_redirects.add(rid)
            elif self.gate.dismissing:
                ajax=any(k.lower()=='wicket-ajax' for k in r.get('headers',{}))
                allow=self.gate.request(url,method,resource=resource,ajax=ajax,main_frame=event.get('frameId')==self._frame)
            else:
                business=self.gate.phase=='business';u=urlsplit(url)
                # Authentication values are never accessed. Only the business form endpoint is decoded.
                inspect=business and u.path=='/wicket/page' and u.netloc==urlsplit(self.gate.origin).netloc
                headers={k.lower():v for k,v in r.get('headers',{}).items() if k.lower() in {'content-type','wicket-ajax'}} if inspect else {}
                run_ajax=business and self.gate.is_hub(u) and u.path==self.gate.overview and any(
                    k.lower()=='wicket-ajax' for k in r.get('headers',{}))
                body=r.get('postData','').encode() if inspect else b''
                captured=len(self.gate.run_candidates)
                callbacks = self.gate.callback_count
                allow=self.gate.request(url,method,resource=event.get('resourceType',''),body=body,content_type=headers.get('content-type',''),ajax=run_ajax or headers.get('wicket-ajax','').lower()=='true',main_frame=event.get('frameId')==self._frame)
                if allow and self.gate.callback_count > callbacks:
                    pause.callback_record = self.gate.records[-1]
                    self._fill_callback = pause
                if len(self.gate.run_candidates)>captured:
                    blocked = 'Aborted'
                    pause.timeline.update(captured_run=True, ack_latency_s=None)
                if allow and self.gate.sent and self._submission_id is None:self._submission_id=rid
            if not allow:
                self._defer(self._cdp,'send','Fetch.failRequest',
                            {'requestId':rid,'errorReason':blocked},pause=pause)
            elif response_stage:
                pause.document_response = (resource == 'Document' and frame_id == self._frame
                                           and status not in {204, 205, 301, 302, 303, 307, 308})
                options={'requestId':rid}
                if (event['responseStatusCode']==200 and resource=='Document'
                        and event.get('frameId')==self._frame):
                    # Chrome enforces this even if a popup would start its first
                    # navigation before the target attachment notification.
                    # Return original headers unchanged. No values are logged.
                    headers=[*event.get('responseHeaders',[]),
                        {'name':'Content-Security-Policy','value':POPUP_SANDBOX}]
                    options.update(responseCode=200,responsePhrase=event.get('responseStatusText') or 'OK',
                                   responseHeaders=headers)
                self._defer(self._cdp,'send','Fetch.continueResponse',options,pause=pause,continuing=True)
            else:
                options={'requestId':rid}
                if resource=='Document' or rid==self._submission_id:
                    options['interceptResponse']=True
                self._defer(self._cdp,'send','Fetch.continueRequest',options,pause=pause,continuing=True)
        except Exception:
            self._fatal='request_gate_failed'
            self.gate.record_request(url,r.get('method',''),resource,self._fatal)
            self._fail_pause(pause)
    def _check_gate(self):
        self._check_pause_fault()
        if self._fatal or self.gate.fatal:
            raise FlowError(4,self._fatal or self.gate.fatal,**self._operation_evidence())
    def _check(self):
        self._check_gate()
        self._check_manual_login()
        u=urlsplit(self._page.url)
        if self.gate.phase!='business' or u.scheme+'://'+u.netloc!=self.gate.origin or u.path!='/wicket/page' or not u.query.isdecimal():raise FlowError(4,'business_page_required')
    def open(self,expose,confirm):
        self.launch();expose()
        dashboard=self.gate.origin+'/dashboard';start=self.gate.origin+'/'
        self.gate.navigation(start,login_entry=True)
        try:self._page.goto(start,wait_until='domcontentloaded')
        except Exception:
            self._check_manual_login()
            if self._fatal:raise FlowError(5,self._fatal) from None
        deadline=time.monotonic()+self.config.raw['submit']['login_wait_s']
        while self.gate.phase!='account' or self._page.url!=dashboard:
            self._check_manual_login()
            if self._fatal or self.gate.fatal:raise FlowError(4,self._fatal or self.gate.fatal)
            if time.monotonic()>deadline:raise FlowError(3,'login_wait_expired')
            self._page.wait_for_timeout(100)
        self._page.wait_for_load_state('domcontentloaded')
        self._check_manual_login()
        self._check_account(dashboard)
        self.gate.verify_account()
        entry=self.gate.origin+'/overview/'+self.config.raw['submit']['target_config_id'];self.gate.navigation(entry)
        try:self._page.goto(entry,wait_until='domcontentloaded')
        except Exception:
            self._check_manual_login()
            raise FlowError(5,'target_navigation_failed') from None
        if self._page.url!=entry or self.gate.phase!='business':raise FlowError(5,'target_navigation_failed')
        self._wait_for_quiet(load=True)
        self._dismiss_notice(entry)
        self._run_editor(entry,confirm)
        self._check()
    def _manual_login_error(self):
        return FlowError(3,'hub_manual_login_page',todo={'reason':'hub_manual_login_page',
                        'message':'log in through SSO only; restart'})
    def _check_manual_login(self):
        url=self._page.url
        u=urlsplit(url)
        if self.gate.manual_login or self.gate.manual_url(u):raise self._manual_login_error()
        if self.gate.is_hub(u):
            try:probe=self._fixed_script('login_probe')
            except FlowError as err:
                # During auth, the document may be replaced as the probe runs.
                if err.reason=='fixed_script_failed' and self.gate.phase=='auth':return
                raise
            if probe['manual_login']:raise self._manual_login_error()
    def _run_probe(self, entry, operation):
        self._check_manual_login()
        self._check_gate()
        if self._page.url != entry:
            raise FlowError(5, 'target_navigation_failed')
        position = self._fixed_script(operation)
        if position.get('password_present'):
            raise self._manual_login_error()
        return position

    def _run_position(self, entry, operation='run_position'):
        self._check_gate()
        self._ensure_normal_window()
        position = self._run_probe(entry, operation)
        if not position['clear'] and position['reason'] == 'hit_outside_viewport':
            self._ensure_normal_window()
            self._run_probe(entry, 'scroll_run')
            self._wait_for_quiet()
            self._ensure_normal_window()
            position = self._run_probe(entry, 'run_position')
        if not position['clear']:
            hit_reason = position.pop('reason')
            raise FlowError(4, 'run_button_obscured', **position, hit_reason=hit_reason, window_state=self._window_state())
        return position

    def _run_click_position(self, entry):
        for _ in range(2):
            position = self._run_position(entry)
            state = self._window_state()
            if state == 'normal':
                return position['x'], position['y']
            # If the window changed during the probe, restore and re-prove the hit.
        raise self._run_window_error(state)

    def _wait_for_quiet(self,*,load=False):
        """Require a quiet window after load, counting network work between Fetch pauses."""
        start=time.monotonic()
        deadline=start+self.quiet_timeout_s
        phase = 'load' if load else 'quiet'
        try:
            self._check_gate()
            try:
                if load:
                    self._page.wait_for_load_state('load',timeout=max(1,int((deadline-time.monotonic())*1000)))
                    start=time.monotonic()
                    phase = 'quiet'
                while True:
                    self._check_gate()
                    now=time.monotonic()
                    if now>=deadline:raise FlowError(5,'target_page_not_quiet')
                    if (not self._in_flight and not self._pauses and self._loader_sampled == self._loader_sample
                            and now-max(start,self._last_activity)>=self.quiet_window_s):
                        return
                    self._page.wait_for_timeout(min(50,max(1,int((deadline-now)*1000))))
            except FlowError:raise
            except Exception:
                self._check_gate()
                raise FlowError(5,'target_page_not_quiet') from None
        except FlowError as error:
            raise FlowError(error.code, error.reason, **{**self._operation_evidence(), **error.details,
                            'wait_phase': phase, 'in_flight': len(self._in_flight),
                            'in_flight_requests': self._in_flight_evidence(time.monotonic()),
                            'requests_started': self._network_started, 'requests_finished': self._network_finished}) from None
    def _dismiss_notice(self,entry):
        self.gate.dismissing=True
        try:
            self._run_position(entry,'dismiss_notice')
            self._wait_for_quiet()
        finally:self.gate.dismissing=False
    def _run_editor(self,entry,confirm):
        # The first click is observed but never sent. Permission is for the exact GET only.
        self._wait_for_quiet(load=True)
        position = self._run_click_position(entry)
        self.gate.capture_run=True
        try:
            self._page.mouse.click(*position)
            deadline=time.monotonic()+5
            while not self.gate.run_candidates and not (self._fatal or self.gate.fatal) and time.monotonic()<deadline:
                self._page.wait_for_timeout(20)
        finally:self.gate.capture_run=False
        self._check_gate()
        if len(self.gate.run_candidates)!=1:raise FlowError(4,'run_pattern_unregistered')
        candidate={'method':'GET','path':self.gate.overview,'listener':'ILinkListener','behavior':None,'component':'run'}
        if confirm({'confirmation':'run','target':submit_model.target(self.config),'run_pattern':candidate,'confirm':'allow-run'})!='allow-run':
            raise confirmation_error('run','allow-run')
        position = self._run_click_position(entry)
        self.gate.allow_run(self.gate.run_candidates[0])
        self._page.mouse.click(*position)
        try:self._page.wait_for_url(re.compile(re.escape(self.gate.origin)+r'/wicket/page\?[0-9]+$'),timeout=5000)
        except Exception:
            self._check_manual_login()
            raise FlowError(5,'run_navigation_failed') from None
        self._wait_for_quiet(load=True)

    def _window_state(self):
        info = self._cdp.send('Browser.getWindowForTarget')
        state = info.get('bounds', {}).get('windowState')
        return state if state in ('normal', 'minimized', 'maximized', 'fullscreen') else 'unknown'

    @staticmethod
    def _run_window_error(state):
        return FlowError(3, 'run_window_not_normal', window_state=state,
                         todo={'reason': 'run_window_not_normal', 'message': 'restore the Chrome window and rerun'})

    def _ensure_normal_window(self):
        state = self._window_state()
        if state == 'normal':
            return
        info = self._cdp.send('Browser.getWindowForTarget')
        try:
            self._cdp.send('Browser.setWindowBounds', {'windowId': info['windowId'], 'bounds': {'windowState': 'normal'}})
        except Exception:
            # A window manager can reject the command. Only the observed state permits a click.
            self._check_gate()
        deadline = time.monotonic() + self.window_restore_timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            self._page.wait_for_timeout(min(100, max(1, int(remaining * 1000))))
            self._check_gate()
            state = self._window_state()
            if state == 'normal':
                return
        raise self._run_window_error(state)

    def _check_account(self, dashboard):
        account=self.config.raw['submit']['account']
        unmatched={'matched':False,'element':None,'container':None}
        evidence=unmatched
        if self.gate.phase=='account' and self._page.url==dashboard and not (self._fatal or self.gate.fatal):
            evidence=self._fixed_script('account',account=account)
            if evidence.get('password_present'):raise self._manual_login_error()
            if self._page.url!=dashboard:evidence=unmatched
        self.gate.records.append({'account_check':evidence})
        if not evidence['matched']:
            raise FlowError(3,'hub_account_mismatch',account_check=evidence,
                            todo={'reason':'hub_account_mismatch','message':f'log in as {account} or change submit.account'})
    def _fixed_script(self,operation,**kw):
        args=arguments(operation,target=self.config.raw['submit']['target_config'],**kw)
        if digest(SCRIPT.encode())!=DIGEST:raise FlowError(4,'fixed_script_digest_changed')
        try:value=self._page.evaluate(SCRIPT,args)
        except Exception:raise FlowError(5,'fixed_script_failed') from None
        submit_model.ensure_safe(self.config,value);return value
    def _script(self,operation,**kw):
        self._check();value=self._fixed_script(operation,**kw)
        if isinstance(value,dict) and value.get('form_unrecognized'):
            details = {key: fact for key, fact in value.items() if key != 'form_unrecognized'}
            raise FlowError(5, 'form_unrecognized', **details, **self._operation_evidence())
        if isinstance(value,dict) and value.get('password_present'):raise self._manual_login_error()
        return value
    def snapshot(self):return self._script('snapshot')
    def _wait_for_fill_callback(self, index, deadline):
        while True:
            self._check_gate()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FlowError(5, 'callback_timeout', control_index=index)
            pause = self._fill_callback
            if pause is not None and pause.timeline['acked_at'] is not None:
                # Use events for this callback's correlated Network request.
                # An acknowledgement alone only means Fetch released it.
                events = pause.flight.network_events_seen
                if 'loadingFinished' in events or 'loadingFailed' in events:
                    return
            self._page.wait_for_timeout(min(50, max(1, int(remaining * 1000))))

    def fill(self,index,value):
        snap=self.snapshot();c=snap['controls'][index]
        wire_value = value
        if c['kind'] == 'select':
            matches = [o['value'] for o in c['options'] if o['text'] == value]
            if len(matches) != 1:
                raise FlowError(4, 'enum_encoding_unregistered')
            wire_value = matches[0]
        component = 'form-' + c['name'].replace(':', '-')
        expects_callback = not self.gate.recording and any(
            pattern['component'] == component for pattern in self.gate.s['gate_patterns'])
        self.gate.filling = (component, c['name'], multipart_line_endings(wire_value))
        self.gate.callback_count = 0
        self._fill_callback = None
        try:
            deadline = time.monotonic() + self.callback_timeout_s
            self._script('fill', index=index, value=value)
            if expects_callback:
                self._wait_for_fill_callback(index, deadline)
            self._wait_for_quiet()
        except BaseException:
            # Keep attribution until teardown and refuse further callbacks.
            self.gate.fatal = self.gate.fatal or 'fill_aborted'
            raise
        else:
            self.gate.filling = None
            self._fill_callback = None
    def serialize_check(self,snapshot,form,*,rehearse):
        if self.gate.s['gate_patterns_confirmed']:
            self._wait_for_quiet()
        pairs=self._script('serialize')
        if len(dict(pairs))!=len(pairs):raise FlowError(4,'submit_parts_invalid')
        evidence = {}
        try:
            expected = wire_values(self.config, snapshot, form, rehearsal=rehearse, evidence=evidence)
        except FlowError as e:
            if not rehearse or e.reason == 'ks_mapping_unregistered':
                raise
            # No automatic registration. Record only digests, never guess encoding.
            return {**evidence, 'verified':False,'reason':e.reason,'parts':[{'name':k,'length':len(v),'sha256':digest(v.encode())} for k,v in pairs]}
        # The HTML multipart encoder converts line endings on the wire:
        # https://html.spec.whatwg.org/multipage/form-control-infrastructure.html#multipart-form-data
        # Apply that conversion here to DOM textarea entries only.
        textareas = {control['name'] for control in snapshot['controls'] if control['kind'] == 'textarea'}
        parts = {name: multipart_line_endings(value) if name in textareas else value for name, value in pairs}
        return {**evidence, 'verified': True, 'hidden_name': snapshot['hidden'],
                'parts': verify_parts(self.config, parts, expected, snapshot['hidden'], rehearsal=rehearse)}
    def records(self):return self.gate.records
    def release(self,expected,hidden):
        self._check();self.gate.arm(expected,hidden,intent_recorded=True)
        try:self._page.get_by_role('button',name='Ok',exact=True).click(timeout=10000)
        except Exception:pass
        deadline=time.monotonic()+15
        while not self._result and not self.gate.fatal and not self._pause_fault and time.monotonic()<deadline:self._page.wait_for_timeout(50)
        self._check_pause_fault()
        return 'blocked_before_send' if self.gate.fatal=='blocked_before_send' else self._result or 'uncertain'
    async def _join_deferred(self):
        tasks=tuple(self._deferred)
        if tasks:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)

    def close(self):
        failed=False
        self._closing=True
        try:
            deadline=time.monotonic()+2*self.pause_timeout_s
            while self._deferred and self._page is not None and time.monotonic()<deadline:
                try:self._page.wait_for_timeout(20)
                except Exception:break
            self._tearing_down=True
            if self._context:
                if self._deferred:self._context._sync(self._join_deferred())
                self._context.close()
                if self._deferred:self._context._sync(self._join_deferred())
        except Exception:
            failed=True
        finally:
            self._context=None
            if self._browser:
                try:self._browser.close()
                except Exception:failed=True
                self._browser=None
            if self._pw:
                try:self._pw.stop()
                except Exception:failed=True
                self._pw=None
            for pause in tuple(self._pauses.values()):
                if not failed and pause.teardown:self._resolve_pause(pause,cancelled_on_close=True)
                else:self._lose_pause(pause)
        profile=submit_sessions.profile_path(self.config,self.session)
        # Process identity/shutdown must be checked before deleting socket files.
        submit_sessions.Processes().close(profile)
        browser_temp.cleanup(profile)
        if failed:raise FlowError(6,'browser_cleanup_unverified')
        if self.gate is not None:
            self.gate.filling = None
        self._fill_callback = None
