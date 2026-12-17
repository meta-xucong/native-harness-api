"""Ordinary API-key Chat Completions ingress over the existing Bridge ledger.

One trusted resource domain, not downstream-user isolation. Without a directly
received Idempotency-Key every HTTP request is a new operation, including a
gateway retry. This process never retries submission or executes a model.
"""
from datetime import datetime, timezone
import hashlib
import math
import sys
import time
import threading
import uuid

from .contracts import MAX_REQUEST_BYTES, MAX_RESULT_BYTES, Identity, canonical, checked_task, completion, digest, envelope, identifier, normalize_request
from .errors import ChannelError
from .event_contract import project_events
from .facade import Facade
from .http_server import EventStream, single_header
from .workbuddy_chat import (DSH_WAIT_STATUS, MAX_REQUESTED_OUTPUT, MAX_WORKBUDDY_HTTP_BYTES,
                            OUTPUT_LIMIT_FIELD, text_history, without_dsh_tool_time_context)
from .workbuddy_tool_contract import (PARENT_FIELD, TOOLS_FIELD, TOOL_ERRORS, TOOL_REQUEST_FIELDS,
                                    client_call_index, client_call_task, normalize_tools, result_proposals, same_client_call)

MAX_OBSERVATION_WAIT_SECONDS = 7200
STREAM_HEARTBEAT_SECONDS = 15
DSH_FIRST_PROGRESS_SECONDS = 5
DSH_PROGRESS_SECONDS = 20


def normalize_provider_request(payload, *, workbuddy_chat=False, workbuddy_client_tools=False,
                               dsh_time_context=False):
    if not isinstance(payload, dict):
        raise ChannelError("INVALID_REQUEST", 400)
    value = dict(payload)
    private = ({OUTPUT_LIMIT_FIELD} | TOOL_REQUEST_FIELDS).intersection(value)
    if private:
        raise ChannelError("UNSUPPORTED_PARAMETER", 400, param=sorted(private)[0])
    alias = value.get("model")
    compatible = workbuddy_chat and isinstance(alias, str) and alias.startswith("workbuddy-")
    client_tools = compatible and workbuddy_client_tools
    stream = value.get("stream", False)
    if type(stream) is not bool:
        raise ChannelError("INVALID_STREAM", 400)
    if "stream_options" in value:
        options = value.pop("stream_options")
        if (not isinstance(options, dict) or set(options) - {"include_usage"}
                or ("include_usage" in options and type(options["include_usage"]) is not bool)):
            raise ChannelError("INVALID_STREAM_OPTIONS", 400, param="stream_options")

    limits = {}
    for field in ("max_completion_tokens", "max_tokens"):
        limit = value.pop(field, None)
        if limit is None:
            continue
        if type(limit) is not int or limit < 1 or (compatible and limit > MAX_REQUESTED_OUTPUT):
            raise ChannelError("INVALID_OUTPUT_TOKEN_LIMIT", 400, param=field)
        limits[field] = limit
    if len(set(limits.values())) > 1:
        raise ChannelError("CONFLICTING_OUTPUT_TOKEN_LIMITS", 400, param="max_completion_tokens")
    if limits and not compatible:
        # Only the opt-in WorkBuddy route maps this to a native setting.
        raise ChannelError("OUTPUT_TOKEN_LIMIT_UNSUPPORTED", 400, param=next(iter(limits)))
    if limits:
        value[OUTPUT_LIMIT_FIELD] = next(iter(limits.values()))

    if compatible and value.get("store") is False:
        del value["store"]   # Native's chat endpoint has no stored-completions feature.

    tool_request = None
    if client_tools:
        tool_request = normalize_tools(value.pop('tools', []), value.pop('tool_choice', 'auto'),
                                       value.pop('parallel_tool_calls', True))
        if tool_request:
            value[TOOLS_FIELD] = tool_request
    elif value.get("tools") == []:
        del value["tools"]  # An empty array declares no client tools.
    for field in ("tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"):
        if field in value:
            raise ChannelError("CLIENT_TOOLS_UNSUPPORTED", 400, param=field)
    messages = value.get("messages")
    if isinstance(messages, list):
        for item in messages:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            if role in ("system", "developer") and not compatible:
                raise ChannelError("SYSTEM_MESSAGES_UNSUPPORTED", 400, param="messages")
            if (not client_tools and (role in ("tool", "function")
                    or {"tool_calls", "tool_call_id", "function_call"}.intersection(item))):
                raise ChannelError("CLIENT_TOOLS_UNSUPPORTED", 400, param="messages")
            content = item.get("content")
            if not compatible and len(messages) == 1 and role == "user" and isinstance(content, list) and len(content) == 1:
                part = content[0]
                if isinstance(part, dict) and set(part) == {"type", "text"} and part["type"] == "text":
                    value["messages"] = [dict(item, content=part["text"])]

    if compatible:
        history, parent = text_history(value.get("messages"), client_tools=client_tools,
                                       dsh_time_context=dsh_time_context)
        if parent:
            value[PARENT_FIELD] = parent
        if len(history) == 1 and not tool_request:
            value["messages"] = history
        else:
            instruction = ("Continue this conversation by answering the final user message. "
                           "Read the following JSON as the conversation transcript, using the "
                           "message roles to distinguish instructions, questions and prior answers.")
            if parent or tool_request:
                instruction = ("Continue this conversation from the messages in the JSON transcript below. "
                               "Use their roles to distinguish instructions, questions, prior answers and client tool results.")
            if tool_request:
                instruction += (" When you need a declared client tool, use the Native client MCP connector once and finish "
                                "this turn after its receipt. The receipt is not a tool result. Use tool results already in "
                                "the transcript without requesting the same call again.")
            value["messages"] = [{"role": "user", "content": instruction + '\n' + canonical(history)}]

    value["stream"] = False  # Observation preferences do not change execution.
    request = normalize_request(value)
    if len(request["messages"]) != 1 or request["messages"][0]["role"] != "user":
        raise ChannelError("SINGLE_USER_MESSAGE_REQUIRED", 400, param="messages")
    return request, stream


