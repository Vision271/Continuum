// Offline only: real bridge + Python sidecar, fake DSH services and model.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, readFileSync, rmSync } from 'node:fs'
import { workRoot } from '../workspace.cjs'
import { join, dirname } from 'node:path'
import { randomUUID } from 'node:crypto'
import { setTimeout as sleep } from 'node:timers/promises'
import { apply } from '../../src/pa/harnesses/dsh/bundle/index.js'
import { refreshPrefix } from '../../src/pa/harnesses/dsh/bundle/context.js'

function fixture(t) {
  const ws = mkdtempSync(join(workRoot(), 'continuum-routing-'))
  const runtime = join(ws, 'pa', 'runtime')
  const slot = join(runtime, 'handoff.json')
  const state = join(runtime, 'dsh-sessions.json')
  const write = (path, value) => writeFileSync(path, JSON.stringify(value))
  mkdirSync(runtime, { recursive: true })
  mkdirSync(join(ws, 'pa', 'memory', 'advisor'), { recursive: true })
  write(join(runtime, 'host.json'), { harness: 'dsh' })
  write(join(ws, 'pa', 'profile.json'), {
    memory_enabled: true, memory_namespace: 'advisor', recall_enabled: false, timezone: '+08:00',
    extract: { enabled: true, provider: 'harness', min_turns: 1 }, handoff: { auto: true },
  })
  const hooks = {}, requests = [], observed = [], history = new Map(), agents = new Map()
  const noop = () => {}
  const controls = { async onExtract() {}, async onSummary() {} }
  const services = {
    sessionController: { async resolveAgent(id) {
      return { agent: controls.unavailable ? null : (agents.get(id) || null) }
    } },
    sessionQuery: { async observeSession(id) {
      observed.push(id)
      return { events: history.get(id) || [], [Symbol.dispose]: noop }
    } },
    llm: { async *stream(req) {
      const text = req.messages.map(m => (m.content || []).map(b => b.text || '').join('\n')).join('\n')
      const summary = text.includes('summary') && text.includes('title')
      requests.push(summary ? 'summary' : 'extract')
      if (summary) await controls.onSummary(req)
      else await controls.onExtract()
      if (summary ? controls.abortSummary > 0 : controls.abortExtract) {
        if (summary) controls.abortSummary--
        yield { type: 'text-delta', text: 'discard partial output' }
        yield { type: 'finish', reason: { kind: 'aborted', failure: {
          code: 'ABORTED', message: controls.failureMessage ?? 'OpenAI Responses stream ended before a terminal response event',
        } } }
        return
      }
      yield { type: 'text', text: summary && controls.badJson ? 'PRIVATE_INVALID_JSON' : JSON.stringify(summary
        ? { title: 'Routing', summary: '来自主线的摘要', brief: controls.brief }
        : { entries: [], daily_note: '主线测试' }) }
      if (!(summary && controls.eof)) yield { type: 'finish', reason: { kind: 'stop' } }
    } },
  }
  apply({
    on: (event, fn) => { hooks[event] = fn }, get: k => services[k], effect: fn => fn(),
    systemPrompt: { section(s) { if (s.complete) controls.prefix = s.text }, suppressRuntimeContext: noop, getSectionOrder: () => 0 },
    tools: { register(tool) { controls[tool.name] = tool.execute } }, commands: { register(cmd) {
      if (cmd.name === 'pa-handoff') controls.manual = cmd.handler
      controls[cmd.name] = cmd.handler
    } },
  })
  t.after(async () => {
    hooks.dispose()
    await sleep(60)
    if (dirname(ws) === workRoot() && ws.startsWith(join(workRoot(), 'continuum-routing-'))) {
      rmSync(ws, { recursive: true, force: true, maxRetries: 4, retryDelay: 100 })
    }
  })
  const create = (id, source = 'startup') => {
    const deriveMessages = () => {
      const log = history.get(id) || []
      const derived = [{ role: 'system', content: [{ type: 'text', text: 'PA system' }] }]
      for (const ev of log) {
        if (ev.type === 'user/message') derived.push(ev.data)
        else if (ev.type === 'assistant/message') {
          const content = ev.data?.message?.content
          derived.push({
            role: 'assistant',
            content: typeof content === 'string' ? [{ type: 'text', text: content }] : (content || []),
          })
        }
      }
      return derived
    }
    const agent = {
      status: 'idle',
      inbox: { nextTurn: [], nextStep: [] },
      model: { current: () => ({ provider: 'fake', model: 'offline' }) },
      async runMaintenance(task) {
        const controller = new AbortController()
        return task(controller.signal)
      },
      session: {
        id,
        header: { cwd: ws },
        deriveMessages,
        requestHeader: () => ({ config: { provider: 'fake', model: 'offline' }, tools: [] }),
        toolHistory: () => ({ entries: [] }),
      },
    }
    agent.ready = hooks['agent/created']({ agent, source })
    agents.set(id, agent)
    return agent
  }
  async function step(agent, kinds, options = {}) {
    await agent.ready
    const messages = kinds.map(kind => ({ role: 'user', id: randomUUID(), source: { kind },
      content: [{ type: 'text', text: kind === 'user' ? '记录今天的测试结果。' : 'heartbeat' }] }))
    const decision = await hooks['agent/pre-step']({ agent, messages, step: options.step ?? 1,
      signal: options.signal, modelSelection: { provider: 'fake', model: 'offline' },
    }, async () => ({ kind: options.reject ? 'reject' : 'enter', messages: [...messages, { source: { kind: 'runtime-context' } }] }))
    if (options.reject) return ''
    const log = history.get(agent.session.id) || []
    for (const data of decision.messages.filter(m => m.role === 'user')) log.push({ type: 'user/message', data })
    log.push({ type: 'assistant/message', data: { message: { content: '已经记录完毕。' } } })
    history.set(agent.session.id, log)
    return decision.messages.find(m => m.source?.kind === 'pa-context')?.content[0].text || ''
  }
  return { create, step, requests, observed, controls, slot, write, state, history,
    dispose: agent => hooks['agent/disposed']?.({ agent }),
    active: () => existsSync(state) ? JSON.parse(readFileSync(state)).active : null }
}

