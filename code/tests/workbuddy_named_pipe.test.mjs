import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { mkdir, mkdtemp, readdir, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { PassThrough } from 'node:stream';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { relay, requireManagedProduct } from '../tools/workbuddy_named_pipe.mjs';

function fixture({ listenerReadyMs, meta, connectDelay = 0, newSessionError } = {}) {
  const input = new PassThrough();
  const output = [];
  const listeners = {};
  const ended = Promise.withResolvers();
  const operations = [];
  const client = {
    on(method, callback) { listeners[method] = callback; },
    connection: { closed: ended.promise },
    initialization: { protocolVersion: 1, serverInfo: { name: 'sdk-fixture' },
      ...(meta === undefined ? {} : { _meta: meta }) },
    async connect() {
      operations.push('connect');
      if (connectDelay) await delay(connectDelay);
      listeners['account/updated']({ fixture: 'account' });
      listeners['product/updated']({ fixture: 'product' });
    },
    async close() { operations.push('close'); ended.resolve(); },
    session: {
      async new() {
        operations.push('new');
        throw newSessionError;
      },
      async prompt(params) {
        operations.push('prompt');
        assert.deepEqual(params, { sessionId: 'fixture-session' });
        listeners['session/update']({ sessionId: params.sessionId, update: { sessionUpdate: 'state_update' } });
        return { messageId: 'fixture-message' };
      },
      async close() { throw Object.assign(new Error('private data'), { code: -32602 }); },
    },
  };
  const startupTiming = listenerReadyMs === undefined ? undefined : { listener_ready_ms: listenerReadyMs };
  const done = relay({ createClient: () => client, endpoint: {}, input, startupTiming,
    send: (message) => output.push(message) });
  const send = (message) => input.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
  const receive = async (index) => {
    for (let attempt = 0; attempt < 100 && !output[index]; attempt++) await delay(5);
    assert.ok(output[index], 'Adapter message not received');
    return output[index];
  };
  send({ id: 1, method: 'initialize', params: { protocolVersion: 1, capabilities: {} } });
  return { input, output, listeners, operations, ended, send, receive, done };
}

test('preserves native startup events, returns native ACK and refuses peer requests via the adapter', async () => {
  const io = fixture();
  assert.equal((await io.receive(0)).result.protocolVersion, 1);
  assert.equal(io.output.length, 1);
  io.send({ method: 'initialized', params: {} });
  assert.equal((await io.receive(1)).method, 'account/updated');
  assert.equal((await io.receive(2)).method, 'product/updated');
  const reverse = io.listeners['session/request_permission']({}, { signal: new AbortController().signal });
  const question = await io.receive(3);
  assert.equal(question.method, 'session/request_permission');
  io.send({ id: question.id, result: { outcome: { outcome: 'cancelled' } } });
  assert.deepEqual(await reverse, { outcome: { outcome: 'cancelled' } });
  io.send({ id: 2, method: 'session/prompt', params: { sessionId: 'fixture-session' } });
  assert.equal((await io.receive(4)).method, 'session/update');
  assert.deepEqual((await io.receive(5)).result, { messageId: 'fixture-message' });
  io.send({ id: 3, method: 'session/close', params: { sessionId: 'fixture-session' } });
  assert.deepEqual((await io.receive(6)).error, { code: -32602, message: 'WorkBuddy Client request failed',
    data: { 'native-harness/error-source': 'sdk_coded_error' } });
  io.input.end();
  await io.done;
  assert.deepEqual(io.operations, ['connect', 'prompt', 'close']);
});

test('classifies a session creation exception without forwarding private SDK data or retrying', async () => {
  for (const [code, expectedCode] of [['EACCES', 'EACCES'], ['PRIVATE', undefined]]) {
    const io = fixture({ newSessionError: Object.assign(new Error('PRIVATE'), { code, data: 'PRIVATE' }) });
    await io.receive(0);
    io.send({ method: 'initialized', params: {} });
    io.send({ id: 2, method: 'session/new', params: {} });
    assert.deepEqual(await io.receive(3), { jsonrpc: '2.0', id: 2, error: {
      code: -32603,
      message: 'WorkBuddy Client request failed',
      data: { 'native-harness/error-source': 'sdk_exception',
        ...(expectedCode === undefined ? {} : { 'native-harness/system-code': expectedCode }) },
    } });
    io.input.end();
    await io.done;
    assert.deepEqual(io.operations, ['connect', 'new', 'close']);
  }
});

test('signed-in execution waits for the official Product barrier', async () => {
  const context = { signal: new AbortController().signal, connectionSignal: new AbortController().signal };
  const prepared = Promise.withResolvers();
  const runtime = { prepareSessionRuntime(signal, connectionSignal) {
    assert.equal(signal, context.signal);
    assert.equal(connectionSignal, context.connectionSignal);
    return prepared.promise;
  } };
  const guarded = requireManagedProduct(() => ({ authenticated: true }), Error, -32002);
  let settled = false;
  const reply = guarded.call(runtime, {}, context).then(value => { settled = true; return value; });
  await delay(0);
  assert.equal(settled, false);
  prepared.resolve();
  assert.deepEqual(await reply, { authenticated: true });
  const signedOut = requireManagedProduct(() => ({ authenticated: false }), Error, -32002);
  assert.deepEqual(await signedOut.call({}, {}, context), { authenticated: false });
});

test('managed credential refresh failure is explicit and remains before session creation', async () => {
  class RpcError extends Error {
    constructor(code, message) {
      super(message);
      this.code = code;
    }
  }
  const context = { signal: new AbortController().signal };
  const guarded = requireManagedProduct(() => ({ authenticated: true }), RpcError, -32002);
  for (const [failure, expected] of [
    ['Managed authentication operation failed', 'Managed Product authentication refresh failed'],
    ['PRIVATE upstream error', 'Managed Product startup failed'],
  ]) {
    const runtime = { async prepareSessionRuntime() { throw new Error(failure); } };
    await assert.rejects(guarded.call(runtime, {}, context), { code: -32002, message: expected });
  }
});

test('a lost pipe terminates the adapter without a second connection or prompt', async () => {
  const io = fixture();
  const failure = assert.rejects(io.done, /WorkBuddy Client disconnected/);
  await io.receive(0);
  io.ended.resolve();
  await failure;
  io.input.end();
  assert.deepEqual(io.operations, ['connect', 'close']);
});

test('traces listener readiness separately from SDK connect and preserves existing metadata', async () => {
  const io = fixture({ listenerReadyMs: 400, connectDelay: 50, meta: { fixture: true } });
  const { result } = await io.receive(0);
  io.input.end();
  await io.done;
  assert.equal(result._meta.fixture, true);
  const spans = result._meta['native-harness/named-pipe-timing'];
  assert.equal(spans.listener_ready_ms, 400);
  assert.ok(spans.sdk_handshake_ms >= 40);
  const untraced = fixture({ meta: { fixture: true } });
  const response = await untraced.receive(0);
  untraced.input.end();
  await untraced.done;
  assert.deepEqual(response.result._meta, { fixture: true });
});

async function windowsRelayFixture(t) {
  const parent = await realpath(tmpdir());
  const root = await mkdtemp(join(parent, 'native-pipe-timing-'));
  assert.equal(dirname(await realpath(root)), parent);
  t.after(() => rm(root, { recursive: true, force: true }));
  const sdk = join(root, 'package', 'lib', 'client');
  await mkdir(sdk, { recursive: true });
  await writeFile(join(root, 'package', 'package.json'), '{"type":"module"}');
  await writeFile(join(sdk, 'public.js'), String.raw`
import { createConnection } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';

await delay(90);
if (process.env.WB_TEST_SDK_IMPORT_FAIL === '1') throw new Error('Synthetic SDK import failure');

export function createClient() {
  const ended = Promise.withResolvers();
  return {
    on() {},
    connection: { closed: ended.promise },
    initialization: { protocolVersion: 1, serverInfo: { name: 'sdk-fixture' } },
    async connect({ url, headers }) {
      if (process.env.WB_TEST_RESIDENT_TOKEN && headers.Authorization !== 'Bearer ' + process.env.WB_TEST_RESIDENT_TOKEN) {
        throw new Error('Incorrect synthetic listener token');
      }
      const pipe = '\\\\.\\pipe\\' + url.split('/').at(-2).slice(0, -1);
      await new Promise((resolve, reject) => {
        const socket = createConnection(pipe);
        socket.once('connect', () => { socket.destroy(); resolve(); });
        socket.once('error', reject);
      });
      await delay(150);
    },
    async close() { ended.resolve(); },
  };
}
`);
  const launcher = join(root, 'fixture.mjs');
  await writeFile(launcher, String.raw`
import { writeFileSync } from 'node:fs';
import { createServer } from 'node:net';
import { setTimeout as delay } from 'node:timers/promises';

const url = process.argv[process.argv.indexOf('--listen') + 1];
const pipe = '\\\\.\\pipe\\' + url.split('/').at(-2).slice(0, -1);
const server = createServer((socket) => socket.end());
process.on('SIGINT', () => server.close(() => writeFileSync('server-closed', '1')));
await delay(275);
server.listen(pipe);
`);
  const relayPath = fileURLToPath(new URL('../tools/workbuddy_named_pipe.mjs', import.meta.url));
  const startup = (env = {}) => new Promise((resolve, reject) => {
    const child = execFile(process.execPath, [relayPath, launcher],
      { cwd: root, env: { ...process.env, ...env, NATIVE_HARNESS_PIPE_TIMING: '1' }, windowsHide: true, timeout: 20000 },
      (error, stdout) => error ? reject(error) : resolve(stdout));
    child.stdin.end(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize',
      params: { protocolVersion: 1, capabilities: {} } }) + '\n');
  });
  return { root, startup, launcher, relayPath };
}

