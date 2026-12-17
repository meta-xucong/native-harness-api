import { afterEach, expect, it } from 'vitest'
import { Context } from '@deepseek-ai/cordis'
import LlmRuntime, { createSystemMessage, createUserMessage } from '@deepseek-ai/dsh-llm'
import { PiAiAdapter } from '@deepseek-ai/dsh-llm-pi-ai'
import { resolveProfiles } from '../src/config.ts'
import { assemble } from './assemble.ts'
import { memoryAuth } from './auth-double.ts'
import AgentRegistry from '@deepseek-ai/dsh-agent'
import AgentLoop from '@deepseek-ai/dsh-agent-loop'
import { brandString } from '@deepseek-ai/dsh-brand'
import type { SessionId } from '@deepseek-ai/dsh-session'
import SessionStore from '@deepseek-ai/dsh-session-store'
import PersistedSessionDataService from '@deepseek-ai/dsh-session-data-persisted'
import SessionProjections from '@deepseek-ai/dsh-session-projection'
import SystemPrompt from '@deepseek-ai/dsh-system-prompt'
import Tools, { defineTool } from '@deepseek-ai/dsh-tools'
import * as NativeToolRegistry from '@deepseek-ai/dsh-tool-registry-native'

const context = new Context()
afterEach(async () => { await context.fiber.dispose() })