test('/pa-status measures returned fragments without reassembly or cross-session disclosure', async t => {
  const f = fixture(t)
  const a = f.create('status-a')
  const b = f.create('status-b')
  const status = agent => f.controls['pa-status']({ agent, rawInput: 'context' })
  assert.match(status(a).text, /暂无/)
  await Promise.all([a.ready, b.ready])
  const first = f.controls.prefix({ agent: a })
  assert.match(first, /pa_interface/)
  assert.ok(status(a).text.includes(`合计 ${[...first].length} 字符`))
  const body = await f.step(a, ['user'])
  const prefix = f.controls.prefix({ agent: a })
  const report = status(a).text
  assert.match(report, /time：已装配/)
  assert.match(report, /recall：不适用/)
  assert.ok(report.includes(`合计 ${[...prefix].length + [...body].length} 字符`), report)
  assert.match(status(b).text, /暂无/)
  f.write(f.slot, { secret: 'PRIVATE_SLOT' })
  assert.equal(status(a).text, report)
  assert.equal(JSON.parse(readFileSync(f.slot)).secret, 'PRIVATE_SLOT')
  assert.equal(status({ session: { header: { origin: 'subagent' } } }).kind, 'error')
  await f.step(a, [], { step: 2 })
  assert.match(status(a).text, /pre-step 1[\s\S]*pre-step 2/)
  assert.doesNotMatch(status(a).text, /PRIVATE_SLOT|pa_time|\.md|记录今天/)
})

test('creation and resume wait for the real prefix; invalid configuration blocks startup', async t => {
  const f = fixture(t)
  const root = dirname(dirname(f.slot))
  writeFileSync(join(root, 'self.md'), 'FIRST_PERSONA')
  const agent = f.create('initial')
  assert.throws(() => f.controls.prefix({ agent }), /未就绪/)
  await agent.ready
  assert.match(f.controls.prefix({ agent }), /FIRST_PERSONA/)
  writeFileSync(join(root, 'self.md'), 'RESUMED_PERSONA')
  const resumed = f.create('initial', 'resume')
  await resumed.ready
  assert.match(f.controls.prefix({ agent: resumed }), /RESUMED_PERSONA/)
  writeFileSync(join(root, 'profile.json'), '{invalid')
  const broken = f.create('invalid')
  await assert.rejects(broken.ready, /PA 系统前缀装配失败/)
  assert.throws(() => f.controls.prefix({ agent: broken }), /未就绪/)
  assert.deepEqual(f.requests, [])
})

