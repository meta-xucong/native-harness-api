// Model evidence from the same official AgentServer that executes the ACP prompt.
const COUNTERS = ['prompt_tokens', 'completion_tokens', 'total_tokens', 'prompt_cache_hit_tokens',
  'prompt_cache_miss_tokens', 'prompt_cache_write_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'];
const TERMINAL = ['inputTokens', 'outputTokens', 'totalTokens', 'cachedReadTokens', 'cachedWriteTokens'];
const id = value => typeof value === 'string' && value.length > 0 && value.length <= 512;
const select = (source, keys) => source && Object.fromEntries(keys.filter(key => Object.hasOwn(source, key))
  .map(key => [key, typeof source[key] === 'number' ? source[key] : null]));

export function observeAgentUsage(subscribe, sessionId) {
  const calls = new Map();
  let terminal;
  let failed = false;
  const subscription = subscribe(sessionId, (frame) => {
    if (failed) return;
    if (frame.type === 'run_completed') {
      if (terminal || frame.session_id !== sessionId || frame.stopReason !== 'completed' || !id(frame.runId)) {
        failed = true;
      } else {
        terminal = { runId: frame.runId, usage: select(frame.usage, TERMINAL) };
      }
      return;
    }
    if (frame.type !== 'agent_sdk' || frame.data?.type !== 'raw_model_stream_event') return;
    const raw = frame.data.data;
    if (raw.type !== 'model' && raw.type !== 'response_done') return;
    const generation = raw.providerData?.messageId;
    const runId = raw.providerData?.conversationRequestId;
    if (frame.session_id !== sessionId || frame.parentToolUseId != null || !id(runId) || !id(generation)
        || (raw.type === 'model' && frame.data.source !== 'openai-chat-completions')) {
      failed = true;
      return;
    }
    let call = calls.get(generation);
    if (!call) {
      if (calls.size >= 512) { failed = true; return; }
      call = { requestId: generation, runId, models: new Set(), usage: null, done: false };
      calls.set(generation, call);
    }
    if (call.runId !== runId || call.done || terminal) { failed = true; return; }
    if (raw.type === 'response_done') { call.done = true; return; }
    const { model, usage } = raw.event;
    if (model !== undefined) {
      if (!id(model)) { failed = true; return; }
      call.models.add(model);
      if (call.models.size !== 1) { failed = true; return; }
    }
    if (usage) {
      const counts = select(usage, COUNTERS);
      if (Object.hasOwn(usage.prompt_tokens_details ?? {}, 'cached_tokens')) {
        counts.prompt_tokens_details = select(usage.prompt_tokens_details, ['cached_tokens']);
      }
      if (call.usage && JSON.stringify(call.usage) !== JSON.stringify(counts)) { failed = true; return; }
      call.usage = counts;
    }
  }, { format: 'openai', delivery: 'lossless' });

  return {
    async finish() {
      try {
        await subscription.drain();
        if (failed || !terminal?.usage || !calls.size) return null;
        const requests = [];
        for (const call of calls.values()) {
          if (call.runId !== terminal.runId || !call.done || call.models.size !== 1 || !call.usage) return null;
          requests.push({ requestId: call.requestId, responseModel: call.models.values().next().value,
            usage: call.usage });
        }
        return { sessionId, runId: terminal.runId, terminal: terminal.usage, requests };
      } finally {
        subscription.unsubscribe();
      }
    },
  };
}
