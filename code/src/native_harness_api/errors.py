"""Bounded public failures: never include exception, path, or credential text."""
class ChannelError(Exception):
    def __init__(self, code: str, status: int = 502, *, accepted: bool | None = None, param: str | None = None,
                 reason: str | None = None):
        self.code, self.status, self.accepted = code, status, accepted
        self.request_id = None  # Set by ingress from its own generated request ID.
        self.param = param if isinstance(param, str) and len(param) <= 64 and param.replace("_", "").isalnum() else None
        self.reason = reason if isinstance(reason, str) and len(reason) <= 64 and reason.replace('_', '').isascii() and reason.replace('_', '').isalnum() else None
        super().__init__(code)

    def body(self):
        value = {"error": {"message": self.code, "type": "native_channel_error", "code": self.code}}
        if self.param is not None:
            value["error"]["param"] = self.param
        if self.reason is not None:
            value['error']['reason'] = self.reason
            value['error']['message'] = self.code + ': ' + self.reason
        if self.code.startswith('CLIENT_TOOL_'):
            value['error']['type'] = 'invalid_request_error'
        return value
