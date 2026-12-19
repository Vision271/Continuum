// Offline isolated tests for Step 1: in-session consolidation (C+ /pa-handoff).
// Real PA bridge + real Python sidecar, fake DSH services and deterministic model.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, readFileSync, rmSync } from 'node:fs'
import { workRoot } from '../workspace.cjs'
import { join, dirname } from 'node:path'
import { randomUUID } from 'node:crypto'
import { setTimeout as sleep } from 'node:timers/promises'
import { apply } from '../../src/pa/harnesses/dsh/bundle/index.js'

function createFixture(t, { streamSteps = [], handoffAuto = false, resolveAgent = null } = {}) {
  const ws = mkdtempSync(join(workRoot(), 'continuum-insession-'))
  const runtime = join(ws, 'pa', 'runtime')
  const slot = join(runtime, 'handoff.json')
  mkdirSync(runtime, { recursive: true })
  mkdirSync(join(ws, 'pa', 'memory', 'advisor'), { recursive: true })
  writeFileSync(join(ws, 'pa', 'self.md'), '初始自我设定。', 'utf8')
  writeFileSync(join(runtime, 'host.json'), JSON.stringify({ harness: 'dsh' }))
  writeFileSync(join(ws, 'pa', 'profile.json'), JSON.stringify({
    memory_enabled: true,
    memory_namespace: 'advisor',
    recall_enabled: false,
    timezone: '+08:00',
    extract: { enabled: false, provider: 'harness', min_turns: 4 },
    handoff: { auto: handoffAuto },
  }))

  const hooks = {}
  const commands = {}
  const registeredTools = new Map()
  const llmRequests = []
  const toolExecuteInputs = []
  const renamed = []
  let stepCursor = 0

  const services = {
    ...(resolveAgent ? { sessionController: { resolveAgent } } : {}),
    sessionTitle: {
      rename(session, title) {
        renamed.push({ session, title })
        return { title }
      },
    },
    llm: {
      async *stream(req) {
        llmRequests.push(req)
        const handler = streamSteps[stepCursor++]
        assert.ok(handler, `unexpected llm.stream call #${stepCursor}`)
        const chunks = await handler(req)
        for (const chunk of chunks) yield chunk
      },
    },
  }

  const toolsService = {
    register(def, opts) {
      registeredTools.set(def.name, { def, opts })
      return () => { registeredTools.delete(def.name) }
    },
    async execute(input) {
      toolExecuteInputs.push(input)
      const results = []
      for (const call of input.calls) {
        const entry = registeredTools.get(call.name)
        assert.ok(entry, `tool ${call.name} must be registered`)
        const args = typeof call.arguments === 'string' ? JSON.parse(call.arguments || '{}') : (call.arguments || {})
        try {
          const raw = await entry.def.execute(args, { agent: input.agent, signal: input.signal })
          const content = entry.def.output?.render ? entry.def.output.render(args, raw) : [{ type: 'text', text: JSON.stringify(raw) }]
          results.push({ callId: call.id, result: { content, isError: false } })
        } catch (err) {
          results.push({ callId: call.id, result: { content: [{ type: 'text', text: String(err?.message || err) }], isError: true } })
        }
      }
      return { results, additionalContexts: [], concluded: false }
    },
  }

  apply({
    on: (event, fn) => { hooks[event] = fn },
    get: k => services[k],
    effect: fn => fn(),
    systemPrompt: { section: () => {}, suppressRuntimeContext: () => {}, getSectionOrder: () => 0 },
    tools: toolsService,
    commands: { register(cmd) { commands[cmd.name] = cmd.handler } },
  })

  t.after(async () => {
    await sleep(50)
    hooks.dispose()
    await sleep(80)
    if (dirname(ws) === workRoot() && ws.startsWith(join(workRoot(), 'continuum-insession-'))) {
      rmSync(ws, { recursive: true, force: true, maxRetries: 4, retryDelay: 100 })
    }
  })

  const declaredTools = [
    { name: 'memory_add', description: 'add memory' },
    { name: 'self_get', description: 'get self' },
    { name: 'pwsh', description: 'shell' },
  ]
  const toolHistory = { entries: [{ name: 'memory_add' }] }

  async function createAgent(id, { origin, derived, status = 'idle', nextTurn = [], nextStep = [], failMaintenance = null } = {}) {
    let maintenanceCalls = 0
    const initialDerived = derived ?? [
      { id: randomUUID(), role: 'system', content: [{ type: 'text', text: 'PA static system prompt' }], source: { kind: 'system-prompt' } },
      { id: randomUUID(), role: 'user', content: [{ type: 'text', text: '两张导览图上的展位编号不同，可能有一张是旧版。' }], source: { kind: 'user' } },
      { id: randomUUID(), role: 'assistant', content: [{ type: 'text', text: '好，下午我来核对导览图的印刷批次。' }], source: { kind: 'model', provider: 'deepseek', model: 'deepseek-chat' } },
    ]
    const session = {
      id,
      header: { cwd: ws, ...(origin ? { origin } : {}) },
      deriveMessages: () => initialDerived,
      requestHeader: () => ({
        config: { provider: 'deepseek', model: 'deepseek-chat', reasoningEffort: 'medium' },
        tools: declaredTools,
      }),
      toolHistory: () => toolHistory,
    }
    const agent = {
      status,
      inbox: { nextTurn, nextStep },
      model: { current: () => ({ provider: 'other', model: 'other-model' }) },
      session,
      get maintenanceCalls() { return maintenanceCalls },
      async runMaintenance(task) {
        maintenanceCalls++
        if (failMaintenance) throw failMaintenance
        const controller = new AbortController()
        return task(controller.signal)
      },
    }
    await hooks['agent/created']({ agent, source: 'startup' })
    return agent
  }

  return {
    ws, slot, hooks, commands, registeredTools, llmRequests, toolExecuteInputs, renamed,
    declaredTools, toolHistory, createAgent,
    dispose: agent => hooks['agent/disposed']?.({ agent }),
  }
}

