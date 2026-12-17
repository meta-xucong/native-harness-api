"""Ordinary provider protocol fixtures, not upstream or native-model evidence."""
import copy
from dataclasses import replace
from email.message import Message
import http.client
import json
from types import SimpleNamespace
import unittest
import threading
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit
from native_harness_api.contracts import MAX_RESULT_BYTES, Binding
from native_harness_api.errors import ChannelError
from native_harness_api.facade import Service
from native_harness_api.openai_provider import (DSH_FIRST_PROGRESS_SECONDS, DSH_PROGRESS_SECONDS, OpenAIProvider,
                                               normalize_provider_request)
from native_harness_api.workbuddy_chat import DSH_WAIT_STATUS
from tests.fakes.server import running
from tests.test_contracts import request, task_result

TOKEN = "fixture-provider-token"

class Bridge:
    ledger_instance = "ledger"
    def __init__(self):
        self.records = {}; self.submissions = self.lookups = 0
        self.ready = True; self.pages = []; self.lost_submit = False; self.terminal_result = None
    def lookup(self, origin):
        self.lookups += 1
        return copy.deepcopy(self.records.get(origin))
    def submit(self, value):
        self.submissions += 1
        task = dict(value, remote_task_id="task-" + str(self.submissions), created=1,
                    outcome="pending", liveness="running", result=None, result_expired=False)
        if self.ready: task["result"] = task_result()["result"]
        self.records[value["origin_key"]] = copy.deepcopy(task)
        if self.lost_submit: raise ChannelError("BRIDGE_TRANSPORT_UNCERTAIN")
        return task
    def task(self, task_id):
        return copy.deepcopy(next(v for v in self.records.values() if v["remote_task_id"] == task_id))
    def events(self, task_id, cursor, *, format="v1"):
        if self.pages:
            page = self.pages.pop(0)
            if any(e["type"] == "task_terminal" for e in page["events"]):
                result = self.terminal_result if self.terminal_result is not None else task_result()["result"]
                for task in self.records.values(): task["result"] = copy.deepcopy(result)
            return dict(page, remote_task_id=task_id, schema_version=f"native-events-{format}")
        return {"schema_version":f"native-events-{format}", "remote_task_id":task_id, "events":[],
                "next_cursor":cursor, "has_more":False, "terminal_seq":None}

def page(*events, start=1, terminal=None, more=False):
    return {"events":[{"seq":i,"type":kind,"data":data} for i,(kind,data) in enumerate(events,start)],
            "next_cursor":start+len(events)-1,"terminal_seq":terminal,"has_more":more}