test('/pa-status does not mistake a cache refresh for an observed assembly', async t => {
  const f = fixture(t)
  const agent = f.create('switch-status')
  const status = () => f.controls['pa-status']({ agent, rawInput: 'context' }).text
  await f.step(agent, ['user'])
  f.controls.prefix({ agent })
  const before = status()
  const result = await f.controls['pa-activity']({ agent, rawInput: 'enter focus class=autonomous title=PRIVATE_TITLE' })
  assert.equal(result.kind, 'success', result.text)
  assert.equal(status(), before)
  const prefix = f.controls.prefix({ agent })
  const body = await f.step(agent, ['user'])
  const report = status()
  assert.match(report, /profile：不适用/)
  assert.match(report, /focus \[autonomous\]/)
  assert.match(report, /activity.enter：已装配/)
  assert.doesNotMatch(report, /PRIVATE_TITLE/)
  assert.ok(report.includes(`合计 ${[...prefix].length + [...body].length} 字符`), report)
})

test('overview is read-only and anchors update only the next material delta', async t => {
  const f = fixture(t)
  const agent = f.create('overview')
  const status = async () => (await f.controls['pa-status']({ agent })).text
  const prefix = () => f.controls.prefix({ agent })
  await f.step(agent, ['user'])
  await waitFor(async () => (await status()).includes('缓存：已就绪'))
  const old = prefix()
  assert.match(old, /pa_interface/)
  assert.match(await status(), /已响应[\s\S]*长期记忆：开启[\s\S]*自动召回：关闭[\s\S]*已就绪/)
  assert.equal(f.controls['pa-status']({ agent, rawInput: 'bogus' }).kind, 'error')
  await f.controls.anchors_set({ content: 'PRIVATE_ANCHOR' }, { agent })
  assert.match(await status(), /缓存：已就绪/)
  assert.equal(prefix(), old)
  assert.match(await f.step(agent, [], { step: 2 }), /PRIVATE_ANCHOR/)
  assert.doesNotMatch(await f.step(agent, ['user']), /PRIVATE_ANCHOR/)
  assert.equal(prefix(), old)
  assert.doesNotMatch(await status(), /PRIVATE_ANCHOR/)
  const res = await f.controls.manual({ agent })
  assert.equal(res.kind, 'success', res.text)
  const handoff = join(dirname(f.slot), 'activities', 'situations', 'chat-default.json')
  const before = readFileSync(handoff)
  assert.match(await status(), /handoff 完成[\s\S]*待消费交接：有/)
  assert.match(f.controls['pa-status']({ agent, rawInput: 'context' }).text, /最近 handoff 引导/)
  assert.deepEqual(readFileSync(handoff), before)
})

test('first inference after cross-session edits sees the new profile and just-published brief', async t => {
  const f = fixture(t)
  const previous = f.create('prior')
  await f.step(previous, ['user'])
  await f.controls.memory_profile_set({ content: 'OLD_PROFILE' }, { agent: previous })
  const agent = f.create('preloaded')
  await agent.ready
  const stable = f.controls.prefix({ agent })
  assert.doesNotMatch(stable, /OLD_PROFILE|<pa_life kind=/)
  await f.controls.memory_profile_set({ content: 'NEW_PROFILE' }, { agent: previous })
  f.controls.brief = 'FRESH_BRIEF'
  const first = await f.step(agent, ['user'])
  assert.match(first, /NEW_PROFILE/)
  assert.match(first, /FRESH_BRIEF/)
  assert.doesNotMatch(first, /OLD_PROFILE/)
  for (let i = 0; i < 2; i++) {
    assert.doesNotMatch(await f.step(agent, ['user']), /pa_material/)
    assert.equal(f.controls.prefix({ agent }), stable)
  }
  await f.controls.memory_profile_set({ content: 'NEXT_PROFILE' }, { agent: previous })
  const update = await f.step(agent, ['user'])
  assert.match(update, /NEXT_PROFILE/)
  assert.doesNotMatch(update, /FRESH_BRIEF/)
  // A partial compaction drops the brief but retains the last profile update.
  f.history.get('preloaded').splice(0, 3)
  const restored = await f.step(agent, ['user'])
  assert.match(restored, /FRESH_BRIEF/)
  assert.doesNotMatch(restored, /NEXT_PROFILE/)
  await f.controls.memory_profile_set({ content: '' }, { agent })
  assert.match(await f.step(agent, ['user']), /先前同名资料已失效/)
  assert.doesNotMatch(await f.step(agent, ['user']), /pa_material/)
})