test('measures startup phases through the Windows relay launch path', { skip: process.platform !== 'win32' }, async (t) => {
  const { root, startup } = await windowsRelayFixture(t);
  const output = await startup();
  const timing = JSON.parse(output).result._meta['native-harness/named-pipe-timing'];
  assert.ok(timing.listener_ready_ms >= 275);
  assert.ok(timing.sdk_import_ms >= 80);
  assert.ok(timing.child_spawn_ms >= 0);
  assert.ok(timing.pipe_wait_ms >= 260);
  assert.ok(timing.sdk_handshake_ms >= 140);
  assert.equal((await readdir(root)).some((file) => file.endsWith('.token')), false);
});

test('closes the started Windows listener when SDK import rejects', { skip: process.platform !== 'win32' }, async (t) => {
  const { root, startup } = await windowsRelayFixture(t);
  await assert.rejects(startup({ WB_TEST_SDK_IMPORT_FAIL: '1' }), { code: 1 });
  const files = await readdir(root);
  assert.ok(files.includes('server-closed'));
  assert.equal(files.some((file) => file.endsWith('.token')), false);
});

test('two relay connections leave the same Windows listener alive until its owner closes',
  { skip: process.platform !== 'win32' }, async (t) => {
    const { root, launcher, relayPath } = await windowsRelayFixture(t);
    const name = 'native-harness-workbuddy-' + randomBytes(12).toString('hex');
    const token = randomBytes(32).toString('hex');
    const file = join(root, 'fixture.token');
    await writeFile(file, token);
    const listener = execFile(process.execPath, [relayPath, '--serve', launcher,
      '--listen', 'ws+unix:////./pipe/' + name + ':/rpc'], { cwd: root, windowsHide: true, timeout: 20000 });
    const exited = new Promise((done) => listener.once('exit', done));
    const connect = () => new Promise((resolve, reject) => {
      const child = execFile(process.execPath, [relayPath, '--connect-resident', launcher],
        { cwd: root, windowsHide: true, timeout: 8000, env: { ...process.env,
          NATIVE_HARNESS_RESIDENT_PIPE: name, NATIVE_HARNESS_RESIDENT_TOKEN_FILE: file, WB_TEST_RESIDENT_TOKEN: token } },
        (error, stdout) => error ? reject(error) : resolve(JSON.parse(stdout)));
      child.stdin.end(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize',
        params: { protocolVersion: 1, capabilities: {} } }) + '\n');
    });
    try {
      for (let index = 0; index < 2; index += 1) {
        assert.equal((await connect()).result.serverInfo.name, 'sdk-fixture');
        assert.equal(listener.exitCode, null);
        assert.equal((await readdir(root)).includes('server-closed'), false);
      }
    } finally {
      listener.stdin.end();
      assert.equal(await exited, 0);
    }
    assert.ok((await readdir(root)).includes('server-closed'));
  });
