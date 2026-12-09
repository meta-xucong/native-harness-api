"""Bounded beta16 model-request and fresh-session token receipts.

Source: official 0.2.0-beta.16 docs/acp-v2.md usage contract (SHA256
97c612e2682ab1ed235ec3797f8bbab7ccd8f9f918a6204e34b8ca75d1fec9c2).
Scalar names below are an explicit conservative projection allowlist, NOT a
promise every provider supplies them or that similarly named counters add up.
The terminal cumulative snapshot corroborates a single fresh, unresumed session.
"""
import hashlib
import json
import math

from .workbuddy_token_usage import COUNTERS, METERED_MODELS, measured_usage, token_count

TOKEN_FIELDS = frozenset({
    'input_tokens', 'output_tokens', 'prompt_tokens', 'completion_tokens', 'total_tokens',
    'cache_read_input_tokens', 'cache_creation_input_tokens',
    'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens', 'prompt_cache_write_tokens',
    'inputTokens', 'outputTokens', 'totalTokens', 'cacheReadTokens', 'cacheCreationTokens',
})
CREDIT_FIELDS = frozenset({'credit', 'credits'})
_DETAIL = 'prompt_tokens_details.cached_tokens'
_REQUEST_MODEL = 'codebuddy.ai/requestModelId'
_RESPONSE_MODEL = 'codebuddy.ai/responseModelId'


def _identity(value):
    return type(value) is str and 0 < len(value) <= 512


def _number(value, *, integer=False):
    if type(value) not in (int, float) or (integer and type(value) is not int):
        return False
    return 0 <= value <= (2**53 - 1 if integer else 10**12) and math.isfinite(value)


