"""Bounded Native Ledger HTTP transport with the original bridge wire paths."""
from __future__ import annotations
import ipaddress
import http.client
import re
import urllib.error
import urllib.parse
import urllib.request
from .contracts import CONTRACT, MAX_TASK_WIRE_BYTES, TASK_WAIT_MS, NodeOffer, canonical, identifier, parse_json
from .errors import ChannelError
from .stage_timing import timed_stage


def origin(value):
    parsed = urllib.parse.urlsplit(value)
    if (parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"} or not parsed.hostname):
        raise ValueError("Expected an origin, not a URL containing path or credentials")
    try:
        loopback = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = parsed.hostname == "localhost"
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("HTTPS required outside loopback")
    parsed.port  # reject malformed port
    return value.rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPTransport:
    def __init__(self, base_url, token, *, timeout=5, max_response=MAX_TASK_WIRE_BYTES):
        self.base_url = origin(base_url)
        if (not isinstance(token, str) or not 16 <= len(token) <= 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise ValueError("An explicit service credential is required")
        if not 0 < timeout <= 60 or not 1 <= max_response <= MAX_TASK_WIRE_BYTES:
            raise ValueError("Invalid transport limits")
        self.token, self.timeout, self.max_response = token, timeout, max_response
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, method, path, payload=None, *, extra_headers=None):
        query_ok = (method == "GET" and re.fullmatch(
            r"/bridge/v1/tasks/[A-Za-z0-9_.:-]+/harness-events\?after=(0|[1-9][0-9]{0,15})&limit=8(?:&format=v2)?", path))
        if not path.startswith("/") or path.startswith("//") or ("?" in path and not query_ok) or "#" in path:
            raise ValueError("Invalid internal path")
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if extra_headers:
            for key, value in extra_headers.items():
                if key.lower() in {"authorization", "host", "content-length", "content-type"}:
                    raise ValueError("Protected HTTP header")
                if not isinstance(value, str) or any(ord(c) < 32 or ord(c) > 126 for c in value):
                    raise ValueError("Invalid HTTP header")
                headers[key] = value
        body = None if payload is None else canonical(payload).encode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            try:
                response = self.opener.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                if 300 <= response.status < 400:
                    raise ChannelError("BRIDGE_REDIRECT_REJECTED")
                # Bounded read(n) does NOT enforce Content-Length in http.client.
                # A peer can send complete JSON then EOF before its declared length.
                # Validate framing independently before interpreting success/error JSON.
                lengths = response.headers.get_all("Content-Length", [])
                transfers = response.headers.get_all("Transfer-Encoding", [])
                declared = None
                # P1a non-streaming contract requires one explicit length.
                # Chunked/close-delimited responses are not supported in this
                # version; do not infer completeness merely from valid JSON.
                if (len(lengths) != 1 or transfers or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
                    raise ChannelError("BRIDGE_INVALID_FRAMING")
                declared = int(lengths[0])
                if declared > self.max_response:
                    raise ChannelError("BRIDGE_RESPONSE_TOO_LARGE")
                raw = response.read(self.max_response + 1)
                if len(raw) > self.max_response:
                    raise ChannelError("BRIDGE_RESPONSE_TOO_LARGE")
                if declared is not None and len(raw) != declared:
                    raise ChannelError("BRIDGE_TRANSPORT_UNCERTAIN", 504)
                if response.headers.get_content_type() != "application/json":
                    raise ChannelError("BRIDGE_INVALID_RESPONSE")
                try:
                    value = parse_json(raw, self.max_response)
                except ChannelError:
                    raise ChannelError("BRIDGE_INVALID_RESPONSE") from None
                if not 200 <= response.status < 300:
                    error = value.get("error") if isinstance(value, dict) else None
                    code = error.get("code") if isinstance(error, dict) else None
                    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", code):
                        code = "BRIDGE_REQUEST_FAILED"
                    accepted = response.headers.get("X-Native-Accepted")
                    accepted = {"true": True, "false": False}.get(accepted)
                    raise ChannelError(code, response.status, accepted=accepted,
                                       param=error.get("param") if isinstance(error, dict) else None)
                return value
        except ChannelError:
            raise
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError):
            raise ChannelError("BRIDGE_TRANSPORT_UNCERTAIN", 504) from None


class BridgeClient:
    def __init__(self, base_url, token, ledger_instance, **transport_options):
        self.http = HTTPTransport(base_url, token, **transport_options)
        self.ledger_instance = identifier(ledger_instance)

    @staticmethod
    def key(value):
        return urllib.parse.quote(identifier(value), safe="")

    def capabilities(self):
        result = self.http.request("GET", "/bridge/v1/capabilities")
        if (not isinstance(result, dict) or result.get("harness_contract") != CONTRACT
                or result.get("ledger_instance") != self.ledger_instance
                or result.get("native_event_upload_versions") != [1, 2]
                or result.get("native_event_read_formats") != ["v1", "v2"]):
            raise ChannelError("BRIDGE_HARNESS_EXTENSION_REQUIRED", 503, accepted=False)
        return result

    def lookup(self, origin_key):
        try:
            return self.http.request("GET", "/bridge/v1/tasks/by-origin/" + self.key(origin_key))
        except ChannelError as exc:
            if exc.status == 404 and exc.code == "not_found":
                return None
            raise

    def submit(self, payload):
        self.capabilities()
        return self.http.request("POST", "/bridge/v1/tasks", payload)

    def events(self, task_id, cursor, *, format="v1"):
        from .event_contract import parse_cursor
        if format not in ("v1", "v2"):
            raise ValueError("Invalid native event format")
        cursor = parse_cursor(str(cursor))
        path = ("/bridge/v1/tasks/" + self.key(task_id) + "/harness-events?after="
                + str(cursor) + "&limit=8")
        if format == "v2":
            path += "&format=v2"
        return self.http.request("GET", path)

    def task(self, task_id):
        return self.http.request("GET", "/bridge/v1/tasks/" + self.key(task_id))


class NodeClient:
    def __init__(self, base_url, token, **transport_options):
        self.http = HTTPTransport(base_url, token, **transport_options)
        self.task_wait_supported = False

    def heartbeat(self, state, binding_digests):
        result = self.http.request("POST", "/bridge/node/v1/harness-heartbeat",
                                   {"state": state, "binding_digests": binding_digests})
        if (not isinstance(result, dict) or result.get("accepted") is not True
                or result.get("harness_contract") != CONTRACT
                or result.get("native_event_upload_versions") != [1, 2]):
            raise ChannelError("BRIDGE_HARNESS_EVENT_V2_REQUIRED", 503, accepted=False)
        self.task_wait_supported = (result.get("native_task_wait_ms") == TASK_WAIT_MS
                                    and self.http.timeout > TASK_WAIT_MS / 1000)
        return result

    def next_task(self, *, wait=False):
        path = "/bridge/node/v1/tasks/next"
        if wait and self.task_wait_supported:
            headers = {"X-Native-Task-Wait-Ms": str(TASK_WAIT_MS)}
            value = self.http.request("GET", path, extra_headers=headers)
        else:
            value = self.http.request("GET", path)
        if not isinstance(value, dict) or set(value) != {"task_id"}:
            raise ChannelError("BRIDGE_INVALID_OFFER")
        task_id = value["task_id"]
        if task_id is None:
            return None
        task_id = identifier(task_id, code="BRIDGE_INVALID_OFFER")
        task = self.http.request("GET", "/bridge/node/v1/tasks/" + BridgeClient.key(task_id))
        if not isinstance(task, dict) or task.get("remote_task_id") != task_id:
            raise ChannelError("BRIDGE_OFFER_ID_MISMATCH")
        return NodeOffer(task_id, task)

    def claim(self, task_id):
        return self.http.request("POST", f"/bridge/node/v1/tasks/{BridgeClient.key(task_id)}/claim", {"mode": "execute"})

    def start(self, task_id, claim_id):
        return self.http.request("POST", f"/bridge/node/v1/tasks/{BridgeClient.key(task_id)}/start", {"claim_id": claim_id})

    def observation(self, task_id, claim_id, grant_id, outcome, liveness, code):
        return self.http.request("POST", f"/bridge/node/v1/tasks/{BridgeClient.key(task_id)}/harness-observation",
                                 {"claim_id": claim_id, "start_grant_id": grant_id,
                                  "outcome": outcome, "liveness": liveness, "code": code})

    def event(self, task_id, claim_id, grant_id, event_seq, event):
        from .native_live_events import checked_event, MAX_EVENTS
        event, _ = checked_event(event)
        if type(event_seq) is not int or not 1 <= event_seq <= MAX_EVENTS:
            raise ValueError("LIVE_EVENT_SEQUENCE_INVALID")
        path = f"/bridge/node/v1/tasks/{BridgeClient.key(task_id)}/harness-event"
        payload = {"claim_id": claim_id, "start_grant_id": grant_id, "event_seq": event_seq,
                   "event_schema_version": 2, "event": event}
        try:
            receipt = self.http.request("POST", path, payload)
        except ChannelError as error:
            if (error.code, error.status) != ("BRIDGE_TRANSPORT_UNCERTAIN", 504):
                raise
            # Ledger binds the exact event digest to its grant and producer sequence.
            # Retry only this event once when the transport could not tell us whether it committed.
            with timed_stage('node.event_ack_retry', event_seq=event_seq, event_type=event['type']):
                receipt = self.http.request("POST", path, payload)
        expected = {"remote_task_id": task_id, "claim_id": claim_id, "start_grant_id": grant_id,
                    "event_seq": event_seq, "accepted": True}
        if receipt != expected or type(receipt.get("event_seq")) is not int or receipt.get("accepted") is not True:
            raise ChannelError("BRIDGE_INVALID_EVENT_ACK")
        return True

    def result(self, task_id, claim_id, grant_id, result):
        receipt = self.http.request("POST", f"/bridge/node/v1/tasks/{BridgeClient.key(task_id)}/harness-result",
                                    {"claim_id": claim_id, "start_grant_id": grant_id, "result": result})
        if (not isinstance(receipt, dict) or receipt.get("schema_version") != CONTRACT
                or receipt.get("remote_task_id") != task_id or receipt.get("claim_id") != claim_id
                or receipt.get("start_grant_id") != grant_id or receipt.get("result") != result):
            raise ChannelError("BRIDGE_INVALID_RESULT_ACK")
        return receipt
