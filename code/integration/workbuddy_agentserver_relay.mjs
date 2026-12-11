// Same Native relay and receipt collector as the client, with an official in-memory ACP fixture.
import { Console } from 'node:console';
import { appendFileSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { relay } from '../tools/workbuddy_named_pipe.mjs';
import { observeAgentUsage } from '../tools/workbuddy_agent_usage.mjs';

globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });
const [sdk, productFile] = process.argv.slice(2);
const { createHarness, createClient } = await import(pathToFileURL(join(sdk, 'package', 'lib', 'public.js')));
const { subscribe } = await import(pathToFileURL(join(sdk, 'package', 'cli', 'server.mjs')));
const startup = JSON.parse(await readFile(productFile, 'utf8'));
const origin = `http://127.0.0.1:${process.env.NH_FIXTURE_PORT}`;
const { configuration } = startup;
configuration.endpoint = configuration.stagingEndpoint = origin;
configuration.officialEndpoints = [origin];
const model = configuration.models.find(row => row.id === 'deepseek-v4.1-flash');
Object.assign(model, { vendor: 'openai', api: 'openai-completions', url: `${origin}/v1/chat/completions`,
  apiKey: 'loopback-only', tags: ['custom'] });
const host = await createHarness({ productConfig: startup, settingSources: [], strictMcpConfig: true,
  env: { DISABLE_TELEMETRY: '1' } });
let observer;
try {
  await relay({
    createClient(options) {
      const client = createClient({ ...options, account: { mode: 'external' }, product: { mode: 'external' } });
      return { ...client, get initialization() { return { ...client.initialization, authMethods: [
        { description: null, methodId: 'workbuddy-desktop', name: 'TencentCloud', type: 'agent' },
      ] }; }, get connection() { return client.connection; }, close: client.close,
        // The empty test profile uses external provisioning; report its fixture
        // identity through the same account and Product reads as the managed relay.
        on(event, handler) {
          if (!['account/updated', 'product/updated'].includes(event)) return client.on(event, handler);
        },
        account: { read: async () => ({ ...await client.account.read(), mode: 'managed' }) },
        product: { read: async () => ({ ...await client.product.read(), mode: 'managed' }) },
        async connect(endpoint) {
          await client.connect(endpoint);
          await client.account.provision({ state: 'authenticated', account: { id: 'synthetic-account', authMethodId: 'workbuddy-desktop' },
            credential: { type: 'bearer', accessToken: 'loopback-only' } });
          const product = await client.product.read();
          await client.product.provision({ product: { ...startup, kind: 'resolved' },
            expectedGeneration: product.generation, expectedRevision: product.revision });
        } };
    },
    endpoint: host, input: process.stdin, send: frame => {
      if (Number.isInteger(frame.id) && frame.id < 8 || frame.method === 'session/request_permission' ||
          ['tool_call', 'tool_call_update'].includes(frame.params?.update?.sessionUpdate)) {
        appendFileSync(join(process.cwd(), 'fixture-initialize.jsonl'), JSON.stringify(frame) + '\n');
      }
      process.stdout.write(JSON.stringify(frame) + '\n');
    },
    async agentUsage(operation, sessionId) {
      if (operation === 'start') { observer = observeAgentUsage(subscribe, sessionId); return null; }
      return observer ? observer.finish() : null;
    },
  });
} finally {
  await host.close();
}
