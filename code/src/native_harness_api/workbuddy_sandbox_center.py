"""Own the pinned WorkBuddy Sandbox Center in a separate Windows Job."""
import json
from queue import Empty, Queue
import re
from threading import Event, Thread
import time

from .supervised_acp_transport import SupervisedACPTransport, TransportError
from .windows_job import WindowsJobError


class WorkBuddySandboxCenter:
    def __init__(self):
        self.transport = SupervisedACPTransport()
        self.exited = Event()
        self._control = Queue()
        self._threads = []
        self._identity = frozenset()

    def _thread(self, callback, *args):
        thread = Thread(target=callback, args=args, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _read(self, stream):
        try:
            for _ in range(2):
                line = stream.readline(128)
                if not line.endswith(b'\n'):
                    return
                self._control.put(line.strip())
            stream.read(1)  # EOF or unexpected data both invalidate readiness.
        except OSError:
            pass
        finally:
            self.exited.set()
            self._control.put(None)

    @staticmethod
    def _drain(stream):
        try:
            while stream.read(4096):
                pass
        except OSError:
            pass

    def _receive(self):
        try:
            line = self._control.get(timeout=30)
        except Empty:
            line = None
        if line is None or self.exited.is_set():
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_NOT_READY')
        return line

    def start(self, command, workspace, env):
        self.transport.start(command, workspace, env)
        self._thread(self._drain, self.transport.stderr)
        self._thread(self._read, self.transport.stdout)
        address = self._receive().decode('ascii', errors='replace')
        pattern = re.escape(r'\\.\pipe\WorkBuddy_SandboxCenter_') + r'[0-9a-f]{16}_' + str(self.transport.pid)
        if re.fullmatch(pattern, address) is None:
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_ADDRESS_INVALID')
        return address

    def _write_uid(self, stream, uid):
        data = memoryview(json.dumps(uid, ensure_ascii=True).encode('ascii') + b'\n')
        try:
            while data:
                count = stream.write(data)
                if not count:
                    raise OSError
                data = data[count:]
        except OSError:
            self.exited.set()
            self._control.put(None)

    def bind(self, uid):
        if type(uid) is not str or not uid.strip():
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_ACCOUNT_UNVERIFIED')
        self._thread(self._write_uid, self.transport.stdin, uid)
        pid = self._receive()
        if not pid.isdigit() or not 0 < int(pid) <= 0xffffffff:
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_NOT_READY')
        root, child = self.transport.pid, int(pid)
        active, _ = self.transport.census()
        self._identity = frozenset(identity for identity in active if identity[0] in (root, child))
        if not self.healthy():
            raise RuntimeError('WORKBUDDY_SANDBOX_CENTER_SCOPE_UNCONFIRMED')

    def healthy(self):
        if self.exited.is_set() or len(self._identity) != 2:
            return False
        try:
            active, _ = self.transport.census()
        except (TransportError, WindowsJobError):
            return False
        return self._identity.issubset(active) and not self.exited.is_set()

    def close(self, timeout):
        deadline = time.monotonic() + timeout
        try:
            self.transport.stdin.close()
            grace = deadline - timeout / 2
            while time.monotonic() < grace:
                if self.transport.observe()['owned_job_empty']:
                    break
                time.sleep(.02)
        except (OSError, TransportError):
            pass
        state = self.transport.close(timeout=max(0, deadline - time.monotonic()))
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))
        return (state['owned_job_empty'] is True and state['cleanup_complete'] is True
                and all(not thread.is_alive() for thread in self._threads))
