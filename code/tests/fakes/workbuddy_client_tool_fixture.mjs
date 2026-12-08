// Exercise the Native endpoint using the locked upstream MCP TypeScript SDK.
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'
import { join } from 'node:path'
import { readFileSync } from 'node:fs'

const root = process.env.NATIVE_FIXTURE_MCP_SDK
const { Client } = await import(pathToFileURL(join(root, 'index.js')).href)
const { StreamableHTTPClientTransport } = await import(pathToFileURL(join(root, 'streamableHttp.js')).href)
const { server, answered, catalogOnly } = JSON.parse(readFileSync(0, 'utf8'))
const url = new URL(server.url)
assert.equal(url.hostname, '127.0.0.1')
const headers = Object.fromEntries(server.headers.map(({ name, value }) => [name, value]))
const client = new Client({ name: 'workbuddy-protocol-fixture', version: '1' })
try {
  await client.connect(new StreamableHTTPClientTransport(url, { requestInit: { headers } }))
  const { tools } = await client.listTools()
  assert.deepEqual(tools.map(tool => tool.name), ['fixture_tool'])
  if (!catalogOnly) {
    const request = { name: 'fixture_tool', arguments: { a: 2 } }
    const first = await client.callTool(request)
    const duplicate = await client.callTool(request)
    assert.deepEqual(first, duplicate)
    assert.equal(!!first.isError, answered)
    if (!answered) assert.match(first.content[0].text, /No tool was executed/)
  }
} finally {
  await client.close()
}