test('C+ /pa-handoff reuses prefix, executes allowed PA tools without log, denies non-PA tools, publishes handoff, and renames session', async t => {
  const f = createFixture(t, {
    streamSteps: [
      async () => [
        { type: 'block-start', index: 0, blockType: 'reasoning' },
        { type: 'reasoning-delta', index: 0, text: '先落盘一条记忆，顺便查一下自我设定。' },
        { type: 'block-end', index: 0, block: { type: 'reasoning', text: '先落盘一条记忆，顺便查一下自我设定。' } },
        {
          type: 'block-end',
          index: 1,
          block: {
            type: 'tool-call',
            id: 'call_mem_1',
            name: 'memory_add',
            arguments: JSON.stringify({
              title: '展位编号讨论',
              content: 'Mira 发现两张导览图上的展位编号不同，怀疑其中一张是旧版。',
              type: 'fact',
              decay_policy: 'none',
            }),
          },
        },
        {
          type: 'block-end',
          index: 2,
          block: {
            type: 'tool-call',
            id: 'call_char_1',
            name: 'self_get',
            arguments: '{}',
          },
        },
        {
          type: 'block-end',
          index: 3,
          block: {
            type: 'tool-call',
            id: 'call_denied_1',
            name: 'pwsh',
            arguments: JSON.stringify({ command: 'echo should-not-run' }),
          },
        },
        { type: 'finish', reason: { kind: 'tool-calls' }, replayState: { token: 'r1' } },
      ],
      async () => [
        { type: 'text-delta', index: 0, text: '{"title":"展位编号排查","summary":"上午讨论了展位编号的差异，下一步核对两张导览图的印刷批次。"}' },
        { type: 'finish', reason: { kind: 'stop' } },
      ],
    ],
  })

  const agent = await f.createAgent('sess-orig-1')
  const result = await f.commands['pa-handoff']({ agent, session: agent.session, rawInput: '' })
  assert.equal(result.kind, 'success', result.text)
  assert.match(result.text, /记忆写 1 项/)
  assert.match(result.text, /交接 \d+ 字/)
  assert.match(result.text, /已重命名/)

  // 1. Atomic maintenance lock used once.
  assert.equal(agent.maintenanceCalls, 1)

  // 2. Prefix cache preservation across both steps.
  assert.equal(f.llmRequests.length, 2)
  for (const req of f.llmRequests) {
    assert.equal(req.provider, 'deepseek')
    assert.equal(req.model, 'deepseek-chat')
    assert.equal(req.reasoningEffort, 'medium')
    assert.equal(req.sessionId, 'sess-orig-1')
    assert.equal(req.system, undefined)
    assert.equal(req.purpose, undefined)
    assert.strictEqual(req.tools, f.declaredTools)
    assert.strictEqual(req.toolHistory, f.toolHistory)
  }
  assert.equal(f.llmRequests[0].messages.length, 4) // 3 derived + 1 instruction
  assert.equal(f.llmRequests[0].messages[3].source.kind, 'pa-handoff')

  // 3. Only allowed PA tools executed, and WITHOUT `log` so original session stays clean.
  assert.equal(f.toolExecuteInputs.length, 1)
  assert.equal(f.toolExecuteInputs[0].log, undefined)
  assert.equal(f.toolExecuteInputs[0].agent, agent)
  assert.deepEqual(f.toolExecuteInputs[0].calls.map(c => c.name), ['memory_add', 'self_get'])

  // Second request carries assistant message (with replayState) + 3 tool results in call order.
  const step2Msgs = f.llmRequests[1].messages
  assert.equal(step2Msgs.length, 8) // 4 + 1 assistant + 3 tool results
  assert.equal(step2Msgs[4].role, 'assistant')
  assert.deepEqual(step2Msgs[4].source.replayState, { token: 'r1' })
  assert.equal(step2Msgs[5].role, 'tool')
  assert.equal(step2Msgs[5].toolCallId, 'call_mem_1')
  assert.equal(step2Msgs[5].isError, false)
  assert.equal(step2Msgs[6].toolCallId, 'call_char_1')
  assert.equal(step2Msgs[6].isError, false)
  assert.equal(step2Msgs[7].toolCallId, 'call_denied_1')
  assert.equal(step2Msgs[7].isError, true)
  assert.match(step2Msgs[7].content[0].text, /not allowed/)

  // 4. Verify all 3 persisted outputs independently.
  const userMd = readFileSync(join(f.ws, 'pa', 'memory', 'advisor', 'people', 'default.md'), 'utf8')
  assert.match(userMd, /展位编号讨论/)
  assert.ok(existsSync(f.slot))
  const slotData = JSON.parse(readFileSync(f.slot, 'utf8'))
  assert.equal(slotData.namespace, 'advisor')
  assert.match(slotData.body, /核对两张导览图的印刷批次/)
  assert.equal(f.renamed.length, 1)
  assert.strictEqual(f.renamed[0].session, agent.session)
  assert.equal(f.renamed[0].title, '展位编号排查')

  // 5. Next window consumes the handoff seamlessly via agent/pre-step.
  const nextAgent = await f.createAgent('sess-next-2')
  const userMsg = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '继续下午的核对' }] }
  const decision = await f.hooks['agent/pre-step'](
    { agent: nextAgent, messages: [userMsg], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [userMsg] }),
  )
  const injected = decision.messages.find(m => m.source?.kind === 'pa-context')?.content?.[0]?.text || ''
  assert.match(injected, /<pa_situation class="chat" part="handoff">/)
  assert.match(injected, /核对两张导览图的印刷批次/)
  assert.ok(!existsSync(f.slot))
})