test('stable writes finish refresh for every bound agent before returning', async t => {
  const f = fixture(t)
  const agents = [f.create('one'), f.create('two')]
  await Promise.all(agents.map(a => a.ready))
  await f.controls.self_set({ content: 'NEW_SELF' }, { agent: agents[0] })
  for (const agent of agents) assert.match(f.controls.prefix({ agent }), /NEW_SELF/)
})

test('prefix reads coalesce, retry concurrent edits and reject failed refresh', async () => {
  const state = { revision: 0 }
  let calls = 0
  const client = { async call() { return { text: `snapshot-${++calls}` } } }
  const first = refreshPrefix(state, client)
  state.revision++
  await Promise.all([first, refreshPrefix(state, client)])
  assert.equal(calls, 2)
  assert.equal(state.zone.text, 'snapshot-2')
  state.revision++
  await assert.rejects(refreshPrefix(state, { async call() { throw Error('offline') } }), /装配失败/)
  assert.notEqual(state.version, state.revision)
  await refreshPrefix(state, client)
  assert.equal(state.zone.text, 'snapshot-3')
})

test('activity entry, roam and explicit artifact lookup use different scopes', async t => {
  const f = fixture(t)
  const agent = f.create('artifact-scope')
  await agent.ready
  const ws = agent.session.header.cwd
  writeFileSync(join(ws, 'note.md'), 'PRIVATE_CONTENT')
  const enter = rawInput => f.controls['pa-activity']({ agent, rawInput })
  const list = async args => JSON.parse((await f.controls.artifact_list(args, { agent })).json).items
  await f.controls.artifact_record({ path: 'note.md', activity_id: 'focus' }, { agent })
  assert.equal((await enter('enter focus class=autonomous')).kind, 'success')
  assert.doesNotMatch(f.controls.prefix({ agent }), /note\.md/)
  assert.match(await f.step(agent, ['user']), /note\.md/)
  assert.equal((await list({})).length, 1)
  assert.equal((await enter('roam')).kind, 'success')
  assert.doesNotMatch(f.controls.prefix({ agent }), /note\.md|PRIVATE_CONTENT/)
  assert.doesNotMatch(await f.step(agent, ['user']), /note\.md|PRIVATE_CONTENT/)
  assert.deepEqual(await list({}), [])
  assert.equal((await list({ activity_id: 'focus' })).length, 1)
})

for (const count of [0, 48]) test(`main handoff across ${count} heartbeats`, async t => {
  const f = fixture(t)
  const a = f.create('A')
  assert.equal(f.active(), null)
  assert.match(await f.step(a, ['user']), /pa_time/)
  assert.equal(f.active(), 'A')
  for (let i = 0; i < count; ++i) {
    const b = f.create('B' + i)
    const context = await f.step(b, ['schedule'])
    assert.match(context, /pa_time/)
    assert.doesNotMatch(context, /pa_handoff/)
    f.dispose(b)
  }
  f.dispose(a)
  assert.equal(f.active(), 'A')
  assert.deepEqual(f.requests, [])
  assert.deepEqual(f.observed, [])
  const c = f.create('C')
  assert.match(await f.step(c, ['user']), /来自主线的摘要/)
  assert.equal(f.active(), 'C')
  assert.doesNotMatch(await f.step(c, ['user']), /pa_handoff/)
  assert.deepEqual(f.requests, ['summary'])
  assert.ok(!existsSync(f.slot))
})

