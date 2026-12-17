"""Authenticated local console view of official WorkBuddy account readbacks."""
from contextlib import contextmanager
from functools import wraps
import hmac
from threading import Event, Lock, Thread
import time

from native_harness_api.errors import ChannelError
from native_harness_api.http_server import bearer
from public_harness_auth_status import RETAINED, bound_target, hold_retained, read_account, read_resident_account
from public_harness_login import RETAINED as LOGIN_RETAINED, _hold_retained as hold_login_retained
from workbuddy_account_actions import WorkBuddyAccountActions


VERIFIED = frozenset(('signed_in', 'signed_out', 'different_account'))


class WorkBuddyAuthConsole:
    def __init__(self, application, controller, config_path, *,
                 resident_reader=read_resident_account, profile_reader=read_account):
        self.application = application
        self.controller = controller
        self.target = bound_target(config_path)
        self.read_resident = resident_reader
        self.read_profile = profile_reader
        self.lock = Lock()
        # A Node cannot start the same profile while the standalone probe owns it.
        self.profile_gate = Lock()
        self.stopping = Event()
        self.resident = None
        self.runner_attached = False
        self.worker = None
        self.worker_cancel = None
        self.worker_profile = False
        self.source = None
        self.next_read = 0
        self.observation = None
        self.last_verified = None
        self.cleanup_uncertain = False
        self.accounts = WorkBuddyAccountActions(self, config_path)
        if self.target:
            controller.node = _ObservedNode(controller.node, self)

    def handle(self, method, path, headers, payload):
        if (method == 'GET' and path in ('/api/workbuddy-auth', '/api/workbuddy-auth/refresh')
                or method == 'POST' and path == '/api/workbuddy-auth/actions'):
            if not hmac.compare_digest(bearer(headers), self.controller.ui_token):
                raise ChannelError('UNAUTHORIZED', 401)
            if method == 'POST':
                with self.lock:
                    return 200, self.accounts.action(payload), {}
            return 200, self.snapshot(force=path.endswith('/refresh')), {}
        if (method == 'POST' and path.endswith('/control') and type(payload) is dict
                and payload.get('action') == 'online'):
            if not hmac.compare_digest(bearer(headers), self.controller.ui_token):
                raise ChannelError('UNAUTHORIZED', 401)
            with self.lock:
                if (self.accounts.thread or self.accounts.selected != 'bound'
                        or self.cleanup_uncertain):
                    raise ChannelError('WORKBUDDY_ACCOUNT_NOT_READY_FOR_NODE', 409)
                return self.application.handle(method, path, headers, payload)
        return self.application.handle(method, path, headers, payload)

    def _connection(self):
        resident = self.resident
        if resident is None or not resident.ready or resident.blocked:
            return None, None
        host = resident.host
        if host is None or resident.token_file is None:
            return None, None
        return host, (resident.relay_command, resident.token_file.parent, resident.relay_env)

    def _source(self):
        host, wire = self._connection()
        if host is not None:
            return host, wire
        if self.resident is not None or self.controller.fatal_cleanup:
            return None, None
        return 'retained_profile', None

    def _profile_idle(self):
        return self.controller.state == 'ready' if self.runner_attached else (
            self.controller.state not in ('starting', 'ready', 'working', 'recovering'))

    @staticmethod
    def retained_probe():
        return bool(RETAINED)

    @contextmanager
    def _profile_access(self, cancellation):
        with self.profile_gate:
            with self.lock:
                allowed = (self._source()[0] == 'retained_profile' and self._profile_idle()
                           and not cancellation.is_set() and not self.stopping.is_set())
            yield allowed

    def _cancel_profile_probe(self):
        if self.worker_profile:
            self.worker_cancel.set()

    def snapshot(self, *, force=False):
        if self.target is None:
            return {'status': 'unconfigured'}
        with self.lock:
            now = time.time()
            source, wire = self._source()
            if source != self.source:
                self.source = source
                self.observation = None
                self.next_read = 0
            if (source is not None and (wire is not None or self._profile_idle())
                    and self.worker is None and not self.stopping.is_set()
                    and not self.accounts.thread
                    and not self.cleanup_uncertain and (force or time.monotonic() >= self.next_read)):
                self.worker_cancel = Event()
                self.worker_profile = wire is None
                self.worker = Thread(target=self._observe, args=(source, wire, self.worker_cancel),
                                     name='workbuddy-auth-check')
                self.worker.start()
            if self.observation and now <= self.observation.get('expires_at', -1):
                value = dict(self.observation)
            else:
                value = {'status': 'checking' if self.worker is not None else 'unavailable'}
            if self.last_verified is not None:
                value['last_verified_at'] = self.last_verified
            return {**value, **self.accounts.view()}

    def _observe(self, source, wire, cancellation):
        interval = 12 if wire is not None else 60
        result = {'status': 'unavailable'}
        try:
            if wire is not None:
                result = self.read_resident(wire, self.target.recipe['account_fingerprint'], cancellation)
            else:
                result = self.read_profile(self.target, cancellation,
                                           profile_access=lambda: self._profile_access(cancellation))
        except Exception:
            result = {'status': 'unavailable'}
        finally:
            with self.lock:
                if result.get('reason') == 'CLEANUP_UNCONFIRMED' or RETAINED:
                    self.cleanup_uncertain = True
                    self.observation = None
                if (source == self.source and source == self._source()[0] and not cancellation.is_set()
                        and result.get('reason') != 'PROBE_DEFERRED'):
                    self.observation = {'status': result['status']}
                    if result['status'] in VERIFIED:
                        self.last_verified = self.observation['observed_at'] = result['observed_at']
                        self.observation['expires_at'] = result['observed_at'] + interval + 8
                    self.next_read = time.monotonic() + interval
                self.worker = None
                self.worker_cancel = None
                self.worker_profile = False

    def bind(self, runner):
        with self.lock:
            self._cancel_profile_probe()
            self.runner_attached = runner is not None
            self.resident = runner.resident if runner is not None else None
            self.source = None
            self.observation = None
            self.next_read = 0

    def close(self):
        self.stopping.set()
        with self.lock:
            worker = self.worker
            account_worker = self.accounts.thread
            if self.accounts.interaction:
                self.accounts.interaction.cancel_requested = True
            if self.worker_cancel is not None:
                self.worker_cancel.set()
        if worker is not None:
            worker.join()
        if account_worker is not None:
            account_worker.join()
        if LOGIN_RETAINED:
            hold_login_retained()
        if RETAINED:
            hold_retained()


class _ObservedNode:
    def __init__(self, node, status):
        self.node = node
        self.status = status

    def __getattr__(self, name):
        return getattr(self.node, name)

    def runner(self, environment=None):
        with self.status.lock:
            self.status._cancel_profile_probe()
        with self.status.profile_gate:
            runner = self.node.runner(environment)
            self.status.bind(runner)
        return _ObservedRunner(runner, self.status)


class _ObservedRunner:
    def __init__(self, runner, status):
        self.runner = runner
        self.status = status
        if runner.resident is None:
            start_task = runner.adapter.start

            @wraps(start_task)
            def start(*args, **kwargs):
                with status.lock:
                    status._cancel_profile_probe()
                with status.profile_gate:
                    return start_task(*args, **kwargs)

            runner.adapter.start = start

    def __getattr__(self, name):
        return getattr(self.runner, name)

    def close(self):
        try:
            self.runner.close()
        finally:
            self.status.bind(None)