test('C+ /pa-handoff rejects busy, queued, empty, and auxiliary sessions without calling LLM', async t => {
  const f = createFixture(t)
  const busy = await f.createAgent('s-busy', { status: 'running' })
  assert.equal((await f.commands['pa-handoff']({ agent: busy, session: busy.session })).kind, 'error')
  assert.equal(busy.maintenanceCalls, 0)

  const queued = await f.createAgent('s-queued', { nextTurn: [{ id: 'q1' }] })
  assert.equal((await f.commands['pa-handoff']({ agent: queued, session: queued.session })).kind, 'error')
  assert.equal(queued.maintenanceCalls, 0)

  const empty = await f.createAgent('s-empty', { derived: [{ role: 'system', content: [{ type: 'text', text: 'sys' }] }] })
  assert.equal((await f.commands['pa-handoff']({ agent: empty, session: empty.session })).kind, 'error')
  assert.equal(empty.maintenanceCalls, 1)

  const side = await f.createAgent('s-side', { origin: 'side' })
  assert.equal((await f.commands['pa-handoff']({ agent: side, session: side.session })).kind, 'error')
  assert.equal(side.maintenanceCalls, 0)

  assert.equal(f.llmRequests.length, 0)
  assert.ok(!existsSync(f.slot))
})

test('subagent and side sessions do not hijack boundAgent maintenance tool sync', async t => {
  const f = createFixture(t)
  const main = await f.createAgent('s-main')
  // Claim a user turn on main -> enables maintenance tools (memory_list/get/snapshot).
  f.hooks['agent/inbox/claimed']({ agent: main, message: { id: 'm1', source: { kind: 'user' } } })
  assert.ok(f.registeredTools.has('memory_list'))

  // Creating and disposing subagent & side sessions must NOT clear main's maintenance tools.
  const sub = await f.createAgent('s-sub', { origin: 'subagent' })
  const side = await f.createAgent('s-side', { origin: 'side' })
  f.dispose(sub)
  f.dispose(side)
  assert.ok(f.registeredTools.has('memory_list'))

  // Disposing main itself cleans up maintenance tools.
  f.dispose(main)
  assert.ok(!f.registeredTools.has('memory_list'))
})