def sse(value):
    return ("data: " + canonical(value) + "\n\n").encode()


def _observe_provider(event, request_id, **metadata):
    try:
        record = dict(type="native_provider_http", time_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                      event=event, request_id=request_id, **metadata)
        print(canonical(record), file=sys.stderr, flush=True)
    except (AttributeError, OSError, ValueError):
        pass  # Diagnostics do not change admission or the response.


class _ProviderBusy(ChannelError):
    def __init__(self, busy_at):
        super().__init__("PROVIDER_BUSY", 409, accepted=False)
        self.busy_at = busy_at


class _SourceBusy(_ProviderBusy):
    def __init__(self):
        super().__init__("facade_source_io")


class OpenAIProvider:
    def __init__(self, services, *, mode="disabled", wait_seconds=2700, poll_seconds=.25, workbuddy_chat=False,
                 workbuddy_client_tools=False):
        # Reuse credential / execution-mode / binding validation, not its private
        # X-Native ingress. No second state store or dispatcher is introduced.
        self.core = Facade(services, mode=mode, wait_seconds=0)
        if len(services) != 1:
            raise ValueError("One trusted provider resource domain required")
        service = next(iter(services.values()))
        if type(service.owner) is not tuple or len(service.owner) != 2:
            raise ValueError("Explicit provider owner required")
        for part in service.owner:
            identifier(part)
        if (type(wait_seconds) not in (int, float) or not math.isfinite(wait_seconds)
                or not 0 <= wait_seconds <= MAX_OBSERVATION_WAIT_SECONDS or type(poll_seconds) not in (int, float)
                or not math.isfinite(poll_seconds) or not .001 <= poll_seconds <= 1):
            raise ValueError("Invalid bounded provider observation timing")
        self.services = self.core.services
        self.workbuddy_chat = workbuddy_chat
        self.workbuddy_client_tools = workbuddy_client_tools
        self.max_body_bytes = MAX_WORKBUDDY_HTTP_BYTES if workbuddy_chat else MAX_REQUEST_BYTES
        self.wait_seconds, self.poll_seconds = wait_seconds, poll_seconds
        self._bridge_io = threading.Lock()

    def handle(self, method, path, headers, payload):
        service = self.core.authenticate(headers)
        if method == "GET" and path == "/v1/models":
            bindings = self.core.validated_bindings(service, self.core.mode)
            models = sorted(bindings) if service.accepting_new else []
            return 200, {"object": "list", "data": [
                {"id": alias, "object": "model", "created": 0, "owned_by": "native-harness"}
                for alias in models]}, {}
        if method != "POST" or path != "/v1/chat/completions":
            raise ChannelError("NOT_FOUND", 404)
        request_id = uuid.uuid4().hex
        try:
            status, body, response_headers = self._complete(service, headers, payload, request_id)
        except ChannelError as error:
            error.request_id = request_id
            if isinstance(error, _ProviderBusy):
                _observe_provider("busy", request_id, busy_at=error.busy_at)
            raise
        return status, body, {**response_headers, "X-Request-ID": request_id}

    def _complete(self, service, headers, payload, request_id):
        if single_header(headers, "X-Native-Stream-Protocol", required=False) is not None:
            raise ChannelError("NATIVE_STREAM_PROTOCOL_UNSUPPORTED", 400)
        user_agents = headers.get_all("User-Agent", [])
        dsh_progress = self.workbuddy_chat and len(user_agents) == 1 and user_agents[0].startswith("deepseek-harness/")
        request, stream = normalize_provider_request(payload, workbuddy_chat=self.workbuddy_chat,
                                                      workbuddy_client_tools=self.workbuddy_client_tools,
                                                      dsh_time_context=dsh_progress)
        dsh_progress = dsh_progress and request["model"].startswith("workbuddy-")
        key = single_header(headers, "Idempotency-Key", required=False)
        if key is not None and (len(key) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in key)):
            raise ChannelError("INVALID_IDEMPOTENCY_KEY", 400)
        resume = single_header(headers, "Last-Event-ID", required=False)
        if resume is not None and (resume != "0" or key is None or not stream):
            raise ChannelError("STREAM_RESUME_NOT_SUPPORTED", 400)
        operation = "provider-" + (hashlib.sha256(key.encode()).hexdigest() if key else uuid.uuid4().hex)
        parent = request.get(PARENT_FIELD)
        if parent:
            operation = "provider-tool-" + hashlib.sha256(parent['id'].encode()).hexdigest()
        identity = Identity(service.source, *service.owner, operation)
        request_digest = digest(request)
        task = self._call_bridge(service.bridge.lookup, identity.origin_key)
        if task is None:
            if parent:
                next_proposal = self._check_tool_parent(service, request['model'], parent)
                if next_proposal is not None:
                    return self._next_tool_response(next_proposal, stream, self._stream_receipt(
                        request_id, client_call_task(parent['id'])))
            if resume is not None:
                raise ChannelError("TASK_NOT_FOUND", 404, accepted=False)
            bindings = self.core.validated_bindings(service, self.core.mode)
            if not service.accepting_new:
                raise ChannelError("NEW_ADMISSION_DISABLED", 503, accepted=False)
            binding = bindings.get(request["model"])
            if binding is None:
                raise ChannelError("MODEL_NOT_AVAILABLE", 400, accepted=False, param="model")
            frozen_binding = digest(binding.wire())
            try:
                task = self._call_bridge(service.bridge.submit, envelope(identity, request, binding, service.bridge.ledger_instance))
            except ChannelError as error:
                if parent and dsh_progress and error.code == "idempotency_conflict":
                    task = self._call_bridge(service.bridge.lookup, identity.origin_key)
                    if task is None:
                        raise
                    request_digest = self._tool_replay_digest(task, request, request_digest)
                elif error.accepted is False:
                    # This conflict belongs to the request, not the upstream account.
                    # A 429 makes some OpenAI gateways cool down the whole provider.
                    if (error.code, error.status) == ("queue_capacity", 429):
                        raise _ProviderBusy("ledger_execution_slot") from None
                    raise
                else:
                    raise ChannelError("EXECUTION_UNCERTAIN", 409, accepted=True) from None
            checked_task(task, identity, request_digest, service.bridge.ledger_instance)
            if digest(task["request"]["binding"]) != frozen_binding:
                raise ChannelError("BRIDGE_BINDING_MISMATCH", 409, accepted=True)
        else:
            if parent and dsh_progress:
                request_digest = self._tool_replay_digest(task, request, request_digest)
            checked_task(task, identity, request_digest, service.bridge.ledger_instance)
            frozen_binding = digest(task["request"]["binding"])
        deadline = time.monotonic() + self.wait_seconds
        context = (service.bridge, identity, request_digest, frozen_binding, task["remote_task_id"])
        if (task.get('result') or {}).get('code') in TOOL_ERRORS:
            # A replay can return the original error before committing SSE headers.
            completion(task)
        if stream:
            # Reserve the final error flush inside, never beyond, the budget.
            observe_deadline = deadline - min(.05, self.wait_seconds / 2)
            include_usage = payload.get('stream_options', {}).get('include_usage', False)
            return 200, EventStream(self._stream(task, context, observe_deadline, include_usage, dsh_progress, request_id),
                                    deadline, self._stream_receipt(request_id, context[4])), {}
        try:
            while True:
                self._check(task, context)
                if task.get("result") or task.get("result_expired"):
                    return 200, completion(task), {}
                self._pause(task, deadline)
                try:
                    task = self._call_bridge(service.bridge.task, context[4])
                except _SourceBusy:
                    continue
        except ChannelError as error:
            raise self._accepted_error(error) from None

    @staticmethod
    def _tool_replay_digest(task, request, request_digest):
        frozen = task["request"]["client_request"]
        if (task["request_digest"] != request_digest
                and without_dsh_tool_time_context(frozen) == without_dsh_tool_time_context(request)):
            return task["request_digest"]
        return request_digest

    def _check_tool_parent(self, service, model, parent):
        task_id = client_call_task(parent['id'])
        index = client_call_index(parent['id'])
        task = self._call_bridge(service.bridge.task, task_id)
        try:
            identity = Identity(**task['identity'])
            if (task['remote_task_id'] != task_id or identity.source != service.source
                    or (identity.tenant, identity.principal) != service.owner):
                raise ValueError('Tool parent owner mismatch')
            checked_task(task, identity, task['request_digest'], service.bridge.ledger_instance)
            result = task['result']
            proposals = result_proposals(result)
            received = [*(item['call'] for item in parent.get('previous', [])), parent['call']]
            if (task.get('result_expired') or task['request']['binding']['model_alias'] != model
                    or result.get('outcome') != 'succeeded' or len(proposals) <= index or len(received) != index+1
                    or not all(same_client_call(stored, caller) for stored, caller in zip(proposals, received))
                    or completion(task)['choices'][0]['finish_reason'] != 'tool_calls'):
                raise ValueError('Tool parent result mismatch')
            if index + 1 < len(proposals):
                return completion(task, proposal_index=index+1)
        except (KeyError, TypeError, ValueError, AttributeError, ChannelError):
            raise ChannelError('CLIENT_TOOL_RESULT_MISMATCH', 409, accepted=False, param='messages') from None

    @staticmethod
    def _stream_receipt(request_id, task_id):
        def on_close(reason, done_written):
            _observe_provider("stream_closed", request_id, task_id=task_id, reason=reason, done_written=done_written)
        return on_close

    @staticmethod
    def _next_tool_response(reply, stream, on_close):
        if not stream:
            return 200, reply, {}
        base = {**reply, 'object': 'chat.completion.chunk'}
        tool, = reply['choices'][0]['message']['tool_calls']
        frames = (sse({**base, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'tool_calls': [
            {'index': 0, **tool}]}, 'finish_reason': None}]}),
            sse({**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]}), b'data: [DONE]\n\n')
        return 200, EventStream((frame for frame in frames), time.monotonic()+5, on_close), {}

    def _call_bridge(self, method, *args):
        # One source call leaves the Bridge's other bounded slot for the Node.
        # Admission fails immediately; accepted observers keep their own deadline.
        if not self._bridge_io.acquire(blocking=False):
            raise _SourceBusy()
        try:
            return method(*args)
        finally:
            self._bridge_io.release()

    @staticmethod
    def _accepted_error(error):
        # Conflict is not an anti-retry mechanism: many SDKs retry HTTP 409.
        status = 422 if error.code in TOOL_ERRORS else (410 if error.status == 410 else 409)
        return ChannelError(error.code, status, accepted=True, param=error.param, reason=error.reason)

    @staticmethod
    def _check(task, context):
        bridge, identity, request_digest, frozen_binding, task_id = context
        checked_task(task, identity, request_digest, bridge.ledger_instance)
        if task["remote_task_id"] != task_id or digest(task["request"]["binding"]) != frozen_binding:
            raise ChannelError("BRIDGE_BINDING_MISMATCH", 409, accepted=True)

    def _pause(self, task, deadline):
        if task.get("liveness") == "unknown":
            raise ChannelError("EXECUTION_UNCERTAIN", 409, accepted=True)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            code = "APPROVAL_PENDING" if task.get("liveness") == "waiting_approval" else "TASK_WAIT_TIMEOUT"
            raise ChannelError(code, 409, accepted=True)
        time.sleep(min(self.poll_seconds, remaining))

    def _stream(self, task, context, deadline, include_usage=False, dsh_progress=False, request_id=None):
        bridge, identity, request_digest, frozen_binding, task_id = context
        client_tools = TOOLS_FIELD in task['request']['client_request']
        cursor, sent_parts, sent_length, sent_bytes = 0, [], 0, 0
        last_heartbeat = time.monotonic()
        next_progress = last_heartbeat + DSH_FIRST_PROGRESS_SECONDS
        progress_written = False

        def heartbeat():
            nonlocal last_heartbeat, next_progress, progress_written
            now = time.monotonic()
            # A large-request gateway may hold headers, the role and comments
            # until the first semantic chunk. Send the first DSH status early.
            if dsh_progress and now >= next_progress:
                last_heartbeat = now
                next_progress = now + DSH_PROGRESS_SECONDS
                yield chunk({"reasoning_content": DSH_WAIT_STATUS + "\n"})
                # The HTTP writer resumes after the frame was written and flushed.
                if not progress_written:
                    progress_written = True
                    if request_id is not None:
                        _observe_provider("dsh_progress_written", request_id, task_id=task_id)
            elif now - last_heartbeat >= STREAM_HEARTBEAT_SECONDS:
                last_heartbeat = now
                yield b": observing\n\n"

        base_chunk = {"id": "chatcmpl-" + task_id, "object": "chat.completion.chunk",
                      "created": task["created"], "model": task["request"]["binding"]["model_alias"]}

        def chunk(delta, finish=None):
            return sse({**base_chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})
        def suffix(text):
            nonlocal sent_length, sent_bytes
            size = len(text.encode("utf-8"))
            if size > MAX_RESULT_BYTES:
                raise ChannelError("RESULT_TOO_LARGE", 413, accepted=True)
            offset = 0
            for part in sent_parts:
                if not text.startswith(part, offset):
                    raise ChannelError("NATIVE_STREAM_REWRITE_REQUIRED", 409, accepted=True)
                offset += len(part)
            if len(text) < sent_length:
                raise ChannelError("NATIVE_STREAM_REWRITE_REQUIRED", 409, accepted=True)
            delta = text[sent_length:]
            # A complete snapshot becomes the new comparison baseline. Keeping
            # every old delta here would make each later snapshot rescan the
            # entire history even though the bytes have already been verified.
            sent_parts[:] = [text]
            sent_length = len(text)
            sent_bytes = size
            return delta
        try:
            self._check(task, context)
            yield chunk({"role": "assistant"})
            last_heartbeat = time.monotonic()
            next_progress = last_heartbeat + DSH_FIRST_PROGRESS_SECONDS
            while True:
                if task.get("result") or task.get("result_expired"):
                    final = completion(task)
                else:
                    try:
                        page = self._call_bridge(lambda: project_events(
                            bridge.events(task_id, cursor, format="v2"), task, identity,
                            request_digest, frozen_binding, bridge, cursor))
                    except _SourceBusy:
                        self._pause(task, deadline)
                        yield from heartbeat()
                        continue
                    final = None
                    for event in page["events"]:
                        kind, data = event["type"], event["data"]
                        if (client_tools and kind in ("text_snapshot", "text_delta")
                                and data.get("client_visible") is not True):
                            yield from heartbeat()
                            continue
                        if kind == "text_snapshot":
                            delta = suffix(data["text"])
                            if delta:
                                yield chunk({"content": delta})
                                last_heartbeat = time.monotonic()
                                next_progress = last_heartbeat + DSH_PROGRESS_SECONDS
                        elif kind == "text_delta":
                            size = len(data["text"].encode("utf-8"))
                            if sent_bytes + size > MAX_RESULT_BYTES:
                                raise ChannelError("RESULT_TOO_LARGE", 413, accepted=True)
                            sent_parts.append(data["text"])
                            sent_length += len(data["text"])
                            sent_bytes += size
                            yield chunk({"content": data["text"]})
                            last_heartbeat = time.monotonic()
                            next_progress = last_heartbeat + DSH_PROGRESS_SECONDS
                        elif kind == "completion":
                            final = data
                        elif kind == "task_error":
                            raise ChannelError(data["code"], data["status"], accepted=True, reason=data.get('reason'))
                        else:
                            yield from heartbeat()
                    cursor = page["next_cursor"]
                    if final is None and page["has_more"]:
                        if time.monotonic() >= deadline:
                            raise ChannelError("TASK_WAIT_TIMEOUT", 409, accepted=True)
                        continue
                if final is not None:
                    message = final["choices"][0]["message"]
                    if message.get('tool_calls'):
                        yield chunk({'tool_calls': [{'index': 0, **message['tool_calls'][0]}]})
                    else:
                        delta = suffix(message["content"] or "")
                        if delta:
                            yield chunk({"content": delta})
                    if message.get("refusal"):
                        yield chunk({"refusal": message["refusal"]})
                    yield chunk({}, final["choices"][0]["finish_reason"])
                    if include_usage and 'usage' in final:
                        yield sse({**base_chunk, 'choices': [], 'usage': final['usage']})
                    yield b"data: [DONE]\n\n"
                    return
                self._pause(task, deadline)
                yield from heartbeat()
                # Refresh liveness and validate the same task. Durable event
                # pages still own the sequence; no subsequent call can submit.
                try:
                    task = self._call_bridge(bridge.task, task_id)
                except _SourceBusy:
                    continue
                self._check(task, context)
        except ChannelError as error:
            yield sse(self._accepted_error(error).body())
            if error.code in TOOL_ERRORS:
                # End transport after the explicit error, without a success choice or usage.
                # The raw Chat Completions gateway otherwise replaces the error with a truncation.
                yield b'data: [DONE]\n\n'
        except Exception:
            yield sse(ChannelError("OBSERVATION_UNAVAILABLE", 409, accepted=True).body())
