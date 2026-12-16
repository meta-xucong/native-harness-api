// The native adapter owns this process tree. The vendor process's console is
// separate from the Python adapter's private control stream.
import { spawn } from 'node:child_process';
import { Console } from 'node:console';
import { randomBytes } from 'node:crypto';
import { readFile, rm, writeFile } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { dirname, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { observeAgentUsage } from './workbuddy_agent_usage.mjs';

// The method names and value schemas are provided by the fixed official Client.
const requests = {
  'product/read': 'product.read',
  'account/read': 'account.read',
  'auth/status': 'auth.status',
  'session/new': 'session.new',
  'session/set_config_option': 'session.setConfigOption',
  'session/prompt': 'session.prompt',
  'session/close': 'session.close',
};

const sdkSystemErrors = new Set(['EACCES', 'EPERM', 'ENOENT', 'EIO', 'EPIPE', 'ECONNRESET', 'ETIMEDOUT',
  'ERR_MODULE_NOT_FOUND', 'ERR_INVALID_ARG_TYPE']);
const productAuthRefreshFailed = 'Managed Product authentication refresh failed';
const productStartupFailed = 'Managed Product startup failed';
const productReadinessMessages = new Set([productAuthRefreshFailed, productStartupFailed]);

function rpcError(error) {
  const code = error?.code;
  const coded = Number.isSafeInteger(code);
  const data = { 'native-harness/error-source': coded ? 'sdk_coded_error' : 'sdk_exception' };
  if (sdkSystemErrors.has(code)) data['native-harness/system-code'] = code;
  const safeMessage = code === -32002 && productReadinessMessages.has(error?.message);
  return { code: coded ? code : -32603, message: safeMessage ? error.message : 'WorkBuddy Client request failed', data };
}

export async function relay({ createClient, endpoint, input, send, startupTiming, agentUsage }) {
  const reader = createInterface({ input, crlfDelay: Infinity });
  const early = [];
  const peerRequests = new Map();
  let peerId = 1000000000;
  let client;
  let initialized = false;
  let closing = false;
  let lostConnection = false;
  const output = (message) => {
    if (!closing) send({ jsonrpc: '2.0', ...message });
  };

  const reportUpdate = (method, params) => {
    if (initialized) output({ method, params });
    else {
      if (early.length >= 64) throw new Error('Initialization update limit exceeded');
      early.push({ method, params });
    }
  };
  const reverseRequest = (method, params, { signal }) => new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const id = peerId++;
    const abort = () => {
      peerRequests.delete(id);
      reject(signal.reason);
    };
    signal.addEventListener('abort', abort, { once: true });
    peerRequests.set(id, (response) => {
      signal.removeEventListener('abort', abort);
      if ('error' in response) reject(new Error('Native adapter refused the reverse request'));
      else resolve(response.result);
    });
    output({ id, method, params });
  });

  try {
    for await (const line of reader) {
      const message = JSON.parse(line);
      const { id, method, params } = message;
      if (message.jsonrpc !== '2.0') throw new Error('Invalid adapter request');
      if (method === 'initialize' && !client && params.protocolVersion === 1) {
        const { agent, account, product } = params.capabilities;
        client = createClient({ clientInfo: params.clientInfo, capabilities: agent, account, product });
        for (const event of ['account/updated', 'product/updated', 'session/update']) {
          client.on(event, (update) => reportUpdate(event, update));
        }
        for (const event of ['elicitation/create', 'session/request_permission']) {
          client.on(event, (request, context) => reverseRequest(event, request, context));
        }
        const handshakeStart = startupTiming === undefined ? undefined : performance.now();
        await client.connect(endpoint);
        const sdkHandshakeMs = handshakeStart === undefined ? undefined : performance.now() - handshakeStart;
        void client.connection.closed.then(() => {
          if (!closing) {
            lostConnection = true;
            reader.close();
          }
        });
        const initialization = client.initialization;
        const meta = initialization?._meta;
        const canExtendMeta = meta == null || (typeof meta === 'object' && !Array.isArray(meta));
        const result = (agentUsage || sdkHandshakeMs !== undefined) && initialization && typeof initialization === 'object'
          && !Array.isArray(initialization) && canExtendMeta
          ? { ...initialization, _meta: { ...meta, ...(agentUsage ? { 'native-harness/agent-metering': 'v1' } : {}),
            ...(sdkHandshakeMs === undefined ? {} : { 'native-harness/named-pipe-timing': {
              ...startupTiming, sdk_handshake_ms: sdkHandshakeMs,
            } }) } }
          : initialization;
        output({ id, result });
      } else if (method === 'initialized' && client && !initialized) {
        // The official Client already sent initialized. The Python peer now
        // expects the managed Account and Product notifications in wire order.
        initialized = true;
        for (const update of early.splice(0)) output(update);
      } else if (initialized && method === 'session/cancel') {
        void client.session.cancel(params).catch(() => {
          lostConnection = true;
          reader.close();
        });
      } else if (initialized && Object.hasOwn(requests, method)) {
        const [group, name] = requests[method].split('.');
        const invoke = async () => {
          if (agentUsage && method === 'session/prompt') await agentUsage('start', params.sessionId);
          if (agentUsage && method === 'session/close') {
            const usage = await agentUsage('finish', params.sessionId);
            if (usage) output({ method: 'native-harness/agentUsage', params: usage });
          }
          let request = params;
          if (agentUsage && method === 'session/set_config_option') request = { ...params, type: 'id' };
          if (agentUsage && method === 'session/new' && params.mcpServers?.length) {
            request = { ...params, mcpServers: params.mcpServers.map(server => ({ ...server,
              _meta: { ...server._meta, 'codebuddy.ai/waitForToolCatalog': true } })) };
          }
          return client[group][name](request);
        };
        void invoke().then(
          (result) => output({ id, result }),
          (error) => output({ id, error: rpcError(error) }),
        );
      } else if (!method) {
        // A reply for a reverse request already cancelled by the SDK can arrive late.
        const reply = peerRequests.get(id);
        peerRequests.delete(id);
        reply?.(message);
      } else {
        throw new Error('Unsupported adapter message');
      }
    }
  } finally {
    closing = true;
    reader.close();
    await client?.close();
  }
  if (lostConnection) throw new Error('WorkBuddy Client disconnected');
}