test('C+ /pa-flush persists memories and renames session without creating a handoff slot', async t => {
  const f = createFixture(t, {
    streamSteps: [
      async () => [
        {
          type: 'block-end',
          index: 0,
          block: {
            type: 'tool-call',
            id: 'call_flush_mem',
            name: 'memory_add',
            arguments: JSON.stringify({
              title: '仅落盘测试事实',
              content: '通过 /pa-flush 落盘但不生成 handoff。',
              type: 'fact',
              decay_policy: 'none',
            }),
          },
        },
        { type: 'finish', reason: { kind: 'tool-calls' } },
      ],
      async () => [
        { type: 'text-delta', index: 0, text: '{"title":"仅落盘会话标题"}' },
        { type: 'finish', reason: { kind: 'stop' } },
      ],
    ],
  })
  const agent = await f.createAgent('sess-flush-1')
  const res = await f.commands['pa-flush']({ agent, session: agent.session, rawInput: '' })
  assert.equal(res.kind, 'success', res.text)
  assert.match(res.text, /落盘完成：记忆写 1 项，已重命名/)
  assert.equal(agent.maintenanceCalls, 1)
  assert.equal(f.llmRequests[0].messages.at(-1).source.kind, 'pa-flush')
  assert.equal(f.toolExecuteInputs[0].log, undefined)
  const userMd = readFileSync(join(f.ws, 'pa', 'memory', 'advisor', 'people', 'default.md'), 'utf8')
  assert.match(userMd, /仅落盘测试事实/)
  assert.equal(f.renamed.length, 1)
  assert.equal(f.renamed[0].title, '仅落盘会话标题')
  assert.ok(!existsSync(f.slot), '/pa-flush must not create a handoff slot')
})

