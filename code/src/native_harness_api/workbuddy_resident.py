"""Run independent WorkBuddy sessions against one owned Named Pipe listener."""
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from threading import Event, Thread
import time
from uuid import uuid4

from .contracts import pre_prompt_abort_result
from .native_trial_runtime import _tools, _QUARANTINED_ENGINES, _QUARANTINED_PROFILES
from .public_sfe_adapter import _owned_cleanup_confirmed, project_workbuddy_node_result
from .stage_timing import begin_stage, end_stage, timed_stage, trace_enabled
from .supervised_acp_transport import SupervisedACPTransport, TransportError
from .windows_job import WindowsJobError
from .workbuddy_node_assets import PIPE_ADAPTER_ID
from .workbuddy_node_session import WorkBuddyNodeOwnedSession, WorkBuddyWarmupSession
from .workbuddy_sandbox_center import WorkBuddySandboxCenter
from .workbuddy_chat import effective_output_limit, workbuddy_output_environment


def project_resident_result(value, model):
    if type(value) is dict and value == {'stopped_before_relay': True} and value['stopped_before_relay'] is True:
        return pre_prompt_abort_result(False)
    return project_workbuddy_node_result(value, model)


class ResidentWorkBuddy:
    # Measured first empty-session background work settled in 18–20 seconds.
    STARTUP_SETTLE_SECONDS = 35
    STARTUP_QUIET_SECONDS = 2

    def __init__(self, target, cleanup_timeout, *, borrow_center=False, warm_output_tokens=None):
        self.target = target
        self.cleanup_timeout = cleanup_timeout
        self.borrow_center = borrow_center
        self.profile = self.host = self.token_file = None
        self.center = None
        self.task_workspace = None
        self.readers = []
        self.marked = self.ready = self.blocked = self.rotate = False
        self.relay_uncertain = False
        self.max_output_tokens = effective_output_limit(warm_output_tokens)

    def _verify_assets(self):
        _tools()
        from public_harness_runtime_assets import verify_node_runtime_assets, workbuddy_command

        with timed_stage('workbuddy.verify_assets'):
            assets = verify_node_runtime_assets(self.target.assets_root, adapter_id=PIPE_ADAPTER_ID)
            return assets, workbuddy_command(assets)

    def _mark(self):
        self.marked = True

    @staticmethod
    def _drain(stream):
        try:
            while stream.read(4096):
                pass
        except OSError:
            pass

    def prepare(self):
        if self.blocked:
            raise RuntimeError('RESIDENT_WORKBUDDY_CLEANUP_UNCONFIRMED')
        if self.ready:
            if (not self.rotate and self.host.observe()['host_exited'] is False
                    and (self.center is None or not self.center.exited.is_set())):
                return
            if not self.close():
                raise RuntimeError('RESIDENT_WORKBUDDY_CLEANUP_UNCONFIRMED')
        try:
            with timed_stage('workbuddy.resident_start'):
                self._start()
        except BaseException:
            self.close()
            raise

    def _start(self):
        recipe = self.target.recipe
        _, _, open_profile = _tools()
        assets, command = self._verify_assets()
        executable, relay, launcher, *args = command
        with timed_stage('workbuddy.resident_profile'):
            self.profile = open_profile(Path(recipe['profile_path']))
        if (self.profile.state != 'authenticated_confirmed' or self.profile.root.name != recipe['profile_id']
                or self.profile.expected_account_digest != recipe['account_fingerprint']):
            raise ValueError('Resident WorkBuddy profile binding mismatch')

        workspace = self.profile.root / 'workspace' / ('resident-' + uuid4().hex)
        workspace.mkdir()
        name = 'native-harness-workbuddy-' + token_hex(12)
        self.token_file = workspace / 'listener.token'
        with self.token_file.open('x', encoding='ascii') as stream:
            stream.write(token_hex(32))
        with timed_stage('workbuddy.resident_profile_mark'):
            env = self.profile.begin_node_execution(assets['host_node'], before_mark=self._mark)
        if self.borrow_center:
            self.center = WorkBuddySandboxCenter()
            with timed_stage('workbuddy.sandbox_center_start'):
                address = self.center.start([executable, relay, '--sandbox-center', launcher], workspace, env)
            env = {**env, 'SANDBOX_CENTER_IPC_ADDRESS': address}
        env = workbuddy_output_environment(env, self.max_output_tokens)
        self.relay_env = {**env, 'NATIVE_HARNESS_RESIDENT_PIPE': name,
                          'NATIVE_HARNESS_RESIDENT_TOKEN_FILE': str(self.token_file)}
        self.relay_command = [executable, relay, '--connect-resident', launcher]
        self.product_version = assets['product_version']
        self.host = SupervisedACPTransport()
        with timed_stage('workbuddy.resident_listener_spawn'):
            self.host.start([executable, relay, '--serve', launcher, *args,
                             '--listen', 'ws+unix:////./pipe/' + name + ':/rpc',
                             '--ws-auth', 'capability-token', '--ws-token-file', str(self.token_file)], workspace, env)
        for stream in (self.host.stdout, self.host.stderr):
            thread = Thread(target=self._drain, args=(stream,), daemon=True)
            thread.start()
            self.readers.append(thread)

        warmup = WorkBuddyWarmupSession(SupervisedACPTransport(), on_ready=self._bind_startup,
                                      retain_verified_uid=self.borrow_center, product_version=self.product_version)
        empty = workspace / 'warmup'
        empty.mkdir()
        with timed_stage('workbuddy.resident_warmup'):
            self._check_startup_session(warmup, empty, model_id=self.target.binding.native_model)
        if not self._session_stopped('startup', timeout=self.STARTUP_SETTLE_SECONDS,
                                     quiet=self.STARTUP_QUIET_SECONDS) or self.rotate:
            raise RuntimeError('RESIDENT_WORKBUDDY_STARTUP_JOB_UNCONFIRMED')
        if self.center is not None and not self.center.healthy():
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_SCOPE_UNCONFIRMED')
        self.ready = True

    def _bind_startup(self, protocol):
        if self.center is not None:
            try:
                with timed_stage('workbuddy.sandbox_center_prepare'):
                    self.center.bind(protocol.verified_uid)
            finally:
                protocol.verified_uid = None
        processes, _ = self.host.census()
        self.baseline = frozenset(identity for identity in processes if identity[0] == self.host.pid)
        if len(self.baseline) != 1:
            raise RuntimeError('RESIDENT_WORKBUDDY_NOT_READY')

    def _retain_unclosed_relay(self, probe):
        if probe.transport.observe().get('cleanup_complete') is not True:
            self.relay_uncertain = True
            _QUARANTINED_ENGINES.append(probe)

    def _check_startup_session(self, probe, workspace, *, model_id):
        try:
            result = probe.run(self.relay_command, workspace, self.relay_env, workspace=str(workspace),
                               model_id=model_id, prompt=None, expected_account_digest=self.profile.expected_account_digest,
                               timeout=120, cleanup_timeout=self.cleanup_timeout)
        finally:
            self._retain_unclosed_relay(probe)
        session = result['session']
        if (self.relay_uncertain or result['fault'] is not None or session['protocol_ready'] is not True
                or session['account_verified'] is not True or not _owned_cleanup_confirmed(result)
                or session['prompt_intent_issued'] is not False
                or session['model_confirmed'] is not True or session['session_close_acknowledged'] is not True):
            raise RuntimeError('RESIDENT_WORKBUDDY_NOT_READY')

    def _session_stopped(self, phase, *, timeout=None, quiet=0):
        timing = begin_stage('workbuddy.resident_job_census', phase=phase)
        deadline = time.monotonic() + (min(2, self.cleanup_timeout / 4) if timeout is None else timeout)
        quiet_total = None
        quiet_since = 0
        decision = 'unexpected_error'
        active_count = job_total = None
        try:
            while True:
                active_count = job_total = None
                try:
                    active, job_total = self.host.census()
                    active_count = len(active)
                except WindowsJobError as error:
                    if error.code == 'PROCESS_TRACKING_UNCONFIRMED':
                        decision = 'tracking_unconfirmed'
                        return False  # The Job retains this fault for its whole lifetime.
                    decision = 'census_unavailable'
                    quiet_total = None
                except TransportError:
                    decision = 'transport_unavailable'
                    return False
                else:
                    if active == self.baseline:
                        now = time.monotonic()
                        if quiet_total != job_total:
                            quiet_total, quiet_since = job_total, now
                        if now - quiet_since >= quiet:
                            # Leave headroom for one task's descendants in the existing Job tracker.
                            self.rotate = job_total >= 2048
                            decision = 'rotation_due' if self.rotate else 'baseline_restored'
                            return True
                        decision = 'baseline_not_quiet'
                    elif not self.baseline.issubset(active):
                        decision = 'baseline_missing'
                        return False
                    else:
                        decision = 'additional_processes'
                        quiet_total = None
                if time.monotonic() >= deadline:
                    return False
                time.sleep(.1 if quiet else .02)
        finally:
            end_stage(timing, decision=decision, active_count=active_count, job_total=job_total,
                      baseline_count=len(self.baseline))

    @contextmanager
    def prepare_task(self, *, max_output_tokens=None):
        """Prepare an independent workspace before claiming the offer."""
        with timed_stage('workbuddy.task_preflight'):
            limit = effective_output_limit(max_output_tokens)
            if limit != self.max_output_tokens:
                with timed_stage('workbuddy.output_limit_rotate'):
                    if not self.close():
                        raise RuntimeError('RESIDENT_WORKBUDDY_CLEANUP_UNCONFIRMED')
                    self.max_output_tokens = limit
            self.prepare()
            with timed_stage('workbuddy.profile_workspace'):
                workspaces = self.profile.execution_workspace()
            with timed_stage('workbuddy.process_baseline'):
                if (not self._session_stopped('preflight') or self.rotate
                        or self.center is not None and not self.center.healthy()):
                    raise RuntimeError('RESIDENT_WORKBUDDY_NOT_IDLE')
            workspace = workspaces / ('request-' + uuid4().hex)
            workspace.mkdir()
            self.task_workspace = workspace
        try:
            yield
        finally:
            self.task_workspace = None

    def invoke(self, *, execution_timeout, model_id, messages, on_event=None, cancellation=None, max_output_tokens=None,
               mcp_handoff=None):
        workspace, self.task_workspace = self.task_workspace, None
        if not self.ready or workspace is None or len(messages) != 1 or messages[0]['role'] != 'user':
            raise ValueError('One bound user prompt and a ready listener are required')
        if effective_output_limit(max_output_tokens) != self.max_output_tokens:
            return {'stopped_before_relay': self.close()}
        try:
            idle = (self.host.census()[0] == self.baseline
                    and (self.center is None or self.center.healthy()))
        except (WindowsJobError, TransportError):
            idle = False
        if not idle:
            # No relay for this grant has been constructed. Only whole-Job stop
            # proof may convert this local abort into an authoritative result.
            return {'stopped_before_relay': self.close()}
        keep = False
        retirement = 'relay_or_turn_unconfirmed'
        engine = None
        result = None
        if self.center is not None:
            cancellation = _CancelOnCenterExit(self.center.exited, cancellation)
        try:
            engine = WorkBuddyNodeOwnedSession(SupervisedACPTransport(),
                                              product_version=self.product_version, trace_pipe=trace_enabled())
            result = engine.run(self.relay_command, workspace, self.relay_env,
                                workspace=str(workspace), model_id=model_id, prompt=messages[0]['content'],
                                expected_account_digest=self.profile.expected_account_digest,
                                timeout=execution_timeout, cleanup_timeout=self.cleanup_timeout,
                                cancellation=cancellation, on_event=on_event,
                                **({} if mcp_handoff is None else {'mcp_handoff': mcp_handoff}))
            if self.center is not None and self.center.exited.is_set():
                retirement = 'sandbox_center_lost'
                result['fault'] = 'RESIDENT_WORKBUDDY_SANDBOX_CENTER_LOST'
            elif result.get('cleanup_not_required') is True:
                keep = True
            elif result['fault'] is None and _owned_cleanup_confirmed(result):
                retirement = 'job_census'
                keep = self._session_stopped('post_turn')
                if self.center is not None and not self.center.healthy():
                    keep = False
                    retirement = 'sandbox_center_lost'
                    result['fault'] = 'RESIDENT_WORKBUDDY_SANDBOX_CENTER_LOST'
        finally:
            if not keep:
                if engine is not None and (result is None or not _owned_cleanup_confirmed(result)):
                    self._retain_unclosed_relay(engine)
                with timed_stage('workbuddy.resident_retire', reason=retirement):
                    clean = self.close()
                if not clean and result is not None:
                    result['fault'] = 'RESIDENT_WORKBUDDY_CLEANUP_UNCONFIRMED'
        return result

    def close(self):
        self.ready = False
        if self.blocked:
            return False
        if self.profile is None:
            return True
        clean = host_complete = self.host is None
        center_complete = self.center is None
        try:
            try:
                if self.host is not None:
                    clean, host_complete = self._stop_host()
            finally:
                if self.center is not None:
                    center_complete = self.center.close(self.cleanup_timeout)
            clean = clean and center_complete and not self.relay_uncertain
            if host_complete and center_complete and not self.relay_uncertain and self.token_file is not None:
                self.token_file.unlink(missing_ok=True)
            if self.marked:
                if clean:
                    self.profile.finish_execution(cleanup_confirmed=True)
                else:
                    self.profile.quarantine()
        except Exception:
            clean = False
        finally:
            if host_complete and center_complete and not self.relay_uncertain:
                self.profile.close()
            else:
                _QUARANTINED_PROFILES.append(self.profile)
                if not host_complete:
                    _QUARANTINED_ENGINES.append(self.host)
                if not center_complete:
                    _QUARANTINED_ENGINES.append(self.center)
            self.profile = self.host = self.token_file = None
            self.center = None
            self.readers.clear()
            self.marked = False
            self.blocked = not clean
        return clean

    def _stop_host(self):
        deadline = time.monotonic() + self.cleanup_timeout
        natural = False
        try:
            self.host.stdin.close()
            grace = deadline - self.cleanup_timeout / 2
            while time.monotonic() < grace:
                state = self.host.observe()
                if state['host_exited'] and state['owned_job_empty']:
                    natural = state['host_exit_code'] == 0
                    break
                time.sleep(.02)
        except Exception:
            pass  # The owner must still try whole-Job cleanup.
        state = self.host.close(timeout=max(0, deadline - time.monotonic()))
        for reader in self.readers:
            reader.join(max(0, deadline - time.monotonic()))
        complete = (state['owned_job_empty'] is True and state['cleanup_complete'] is True
                    and all(not reader.is_alive() for reader in self.readers))
        return natural and complete, complete


class _CancelOnCenterExit(Event):
    def __init__(self, center_exit, requested):
        super().__init__()
        self.center_exit = center_exit
        self.requested = requested

    def is_set(self):
        return self.center_exit.is_set() or (self.requested is not None and self.requested.is_set())