function agentUsageChannel(child) {
  let sequence = 0;
  return (operation, sessionId) => new Promise(resolve => {
    const id = ++sequence;
    const finish = value => {
      clearTimeout(timer);
      child.off('message', receive);
      child.off('disconnect', disconnected);
      resolve(value);
    };
    const receive = message => { if (message?.id === id) finish(message.batch ?? null); };
    const disconnected = () => finish(null);
    const timer = setTimeout(disconnected, 1800);
    child.on('message', receive);
    child.once('disconnect', disconnected);
    if (!child.connected) disconnected();
    else child.send({ id, operation, sessionId }, error => { if (error) disconnected(); });
  });
}

export function requireManagedProduct(readStatus, RpcError, notReady) {
  return async function (params, context) {
    const status = await readStatus.call(this, params, context);
    if (!status.authenticated) return status;
    try {
      // The pinned SDK uses this same barrier at the start of session/new.
      // Run it at the Native auth gate so a rejected credential never sends
      // session/new and can use the existing proven pre-prompt stop path.
      await this.prepareSessionRuntime(context.signal, context.connectionSignal);
    } catch (error) {
      if (context.signal.aborted || context.connectionSignal?.aborted) throw error;
      const rejected = error?.message === 'Managed authentication operation failed'
        || error?.data?.reason === 'credential_rejected';
      throw new RpcError(notReady, rejected ? productAuthRefreshFailed : productStartupFailed);
    }
    return status;
  };
}