it('uses the stock DSH transport through a stock Sub2API forwarder and Native WorkBuddy', { timeout: 40000 }, async () => {
  const origin = process.env.NATIVE_DSH_FORWARDER_ORIGIN ?? ''
  expect(origin).toMatch(/^http:\/\/127\.0\.0\.1:[1-9][0-9]*$/)
  const provider = 'native-fixture'
  const deepseek = 'workbuddy-deepseek-v4.1-flash'
  const glm = 'workbuddy-glm-5.3-flash'
  const overlap = process.env.NATIVE_DSH_OVERLAP_FIXTURE === '1'
  const largeRound = process.env.NATIVE_DSH_LARGE_ROUND
  const observesStatus = overlap || !!largeRound
  const toolPrompt = 'Call fixture_tool with a=2, then use its result'
    + (largeRound ? '\n' + 'x'.repeat(70 * 1024) : '')
  await context.plugin(LlmRuntime)
  const profile = { api: 'openai-completions' as const, baseURL: origin + '/v1', models: [
    { id: deepseek }, { id: glm, compat: { maxTokensField: 'max_tokens' as const } },
  ] }
  let profiles = resolveProfiles({ [provider]: profile })
  const dispose = context.llm.registerAdapter([provider], new PiAiAdapter({
    profiles: () => profiles, resolveApiKey: () => Promise.resolve('fixture-sub2-user-token'), auth: memoryAuth(),
  }))
  const user = (text: string) => createUserMessage({ content: [{ type: 'text', text }], source: { kind: 'user' } })
  try {
    const plain = await assemble(context, { provider, model: deepseek, messages: [user('First isolated user prompt')] })
    expect(plain.finish.kind, JSON.stringify(plain.finish)).toBe('stop')
    expect(plain.message.content.filter(block => !observesStatus || block.type !== 'reasoning'))
      .toEqual([{ type: 'text', text: 'Fixture first response' }])

    const history = [createSystemMessage('Fixture system instruction'), user('First isolated user prompt'),
      plain.message, user('Isolated follow-up')]
    const limited = await assemble(context, { provider, model: glm, messages: history, maxTokens: 4 })
    expect(limited.finish.kind).toBe('max-tokens')
    expect(limited.message.content.filter(block => !observesStatus || block.type !== 'reasoning'))
      .toEqual([{ type: 'text', text: 'PONG' }])

    if (process.env.NATIVE_DSH_CLIENT_TOOLS !== '1') {
      const tools = [{ name: 'fixture_tool', description: 'Fixture', parameters: { type: 'object', properties: {} } }]
      const external = await assemble(context, { provider, model: deepseek, messages: [user('Use fixture_tool')], tools })
      expect(external.finish.kind).toBe('error')
      expect(JSON.stringify(external.finish)).toContain('CLIENT_TOOLS_UNSUPPORTED')
    } else {
      if (observesStatus) profiles = resolveProfiles({ [provider]: { ...profile, streamIdleTimeoutMs: 3000 } })
      if (largeRound === 'baseline') {
        const quiet = await assemble(context, { provider, model: deepseek, messages: [user(toolPrompt)],
          tools: [{ name: 'fixture_tool', description: 'Fixture', parameters: {
            type: 'object', properties: { a: { type: 'number' } }, required: ['a'],
          } }] })
        expect(quiet.finish.kind, JSON.stringify(quiet.finish)).toBe('error')
        expect(JSON.stringify(quiet.finish)).toMatch(/stream idle timeout after 3000ms/i)
        expect(quiet.message.content).toEqual([])
        return
      }
      await context.plugin(SessionStore)
      await context.plugin(PersistedSessionDataService)
      await context.plugin(SessionProjections)
      await context.plugin(SystemPrompt)
      await context.plugin(Tools)
      await context.plugin(NativeToolRegistry)
      await context.plugin(AgentRegistry)
      await context.plugin(AgentLoop, { agents: [] })
      let executions = 0
      context.tools.register(defineTool({
        name: 'fixture_tool', description: 'Read a deterministic fixture value.',
        parameters: { a: { type: 'number' } },
        output: { schema: { type: 'string' }, render: (_args, result) => [{ type: 'text', text: result }] },
        execute: async (args) => { executions++; return String(40 + args.a) },
      }))
      const agent = await context.agentLoop.create(brandString<SessionId>('native-client-tool-fixture'), { provider, model: deepseek })
      const idle = new Promise<void>((resolve) => {
        const stop = context.on('agent/status', event => {
          if (event.agent === agent && event.status === 'idle') { stop(); resolve() }
        })
      })
      agent.followup(user(toolPrompt))
      await idle
      const events = agent.session.snapshotEvents()
      const results = events.filter(event => event.type === 'tool/result')
      const assistants = events.filter(event => event.type === 'assistant/message')
      const calls = assistants.flatMap(event => event.data.message.content).filter(block => block.type === 'tool-call')
      const serial = process.env.NATIVE_DSH_SERIAL_TOOL_FIXTURE === '1'
      const count = serial ? 2 : 1
      const call = calls[0]
      expect(executions).toBe(count)
      expect(results).toHaveLength(count)
      expect(calls).toHaveLength(count)
      expect(call?.id).toMatch(/^call_native_task_[0-9a-f]{32}$/)
      expect(results[0]?.data.message).toMatchObject({ toolCallId: call?.id, content: [{ type: 'text', text: '42' }], isError: false })
      if (serial) {
        expect(calls[1]?.id).toBe(`${call?.id}_2`)
        expect(results[1]?.data.message).toMatchObject({ toolCallId: calls[1]?.id, content: [{ type: 'text', text: '43' }], isError: false })
      }
      if (observesStatus) {
        expect(assistants[0]?.data.message.content.some(block => block.type === 'reasoning'
          && block.text.includes('[Native Harness 状态]'))).toBe(true)
      }
      expect(assistants.at(-1)?.data.message.content.filter(block => !observesStatus || block.type !== 'reasoning'))
        .toEqual([{ type: 'text', text: '42' }])
      const directlyAdvertisedTool = process.env.NATIVE_SDK_EAGER_TOOL_FIXTURE === '1'
      expect(assistants.map(event => event.data.usage)).toEqual([
        expect.objectContaining(directlyAdvertisedTool
          ? serial ? { inputTokens: 7, outputTokens: 3, cacheReadTokens: 5, cacheWriteTokens: 2, totalTokens: 17 }
            : { inputTokens: 6, outputTokens: 2, cacheReadTokens: 3, cacheWriteTokens: 1, totalTokens: 12 }
          : { inputTokens: 6, outputTokens: 3, cacheReadTokens: 4, cacheWriteTokens: 2, totalTokens: 15 }),
        ...(serial ? [expect.toSatisfy((usage) => !usage || usage.totalTokens === 0)] : []),
        expect.objectContaining({ inputTokens: 10, outputTokens: 2, cacheReadTokens: 4, cacheWriteTokens: 1, totalTokens: 17 }),
      ])

      const denied = await assemble(context, { provider, model: deepseek,
        messages: [user('Request fixture_tool in the denial fixture')],
        tools: [{ name: 'fixture_tool', description: 'Fixture', parameters: { type: 'object', properties: {} } }],
      })
      expect(denied.finish.kind).toBe('error')
      expect(JSON.stringify(denied.finish)).toContain('CLIENT_TOOL_PERMISSION_DENIED')
      expect(JSON.stringify(denied.finish)).toContain('missing_tool_evidence')
      expect(executions).toBe(count)
    }
  } finally {
    dispose()
  }
})
