// Run next to a scratch copy of the official package and its npm dependencies.
import assert from 'node:assert/strict';
import { Console } from 'node:console';
import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { Effect } from 'effect';
import { z } from 'zod';
import { AgentServer, tool } from './package/lib/server/public.js';

const [productFile, workspace, scenario] = process.argv.slice(2);
const product = JSON.parse(await readFile(productFile, 'utf8')).configuration;
const origin = `http://127.0.0.1:${process.env.NH_FIXTURE_PORT}`;
const model = 'custom:nh-model-fixture';
const input = 'Synthetic test prompt.';
product.endpoint = product.stagingEndpoint = origin;
product.officialEndpoints = [origin];
product.models.push({
  id: model, name: 'Synthetic loopback model', vendor: 'openai', api: 'openai-completions',
  url: `${origin}/v1/chat/completions`, apiKey: 'local-fixture-only', maxInputTokens: 64000,
  maxOutputTokens: 400, supportsToolCall: true, tags: ['custom'],
});

function print(row) {
  process.stdout.write(JSON.stringify(row) + '\n');
}

globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });

const run = Effect.gen(function* () {
  const server = yield* AgentServer;
  yield* Effect.promise(async () => {
    const session = randomUUID();
    let executions = 0;
    const arithmetic = tool('fixture_tool', 'Double the given number', { a: z.number() }, async ({ a }) => {
      executions += 1;
      assert.equal(a, 21);
      return { content: [{ type: 'text', text: String(a * 2) }] };
    });
    const raw = [];
    const terminal = [];
    await server.createSession(session, { cwd: workspace });
    const subscription = server.subscribe(session, (frame) => {
      if (frame.type === 'run_completed') {
        terminal.push({ run: frame.runId, reason: frame.stopReason, usage: frame.usage });
      }
      if (frame.type !== 'agent_sdk' || frame.data.type !== 'raw_model_stream_event') return;
      const native = frame.data.data;
      if (native.type !== 'model' && native.type !== 'response_done') return;
      const event = native.event;
      const usage = event?.usage && Object.fromEntries([
        'prompt_tokens', 'completion_tokens', 'total_tokens', 'prompt_cache_hit_tokens',
        'prompt_cache_miss_tokens', 'prompt_cache_write_tokens',
      ].filter(key => Object.hasOwn(event.usage, key)).map(key => [key, event.usage[key]]));
      if (usage && Object.hasOwn(event.usage.prompt_tokens_details ?? {}, 'cached_tokens')) {
        usage.prompt_tokens_details = { cached_tokens: event.usage.prompt_tokens_details.cached_tokens };
      }
      if (raw.length >= 100) throw new Error('NH_FIXTURE_FRAME_LIMIT');
      raw.push({ type: native.type, source: frame.data.source, session: frame.session_id,
        run: native.providerData?.conversationRequestId, generation: native.providerData?.messageId,
        model: event?.model, usage, parent: frame.parentToolUseId, terminalModel: native.response?.model });
    }, { format: 'openai', delivery: 'lossless' });
    try {
      const ticket = server.query(session, input, {
        cwd: workspace, model, product, auth: { accessToken: 'local-fixture-only' },
        account: { uid: 'nh-isolated-test' }, settingSources: [],
        tools: scenario === 'tool' ? [arithmetic] : [],
        allowedTools: scenario === 'tool' ? ['fixture_tool'] : [],
      });
      const result = await ticket;
      await subscription.drain();
      print({ scenario, session, run: ticket.runId, executions, terminal, reason: result.stopReason,
        text: result.assistantText, error: result.errorMessage, raw });
    } finally {
      subscription.unsubscribe();
      await server.close(session);
    }
  });
});

await Effect.runPromise(run.pipe(Effect.provide(AgentServer.layer({
  product, settingSources: [], env: { DISABLE_TELEMETRY: '1' },
}))));