async function serveMetered(launcher, args) {
  const packageRoot = join(dirname(launcher), 'package');
  if (process.env.NATIVE_HARNESS_REQUIRE_PRODUCT_READY === '1') {
    const { CodeBuddyAuthRuntime } = await import(pathToFileURL(join(packageRoot, 'lib', 'runtime', 'codebuddy-auth.js')));
    const { AgentHarnessJsonRpcError, AGENT_HARNESS_JSON_RPC_ERROR_CODES } = await import(
      pathToFileURL(join(packageRoot, 'lib', 'server', 'errors.js')));
    const prototype = CodeBuddyAuthRuntime.prototype;
    prototype.readAuthStatus = requireManagedProduct(
      prototype.readAuthStatus, AgentHarnessJsonRpcError, AGENT_HARNESS_JSON_RPC_ERROR_CODES.notReady);
  }
  const { subscribe } = await import(pathToFileURL(join(packageRoot, 'cli', 'server.mjs')));
  let active;
  process.on('message', async ({ id, operation, sessionId }) => {
    let batch = null;
    try {
      if (operation === 'start' && !active) active = { sessionId, observer: observeAgentUsage(subscribe, sessionId) };
      if (operation === 'finish' && active?.sessionId === sessionId) {
        const { observer } = active;
        active = undefined;
        batch = await observer.finish();
      }
    } catch { /* Account, execution and cleanup stay on the official ACP channel. */ }
    if (process.connected) process.send({ id, batch }, () => {});
  });
  return serve(launcher, args);
}

async function serve(launcher, args) {
  process.argv.splice(1, process.argv.length - 1, launcher, ...args);
  process.stdin.once('end', () => process.emit('SIGINT'));
  process.stdin.resume();
  await import(pathToFileURL(launcher));
}

function isListening(pipe) {
  return new Promise((resolve) => {
    const socket = createConnection(pipe);
    socket.once('connect', () => { socket.destroy(); resolve(true); });
    socket.once('error', () => { socket.destroy(); resolve(false); });
  });
}

async function waitForListener(child, pipe, spawnReturned, timing) {
  const deadline = spawnReturned + 30000;
  while (!await isListening(pipe)) {
    if (child.exitCode !== null || child.signalCode !== null || child.pid === undefined || performance.now() >= deadline) {
      throw new Error('WorkBuddy listener failed to start');
    }
    await delay(40);
  }
  if (timing) {
    // performance.now() measures time since this local relay started.
    const readyAt = performance.now();
    timing.pipe_wait_ms = readyAt - spawnReturned;
    timing.listener_ready_ms = readyAt;
  }
}

async function main(launcher, args) {
  // SDK-side console diagnostics also use stderr. Only the JSON messages below
  // use this adapter-owned stdout. The vendor CLI lives in the child process.
  globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });
  const metered = args[0] === '--native-agent-metering';
  if (metered) args = args.slice(1);
  const timing = process.env.NATIVE_HARNESS_PIPE_TIMING === '1' ? {} : undefined;
  const sdk = join(dirname(launcher), 'package', 'lib', 'client', 'public.js');
  const loadSdk = async () => {
    const sdkStarted = performance.now();
    const module = await import(pathToFileURL(sdk));
    if (timing) timing.sdk_import_ms = performance.now() - sdkStarted;
    return module;
  };
  const name = 'native-harness-workbuddy-' + randomBytes(12).toString('hex');
  const pipe = '\\\\.\\pipe\\' + name;
  const url = 'ws+unix:////./pipe/' + name + ':/rpc';
  const token = randomBytes(32).toString('hex');
  // cwd is the existing ACL-verified per-attempt workspace under the profile.
  const tokenPath = join(process.cwd(), name + '.token');
  await writeFile(tokenPath, token, { flag: 'wx' });
  let child;
  let exit;
  try {
    const spawnStarted = performance.now();
    child = spawn(process.execPath, [fileURLToPath(import.meta.url), metered ? '--serve-metered' : '--serve', launcher, ...args,
      '--listen', url, '--ws-auth', 'capability-token', '--ws-token-file', tokenPath],
    { stdio: metered ? ['pipe', 'ignore', 'ignore', 'ipc'] : ['pipe', 'ignore', 'ignore'], windowsHide: true });
    const spawnReturned = performance.now();
    if (timing) timing.child_spawn_ms = spawnReturned - spawnStarted;
    child.stdin.on('error', () => {});
    exit = new Promise((resolve) => {
      child.once('exit', resolve);
      child.once('error', () => resolve(null));
    });
    // Both only prepare this authorized attempt. Let the listener settle
    // before closing the child if the SDK import fails during bootstrap.
    const [listener, loaded] = await Promise.allSettled([
      waitForListener(child, pipe, spawnReturned, timing),
      loadSdk(),
    ]);
    if (listener.status === 'rejected') throw listener.reason;
    if (loaded.status === 'rejected') throw loaded.reason;
    const { createClient } = loaded.value;
    await relay({ createClient, endpoint: { url, headers: { Authorization: 'Bearer ' + token }, timeoutMs: 90000 },
      input: process.stdin, startupTiming: timing, agentUsage: metered ? agentUsageChannel(child) : undefined,
      send: (message) => process.stdout.write(JSON.stringify(message) + '\n') });
  } finally {
    child?.stdin.end();
    const code = exit ? await exit : null;
    await rm(tokenPath, { force: true });
    if (code !== 0) process.exitCode = 1;
  }
}