test('seamless auto C+ on window switch consolidates previous session via resolveAgent without slot file', async t => {
  let coldPrev = null
  const f = createFixture(t, {
    handoffAuto: true,
    resolveAgent: async (id) => (coldPrev && coldPrev.session.id === id ? { agent: coldPrev } : { error: new Error('not-found') }),
    streamSteps: [
      async () => [
        {
          type: 'block-end',
          index: 0,
          block: {
            type: 'tool-call',
            id: 'call_auto_mem',
            name: 'memory_add',
            arguments: JSON.stringify({
              title: '无感换窗落盘记忆',
              content: '换窗时无感复用原会话写入的事实。',
              type: 'fact',
              decay_policy: 'none',
            }),
          },
        },
        { type: 'finish', reason: { kind: 'tool-calls' } },
      ],
      async () => [
        { type: 'text-delta', index: 0, text: '{"title":"无感收束标题","summary":"无感换窗交接便签：继续核对实验结果。"}' },
        { type: 'finish', reason: { kind: 'stop' } },
      ],
    ],
  })

  // Session A participates in a turn, then is disposed (simulating cold session on disk).
  const a = await f.createAgent('sess-auto-a')
  const msgA = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '记录第一窗口话题' }] }
  await f.hooks['agent/pre-step'](
    { agent: a, messages: [msgA], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgA] }),
  )
  coldPrev = a
  f.dispose(a)

  // Session B opens without manual /pa-handoff -> seamlessly resolves A, runs C+, persists memory, renames A, injects inline handoff into B!
  const b = await f.createAgent('sess-auto-b')
  const msgB = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '继续新窗口对话' }] }
  const decision = await f.hooks['agent/pre-step'](
    { agent: b, messages: [msgB], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgB] }),
  )
  const injected = decision.messages.find(m => m.source?.kind === 'pa-context')?.content?.[0]?.text || ''
  assert.match(injected, /<pa_situation class="chat" part="handoff">/)
  assert.match(injected, /无感换窗交接便签/)
  assert.equal(a.maintenanceCalls, 1)
  assert.equal(f.llmRequests[0].sessionId, 'sess-auto-a')
  const userMd = readFileSync(join(f.ws, 'pa', 'memory', 'advisor', 'people', 'default.md'), 'utf8')
  assert.match(userMd, /无感换窗落盘记忆/)
  assert.equal(f.renamed.length, 1)
  assert.strictEqual(f.renamed[0].session, a.session)
  assert.equal(f.renamed[0].title, '无感收束标题')
  assert.ok(!existsSync(f.slot), 'inline auto handoff must not leave a stale slot file')
})

test('handoff_retry recovers a failed auto handoff once, returns inline handoff without writing slot, and locks as already_succeeded', async t => {
  let coldPrev = null
  const f = createFixture(t, {
    handoffAuto: true,
    resolveAgent: async (id) => (coldPrev && coldPrev.session.id === id ? { agent: coldPrev } : { error: new Error('not-found') }),
    streamSteps: [
      async () => { throw new Error('provider transient error') },
      async () => [
        { type: 'text-delta', index: 0, text: '{"title":"补回标题","summary":"重试补回的接力便签。"}' },
        { type: 'finish', reason: { kind: 'stop' } },
      ],
    ],
  })

  const a = await f.createAgent('sess-retry-a')
  const msgA = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '第一窗口' }] }
  await f.hooks['agent/pre-step'](
    { agent: a, messages: [msgA], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgA] }),
  )
  coldPrev = a
  f.dispose(a)

  const b = await f.createAgent('sess-retry-b')
  const msgB = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: '第二窗口' }] }
  const decision = await f.hooks['agent/pre-step'](
    { agent: b, messages: [msgB], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgB] }),
  )
  const injected = decision.messages.find(m => m.source?.kind === 'pa-context')?.content?.[0]?.text || ''
  assert.match(injected, /<pa_context_status>/)
  assert.match(injected, /handoff_retry/)
  assert.equal(f.llmRequests.length, 1)

  const tool = f.registeredTools.get('handoff_retry')
  assert.ok(tool, 'handoff_retry must be registered')
  const first = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(first.status, 'succeeded')
  assert.equal(first.source_session_id, 'sess-retry-a')
  assert.equal(first.attempts, 1)
  assert.equal(first.max_attempts, 2)
  assert.equal(first.retryable, false)
  assert.match(first.handoff, /<pa_situation class="chat" part="handoff">/)
  assert.match(first.handoff, /重试补回的接力便签/)
  assert.equal(f.llmRequests.length, 2)
  assert.ok(!existsSync(f.slot), 'handoff_retry must not create or overwrite handoff.json slot')

  const second = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(second.status, 'already_succeeded')
  assert.equal(second.retryable, false)
  assert.equal(f.llmRequests.length, 2, 'already_succeeded must not call LLM again')
})

