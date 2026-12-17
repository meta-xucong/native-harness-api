"""Strict P1a wire types. The harness extension is NOT in Bridge main yet."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import re
from .errors import ChannelError
from .workbuddy_chat import MAX_REQUESTED_OUTPUT, MAX_WORKBUDDY_REQUEST_BYTES, OUTPUT_LIMIT_FIELD
from .workbuddy_tool_contract import (PARENT_FIELD, TOOLS_FIELD, TOOL_ERRORS, TOOL_PERMISSION_REASONS, TOOL_REQUEST_FIELDS,
                                    allow_client_tools, client_call_id, result_proposals, valid_parent, valid_tool_request)
from .workbuddy_token_usage import MAX_USAGE_WIRE_BYTES, METERED_MODELS, measured_usage, openai_usage

CONTRACT = "harness.invoke.v1"
TASK_WAIT_MS = 2000
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESULT_BYTES = 256 * 1024  # Aggregate decoded UTF-8 text/refusal bytes.
MAX_RESULT_WIRE_BYTES = 6 * MAX_RESULT_BYTES + 4096 + MAX_USAGE_WIRE_BYTES
# GET task carries both copies of the request alongside its terminal result.
MAX_TASK_WIRE_BYTES = MAX_RESULT_WIRE_BYTES + 2 * MAX_WORKBUDDY_REQUEST_BYTES + 16 * 1024
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def request_budget(model):
    return MAX_WORKBUDDY_REQUEST_BYTES if model.startswith("workbuddy-") else MAX_REQUEST_BYTES


def identifier(value, *, code="INVALID_IDENTITY"):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ChannelError(code, 400)
    return value


def canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        raise ChannelError("INVALID_JSON", 400) from None


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def parse_json(raw: bytes, maximum=MAX_REQUEST_BYTES):
    if len(raw) > maximum:
        raise ChannelError("BODY_TOO_LARGE", 413)
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result
    def invalid(_):
        raise ValueError("nonfinite")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)
        canonical(value).encode("utf-8")  # also reject lone surrogates
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise ChannelError("INVALID_JSON", 400) from None
    return value


def normalize_request(value):
    if not isinstance(value, dict):
        raise ChannelError("INVALID_REQUEST", 400)
    extra = set(value) - ({"model", "messages", "stream", "n", "user", OUTPUT_LIMIT_FIELD} | TOOL_REQUEST_FIELDS)
    if extra:
        raise ChannelError("UNSUPPORTED_PARAMETER", 400, param=sorted(extra)[0])
    model = identifier(value.get("model"), code="INVALID_MODEL")
    if "stream" in value and type(value["stream"]) is not bool:
        raise ChannelError("INVALID_STREAM", 400)
    if value.get("stream", False):
        raise ChannelError("STREAM_NOT_SUPPORTED", 400)
    if type(value.get("n", 1)) is not int or value.get("n", 1) != 1:
        raise ChannelError("UNSUPPORTED_N", 400)
    if "user" in value and (not isinstance(value["user"], str) or len(value["user"]) > 256):
        raise ChannelError("INVALID_USER_TAG", 400)
    messages = value.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 64:
        raise ChannelError("INVALID_MESSAGES", 400)
    normalized = []
    for item in messages:
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            raise ChannelError("INVALID_MESSAGE", 400)
        if not isinstance(item["role"], str) or item["role"] not in {"user", "assistant"}:
            raise ChannelError("ROLE_NOT_SUPPORTED", 400)
        if not isinstance(item["content"], str) or not item["content"].strip():
            raise ChannelError("INVALID_CONTENT", 400)
        normalized.append({"role": item["role"], "content": item["content"]})
    if normalized[-1]["role"] != "user":
        raise ChannelError("LAST_MESSAGE_MUST_BE_USER", 400)
    result = {"model": model, "messages": normalized, "stream": False, "n": 1}
    if OUTPUT_LIMIT_FIELD in value:
        limit = value[OUTPUT_LIMIT_FIELD]
        if (not model.startswith("workbuddy-") or type(limit) is not int
                or not 1 <= limit <= MAX_REQUESTED_OUTPUT):
            raise ChannelError("INVALID_OUTPUT_TOKEN_LIMIT", 400, param=OUTPUT_LIMIT_FIELD)
        result[OUTPUT_LIMIT_FIELD] = limit
    for field, validate in ((TOOLS_FIELD, valid_tool_request), (PARENT_FIELD, valid_parent)):
        if field in value:
            if not model.startswith('workbuddy-') or not validate(value[field]):
                raise ChannelError('INVALID_CLIENT_TOOL_CONTRACT', 400, param=field)
            result[field] = value[field]
    if len(canonical(result).encode()) > request_budget(model):
        raise ChannelError("BODY_TOO_LARGE", 413)
    return result  # user is ignored and is not part of execution semantics/digest


@dataclass(frozen=True)
class Identity:
    source: str
    tenant: str
    principal: str
    operation: str

    def __post_init__(self):
        for value in (self.source, self.tenant, self.principal, self.operation):
            identifier(value)

    def wire(self):
        return {"source": self.source, "tenant": self.tenant,
                "principal": self.principal, "operation": self.operation}

    @property
    def origin_key(self):
        return "h_" + digest(self.wire())


@dataclass(frozen=True)
class Binding:
    binding_id: str
    revision: int
    model_alias: str
    native_model: str

    def __post_init__(self):
        for value in (self.binding_id, self.model_alias, self.native_model):
            identifier(value)
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("Invalid binding revision")

    def wire(self):
        return {"binding_id": self.binding_id, "revision": self.revision,
                "model_alias": self.model_alias, "native_model": self.native_model}


@dataclass(frozen=True)
class NodeOffer:
    """The requested offer ID plus its fetched body; Node must verify both."""
    task_id: str
    task: dict


def envelope(identity, request, binding, ledger_instance):
    return {"schema_version": CONTRACT, "origin_key": identity.origin_key,
            "identity": identity.wire(), "request_digest": digest(request),
            "ledger_instance": identifier(ledger_instance),
            "request": {"binding": binding.wire(), "messages": request["messages"],
                        "client_request": request}}


def checked_task(task, identity, request_digest, ledger_instance):
    if not isinstance(task, dict) or task.get("schema_version") != CONTRACT:
        raise ChannelError("BRIDGE_CONTRACT_MISMATCH")
    if (task.get("ledger_instance") != ledger_instance or task.get("identity") != identity.wire()
            or task.get("origin_key") != identity.origin_key):
        raise ChannelError("BRIDGE_IDENTITY_MISMATCH")
    if task.get("request_digest") != request_digest:
        raise ChannelError("IDEMPOTENCY_CONFLICT", 409)
    identifier(task.get("remote_task_id"), code="BRIDGE_INVALID_TASK")
    if type(task.get("created")) is not int or task["created"] < 0:
        raise ChannelError("BRIDGE_INVALID_TASK")
    try:
        frozen = task["request"]
        client = normalize_request(frozen["client_request"])
        binding = Binding(**frozen["binding"])
        if (digest(client) != request_digest or frozen["messages"] != client["messages"]
                or binding.model_alias != client["model"]):
            raise ValueError()
    except (KeyError, TypeError, ValueError, ChannelError):
        raise ChannelError("BRIDGE_INVALID_TASK") from None
    return task


PRE_PROMPT_ABORTED = 'PRE_PROMPT_ABORTED'


def pre_prompt_abort_result(session_opened):
    if type(session_opened) is not bool:
        raise ValueError('Explicit WorkBuddy session closure evidence required')
    return {'outcome': 'failed', 'liveness': 'stopped_confirmed', 'code': PRE_PROMPT_ABORTED,
            'output_blocks': [], 'usage': {'state': 'unknown'},
            'pre_prompt_abort': {'prompt_intent_issued': False, 'owned_cleanup_confirmed': True,
                                 'session_new_intent_issued': session_opened,
                                 'session_close_acknowledged': session_opened}}


def completion(task, *, proposal_index=0):
    result = task.get("result")
    if task.get("result_expired"):
        raise ChannelError("RESULT_EXPIRED", 410, accepted=True)
    if not result:
        raise ChannelError("TASK_WAIT_TIMEOUT", 504, accepted=True)
    if (not isinstance(result, dict) or not isinstance(result.get("outcome"), str)
            or result["outcome"] not in {"succeeded", "failed", "cancelled"}):
        raise ChannelError("NATIVE_INVALID_RESULT", accepted=True)
    if result["outcome"] == "failed":
        if result.get("code") == "TASK_EXPIRED":
            raise ChannelError("TASK_EXPIRED", 410, accepted=True)
        if result.get('code') in TOOL_ERRORS:
            reason = result.get('tool_error_reason')
            raise ChannelError(result['code'], 422, accepted=True,
                               reason=reason if type(reason) is str and reason in TOOL_PERMISSION_REASONS else None)
        raise ChannelError("NATIVE_EMPTY_RESULT" if result.get("code") == "NATIVE_EMPTY_RESULT" else
                           "NATIVE_MODEL_MISMATCH" if result.get("code") == "MODEL_MISMATCH" else "NATIVE_FAILED", accepted=True)
    if result["outcome"] == "cancelled":
        raise ChannelError("TASK_CANCELLED", 409, accepted=True)
    native = result.get("native_completion")
    if (not isinstance(native, dict) or native.get("confirmed") is not True
            or native not in ({"confirmed": True}, {"confirmed": True, "stop_reason": "max_tokens"})):
        raise ChannelError("NATIVE_UNCONFIRMED_RESULT", accepted=True)
    try:
        binding = task["request"]["binding"]
        evidence = result["model_evidence"]
        if evidence.get("selected") != binding["native_model"] or evidence.get("reported") != binding["native_model"]:
            raise ChannelError("NATIVE_MODEL_MISMATCH", accepted=True)
        blocks = result["output_blocks"]
        try:
            proposals = result_proposals(result)
        except ValueError:
            raise ChannelError('NATIVE_INVALID_RESULT', accepted=True) from None
        if proposals and (blocks != [] or result.get('liveness') != 'stopped_confirmed'
                or native != {'confirmed': True} or not all(
                    allow_client_tools(task['request']['client_request'], call) for call in proposals)):
            raise ChannelError('NATIVE_INVALID_RESULT', accepted=True)
        if proposal_index and not 0 < proposal_index < len(proposals):
            raise ChannelError('CLIENT_TOOL_RESULT_MISMATCH', 409, accepted=False)
        if not isinstance(blocks, list) or (not blocks and not proposals) or len(blocks) > 32:
            raise ChannelError("NATIVE_EMPTY_RESULT", accepted=True)
        texts, refusals = [], []
        for block in blocks:
            if (not isinstance(block, dict) or set(block) != {"type", "text"}
                    or not isinstance(block["type"], str) or block["type"] not in {"text", "refusal"}
                    or not isinstance(block["text"], str) or not block["text"].strip()):
                raise ChannelError("NATIVE_INVALID_RESULT", accepted=True)
            (texts if block["type"] == "text" else refusals).append(block["text"])
        if sum(len(text.encode("utf-8")) for text in texts + refusals) > MAX_RESULT_BYTES:
            raise ChannelError("RESULT_TOO_LARGE", accepted=True)
        message = {"role": "assistant", "content": "".join(texts) or None}
        if refusals:
            message["refusal"] = "".join(refusals)
        finish = 'length' if native.get('stop_reason') == 'max_tokens' else 'stop'
        if proposals:
            proposal = proposals[proposal_index]
            message['tool_calls'] = [{'id': client_call_id(task['remote_task_id'], proposal_index), 'type': 'function',
                'function': {'name': proposal['name'], 'arguments': canonical(proposal['arguments'])}}]
            finish = 'tool_calls'
        response = {"id": "chatcmpl-" + task["remote_task_id"], "object": "chat.completion",
                    "created": task["created"], "model": binding["model_alias"],
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
        usage = result.get("usage")
        if proposal_index == 0 and usage != {"state": "unknown"}:
            if (binding['native_model'] not in METERED_MODELS or result.get('liveness') != 'stopped_confirmed'
                    or result.get('model_evidence') != {'selected': binding['native_model'],
                                                        'reported': binding['native_model']}
                    or not measured_usage(usage, model=binding['native_model'])):
                raise ChannelError("NATIVE_INVALID_RESULT", accepted=True)
            response['usage'] = openai_usage(usage)
        if proposal_index:
            response['id'] += '-tool-' + str(proposal_index+1)
        if len(canonical(response).encode()) > MAX_RESULT_WIRE_BYTES:
            raise ChannelError("RESULT_TOO_LARGE", accepted=True)
        return response
    except (KeyError, TypeError, AttributeError, UnicodeError):
        raise ChannelError("NATIVE_INVALID_RESULT", accepted=True) from None