async function connectResident(launcher) {
  globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });
  const { NATIVE_HARNESS_RESIDENT_PIPE: name, NATIVE_HARNESS_RESIDENT_TOKEN_FILE: tokenFile } = process.env;
  if (!/^native-harness-workbuddy-[0-9a-f]{24}$/.test(name ?? '') || !tokenFile) {
    throw new Error('Invalid resident listener');
  }
  const token = await readFile(tokenFile, 'ascii');
  if (!/^[0-9a-f]{64}$/.test(token)) throw new Error('Invalid resident listener token');
  const pipe = '\\\\.\\pipe\\' + name;
  const sdk = join(dirname(launcher), 'package', 'lib', 'client', 'public.js');
  const sdkStarted = performance.now();
  const { createClient } = await import(pathToFileURL(sdk));
  const waitStarted = performance.now();
  const deadline = waitStarted + 30000;
  while (!await isListening(pipe)) {
    if (performance.now() >= deadline) throw new Error('Resident listener failed to start');
    await delay(40);
  }
  await relay({ createClient, endpoint: { url: 'ws+unix:////./pipe/' + name + ':/rpc',
    headers: { Authorization: 'Bearer ' + token }, timeoutMs: 90000 },
  startupTiming: { sdk_import_ms: waitStarted - sdkStarted, pipe_wait_ms: performance.now() - waitStarted },
  input: process.stdin, send: (message) => process.stdout.write(JSON.stringify(message) + '\n') });
}

async function superviseSandboxCenter(launcher) {
  globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });
  const appHome = process.env.CODEBUDDY_CONFIG_DIR;
  if (!appHome) throw new Error('Managed profile required');
  const modulePath = join(dirname(launcher), 'package', 'lib', 'runtime', 'sandbox-center.js');
  const { HarnessSandboxCenter } = await import(pathToFileURL(modulePath));
  const center = new HarnessSandboxCenter(appHome, 'managed');
  const reader = createInterface({ input: process.stdin, crlfDelay: Infinity });
  const input = reader[Symbol.asyncIterator]();
  try {
    process.stdout.write(center.address + '\n');
    const account = await input.next();
    if (account.done) return;
    const uid = JSON.parse(account.value);
    if (typeof uid !== 'string' || !uid.trim() || uid.length > 8192) throw new Error('Invalid account');
    await center.prepare(uid, AbortSignal.timeout(15000));
    const child = center.child;
    if (!child || !Number.isSafeInteger(child.pid) || child.exitCode !== null || child.signalCode !== null) {
      throw new Error('Sandbox Center unavailable');
    }
    const exited = new Promise((done) => child.once('exit', () => done(false)));
    process.stdout.write(String(child.pid) + '\n');
    const orderly = await Promise.race([input.next().then((line) => line.done), exited]);
    if (!orderly) {
      process.stdout.write('lost\n');
      throw new Error('Sandbox Center stopped');
    }
  } finally {
    reader.close();
    process.stdin.pause();
    await center.close();
  }
}

if (process.argv[1] && resolve(process.argv[1]).toLowerCase() === fileURLToPath(import.meta.url).toLowerCase()) {
  const [first, ...rest] = process.argv.slice(2);
  try {
    if (first === '--serve') await serve(rest[0], rest.slice(1));
    else if (first === '--serve-metered') await serveMetered(rest[0], rest.slice(1));
    else if (first === '--connect-resident') await connectResident(rest[0]);
    else if (first === '--sandbox-center') await superviseSandboxCenter(rest[0]);
    else await main(first, rest);
  } catch {
    process.stderr.write('WorkBuddy Named Pipe connection stopped.\n');
    process.exitCode = 1;
  }
}