test('handoff_retry stops at exhausted after max_attempts without looping LLM calls', async t => {
  let coldPrev = null
  const f = createFixture(t, {
    handoffAuto: true,
    resolveAgent: async (id) => (coldPrev && coldPrev.session.id === id ? { agent: coldPrev } : { error: new Error('not-found') }),
    streamSteps: [
      async () => { throw new Error('fail-initial') },
      async () => { throw new Error('fail-retry-1') },
      async () => { throw new Error('fail-retry-2') },
    ],
  })

  const a = await f.createAgent('sess-ex-a')
  const msgA = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'A' }] }
  await f.hooks['agent/pre-step'](
    { agent: a, messages: [msgA], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgA] }),
  )
  coldPrev = a
  f.dispose(a)

  const b = await f.createAgent('sess-ex-b')
  const msgB = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'B' }] }
  await f.hooks['agent/pre-step'](
    { agent: b, messages: [msgB], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgB] }),
  )

  const tool = f.registeredTools.get('handoff_retry')
  const r1 = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(r1.status, 'failed')
  assert.equal(r1.attempts, 1)
  assert.equal(r1.retryable, true)

  const r2 = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(r2.status, 'exhausted')
  assert.equal(r2.attempts, 2)
  assert.equal(r2.retryable, false)

  const r3 = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(r3.status, 'exhausted')
  assert.equal(r3.attempts, 2)
  assert.equal(r3.retryable, false)
  assert.equal(f.llmRequests.length, 3, 'exhausted must not call LLM again')
})

test('handoff_retry returns not_retryable for previous_unavailable, rejects source mismatch, and returns none when unset', async t => {
  const f = createFixture(t, {
    handoffAuto: true,
    resolveAgent: async () => ({ error: new Error('not-found') }),
  })
  const tool = f.registeredTools.get('handoff_retry')

  const a = await f.createAgent('sess-na-a')
  const msgA = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'A' }] }
  await f.hooks['agent/pre-step'](
    { agent: a, messages: [msgA], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgA] }),
  )
  const noneRes = JSON.parse((await tool.def.execute({}, { agent: a })).json)
  assert.equal(noneRes.status, 'none')
  assert.equal(noneRes.retryable, false)
  f.dispose(a)

  const b = await f.createAgent('sess-na-b')
  const msgB = { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'B' }] }
  const decision = await f.hooks['agent/pre-step'](
    { agent: b, messages: [msgB], step: 1, modelSelection: { provider: 'deepseek', model: 'deepseek-chat' } },
    async () => ({ kind: 'enter', messages: [msgB] }),
  )
  const injected = decision.messages.find(m => m.source?.kind === 'pa-context')?.content?.[0]?.text || ''
  assert.match(injected, /retryable=false/)

  const mismatch = JSON.parse((await tool.def.execute({ source_session_id: 'other-session' }, { agent: b })).json)
  assert.equal(mismatch.status, 'not_retryable')
  assert.equal(mismatch.reason, 'source_mismatch')
  assert.equal(mismatch.retryable, false)

  const na = JSON.parse((await tool.def.execute({}, { agent: b })).json)
  assert.equal(na.status, 'not_retryable')
  assert.equal(na.reason, 'previous_unavailable')
  assert.equal(na.retryable, false)
})