test('manual slot survives reject, cancellation, schedule, restore and repeated delivery', async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  f.write(f.slot, { namespace: 'advisor', body: 'pending' })
  await f.step(a, ['schedule'])
  await f.step(f.create('X'), ['user'], { reject: true })
  await assert.rejects(f.step(f.create('Y'), ['user'], { signal: AbortSignal.abort() }))
  const b = f.create('B')
  await f.step(b, ['schedule'])
  await f.step(b, ['schedule'])
  await f.step(b, ['user'])
  await f.step(f.create('B', 'resume'), ['user'])
  assert.equal(f.active(), 'A')
  assert.ok(existsSync(f.slot))
  assert.deepEqual(f.requests, [])
  assert.match(await f.step(f.create('C'), ['schedule', 'user']), /pending/)
  assert.ok(!existsSync(f.slot))
  assert.deepEqual(f.requests, [])
})

test('legacy scheduled predecessor must not trigger automated inference', async t => {
  const f = fixture(t)
  await f.step(f.create('old'), ['schedule'])
  f.write(f.state, { active: 'old', sessions: { old: 1 } })
  await f.step(f.create('A'), ['user'])
  assert.equal(f.active(), 'A')
  assert.deepEqual(f.requests, [])
})

test('background activity during settlement does not steal the successor lease', { timeout: 10000 }, async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['schedule', 'user'])
  const started = Promise.withResolvers(), release = Promise.withResolvers()
  f.controls.onSummary = () => { started.resolve(); return release.promise }
  const pending = f.step(f.create('C'), ['user'])
  await started.promise
  try {
    await f.step(a, ['schedule'])
    const b = f.create('B')
    assert.doesNotMatch(await f.step(b, ['schedule']), /pa_handoff/)
    f.dispose(a)
    f.dispose(b)
    assert.equal(f.active(), 'C')
  } finally { release.resolve() }
  assert.match(await pending, /来自主线的摘要/)
  assert.deepEqual(f.requests, ['summary'])
})

test('total timeout releases first step without publishing partial output', { timeout: 10000 }, async t => {
  override(t, 'PA_DSH_HANDOFF_BUDGET_MS', 1200)
  const f = fixture(t)
  await f.step(f.create('A'), ['user'])
  const release = Promise.withResolvers()
  f.controls.onSummary = () => release.promise
  const start = performance.now()
  const result = await f.step(f.create('C'), ['user'])
  assert.ok(performance.now() - start >= 1100)
  assert.match(result, /generation_timeout/)
  assert.doesNotMatch(result, /pa_handoff/)
  assert.deepEqual(f.requests, ['summary'])
  release.resolve()
  await sleep(250)
  assert.ok(!existsSync(f.slot))
  assert.equal(f.active(), 'C')
  assert.match(await f.step(f.create('D'), ['user']), /来自主线的摘要/)
  assert.deepEqual(f.requests, ['summary', 'summary'])
})

test('unavailable previous agent closes handoff with status notice and no LLM call', async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  f.dispose(a)
  f.controls.unavailable = true
  const text = await f.step(f.create('C'), ['user'])
  assert.match(text, /previous_unavailable/)
  assert.doesNotMatch(text, /pa_handoff/)
  assert.deepEqual(f.requests, [])
  assert.equal(f.active(), 'C')
})

test('resuming an older main session restores it as active for the next handoff', async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  assert.equal(f.active(), 'A')
  const b = f.create('B')
  await f.step(b, ['user'])
  assert.equal(f.active(), 'B')
  const aResumed = f.create('A', 'resume')
  await f.step(aResumed, ['user'])
  assert.equal(f.active(), 'A')
  const seenSessionIds = []
  f.controls.onSummary = req => { seenSessionIds.push(req.sessionId) }
  const c = f.create('C')
  await f.step(c, ['user'])
  assert.equal(f.active(), 'C')
  assert.equal(seenSessionIds.at(-1), 'A')
})

test('next-turn delivery in an existing main session preserves its identity', async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  // Simulate the claimed batch at the next turn; no real DSH event loop here.
  await f.step(a, ['schedule'])
  await f.step(f.create('A', 'resume'), ['schedule'])
  assert.equal(f.active(), 'A')
  assert.deepEqual(f.requests, [])
  assert.match(await f.step(f.create('C'), ['user']), /来自主线的摘要/)
  assert.deepEqual(f.requests, ['summary'])
})

