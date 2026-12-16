"""Bounded, ordered native progress delivery, never terminal completion evidence.

The reducer calls enqueue without network I/O. One worker publishes in order;
only a durable Bridge acknowledgement accepts an event. The publisher may recover
a lost acknowledgement for the same event. Delivery failure makes the attempt
uncertain even after native cleanup. Callers retain unfinished workers and never
release that attempt slot or restart inference.
"""
import json
from collections import deque
from contextvars import copy_context
import math
import time
import threading

from .stage_timing import timed_stage

MAX_EVENTS = 4096
MAX_BYTES = 16 * 1024 * 1024
MAX_EVENT_BYTES = 6 * 262144 + 4096
MAX_RECEIVED_EVENTS = 65536
MAX_TEXT_BYTES = 262144


def checked_event(event):
    if type(event) is not dict:
        raise ValueError('LIVE_EVENT_INVALID')
    if event.get('type') in ('text_snapshot', 'text_delta'):
        if (not {'type', 'text'} <= set(event) <= {'type', 'text', 'client_visible'}
                or ('client_visible' in event and event['client_visible'] is not True) or type(event['text']) is not str
                or (event['type'] == 'text_delta' and not event['text'])
                or len(event['text'].encode('utf8')) > MAX_TEXT_BYTES):
            raise ValueError('LIVE_EVENT_INVALID')
    elif event.get('type') == 'native_status':
        if (not {'type', 'state'} <= set(event) <= {'type', 'state', 'stop_reason'} or
                event['state'] not in ('running', 'requires_action', 'idle', 'unknown') or
                ('stop_reason' in event and (event['state'] != 'idle' or event['stop_reason'] not in
                 ('end_turn', 'refusal', 'cancelled', 'max_tokens', '_codebuddy.ai/error')))):
            raise ValueError('LIVE_EVENT_INVALID')
    else:
        raise ValueError('LIVE_EVENT_INVALID')
    raw = json.dumps(event, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()
    if len(raw) > MAX_EVENT_BYTES:
        raise ValueError('LIVE_EVENT_LIMIT')
    return json.loads(raw), len(raw)


class _QueuedEvent:
    __slots__ = ('event', 'size', 'parts', 'text_bytes', 'queued_bytes')

    def __init__(self, event, size):
        self.event, self.size, self.queued_bytes = event, size, size
        if event['type'] in ('text_snapshot', 'text_delta'):
            self.parts = [event['text']]
            self.text_bytes = len(event['text'].encode('utf8'))
        else:
            self.parts = None
            self.text_bytes = 0

    def materialize(self):
        if self.parts is None:
            return self.event, self.size
        return checked_event({**self.event, 'text': ''.join(self.parts)})


def _coalesce_text(previous, current):
    if previous.event.get('client_visible') != current.event.get('client_visible'):
        return None
    if current.event['type'] == 'text_snapshot':
        return current
    text_bytes = previous.text_bytes + current.text_bytes
    if text_bytes > MAX_TEXT_BYTES:
        return None
    previous.event['text'] = ''
    previous.parts.extend(current.parts)
    previous.text_bytes = text_bytes
    previous.queued_bytes += current.queued_bytes
    # The eventual wire size is calculated once, when this queued event is sent.
    previous.size = 0
    return previous


class LiveEventPump:
    """Bounded latest-snapshot coalescing; status events are ordering barriers.

    Sequence numbers and quota are assigned only when a worker takes an event for
    publication. An unsent consecutive snapshot may be replaced, never a status
    or an event already sent. Native state/final close flush preceding text.
    """
    def __init__(self, publish, *, horizon=120):
        if not callable(publish):
            raise ValueError('LIVE_PUBLISHER_REQUIRED')
        if type(horizon) not in (int, float) or not math.isfinite(horizon) or not 0 < horizon <= 3600:
            raise ValueError('LIVE_HORIZON_INVALID')
        self.publish = publish
        self.queue = deque()
        self.condition = threading.Condition()
        self.failed = threading.Event()
        self.closed = threading.Event()
        self.count = self.bytes = self.accepted = self.received = self.coalesced = 0
        # Reserve capacity for boundary/final snapshots and finite state updates.
        # This is pacing, not permission to exceed the hard publication quotas.
        self.byte_rate = (MAX_BYTES - 2 * MAX_EVENT_BYTES - 65536) / horizon
        self.event_rate = (MAX_EVENTS - 66) / horizon
        self.next_snapshot = time.monotonic() + .1
        self.thread = threading.Thread(target=copy_context().run, args=(self._work,),
                                       daemon=True, name='native-live-events')
        self.thread.start()

    def enqueue(self, event):
        try:
            event, size = checked_event(event)
            with self.condition:
                if self.failed.is_set() or self.closed.is_set():
                    return False
                if self.received >= MAX_RECEIVED_EVENTS or self.count >= MAX_EVENTS or self.bytes >= MAX_BYTES:
                    raise ValueError()
                if (self.queue and event['type'] in ('text_delta', 'text_snapshot')
                        and self.queue[-1].event['type'] in ('text_delta', 'text_snapshot')):
                    merged = _coalesce_text(self.queue[-1], _QueuedEvent(event, size))
                    if merged is None:
                        if len(self.queue) >= 64:
                            raise ValueError()
                        self.queue.append(_QueuedEvent(event, size))
                    else:
                        self.queue[-1] = merged
                        self.coalesced += 1
                else:
                    if len(self.queue) >= 64:
                        raise ValueError()
                    self.queue.append(_QueuedEvent(event, size))
                self.received += 1
                self.condition.notify_all()
                return True
        except Exception:
            self.failed.set()
            with self.condition:
                self.condition.notify_all()
            return False

    def _work(self):
        try:
            while True:
                with self.condition:
                    while True:
                        if self.failed.is_set():
                            return
                        if not self.queue:
                            if self.closed.is_set():
                                return
                            self.condition.wait(.02)
                            continue
                        queued = self.queue[0]
                        event = queued.event
                        delay = self.next_snapshot - time.monotonic()
                        # A state barrier or final flush must not overtake text.
                        if (event['type'] in ('text_delta', 'text_snapshot') and len(self.queue) == 1
                                and not self.closed.is_set() and delay > 0):
                            self.condition.wait(min(delay, .1))
                            continue
                        event, size = queued.materialize()
                        if self.count >= MAX_EVENTS or self.bytes + size > MAX_BYTES:
                            raise ValueError()
                        self.queue.popleft()
                        self.count += 1
                        self.bytes += size
                        seq = self.count
                        break
                with timed_stage('node.event_ack', event_seq=seq, event_type=event['type']):
                    if self.publish(seq, event) is not True:
                        raise ValueError()
                self.accepted = seq
                if event['type'] in ('text_delta', 'text_snapshot'):
                    self.next_snapshot = time.monotonic() + min(1., max(.1, queued.queued_bytes / self.byte_rate, 1 / self.event_rate))
        except Exception:
            self.failed.set()

    def finish(self, timeout=6):
        """Close enqueue and drain the original worker.

        A caller with verified native completion and cleanup may pass None to
        let the existing per-request transport timeouts govern queued delivery.
        Missing, rejected or invalid receipts still fail the worker.
        """
        with self.condition:
            self.closed.set()
            self.condition.notify_all()
        self.thread.join(timeout)
        if self.thread.is_alive() or self.accepted != self.count or self.queue:
            self.failed.set()
        return not self.failed.is_set()
