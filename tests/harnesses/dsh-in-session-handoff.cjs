// Isolated real DSH host probe for in-session consolidation and read-only status commands.
// Verifies on real Cordis + dsh-agent-loop + dsh-tools + dsh-commands + dsh-session-title:
// 1. Exact prefix reuse (deriveMessages, requestHeader.tools, toolHistory, sessionId, route).
// 2. Allowed PA memory tool executes via ctx.tools.execute without `log`; non-PA tool denied.
// 3. Zero turn/message/tool events appended to original session A (only command/run, session/title, command/done).
// 4. All 3 outputs independently verified: person memory written, handoff slot written & consumed by session B,
//    and real dsh-session-title pins session A's title.
const assert = require('node:assert/strict')
const { randomUUID } = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')

module.exports = async function probeInSessionHandoff({ load, Context, model, bridge, createUserMessage }) {
  const probeRoot = path.resolve(`insession-${randomUUID().slice(0, 8)}`)
  const ws = path.join(probeRoot, 'ws')
  const home = path.join(probeRoot, 'home')
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'advisor'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'runtime'), { recursive: true })
  fs.writeFileSync(path.join(ws, 'pa', 'self.md'), '真实宿主测试自我设定。\n', 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'runtime', 'host.json'), JSON.stringify({ harness: 'dsh' }))
  fs.writeFileSync(path.join(ws, 'pa', 'profile.json'), JSON.stringify({
    memory_enabled: true,
    memory_namespace: 'advisor',
    recall_enabled: false,
    timezone: '+08:00',
    extract: { enabled: false, provider: 'harness', min_turns: 4 },
    handoff: { auto: false },
  }))

  const pctx = new Context()
  const config = {
    'storage-json': { root: path.join(home, 'storages') },
    'storage-domain': { backend: 'json' },
    'session-persistence-jsonl': { root: path.join(home, 'sessions') },
    'working-directory': { defaultDirectory: ws },
    'session-title': { fallbackMaxWords: 5, fallbackMaxBytes: 40, maxTitleBytes: 80 },
  }
  for (const name of [
    'storage', 'storage-json', 'storage-domain', 'session-projection', 'session-store',
    'session-persistence-jsonl', 'session-data-persisted', 'session-query', 'llm',
    'system-prompt', 'tools', 'tool-registry-native', 'commands', 'fs-local',
    'working-directory', 'agent', 'agent-loop', 'session-title',
  ]) {
    const pkg = load('dsh-' + name)
    await pctx.plugin(pkg.default || pkg, config[name] || {}).await()
  }

  const capturedRequests = []
  let handoffPhase = 0
  let nextWindowPrompt = ''

  async function *stream(opts) {
    capturedRequests.push(opts)
    const lastMsg = opts.messages.at(-1)
    const isHandoffTurn = lastMsg?.source?.kind === 'pa-handoff' || opts.messages.some(m => m.source?.kind === 'pa-handoff')
    if (isHandoffTurn) {
      handoffPhase++
      if (handoffPhase === 1) {
        yield {
          type: 'block-end',
          index: 0,
          block: {
            type: 'tool-call',
            id: 'real_call_mem_1',
            name: 'memory_add',
            arguments: JSON.stringify({
              title: '真实宿主收束记忆',
              content: '通过真实 DSH C+ 原会话收束写入的长期事实。',
              type: 'fact',
              decay_policy: 'none',
            }),
          },
        }
        yield {
          type: 'block-end',
          index: 1,
          block: {
            type: 'tool-call',
            id: 'real_call_denied_1',
            name: 'non_pa_shell',
            arguments: '{}',
          },
        }
        yield { type: 'finish', reason: { kind: 'tool-calls' } }
        return
      }
      yield {
        type: 'text-delta',
        index: 0,
        text: JSON.stringify({
          title: '真实宿主原会话收束',
          brief: 'SYNTH_BRIEF_ONCE',
          summary: '真实宿主 C+ 收束便签：下一步在 B 窗口继续核验。',
        }),
      }
      yield { type: 'finish', reason: { kind: 'stop' } }
      return
    }
    const serialized = JSON.stringify(opts.messages)
    if (serialized.includes('更新测试自我') && !serialized.includes('edit-self')) {
      yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: 'edit-self',
        name: 'self_set', arguments: JSON.stringify({ content: 'SYNTH_SELF_REFRESHED' }) } }
      yield { type: 'finish', reason: { kind: 'tool-calls' } }
      return
    }
    if (serialized.includes('继续 B 窗口')) {
      nextWindowPrompt = serialized
    }
    yield { type: 'text-delta', index: 0, text: '真实宿主普通回复。' }
    yield { type: 'finish', reason: { kind: 'stop' } }
  }

  pctx.llm.registerAdapter([model.provider], {
    providerInfo: id => ({ id, name: 'Local' }),
    providerRetryPolicy: () => undefined,
    resolveModel: () => model,
    listModels: () => [model],
    prepareCall: () => ({ model, stream }),
  })

  const handles = []
  async function createSession(id) {
    const h = await pctx.agents.create({
      sessionId: id,
      agentOptions: { provider: model.provider, model: model.id },
      meta: { cwd: ws },
      setup: async scoped => { await scoped.plugin(bridge, {}).await() },
    })
    handles.push(h)
    return h.agent
  }

  async function observe(id) {
    const obs = await pctx.sessionQuery.observeSession(id, { projectionMode: 'none' })
    try { return [...obs.events] } finally { obs[Symbol.dispose]() }
  }

  try {
    // 1. Run one normal turn on session A so real dsh-agent-loop populates requestHeader and deriveMessages.
    const a = await createSession(`session-a-${randomUUID()}`)
    a.followup(createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text: '上午讨论了展位编号。' }] }))
    await a.whenIdle()
    await pctx.sessions.flush(a.session)

    const mainReq = capturedRequests[0]
    assert.ok(mainReq, 'expected initial foreground request')
    assert.match(JSON.stringify(mainReq.messages.filter(m => m.role === 'system')), /真实宿主测试自我设定/)
    const eventsBefore = await observe(a.session.id)
    const seqBefore = eventsBefore.at(-1).seq

    // 2. Execute /pa-handoff through real DSH commands service.
    const exec = await pctx.commands.execute(a, '/pa-handoff', [], AbortSignal.timeout(15000))
    assert.ok(exec && exec.result, 'expected command execution result')
    const cmdResult = exec.result
    assert.equal(cmdResult.kind, 'success', cmdResult.text)
    assert.match(cmdResult.text, /记忆写 1 项/)
    assert.match(cmdResult.text, /已重命名/)

    // 3. Verify prefix preservation on both C+ stream calls.
    assert.equal(capturedRequests.length, 3) // 1 normal turn + 2 C+ handoff steps
    const handoffReq1 = capturedRequests[1]
    const handoffReq2 = capturedRequests[2]
    assert.equal(handoffReq1.sessionId, a.session.id)
    assert.equal(handoffReq2.sessionId, a.session.id)
    assert.equal(handoffReq1.provider, mainReq.provider)
    assert.equal(handoffReq1.model, mainReq.model)
    assert.equal(handoffReq1.system, undefined)
    assert.equal(handoffReq1.purpose, undefined)
    assert.deepEqual(handoffReq1.tools, mainReq.tools)
    // Denied tool result returned as error in step 2.
    const deniedResult = handoffReq2.messages.find(m => m.role === 'tool' && m.toolCallId === 'real_call_denied_1')
    assert.ok(deniedResult && deniedResult.isError === true)

    // 4. Verify ZERO turn / message / tool events appended to original session A.
    await pctx.sessions.flush(a.session)
    const eventsAfter = await observe(a.session.id)
    const addedEvents = eventsAfter.filter(e => e.seq > seqBefore)
    const forbidden = addedEvents.filter(e => [
      'turn/start', 'turn/end', 'user/message', 'assistant/message', 'tool/call', 'tool/result',
    ].includes(e.type))
    assert.deepEqual(forbidden, [], `unexpected session pollution: ${JSON.stringify(forbidden.map(e => e.type))}`)

    // 5. Verify all 3 outputs independently:
    // (a) Memory persisted to the default person's file
    const userMd = fs.readFileSync(path.join(ws, 'pa', 'memory', 'advisor', 'people', 'default.md'), 'utf8')
    assert.match(userMd, /真实宿主收束记忆/)
    // (b) Session title pinned via real dsh-session-title
    const titleEvents = addedEvents.filter(e => e.type === 'session/title')
    assert.equal(titleEvents.length, 1, `hasService=${Boolean(pctx.get('sessionTitle'))} cmd=${cmdResult.text} events=${JSON.stringify(addedEvents.map(e => e.type))}`)
    assert.equal(titleEvents[0].data.title, '真实宿主原会话收束')
    assert.equal(titleEvents[0].data.source.kind, 'user')
    // (c) Handoff slot published and consumed by next window B
    const slotPath = path.join(ws, 'pa', 'runtime', 'activities', 'situations', 'chat-default.json')
    assert.ok(fs.existsSync(slotPath))
    const overview = await pctx.commands.execute(a, '/pa-status', [], AbortSignal.timeout(5000))
    assert.match(overview.result.text, /长期记忆：开启[\s\S]*索引：可读[\s\S]*待消费交接：有/)
    const detail = await pctx.commands.execute(a, '/pa-status context', [], AbortSignal.timeout(5000))
    assert.match(detail.result.text, /系统前缀[\s\S]*最近 handoff 引导/)
    assert.doesNotMatch(detail.result.text, /真实宿主测试自我设定|真实宿主原会话收束/)
    assert.equal(capturedRequests.length, 3)
    assert.ok(fs.existsSync(slotPath))
    const b = await createSession(`session-b-${randomUUID()}`)
    b.followup(createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text: '继续 B 窗口核验' }] }))
    await b.whenIdle()
    await pctx.sessions.flush(b.session)
    assert.match(nextWindowPrompt, /pa_situation.*handoff/)
    assert.match(nextWindowPrompt, /真实宿主 C\+ 收束便签/)
    assert.ok(!fs.existsSync(slotPath))

    const profilePath = path.join(ws, 'pa', 'memory', 'advisor', 'profile.md')
    fs.writeFileSync(profilePath, 'SYNTH_PROFILE_ONCE')
    for (const text of ['查看资料变化', '资料没有变化']) {
      b.followup(createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text }] }))
      await b.whenIdle()
    }
    const visible = b.session.deriveMessages()
    assert.equal(visible.filter(m => m.role === 'system').length, 1)
    assert.doesNotMatch(JSON.stringify(visible.filter(m => m.role === 'system')), /SYNTH_/)
    for (const marker of ['SYNTH_BRIEF_ONCE', 'SYNTH_PROFILE_ONCE']) {
      assert.equal(visible.filter(m => m.source?.paMaterials && JSON.stringify(m.content).includes(marker)).length, 1)
      assert.equal(nextWindowPrompt.split(marker).length, 2)
    }

    // A and B have separate bridge scopes. A stable write in B must be
    // visible in A's next request, not one step later.
    b.followup(createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text: '更新测试自我' }] }))
    await b.whenIdle()
    a.followup(createUserMessage({ source: { kind: 'user' }, content: [{ type: 'text', text: '检查跨窗口刷新' }] }))
    await a.whenIdle()
    const systems = capturedRequests.at(-1).messages.filter(m => m.role === 'system')
    assert.match(JSON.stringify(systems.at(-1)), /SYNTH_SELF_REFRESHED/)
    console.log('PASS real DSH: prefix reuse, material deltas, cross-mount refresh, no-log tools, memory+handoff+title, status overview and context')
  } finally {
    for (const h of handles) await h.dispose()
    await pctx.scope?.dispose?.()
  }
}