test('aborted summary stream leaves the successor active without a fabricated handoff', async t => {
  const f = fixture(t)
  await f.step(f.create('A'), ['user'])
  f.controls.abortSummary = 2
  const context = await f.step(f.create('C'), ['user'])
  assert.match(context, /pa_time/)
  assert.doesNotMatch(context, /pa_handoff/)
  assert.deepEqual(f.requests, ['summary', 'summary'])
  assert.equal(f.active(), 'C')
  assert.ok(!existsSync(f.slot))
  const log = readFileSync(join(dirname(f.state), 'worker.log'), 'utf8')
  assert.match(log, /ABORTED/)
})

test('truncated inline summary retries once with fresh output, not a second extraction', async t => {
  const f = fixture(t)
  await f.step(f.create('A'), ['user'])
  f.controls.abortSummary = 1
  const c = f.create('C')
  assert.match(await f.step(c, ['user']), /来自主线的摘要/)
  assert.doesNotMatch(await f.step(c, ['user']), /pa_handoff/)
  assert.deepEqual(f.requests, ['summary', 'summary'])
  assert.ok(!existsSync(f.slot))
})

for (const mode of ['cancel', 'unrelated', 'short budget']) {
  test(`no truncation retry for ${mode}`, async t => {
    if (mode === 'short budget') {
      const old = process.env.PA_DSH_HANDOFF_BUDGET_MS
      process.env.PA_DSH_HANDOFF_BUDGET_MS = '4000'
      t.after(() => {
        if (old === undefined) delete process.env.PA_DSH_HANDOFF_BUDGET_MS
        else process.env.PA_DSH_HANDOFF_BUDGET_MS = old
      })
    }
    const f = fixture(t)
    const a = f.create('A')
    await f.step(a, ['user'])
    const controller = new AbortController()
    if (mode === 'cancel') f.controls.onSummary = () => controller.abort()
    if (mode === 'unrelated') f.controls.failureMessage = 'cancelled by caller'
    f.controls.abortSummary = 1
    const run = f.step(f.create('C'), ['user'], { signal: controller.signal })
    if (mode === 'cancel') {
      await assert.rejects(run, { name: 'AbortError' })
      assert.deepEqual(f.requests, ['summary'])
    }
    else {
      assert.doesNotMatch(await run, /pa_handoff/)
      assert.deepEqual(f.requests, ['summary'])
    }
  })
}

async function waitFor(check) {
  for (let i = 0; i < 200; i++) {
    if (await check()) return
    await sleep(20)
  }
  assert.fail('timed out waiting for bridge state')
}
function override(t, key, value) {
  const old = process.env[key]
  process.env[key] = String(value)
  t.after(() => { if (old === undefined) delete process.env[key]; else process.env[key] = old })
}
for (const mode of ['success', 'retry', 'disposed']) {
  test(`blocking handoff: ${mode}`, { timeout: 10000 }, async t => {
    override(t, 'PA_DSH_SETTLE_DEADLINE_MS', 25) // retired setting must not unblock
    const f = fixture(t)
    await f.step(f.create('A'), ['user'])
    const release = Promise.withResolvers(), calls = []
    f.controls.onSummary = req => { calls.push(req); return release.promise }
    if (mode === 'retry') f.controls.abortSummary = 1
    const c = f.create('C')
    let returned = false
    const first = f.step(c, ['user']).finally(() => { returned = true })
    await waitFor(() => calls.length > 0)
    await sleep(100)
    assert.equal(returned, false)
    if (mode === 'disposed') f.dispose(c)
    release.resolve()
    const text = await first
    if (mode === 'disposed') assert.doesNotMatch(text, /来自主线的摘要/)
    else assert.match(text, /来自主线的摘要/)
    assert.equal(calls.length, mode === 'retry' ? 2 : 1)
    for (const req of calls) {
      assert.equal(req.provider, 'fake')
      assert.equal(req.model, 'offline')
    }
    assert.match(readFileSync(join(dirname(f.state), 'worker.log'), 'utf8'), /timeout_ms=180000/)
    assert.doesNotMatch(await f.step(c, ['user']), /pa_handoff/)
    assert.ok(!existsSync(f.slot))
  })
}

