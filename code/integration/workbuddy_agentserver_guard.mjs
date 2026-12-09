// This preload confines the official SDK fixture to its synthetic HTTP endpoint.
import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import dgram from 'node:dgram';
import dns from 'node:dns';
import net from 'node:net';
import tls from 'node:tls';
import { resolve } from 'node:path';
import { syncBuiltinESMExports } from 'node:module';

const port = Number(process.env.NH_FIXTURE_PORT);
assert(Number.isInteger(port) && port > 1024 && port < 65536);
const deny = (kind) => { throw new Error(`NH_FIXTURE_EXTERNAL_IO_DENIED_${kind}`); };
const mcpPort = Number(process.env.NH_FIXTURE_MCP_PORT);
const loopback = (address, candidatePort) => address === '127.0.0.1'
  && (Number(candidatePort) === port || (mcpPort > 1024 && Number(candidatePort) === mcpPort));
const connect = net.Socket.prototype.connect;
net.Socket.prototype.connect = function (...args) {
  const normalized = Array.isArray(args[0]) ? args[0] : args;
  const [target, host] = normalized;
  const allowed = typeof target === 'object' && target !== null
    ? target.path == null && loopback(target.hostname ?? target.host, target.port)
    : loopback(host, target);
  return allowed ? connect.apply(this, args) : deny('socket');
};
const fetch = globalThis.fetch;
globalThis.fetch = function (request, options) {
  const url = new URL(request instanceof Request ? request.url : request);
  if (url.protocol !== 'http:' || !loopback(url.hostname, url.port)) return deny('fetch');
  return fetch(request, { ...options, redirect: 'error' });
};
for (const name of ['spawn', 'spawnSync', 'exec', 'execSync', 'execFile', 'execFileSync', 'fork']) {
  const launch = childProcess[name];
  childProcess[name] = (file, args, options) => {
    const capsule = process.env.NH_FIXTURE_CAPSULE;
    const samePath = (left, right) => typeof left === 'string' && typeof right === 'string'
      && resolve(left).toLowerCase() === resolve(right).toLowerCase();
    if (name === 'fork' && samePath(file, capsule) && samePath(options?.execPath ?? process.execPath, process.execPath)) {
      return launch(file, args, { ...options, env: { ...options?.env, ...fixtureEnvironment() } });
    }
    if (name === 'spawn' && samePath(file, process.execPath) && Array.isArray(args)
        && args.some(arg => samePath(arg, capsule))) {
      return launch(file, args, { ...options, env: { ...options?.env, ...fixtureEnvironment() } });
    }
    return deny('process');
  };
}
function fixtureEnvironment() {
  return Object.fromEntries(['NODE_OPTIONS', 'NH_FIXTURE_PORT', 'NH_FIXTURE_MCP_PORT', 'NH_FIXTURE_CAPSULE']
    .map(key => [key, process.env[key]]));
}
net.Server.prototype.listen = () => deny('listen');
tls.connect = () => deny('tls');
dgram.createSocket = () => deny('datagram');
dns.lookup = dns.resolve = dns.promises.lookup = dns.promises.resolve = () => deny('dns');
syncBuiltinESMExports();
assert.throws(() => net.connect(1, '127.0.0.1'), /NH_FIXTURE_EXTERNAL_IO_DENIED/);