class UsageEvidence:
    """Capture after bounded JSON/frame validation; expose only ACK-bound scope.

    Does not throw observer failures into native execution. Records and reasons
    are bounded. Conflicting revisions are flagged, never silently last-wins.
    Cost/context/session-total frames are deliberately not added to turn totals.
    """
    def __init__(self, *, max_records=512, max_events=4096):
        if (type(max_records) is not int or not 1 <= max_records <= 512
                or type(max_events) is not int or not 1 <= max_events <= 65536):
            raise ValueError('USAGE_EVIDENCE_LIMIT_INVALID')
        self.max_records, self.max_events = max_records, max_events
        self._records = {}
        self._events = 0
        self._issues = set()
        self._scope_only = 0
        self._terminal = {}
        self._models = {}

    def observe(self, envelope):
        self._events += 1
        if self._events > self.max_events:
            self._issues.add('event_limit')
            return
        try:
            if type(envelope) is not dict or type(envelope.get('update')) is not dict:
                self._issues.add('invalid_envelope')
                return
            update = envelope['update']
            meta = update.get('_meta')
            if type(meta) is not dict:
                if update.get('sessionUpdate') == 'usage_update':
                    self._scope_only += 1
                return
            root_session = envelope.get('sessionId')
            run = meta.get('codebuddy.ai/requestId')
            root_run = meta.get('codebuddy.ai/rootRequestId')
            message = meta.get('codebuddy.ai/messageId')
            child = meta.get('codebuddy.ai/subagent')
            if child is None and root_run is None:
                root_run = run
            if (update.get('sessionUpdate') == 'state_update' and update.get('state') == 'idle'
                    and 'usage' in update and child is None and root_run == run
                    and _identity(root_session) and _identity(run)):
                self._remember(self._terminal, (root_session, run), self._terminal_counts(update['usage']))
            session = child.get('sessionId') if type(child) is dict else root_session
            attributed = (all(_identity(v) for v in (root_session, root_run, session, run, message))
                          and (root_run == run if child is None else type(child) is dict and session != root_session))
            key = (root_session, root_run, session, run, message) if attributed else None
            if key and (_REQUEST_MODEL in meta or _RESPONSE_MODEL in meta):
                models = self._models.get(key)
                if models is None and len(self._models) < self.max_records:
                    models = self._models[key] = {}
                if models is None:
                    self._issues.add('record_limit')
                else:
                    for field in (_REQUEST_MODEL, _RESPONSE_MODEL):
                        if field in meta:
                            value = meta[field]
                            self._remember(models, field, value if _identity(value) else None)
            if 'usage' not in meta:
                if update.get('sessionUpdate') == 'usage_update':
                    self._scope_only += 1
                return
            raw = meta['usage']
            if type(raw) is not dict or len(raw) > 64:
                self._issues.add('invalid_usage')
                return
            if not all(_identity(v) for v in (root_session, root_run, session, run, message)):
                self._issues.add('unattributed_usage')
                return
            if key is None:
                self._issues.add('identity_conflict')
                return
            fields = {}
            issues = set()
            for name, value in raw.items():
                if name in TOKEN_FIELDS:
                    if _number(value, integer=True):
                        fields[name] = value
                    else:
                        issues.add('invalid_counter')
                elif name in CREDIT_FIELDS:
                    if _number(value):
                        fields[name] = value
                    else:
                        issues.add('invalid_counter')
                elif name == 'prompt_tokens_details':
                    if type(value) is not dict:
                        issues.add('invalid_counter')
                    elif 'cached_tokens' in value:
                        if token_count(value['cached_tokens']):
                            fields[_DETAIL] = value['cached_tokens']
                        else:
                            issues.add('invalid_counter')
                else:
                    # Do not export arbitrary metadata (including numeric IDs),
                    # nested provider objects, prompt text or credentials.
                    issues.add('unsupported_native_fields')
            if not fields:
                issues.add('no_supported_counters')
            previous = self._records.get(key)
            if previous is None:
                if len(self._records) >= self.max_records:
                    self._issues.add('record_limit')
                    return
                self._records[key] = {'fields': fields, 'issues': issues, 'duplicates': 0}
            else:
                previous['issues'].update(issues)
                if previous['fields'] == fields:
                    previous['duplicates'] += 1
                else:
                    # Additional non-conflicting counters enrich the same model
                    # request. Changed/removed values have no official sequence
                    # version here; flag a conflict rather than choose a price.
                    if any(k in previous['fields'] and previous['fields'][k] != v for k, v in fields.items()) or not set(previous['fields']) <= set(fields):
                        previous['issues'].add('conflicting_revision')
                    else:
                        previous['fields'].update(fields)
        except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
            self._issues.add('invalid_usage')

    def _remember(self, collection, key, value):
        if key not in collection and len(collection) >= self.max_records:
            self._issues.add('record_limit')
        elif key in collection and collection[key] != value:
            collection[key] = None  # No sequence that can reconcile conflicting receipts.
        else:
            collection[key] = value

    @staticmethod
    def _terminal_counts(raw):
        if type(raw) is not dict:
            return None
        values = tuple(raw.get(key) for key in ('inputTokens', 'outputTokens', 'totalTokens'))
        caches = tuple(raw.get(key) for key in ('cachedReadTokens', 'cachedWriteTokens'))
        if not all(token_count(value) for value in values) or not all(
                value is None or token_count(value) for value in caches):
            return None
        return values, caches

    @staticmethod
    def _partition(raw):
        # Raw fields seen on both pinned WorkBuddy routes. The generic read
        # counter can be zero even when the provider-specific hit is nonzero.
        full, output = raw.get('prompt_tokens'), raw.get('completion_tokens')
        read, miss, write = (raw.get(key) for key in ('prompt_cache_hit_tokens', 'prompt_cache_miss_tokens',
                                                      'prompt_cache_write_tokens'))
        if not all(token_count(value) for value in (full, output, read, miss, write, raw.get('total_tokens'))):
            return None
        if (full != miss + read + write or raw['total_tokens'] != full + output
                or raw.get(_DETAIL, read) != read or raw.get('cache_read_input_tokens', read) not in (0, read)
                or raw.get('cache_creation_input_tokens', write) != write):
            return None
        return full, output, read, write

    def verified_turn(self, session, run, model):
        """Measure only an ACK-bound turn in one fresh session on a known route."""
        terminal = self._terminal.get((session, run))
        if terminal is None or self._issues or model not in METERED_MODELS:
            return None
        records = [(key, record) for key, record in self._records.items() if key[:2] == (session, run)]
        totals = [0] * len(COUNTERS)
        for key, record in records:
            models = self._models.get(key, {})
            # The pinned SDK may omit model metadata on the one primary model
            # request. Multiple requests need an explicit model for each one.
            default = model if len(records) == 1 else None
            if (key[2] != session or models.get(_REQUEST_MODEL, default) != model
                    or models.get(_RESPONSE_MODEL, model) != model
                    or record['issues'] - {'unsupported_native_fields'}):
                return None
            partition = self._partition(record['fields'])
            if partition is None:
                return None
            totals = [a + b for a, b in zip(totals, partition)]
        full, output, read, write = totals
        (terminal_input, terminal_output, terminal_total), caches = terminal
        if (terminal_output != output or terminal_input != full or terminal_total != full + output
                or any(value is not None and value != actual for value, actual in zip(caches, (read, write)))):
            return None
        usage = {'state': 'measured', **dict(zip(COUNTERS, totals))}
        return usage if measured_usage(usage) else None

    def summary(self, root_session, root_run, *, accepted=False, terminal_observed=False):
        result = {'schema_version': 'native-metering-evidence-v1', 'state': 'unknown',
                  'coverage': 'unproven', 'billing_eligible': False, 'total_usage': None,
                  'records': [], 'issues': sorted(self._issues),
                  'terminal_observed': terminal_observed is True,
                  'context_or_session_frames_ignored': self._scope_only}
        if accepted is not True or not _identity(root_session) or not _identity(root_run):
            result['issues'] = sorted(set(result['issues']) | {'accepted_identity_unavailable'})
            return result
        for key, record in sorted(self._records.items()):
            if key[:2] != (root_session, root_run):
                continue
            opaque = hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
            result['records'].append({'request_evidence_id': opaque,
                                      'scope': 'root' if key[2] == root_session else 'subagent',
                                      'native_fields': dict(record['fields']),
                                      'issues': sorted(record['issues']),
                                      'duplicate_observations': record['duplicates']})
        if result['records']:
            result['state'] = 'partial'
        # Idle/terminal does not supply an exhaustive model-request manifest or
        # prove late descendants and transport gaps absent. Never assert complete.
        result['issues'] = sorted(set(result['issues']) | {'coverage_not_proven'})
        return result