class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.bridge = Bridge(); self.binding = Binding("binding",1,"synthetic-model","fake-v1")
        self.service = Service("source",self.bridge,{self.binding.model_alias:self.binding},True,("provider","resource"))
        self.provider = OpenAIProvider({TOKEN:self.service},mode="p1b_integration",wait_seconds=.01,poll_seconds=.001)
    def headers(self, key="operation", **extra):
        result = Message(); result["Authorization"] = "Bearer " + TOKEN
        if key is not None: result["Idempotency-Key"] = key
        for name,value in extra.items(): result[name] = value
        return result
    def call(self, body=None, key="operation", headers=None):
        return self.provider.handle("POST","/v1/chat/completions",self.headers(key) if headers is None else headers,request() if body is None else body)
    def stream(self, body=None, **kwargs):
        status,stream,_ = self.call(dict(request(),stream=True) if body is None else body,**kwargs)
        self.assertEqual(status,200)
        return b"".join(stream.frames).decode()
    def error(self, code, callback):
        with self.assertRaises(ChannelError) as caught: callback()
        self.assertEqual(caught.exception.code,code)
        return caught.exception
    def test_concurrent_source_io_is_rejected_without_queue_or_retry(self):
        entered, release = threading.Event(), threading.Event()
        original = self.bridge.lookup
        def held_lookup(origin):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release lookup")
            return original(origin)
        self.bridge.lookup = held_lookup
        with ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(self.call)
            try:
                self.assertTrue(entered.wait(5))
                others = [pool.submit(self.call) for _ in range(3)]
                for future in others:
                    with self.assertRaises(ChannelError) as caught:
                        future.result(timeout=2)
                    self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.accepted),
                                     ("PROVIDER_BUSY", 409, False))
                    self.assertEqual(caught.exception.busy_at, "facade_source_io")
                self.assertEqual(self.bridge.submissions, 0)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=5)[0], 200)
        self.assertEqual(self.bridge.lookups, 1)
        self.assertEqual(self.bridge.submissions, 1)
        self.assertEqual(self.call()[0], 200)
        self.assertEqual(self.bridge.submissions, 1)

    def test_rejected_new_request_does_not_cut_off_accepted_stream(self):
        self.provider.wait_seconds = 5
        self.bridge.ready = False
        self.bridge.pages = [
            page(("text_delta", {"text": "O"}), more=True),
            page(("text_delta", {"text": "K"}),
                 ("task_terminal", {"outcome": "succeeded", "liveness": "stopped_confirmed"}),
                 start=2, terminal=3),
        ]
        self.bridge.terminal_result = task_result()["result"] | {
            "output_blocks": [{"type": "text", "text": "OK"}],
        }
        _, stream, _ = self.call(dict(request(), stream=True))
        next(stream.frames)
        self.assertIn(b'"content":"O"', next(stream.frames))
        entered, release = threading.Event(), threading.Event()

        def reject_at_capacity(_):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the new request")
            raise ChannelError("queue_capacity", 429, accepted=False)

        with patch.object(self.bridge, "submit", side_effect=reject_at_capacity):
            with ThreadPoolExecutor(max_workers=1) as pool:
                other = pool.submit(self.call, key="different-operation")
                try:
                    self.assertTrue(entered.wait(5))
                    with patch("native_harness_api.openai_provider.STREAM_HEARTBEAT_SECONDS", 0):
                        self.assertEqual(next(stream.frames), b": observing\n\n")
                finally:
                    release.set()
                with self.assertRaises(ChannelError) as caught:
                    other.result(timeout=5)
                self.assertEqual((caught.exception.code, caught.exception.status, caught.exception.accepted),
                                 ("PROVIDER_BUSY", 409, False))
                self.assertEqual(caught.exception.busy_at, "ledger_execution_slot")

        remaining = b"".join(stream.frames)
        self.assertIn(b'"content":"K"', remaining)
        self.assertTrue(remaining.endswith(b"data: [DONE]\n\n"))
        self.assertEqual(self.bridge.submissions, 1)

    def test_terminal_projection_task_read_uses_source_io_budget(self):
        self.bridge.ready = False
        self.bridge.pages = [page(("task_terminal", {"outcome":"succeeded",
            "liveness":"stopped_confirmed"}), terminal=1)]
        entered, release = threading.Event(), threading.Event()
        original = self.bridge.task
        def held_task(task_id):
            entered.set()
            if not release.wait(5):
                raise AssertionError("terminal read not released")
            return original(task_id)
        self.bridge.task = held_task
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.stream)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.error("PROVIDER_BUSY", self.call).status, 409)
            finally:
                release.set()
            self.assertIn("data: [DONE]", first.result(timeout=5))
        self.assertEqual(self.bridge.submissions, 1)

    def test_source_io_lock_released_on_exception_and_stream_yield(self):
        def fail():
            raise ChannelError("BRIDGE_TRANSPORT_UNCERTAIN", 504)
        self.error("BRIDGE_TRANSPORT_UNCERTAIN", lambda: self.provider._call_bridge(fail))
        self.assertEqual(self.call()[0], 200)
        _, stream, _ = self.call(dict(request(), stream=True))
        frames = iter(stream.frames)
        next(frames)
        # A slow consumer must not hold the source I/O budget across yields.
        self.assertEqual(self.call()[0], 200)
        self.assertIn(b"data: [DONE]", b"".join(frames))

    def test_standard_bearer_only_and_models(self):
        status,value,_ = self.provider.handle("GET","/v1/models",self.headers(None),None)
        self.assertEqual(status,200)
        self.assertEqual(value["data"][0],{"id":"synthetic-model","object":"model","created":0,"owned_by":"native-harness"})
        self.assertEqual(self.call(key=None)[1]["choices"][0]["message"]["content"],"real synthetic output")
        self.assertNotIn("usage",self.call(key=None)[1])

    def test_long_observation_window_is_bounded_at_two_hours(self):
        provider=OpenAIProvider({TOKEN:self.service},mode="p1b_integration",wait_seconds=7200)
        self.assertEqual(provider.wait_seconds,7200)
        with self.assertRaises(ValueError):
            OpenAIProvider({TOKEN:self.service},mode="p1b_integration",wait_seconds=7201)

    def test_native_stream_protocol_header_is_not_silently_ignored(self):
        for stream in (False, True):
            headers=self.headers(**{'X-Native-Stream-Protocol':'native-events-v1'})
            self.error('NATIVE_STREAM_PROTOCOL_UNSUPPORTED',lambda:self.call(dict(request(),stream=stream),headers=headers))
        self.assertEqual((self.bridge.lookups,self.bridge.submissions),(0,0))
    def test_key_required_before_bridge_io(self):
        self.error("UNAUTHORIZED",lambda:self.call(headers=Message()))
        bad=self.headers();bad.replace_header("Authorization","Bearer wrong")
        self.error("UNAUTHORIZED",lambda:self.call(headers=bad));self.assertEqual(self.bridge.lookups,0)
    def test_provider_owner_not_body_or_internal_headers(self):
        self.call(dict(request(),user="attacker"),headers=self.headers(**{"X-Native-Tenant":"attacker","X-Native-Principal":"attacker","X-Native-Operation":"attacker","X-Native-Source":"attacker","X-Native-Admission-Allowed":"false"}))
        task=next(iter(self.bridge.records.values()))
        self.assertEqual((task["identity"]["tenant"],task["identity"]["principal"]),self.service.owner)
        self.assertEqual(task["identity"]["source"],"source");self.assertNotIn("user",task["request"]["client_request"])
    def test_semantic_validation_before_bridge_io(self):
        for patch in ({"temperature":1},{"stream":1},{"n":True},
                      {"stream":True,"stream_options":{"include_usage":1}},
                      {"stream":True,"stream_options":{"unknown":True}}):
            with self.subTest(patch=patch),self.assertRaises(ChannelError): self.call(dict(request(),**patch))
        self.assertEqual(self.bridge.lookups,0)

    def test_output_token_limits_are_checked_before_bridge_io(self):
        for field in ("max_tokens", "max_completion_tokens"):
            for value in (0, -1, True, 32.0, "32", [], {}):
                with self.subTest(field=field, value=value):
                    error = self.error("INVALID_OUTPUT_TOKEN_LIMIT", lambda: self.call(dict(request(), **{field: value})))
                    self.assertEqual((error.status, error.body()["error"]["param"]), (400, field))
            with self.subTest(field=field):
                error = self.error("OUTPUT_TOKEN_LIMIT_UNSUPPORTED",
                                   lambda: self.call(dict(request(), **{field: 32})))
                self.assertEqual((error.status, error.body()["error"]["param"]), (400, field))
        for legacy, current, code, param in (
            (32, 16, "CONFLICTING_OUTPUT_TOKEN_LIMITS", "max_completion_tokens"),
            (32, 32, "OUTPUT_TOKEN_LIMIT_UNSUPPORTED", "max_completion_tokens"),
            (32, None, "OUTPUT_TOKEN_LIMIT_UNSUPPORTED", "max_tokens"),
            (None, 32, "OUTPUT_TOKEN_LIMIT_UNSUPPORTED", "max_completion_tokens"),
        ):
            with self.subTest(legacy=legacy, current=current):
                error = self.error(code, lambda: self.call(dict(request(), max_tokens=legacy,
                                                               max_completion_tokens=current)))
                self.assertEqual((error.status, error.param), (400, param))
        self.assertEqual((self.bridge.lookups, self.bridge.submissions), (0, 0))

    def test_null_output_token_limits_replay_like_omitted_fields(self):
        _, result, _ = self.call()
        uncapped = dict(request(), max_tokens=None, max_completion_tokens=None)
        self.assertEqual(self.call(uncapped)[1], result)
        wire = self.stream(dict(uncapped, stream=True, stream_options={"include_usage": True}))
        self.assertIn(result["id"], wire)
        self.assertIn("data: [DONE]", wire)
        self.assertEqual(self.bridge.submissions, 1)

    def test_native_workbuddy_budget_is_frozen_across_observation_modes(self):
        payload = dict(request(), model='workbuddy-test')
        first, stream = normalize_provider_request(dict(payload, max_completion_tokens=8, stream=True), workbuddy_chat=True)
        replay, _ = normalize_provider_request(dict(payload, max_tokens=8, store=False), workbuddy_chat=True)
        changed, _ = normalize_provider_request(dict(payload, max_tokens=4), workbuddy_chat=True)
        self.assertTrue(stream)
        self.assertEqual(first, replay)
        self.assertEqual(first['workbuddy_max_output_tokens'], 8)
        self.assertNotEqual(first, changed)
        for field, value, code in (
            ('store', True, 'UNSUPPORTED_PARAMETER'),
            ('workbuddy_max_output_tokens', 8, 'UNSUPPORTED_PARAMETER'),
            ('tools', [{'type': 'function'}], 'CLIENT_TOOLS_UNSUPPORTED'),
        ):
            with self.subTest(field=field), self.assertRaises(ChannelError) as error:
                normalize_provider_request(dict(payload, **{field: value}), workbuddy_chat=True)
            self.assertEqual(error.exception.code, code)

    def test_single_text_part_and_empty_tools_preserve_execution_identity(self):
        text = "测试\n  literal whitespace  "
        user = {"role": "user", "content": text}
        wrapped = dict(request(), messages=[dict(user, content=[{"type": "text", "text": text}])], tools=[])
        _, result, _ = self.call(wrapped)
        submitted = next(iter(self.bridge.records.values()))
        self.assertEqual(submitted["request"]["client_request"]["messages"], [user])
        self.assertEqual(self.call(dict(request(), messages=[user]))[1], result)
        wire = self.stream(dict(wrapped, stream=True))
        self.assertIn(result["id"], wire)
        self.assertIn("data: [DONE]", wire)
        self.assertEqual(self.bridge.submissions, 1)

    def test_content_with_extra_semantics_is_rejected_before_lookup(self):
        text = {"type": "text", "text": "fixture"}
        for parts in ([], [text, text], [text, {"type": "image_url", "image_url": {"url": "fixture"}}],
                      [{"type": "input_audio", "input_audio": {}}],
                      [dict(text, prompt_cache_breakpoint={"mode": "explicit"})]):
            with self.subTest(parts=parts):
                body = dict(request(), messages=[{"role": "user", "content": parts}])
                self.error("INVALID_CONTENT", lambda: self.call(body))
        self.assertEqual((self.bridge.lookups, self.bridge.submissions), (0, 0))

    def test_chat_roles_history_and_client_tools_have_specific_errors(self):
        user = {"role": "user", "content": "fixture request"}
        cases = [
            ({"messages": [{"role": "system", "content": "fixture instruction"}, user]},
             "SYSTEM_MESSAGES_UNSUPPORTED", "messages"),
            ({"messages": [{"role": "developer", "content": "fixture instruction"}, user]},
             "SYSTEM_MESSAGES_UNSUPPORTED", "messages"),
            ({"messages": [user, {"role": "assistant", "content": "fixture response"}, user]},
             "SINGLE_USER_MESSAGE_REQUIRED", "messages"),
            ({"messages": [user, user]}, "SINGLE_USER_MESSAGE_REQUIRED", "messages"),
            ({"messages": [{"role": "assistant", "tool_calls": []}, user]},
             "CLIENT_TOOLS_UNSUPPORTED", "messages"),
            ({"messages": [{"role": "tool", "tool_call_id": "fixture", "content": "fixture result"}, user]},
             "CLIENT_TOOLS_UNSUPPORTED", "messages"),
            ({"messages": [{"role": "function", "content": "fixture result"}, user]},
             "CLIENT_TOOLS_UNSUPPORTED", "messages"),
            ({"messages": [{"role": "assistant", "function_call": {}}, user]},
             "CLIENT_TOOLS_UNSUPPORTED", "messages"),
        ]
        tool = {"type": "function", "function": {"name": "fixture", "parameters": {"type": "object"}}}
        cases.extend(({field: value}, "CLIENT_TOOLS_UNSUPPORTED", field)
                     for field, value in (("tools", [tool]), ("tools", {}), ("tools", None),
                                          ("tool_choice", "none"), ("parallel_tool_calls", False),
                                          ("functions", []), ("function_call", "auto")))
        cases.append(({"tools": [], "tool_choice": "none"}, "CLIENT_TOOLS_UNSUPPORTED", "tool_choice"))
        for patch, code, param in cases:
            with self.subTest(patch=patch):
                error = self.error(code, lambda: self.call(dict(request(), **patch)))
                self.assertEqual((error.status, error.param), (400, param))
        self.assertEqual((self.bridge.lookups, self.bridge.submissions), (0, 0))
    def test_unknown_model_and_routes_do_not_submit(self):
        self.error("MODEL_NOT_AVAILABLE",lambda:self.call(dict(request(),model="synthetic-missing")))
        for path in ("/v1/responses","/v1/native-harness/events"):
            self.error("NOT_FOUND",lambda:self.provider.handle("POST",path,self.headers(),request()))
        self.assertEqual(self.bridge.submissions,0)
    def test_same_key_replays_across_observation_preferences(self):
        value=self.call()[1]
        wire=self.stream(dict(request(),stream=True,stream_options={"include_usage":True},user="other"))
        self.assertIn(value["id"],wire);self.assertNotIn('"usage"',wire);self.assertIn("data: [DONE]",wire)
        self.assertEqual(self.bridge.submissions,1);self.assertEqual(self.call()[1],value)
    def test_same_key_changed_semantics_conflicts(self):
        self.call();changed=request();changed["messages"][0]["content"]="changed"
        self.error("IDEMPOTENCY_CONFLICT",lambda:self.call(changed));self.assertEqual(self.bridge.submissions,1)
    def test_no_key_same_prompt_two_operations(self):
        first,second=self.call(key=None)[1],self.call(key=None)[1]
        self.assertNotEqual(first["id"],second["id"]);self.assertEqual(self.bridge.submissions,2)
    def test_replay_before_binding_or_admission(self):
        value=self.call()[1];self.provider.services[TOKEN]=replace(self.service,bindings={},accepting_new=False)
        self.assertEqual(self.call()[1],value);self.assertIn("data: [DONE]",self.stream())
        self.error("NEW_ADMISSION_DISABLED",lambda:self.call(key="new"));self.assertEqual(self.bridge.submissions,1)
    def test_lost_submit_ack_never_retries(self):
        self.bridge.lost_submit=True
        self.assertEqual(self.error("EXECUTION_UNCERTAIN",self.call).status,409)
        self.assertEqual(self.call()[0],200);self.assertEqual(self.bridge.submissions,1)
    def test_wait_timeout_does_not_resubmit(self):
        self.bridge.ready=False
        self.assertEqual(self.error("TASK_WAIT_TIMEOUT",self.call).status,409)
        self.error("TASK_WAIT_TIMEOUT",self.call);self.assertEqual(self.bridge.submissions,1)
    def test_bad_duplicate_keys_precede_io(self):
        for key in ("","two words","é","x"*257):
            with self.subTest(key=key),self.assertRaises(ChannelError): self.call(key=key)
        headers=self.headers();headers["Idempotency-Key"]="second"
        self.error("INVALID_HEADER",lambda:self.call(headers=headers));self.assertEqual(self.bridge.lookups,0)
    def test_cursor_zero_readonly_positive_rejected(self):
        self.error("TASK_NOT_FOUND",lambda:self.call(dict(request(),stream=True),headers=self.headers(**{"Last-Event-ID":"0"})))
        self.error("STREAM_RESUME_NOT_SUPPORTED",lambda:self.call(dict(request(),stream=True),headers=self.headers(**{"Last-Event-ID":"1"})))
        self.assertEqual(self.bridge.submissions,0);self.call()
        self.assertIn("data: [DONE]",self.stream(headers=self.headers(**{"Last-Event-ID":"0"})))
    def test_append_pages_and_terminal_only_finish(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_snapshot",{"text":"real "}),("text_snapshot",{"text":"real synthetic output"}),more=True),page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=3,terminal=3)]
        wire=self.stream();self.assertIn('"content":"real "',wire);self.assertIn('"content":"synthetic output"',wire)
        self.assertEqual(wire.count('"finish_reason":"stop"'),1);self.assertEqual(wire.count("data: [DONE]"),1)
        self.assertNotIn('"usage"',wire)

    def test_stream_yields_text_before_terminal_event(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_snapshot",{"text":"partial WorkBuddy feedback"}),more=True),
                           page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=2,terminal=2)]
        status,body,_=self.call(dict(request(),stream=True))
        self.assertEqual(status,200)
        frames=iter(body.frames)
        self.assertIn('"role":"assistant"',next(frames).decode())
        text_frame=next(frames).decode()
        self.assertIn('"content":"partial WorkBuddy feedback"',text_frame)
        self.assertNotIn('[DONE]',text_frame)
        self.assertEqual(len(self.bridge.pages),1)
        frames.close()

    def test_dsh_progress_keeps_reply_separate_from_text_and_usage(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        payload = dict(request(), model=binding.model_alias, stream=True, stream_options={'include_usage': True})
        for user_agent, wants_progress in (('deepseek-harness/0.2.3-alpha.4', True), ('openai-python/2.0', False)):
            with self.subTest(user_agent=user_agent):
                self.setUp()
                service = replace(service, bridge=self.bridge)
                self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial',
                                               wait_seconds=1, poll_seconds=.001, workbuddy_chat=True)
                self.bridge.ready = False
                self.bridge.terminal_result = {
                    **task_result()['result'], 'model_evidence': {'selected': 'fixture-model', 'reported': 'fixture-model'},
                }
                headers = self.headers(**{'User-Agent': user_agent})
                with patch('native_harness_api.openai_provider.DSH_FIRST_PROGRESS_SECONDS', .003), \
                        patch('native_harness_api.openai_provider.DSH_PROGRESS_SECONDS', .003):
                    _, body, _ = self.call(payload, headers=headers)
                    frames = iter(body.frames)
                    first = next(frames)
                    self.assertIn(b'"role":"assistant"', first)
                    if wants_progress:
                        for _ in range(2):
                            frame = json.loads(next(frames)[6:])
                            self.assertEqual(frame['choices'][0]['delta'], {'reasoning_content': DSH_WAIT_STATUS + '\n'})
                            self.assertNotIn('usage', frame)
                    self.bridge.pages = [
                        page(('text_delta', {'text': 'real synthetic output'}),
                             ('task_terminal', {'outcome': 'succeeded', 'liveness': 'stopped_confirmed'}),
                             terminal=2),
                    ]
                    final = b''.join(frames)
                self.assertIn(b'"content":"real synthetic output"', final)
                self.assertNotIn(b'reasoning_content', final)
                self.assertEqual(final.count(b'data: [DONE]'), 1)
                self.assertEqual(self.bridge.submissions, 1)

    def test_first_dsh_progress_precedes_repeat_and_is_logged_once(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial',
                                       wait_seconds=90, poll_seconds=1, workbuddy_chat=True)
        self.bridge.ready = False
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
        payload = dict(request(), model=binding.model_alias, stream=True)
        headers = self.headers(**{'User-Agent': 'deepseek-harness/0.2.2-rc.5'})
        with patch('native_harness_api.openai_provider.time', clock), \
                patch('native_harness_api.openai_provider._observe_provider') as observe:
            _, body, response = self.call(payload, headers=headers)
            frames = body.frames
            next(frames)  # Role frame alone does not count as progress.
            marker = DSH_WAIT_STATUS.encode()
            self.assertIn(marker, next(frames))
            self.assertEqual(elapsed, DSH_FIRST_PROGRESS_SECONDS)
            observe.assert_not_called()
            self.assertIn(marker, next(frame for frame in frames if marker in frame))
            self.assertEqual(elapsed, DSH_FIRST_PROGRESS_SECONDS + DSH_PROGRESS_SECONDS)
            observe.assert_called_once_with('dsh_progress_written', response['X-Request-ID'], task_id='task-1')
            frames.close()

    def test_only_own_dsh_progress_is_skipped_when_history_is_replayed(self):
        messages = [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': '42'},
                    {'role': 'user', 'content': 'second'}]
        payload = dict(request(), model='workbuddy-test', messages=messages)
        expected, _ = normalize_provider_request(payload, workbuddy_chat=True)
        messages[1]['reasoning_content'] = (DSH_WAIT_STATUS + '\n') * 3
        replay, _ = normalize_provider_request(payload, workbuddy_chat=True)
        self.assertEqual(replay, expected)
        self.error("INVALID_MESSAGE", lambda: normalize_provider_request(payload))
        messages[1]['reasoning_content'] += 'arbitrary reasoning'
        self.error("INVALID_MESSAGE", lambda: normalize_provider_request(payload, workbuddy_chat=True))

    def test_v2_delta_events_reach_sse_without_waiting_for_terminal(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_delta",{"text":"first "}), ("text_delta",{"text":"feedback"}), more=True),
                           page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=3,terminal=3)]
        status,body,_=self.call(dict(request(),stream=True))
        self.assertEqual(status,200)
        frames=iter(body.frames)
        self.assertIn('"role":"assistant"',next(frames).decode())
        first=next(frames).decode();second=next(frames).decode()
        self.assertIn('"content":"first "',first)
        self.assertIn('"content":"feedback"',second)
        self.assertNotIn('[DONE]',first);self.assertNotIn('[DONE]',second)
        frames.close()

    def test_tool_preview_is_early_and_tool_call_waits_for_terminal(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial', wait_seconds=2,
                                       workbuddy_chat=True, workbuddy_client_tools=True)
        self.bridge.ready = False
        submit = self.bridge.submit

        def submit_native(value):
            task = {**submit(value), 'remote_task_id': 'task_' + 'a' * 32}
            self.bridge.records[value['origin_key']] = copy.deepcopy(task)
            return task

        self.bridge.submit = submit_native
        self.bridge.terminal_result = {**task_result()['result'], 'output_blocks': [],
                                       'model_evidence': {'selected': 'fixture-model', 'reported': 'fixture-model'},
                                       'client_tool_call': {'name': 'lookup', 'arguments': {}}}
        self.bridge.pages = [page(('text_delta', {'text': 'Visible preamble', 'client_visible': True}), more=True),
                             page(('text_delta', {'text': 'Legacy internal reply'}), start=2, more=True),
                             page(('task_terminal', {'outcome': 'succeeded', 'liveness': 'stopped_confirmed'}),
                                  start=3, terminal=3)]
        _, stream, _ = self.call({'model': binding.model_alias, 'messages': request()['messages'], 'stream': True,
                                  'tools': [{'type': 'function', 'function': {'name': 'lookup'}}]})
        frames = iter(stream.frames)
        next(frames)
        self.assertIn(b'Visible preamble', next(frames))
        self.assertEqual(len(self.bridge.pages), 2)
        remaining = b''.join(frames)
        self.assertNotIn(b'Legacy internal reply', remaining)
        payloads = [json.loads(line[6:]) for line in remaining.splitlines()
                    if line.startswith(b'data: {')]
        calls = [call for payload in payloads for choice in payload['choices']
                 for call in choice['delta'].get('tool_calls', [])]
        self.assertEqual([call['function']['name'] for call in calls], ['lookup'])
        self.assertEqual(remaining.count(b'[DONE]'), 1)

    def test_busy_http_request_leaves_tool_stream_and_its_receipt_intact(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial', wait_seconds=8,
                                       workbuddy_chat=True, workbuddy_client_tools=True)
        self.bridge.ready = False
        self.bridge.terminal_result = {**task_result()['result'], 'output_blocks': [],
            'model_evidence': {'selected': 'fixture-model', 'reported': 'fixture-model'},
            'client_tool_call': {'name': 'lookup', 'arguments': {}}}
        task_id = 'task_' + 'a' * 32
        submit, events = self.bridge.submit, self.bridge.events

        def submit_native(value):
            task = dict(submit(value), remote_task_id=task_id)
            self.bridge.records[value['origin_key']] = copy.deepcopy(task)
            return task

        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def hold_events(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release event read')
            return events(*args, **kwargs)

        self.bridge.submit, self.bridge.events = submit_native, hold_events
        self.bridge.pages = [page(('task_terminal', {'outcome': 'succeeded', 'liveness': 'stopped_confirmed'}), terminal=1)]
        payload = json.dumps({'model': binding.model_alias, 'messages': request()['messages'], 'stream': True,
                              'tools': [{'type': 'function', 'function': {'name': 'lookup'}}]})
        headers = {'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json',
                   'User-Agent': 'deepseek-harness/0.2.3-alpha.4'}
        receipts = []

        def record(event, request_id, **metadata):
            receipts.append((event, request_id, metadata))
            if event == 'stream_closed':
                finished.set()

        with patch('native_harness_api.openai_provider._observe_provider', side_effect=record), running(self.provider) as url:
            address = urlsplit(url)
            first = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
            other = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
            try:
                first.request('POST', '/v1/chat/completions', payload, headers)
                original = first.getresponse()
                first_id = original.getheader('X-Request-ID')
                self.assertEqual(original.status, 200)
                self.assertTrue(entered.wait(5))
                other.request('POST', '/v1/chat/completions', payload, headers)
                rejected = other.getresponse()
                rejected_id = rejected.getheader('X-Request-ID')
                self.assertEqual(rejected.status, 409)
                self.assertNotEqual(first_id, rejected_id)
                self.assertEqual(rejected.getheader('X-Native-Accepted'), 'false')
                self.assertEqual(json.loads(rejected.read())['error']['message'], 'PROVIDER_BUSY')
                release.set()
                wire = original.read()
                self.assertTrue(finished.wait(5))
            finally:
                release.set()
                first.close()
                other.close()

        self.assertEqual(wire.count(b'"id":"call_native_' + task_id.encode() + b'"'), 1)
        self.assertEqual(wire.count(b'"finish_reason":"tool_calls"'), 1)
        self.assertTrue(wire.endswith(b'data: [DONE]\n\n'))
        self.assertEqual(self.bridge.submissions, 1)
        self.assertEqual(receipts, [('busy', rejected_id, {'busy_at': 'facade_source_io'}),
            ('stream_closed', first_id, {'task_id': task_id, 'reason': 'exhausted', 'done_written': True})])

    def test_unknown_task_stops_waiting_and_can_be_observed_again_without_submission(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                self.setUp()
                self.provider.wait_seconds = 2700
                self.bridge.ready = False
                read_task = self.bridge.task

                def unknown(task_id):
                    record = read_task(task_id)
                    record['liveness'] = 'unknown'
                    return record

                self.bridge.task = unknown
                self.bridge.pages = [page(('text_delta', {'text': 'Already received'}))]
                with patch('native_harness_api.openai_provider.time.sleep', side_effect=[None]) as sleep:
                    if streaming:
                        wire = self.stream()
                        self.assertIn('Already received', wire)
                        self.assertIn('EXECUTION_UNCERTAIN', wire)
                        self.assertNotIn('[DONE]', wire)
                    else:
                        error = self.error('EXECUTION_UNCERTAIN', self.call)
                        self.assertTrue(error.accepted)
                    sleep.assert_called_once()
                saved = next(iter(self.bridge.records.values()))
                saved['result'] = task_result()['result']
                self.assertEqual(self.call()[0], 200)
                self.assertEqual(self.bridge.submissions, 1)

    def test_serial_tool_batch_replays_intermediate_reply_and_only_runs_final_continuation(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial', wait_seconds=2,
                                       workbuddy_chat=True, workbuddy_client_tools=True)
        original_submit = self.bridge.submit

        def submit(value):
            task = original_submit(value)
            task['remote_task_id'] = 'task_' + str(self.bridge.submissions)*32
            task['result']['model_evidence'] = {'selected': 'fixture-model', 'reported': 'fixture-model'}
            if self.bridge.submissions == 1:
                task['result'].update(output_blocks=[], client_tool_calls=[
                    {'name':'lookup','arguments':{'n':n}} for n in (1, 2)])
            self.bridge.records[value['origin_key']] = copy.deepcopy(task)
            return task

        self.bridge.submit = submit
        first_user = {'role': 'user', 'content': 'two fixture results'}
        body = {'model': binding.model_alias, 'messages': [first_user],
                'tools': [{'type': 'function', 'function': {'name': 'lookup'}}], 'parallel_tool_calls':False}
        first = self.call(body)[1]['choices'][0]['message']
        first_id, = [tool['id'] for tool in first['tool_calls']]
        self.assertEqual(first_id, 'call_native_task_'+'1'*32)
        result_a = {'role':'tool','tool_call_id':first_id,'content':'A'}
        middle = dict(body, messages=[first_user, first, result_a])
        second_reply = self.call(middle, key=None)[1]
        self.assertEqual(self.bridge.submissions, 1)
        self.assertEqual(self.call(middle,key=None)[1], second_reply)
        second = second_reply['choices'][0]['message']
        second_id, = [tool['id'] for tool in second['tool_calls']]
        self.assertEqual(second_id, first_id+'_2')
        self.assertNotIn('usage',second_reply)
        wire = self.stream(dict(middle,stream=True),key=None)
        self.assertIn(second_id,wire)
        self.assertIn('[DONE]',wire)
        self.assertEqual(self.bridge.submissions, 1)
        result_b = {'role':'tool','tool_call_id':second_id,'content':'B'}
        skipped = dict(body,messages=[first_user,second,result_b])
        self.error('CLIENT_TOOL_RESULT_MISMATCH',lambda: self.call(skipped,key=None))
        final = dict(body,messages=[*middle['messages'],second,result_b])
        answer = self.call(final,key=None)[1]
        self.assertEqual(self.call(final,key=None)[1],answer)
        self.assertEqual(self.bridge.submissions,2)

    def test_dsh_time_context_keeps_tool_parent_and_original_execution_on_replay(self):
        binding = Binding('workbuddy-binding', 1, 'workbuddy-test', 'fixture-model')
        service = replace(self.service, bindings={binding.model_alias: binding})
        self.provider = OpenAIProvider({TOKEN: service}, mode='harness_local_trial', wait_seconds=2,
                                       workbuddy_chat=True, workbuddy_client_tools=True)
        original_submit = self.bridge.submit

        def submit(value):
            task = original_submit(value)
            task['remote_task_id'] = 'task_' + str(self.bridge.submissions) * 32
            task['result']['model_evidence'] = {'selected': 'fixture-model', 'reported': 'fixture-model'}
            if self.bridge.submissions == 1:
                task['result'].update(output_blocks=[], client_tool_call={'name': 'lookup', 'arguments': {'n': 1}})
            self.bridge.records[value['origin_key']] = copy.deepcopy(task)
            return task

        self.bridge.submit = submit
        user = {'role': 'user', 'content': 'fixture'}
        body = {'model': binding.model_alias, 'messages': [user],
                'tools': [{'type': 'function', 'function': {'name': 'lookup'}}]}
        first_wire = self.stream(dict(body, stream=True))
        self.assertIn('[DONE]', first_wire)
        proposal = self.call(body)[1]['choices'][0]['message']
        call_id = proposal['tool_calls'][0]['id']
        result = {'role': 'tool', 'tool_call_id': call_id, 'content': 'fixture result'}
        context = {'role': 'user', 'content':
                   'Time sampled while preparing turn 3, step 8: 2026-12-17T15:04:33+08:00[Asia/Shanghai]\n'
                   'Browser time zone for this request: Asia/Shanghai. '
                   'Interpret otherwise-unqualified dates and times in this zone.\n'
                   'Elapsed since the preceding step context: 2m 1s.'}
        body = dict(body, messages=[user, proposal, result, context])
        dsh = self.headers(None, **{'User-Agent': 'deepseek-harness/0.2.2-rc.5'})
        self.assertIn('[DONE]', self.stream(dict(body, stream=True), headers=dsh))
        record = list(self.bridge.records.values())[-1]['request']['client_request']
        self.assertEqual(record['workbuddy_tool_parent']['id'], call_id)
        self.assertEqual(json.loads(record['messages'][0]['content'].split('\n', 1)[1])[-1], context)
        refreshed = {**context, 'content': context['content'].replace('15:04:33', '15:05:01')}
        replay = dict(body, messages=[user, proposal, result, refreshed], stream=True)
        self.assertIn('[DONE]', self.stream(replay, headers=dsh))

        # The same persisted operation can win between lookup and submission.
        existing = list(self.bridge.records.values())[-1]
        with patch.object(self.bridge, 'lookup', side_effect=[None, existing]), patch.object(
                self.bridge, 'submit', side_effect=ChannelError('idempotency_conflict', 409, accepted=True)):
            self.assertIn('[DONE]', self.stream(replay, headers=dsh))
        changed = dict(replay, messages=[user, proposal, {**result, 'content': 'different tool result'}, refreshed])
        self.error('IDEMPOTENCY_CONFLICT', lambda: self.call(changed, headers=dsh))
        self.assertEqual(self.bridge.submissions, 2)
        for caller, trailing in ((False, context), (True, {**context, 'content': context['content'] + '\nNew task'})):
            normalized, _ = normalize_provider_request(dict(body, messages=[user, proposal, result, trailing]),
                workbuddy_chat=True, workbuddy_client_tools=True, dsh_time_context=caller)
            self.assertNotIn('workbuddy_tool_parent', normalized)

    def test_confirmed_tool_error_terminates_transport_and_replay_returns_specific_http_error(self):
        self.bridge.ready = False
        self.bridge.pages = [page(('task_terminal', {'outcome':'failed','liveness':'stopped_confirmed'}),terminal=1)]
        failed = {**task_result()['result'],'outcome':'failed','output_blocks':[],
                  'code':'CLIENT_TOOL_PERMISSION_DENIED','tool_error_reason':'outside_tool_scope'}
        self.bridge.terminal_result = failed
        wire = self.stream()
        self.assertIn('CLIENT_TOOL_PERMISSION_DENIED: outside_tool_scope',wire)
        self.assertEqual(wire.count('[DONE]'),1)
        self.assertNotIn('"finish_reason":"stop"',wire)
        self.assertNotIn('"usage"',wire)
        error = self.error('CLIENT_TOOL_PERMISSION_DENIED',lambda: self.call(dict(request(),stream=True)))
        self.assertEqual((error.status,error.reason,error.accepted),(422,'outside_tool_scope',True))
        self.assertEqual(self.bridge.submissions,1)
    def test_v2_delta_total_text_limit_fails_without_done(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_delta",{"text":"x"*MAX_RESULT_BYTES}),
                                ("text_delta",{"text":"y"}),more=True)]
        status,body,_=self.call(dict(request(),stream=True))
        self.assertEqual(status,200)
        frames=list(body.frames)
        self.assertIn('"content":"'+'x'*MAX_RESULT_BYTES+'"',frames[1].decode())
        self.assertIn('RESULT_TOO_LARGE',b''.join(frames).decode())
        self.assertNotIn('"content":"y"',b''.join(frames).decode())
        self.assertNotIn(b'[DONE]',b''.join(frames))
    def test_many_v2_deltas_preserve_stream_without_prefix_rebuilds(self):
        self.provider.wait_seconds=10
        self.bridge.ready=False
        pages=[]
        delta=("text_delta",{"text":"a"})
        for batch in range(511):
            pages.append(page(*([delta]*8),start=batch*8+1,more=True))
        pages.append(page(*([delta]*7),("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),
                           start=4089,terminal=4096))
        self.bridge.pages=pages
        status,body,_=self.call(dict(request(),stream=True))
        self.assertEqual(status,200)
        frames=list(body.frames)
        self.assertEqual(sum(b'"content":"a"' in frame for frame in frames),4095)
        self.assertIn(b'NATIVE_STREAM_REWRITE_REQUIRED',frames[-1])
        self.assertNotIn(b'[DONE]',frames[-1])
        self.assertEqual(self.bridge.submissions,1)
    def test_rewrite_errors_without_success(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_snapshot",{"text":"original"}),("text_snapshot",{"text":"revision"}))]
        wire=self.stream();self.assertIn("NATIVE_STREAM_REWRITE_REQUIRED",wire)
        self.assertNotIn('"content":"revision"',wire);self.assertNotIn('"finish_reason":"stop"',wire)
        self.assertNotIn("[DONE]",wire);self.assertEqual(self.bridge.submissions,1)
    def test_final_rewrite_and_nonstream_authority(self):
        self.bridge.ready=False
        self.bridge.pages=[page(("text_snapshot",{"text":"wrong draft"}),more=True),page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=2,terminal=2)]
        wire=self.stream();self.assertIn("NATIVE_STREAM_REWRITE_REQUIRED",wire);self.assertNotIn("[DONE]",wire)
        self.assertEqual(self.call()[1]["choices"][0]["message"]["content"],"real synthetic output");self.assertEqual(self.bridge.submissions,1)
    def test_refusal_not_content_or_tool_call(self):
        self.call();next(iter(self.bridge.records.values()))["result"]["output_blocks"]=[{"type":"refusal","text":"Cannot do that."}]
        wire=self.stream();self.assertIn('"refusal":"Cannot do that."',wire);self.assertNotIn('"content"',wire)
        self.assertNotIn("tool_calls",wire);self.assertIn("[DONE]",wire)
    def test_refusal_after_streamed_text_fails_closed_without_done(self):
        self.bridge.ready=False
        refusal=copy.deepcopy(task_result()["result"])
        refusal["output_blocks"]=[{"type":"refusal","text":"Cannot do that."}]
        self.bridge.terminal_result=refusal
        self.bridge.pages=[page(("text_delta",{"text":"Cannot do that."}),more=True),
                           page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=2,terminal=2)]
        wire=self.stream()
        self.assertIn("NATIVE_STREAM_REWRITE_REQUIRED",wire)
        self.assertNotIn("[DONE]",wire)
    def test_stream_options_survive_same_key_nonstream_recovery(self):
        self.bridge.ready=False
        refusal=copy.deepcopy(task_result()["result"])
        refusal["output_blocks"]=[{"type":"refusal","text":"Cannot do that."}]
        self.bridge.terminal_result=refusal
        self.bridge.pages=[page(("text_delta",{"text":"Cannot do that."}),more=True),
                           page(("task_terminal",{"outcome":"succeeded","liveness":"stopped_confirmed"}),start=2,terminal=2)]
        body=dict(request(),stream=True,stream_options={"include_usage":True})
        stream=self.call(body)
        self.assertIn(b"NATIVE_STREAM_REWRITE_REQUIRED",b"".join(stream[1].frames))
        body["stream"]=False
        status,completion,_=self.call(body)
        self.assertEqual(status,200)
        self.assertEqual(completion["choices"][0]["message"]["refusal"],"Cannot do that.")
        self.assertEqual(self.bridge.submissions,1)
    def test_invalid_terminal_or_usage_never_success(self):
        for change in ({"output_blocks":[]},{"native_completion":{"confirmed":False}},{"usage":{"state":"measured","total_tokens":0}}):
            with self.subTest(change=change):
                self.setUp();self.call();next(iter(self.bridge.records.values()))["result"].update(change)
                wire=self.stream();self.assertIn('"error"',wire);self.assertNotIn('"finish_reason":"stop"',wire);self.assertNotIn("[DONE]",wire)
    def test_idle_without_terminal_times_out(self):
        self.bridge.ready=False;self.bridge.pages=[page(("native_status",{"state":"idle","stop_reason":"end_turn"}))]
        wire=self.stream();self.assertIn("TASK_WAIT_TIMEOUT",wire);self.assertNotIn("[DONE]",wire);self.assertEqual(self.bridge.submissions,1)
    def test_changed_binding_during_observation_rejected(self):
        self.bridge.ready=False
        def mutated(task_id):
            value=Bridge.task(self.bridge,task_id);value["request"]["binding"]["native_model"]="fake-changed";return value
        self.bridge.task=mutated
        self.error("BRIDGE_BINDING_MISMATCH",self.call);self.assertEqual(self.bridge.submissions,1)
    def test_real_http_json_sse_headers(self):
        with running(self.provider) as url:
            address=urlsplit(url)
            for stream in (False,True):
                conn=http.client.HTTPConnection(address.hostname,address.port,timeout=2)
                body = dict(request(), stream=stream)
                if stream:
                    user = body["messages"][0]
                    user["content"] = [{"type": "text", "text": user["content"]}]
                    body["tools"] = []
                conn.request("POST","/v1/chat/completions",json.dumps(body),{"Authorization":"Bearer "+TOKEN,"Content-Type":"application/json"})
                response=conn.getresponse();wire=response.read();self.assertEqual(response.status,200)
                if stream:
                    self.assertEqual(response.getheader("Content-Type"),"text/event-stream");self.assertIsNone(response.getheader("Content-Length"));self.assertIn(b"data: [DONE]",wire)
                else:self.assertEqual(json.loads(wire)["object"],"chat.completion")
                conn.close()

    def test_http_output_limit_error_is_json_even_for_streaming(self):
        with running(self.provider) as url:
            address = urlsplit(url)
            conn = http.client.HTTPConnection(address.hostname, address.port, timeout=2)
            try:
                for field in ("max_tokens", "max_completion_tokens"):
                    with self.subTest(field=field):
                        payload = dict(request(), stream=True, **{field: 32})
                        conn.request("POST", "/v1/chat/completions", json.dumps(payload),
                                     {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"})
                        response = conn.getresponse()
                        error = json.loads(response.read())["error"]
                        self.assertEqual((response.status, error["code"], error["param"]),
                                         (400, "OUTPUT_TOKEN_LIMIT_UNSUPPORTED", field))
            finally:
                conn.close()
        self.assertEqual((self.bridge.lookups, self.bridge.submissions), (0, 0))
    def test_real_http_disconnect_does_not_resubmit(self):
        self.bridge.ready=False;self.provider.wait_seconds=1
        with running(self.provider) as url:
            address=urlsplit(url);conn=http.client.HTTPConnection(address.hostname,address.port,timeout=2)
            conn.request("POST","/v1/chat/completions",json.dumps(dict(request(),stream=True)),{"Authorization":"Bearer "+TOKEN,"Content-Type":"application/json","Idempotency-Key":"operation"})
            response=conn.getresponse();self.assertIn(b'"role":"assistant"',response.readline());response.close();conn.close()
            self.assertEqual(self.bridge.submissions,1)
            next(iter(self.bridge.records.values()))["result"]=task_result()["result"]
            self.assertEqual(self.call()[0],200);self.assertEqual(self.bridge.submissions,1)