test('missing terminal event never accepts even valid summary JSON', async t => {
  const f = fixture(t)
  await f.step(f.create('A'), ['user'])
  f.controls.eof = true
  assert.doesNotMatch(await f.step(f.create('C'), ['user']), /pa_handoff/)
  assert.deepEqual(f.requests, ['summary', 'summary'])
  assert.match(readFileSync(join(dirname(f.state), 'worker.log'), 'utf8'), /code=MISSING_FINISH/)
})

for (const manual of [false, true]) test(`handoff preserves diagnostics without provider text: manual=${manual}`, async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  f.controls.onSummary = () => {
    throw Object.assign(new Error('PRIVATE_PROVIDER_BODY'), {
      name: 'ProviderError', code: 'UPSTREAM_FAILURE', statusCode: 503, cause: { code: 'ECONNRESET' },
    })
  }
  let text
  if (manual) {
    const result = await f.controls.manual({ agent: a })
    assert.equal(result.kind, 'error')
    text = result.text
  } else {
    text = await f.step(f.create('B'), ['user'])
    assert.match(text, /summary_failed/)
  }
  const log = readFileSync(join(dirname(f.state), 'worker.log'), 'utf8')
  for (const output of [text, log]) {
    assert.match(output, /name=ProviderError code=UPSTREAM_FAILURE cause=ECONNRESET status=503/)
    assert.doesNotMatch(output, /PRIVATE_PROVIDER_BODY/)
  }
  assert.equal(f.requests.filter(r => r === 'summary').length, 1)
  assert.ok(!existsSync(f.slot))
})

test('Python parsing failure survives the return trip', async t => {
  const f = fixture(t)
  await f.step(f.create('A'), ['user'])
  f.controls.badJson = true
  const text = await f.step(f.create('B'), ['user'])
  assert.match(text, /summary_failed name=JSONDecodeError/)
  assert.doesNotMatch(text, /PRIVATE_INVALID_JSON/)
})

test('manual handoff rejects missing finish without retry', async t => {
  const f = fixture(t), agent = f.create('A')
  await f.step(agent, ['user'])
  f.controls.eof = true
  const result = await f.controls.manual({ agent })
  assert.equal(result.kind, 'error')
  assert.match(result.text, /MISSING_FINISH/)
  assert.deepEqual(f.requests, ['summary'])
  assert.ok(!existsSync(f.slot))
})

test('resuming a previously created blank session claims handoff and becomes active predecessor', async t => {
  const f = fixture(t)
  const a = f.create('A')
  await f.step(a, ['user'])
  assert.equal(f.active(), 'A')
  f.write(f.slot, { namespace: 'advisor', body: 'MANUAL_FROM_A' })

  // A blank session created earlier and resumed later without any prior messages
  // must enter the main handoff chain on its first user turn.
  const blankResumed = f.create('B', 'resume')
  const bCtx = await f.step(blankResumed, ['user'])
  assert.match(bCtx, /MANUAL_FROM_A/)
  assert.ok(!existsSync(f.slot))
  assert.equal(f.active(), 'B')

  // The next new session must inherit from B, not from A.
  const seenSessionIds = []
  f.controls.onSummary = req => { seenSessionIds.push(req.sessionId) }
  const c = f.create('C')
  const cCtx = await f.step(c, ['user'])
  assert.match(cCtx, /来自主线的摘要/)
  assert.equal(f.active(), 'C')
  assert.equal(seenSessionIds.at(-1), 'B')
})

test('resuming an evicted non-blank session does not steal active or consume handoff', async t => {
  const f = fixture(t)
  const old = f.create('OLD')
  await f.step(old, ['user'])
  const a = f.create('A')
  await f.step(a, ['user'])
  assert.equal(f.active(), 'A')

  // Simulate OLD being evicted from dsh-sessions.json while retaining its dialogue history.
  const state = JSON.parse(readFileSync(f.state, 'utf8'))
  delete state.sessions.OLD
  f.write(f.state, state)
  f.write(f.slot, { namespace: 'advisor', body: 'PENDING_FOR_NEXT_NEW' })

  const oldResumed = f.create('OLD', 'resume')
  const oldCtx = await f.step(oldResumed, ['user'])
  assert.doesNotMatch(oldCtx, /PENDING_FOR_NEXT_NEW/)
  assert.equal(f.active(), 'A')
  assert.ok(existsSync(f.slot))
})
