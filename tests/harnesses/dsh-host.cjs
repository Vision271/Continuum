// Invoked by dsh-host.ps1 inside Electron's Node runtime. No Web UI, real
// providers, shell tools, or Desktop profile. Only controller and LLM are local fixtures.
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict')
const { randomUUID } = require('node:crypto')
const root = process.env.DSH_HOME, ws = path.resolve('fixture')
assert.equal(root, path.resolve('home'))
assert.equal(process.env.DSH_PROFILE, 'routing-test')
const load = name => require(require.resolve('@deepseek-ai/' + name, { paths: [process.env.DSH_INSTALL_DIR] }))
const { Context } = load('cordis'), ctx = new Context()
const { createUserMessage } = load('dsh-llm')
const bridge = require(process.env.ROUTING_BRIDGE)
const model = { provider: 'fixture', id: 'fixture', name: 'Local', reasoning: { efforts: [{ id: 'low', name: 'Low' }] }, inputModalities: ['text'], context: { contextWindow: 32000 } }
const handles = new Map(), requests = [], errors = []
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const json = file => JSON.parse(fs.readFileSync(file, 'utf8'))
const write = (file, obj) => fs.writeFileSync(file, JSON.stringify(obj))
const active = () => json(path.join(ws, 'pa/runtime/dsh-sessions.json')).active
const ids = path.resolve('test-ids.json')
// Replay only the installed client's transition, not a mounted renderer or OS toast.
// Deliberately opt-in: a new client build may change the method boundary.
function probeUnread(id, states) {
  const dir = path.dirname(require.resolve('@deepseek-ai/dsh-client-ui-session/package.json',
    { paths: [process.env.DSH_INSTALL_DIR] }))
  const client = fs.readFileSync(path.join(dir, 'lib/client.js'), 'utf8')
  const method = client.match(/\bobserveRunning\([^()]*\)\{[^{}]*\}(?=reconcileStatus\()/)?.[0]
  assert.ok(method, 'Review installed client observeRunning before replay')
  const observeRunning = require('node:vm').runInNewContext(`({${method}}).observeRunning`)
  assert.deepEqual(states, [true, false])
  for (const main of [false, true]) {
    const ui = { running: new Map(), completionUnread: new Set(), isMain: () => main,
      sessions: { list: { getSnapshot: () => ({ phase: 'ready' }) } }, publishStatus() {} }
    for (const running of states) observeRunning.call(ui, id, running)
    assert.equal(ui.completionUnread.has(id), !main)
    observeRunning.call(ui, id, true)
    assert.equal(ui.completionUnread.has(id), false)
  }
  console.log('PASS empty scheduled response: client replay unread outside main only')
}
const states = [], created = []
const probe = process.env.ROUTING_UNREAD === '1'
let gate, delayed
async function until(condition) {
  for (let i = 0; i < 150; ++i) { if (await condition()) return; await sleep(80) }
  throw Error('event not observed before deadline')
}
async function *stream(opts) {
  const sample = opts.messages[0]?.content?.[0]?.text
  if (sample?.startsWith('FIXTURE_TICK:')) {
    assert.equal(opts.sessionId, undefined)
    requests.push('tick')
    const action = sample.split(':')[1]
    const text = action === 'invalid' ? '{' : JSON.stringify({ action: action === 'skip' ? 'skip' : 'share', item: 'local-1' })
    yield { type: 'text-delta', index: 0, text }
    yield { type: 'finish', reason: action === 'aborted' ? { kind: 'aborted', failure: { message: 'fixture', code: 'ABORTED' } } : { kind: 'stop' } }
    return
  }
  const inSessionHandoff = opts.messages.some(m => m?.source?.kind === 'pa-handoff')
  const auto = opts.purpose === 'compaction' || inSessionHandoff
  const prompt = JSON.stringify(opts.messages)
  const summary = inSessionHandoff || (auto && prompt.includes('summary') && prompt.includes('title'))
  requests.push(auto ? (summary ? 'summary' : 'extract') : 'turn')
  if (delayed && summary && ++delayed.attempts === 1) {
    await sleep(300)
    yield { type: 'finish', reason: { kind: 'aborted', failure: { code: 'ABORTED',
      message: 'OpenAI Responses stream ended before a terminal response event' } } }
    return
  }
  if (delayed && !auto) {
    delayed.inputs.push(prompt)
    if (delayed.inputs.length === 1) {
      yield { type: 'tool-call-delta', index: 0, id: 'clock', name: 'memory_profile_get', argumentsDelta: '{}' }
      yield { type: 'finish', reason: { kind: 'tool-calls' } }
      return
    }
  }
  if (!auto && gate) {
    const hold = gate; gate = null
    hold.started.resolve(); await hold.done.promise
  }
  const text = !auto ? 'local reply' : JSON.stringify(summary
    ? { summary: 'OFFLINE_MAIN_HANDOFF', title: 'Test' } : { entries: [], daily_note: 'test' })
  if (probe && process.env.ROUTING_PHASE === 'create' && requests.length === 2) {
    states.push([...handles.values()][1].agent.status === 'running')
  } else yield { type: 'text-delta', index: 0, text }
  yield { type: 'finish', reason: { kind: 'stop' } }
}
async function agent(id = `session-${randomUUID()}`, resume = false) {
  const options = {
    agentOptions: { provider: model.provider, model: model.id },
    setup: async scoped => { await scoped.plugin(bridge, {}).await() },
  }
  const h = resume ? await ctx.agents.resume({ ...options, resumeSessionId: id })
    : await ctx.agents.create({ ...options, sessionId: id, meta: { cwd: ws } })
  handles.set(id, h)
  return h.agent
}
async function setup() {
  const config = {
    'storage-json': { root: path.join(root, 'storages') }, 'storage-domain': { backend: 'json' },
    'session-persistence-jsonl': { root: path.join(root, 'sessions') }, 'working-directory': { defaultDirectory: ws },
  }
  for (const name of ['storage', 'storage-json', 'storage-domain', 'session-projection', 'session-store',
    'session-persistence-jsonl', 'session-data-persisted', 'session-query', 'llm', 'system-prompt', 'tools', 'tool-registry-native',
    'commands', 'fs-local', 'working-directory', 'agent', 'agent-loop']) {
    const pkg = load('dsh-' + name)
    await ctx.plugin(pkg.default || pkg, config[name] || {}).await()
  }
  ctx.llm.registerAdapter([model.provider], {
    providerInfo: id => ({ id, name: 'Local' }), providerRetryPolicy: () => undefined,
    resolveModel: () => model, listModels: () => [model], prepareCall: () => ({ model, stream }),
  })
  ctx.on('agent/created', ({ agent }) => { created.push(agent.session.id) })
  ctx.on('agent/error', e => errors.push(String(e.error)))
  ctx.provide('sessionController', {
    create: async ({ sessionId, cwd }) => { assert.equal(cwd, ws); await agent(sessionId) },
    resolveAgent: async id => handles.has(id) ? { agent: handles.get(id).agent } : { error: Error('unknown test agent') },
  })
  await ctx.plugin(load('dsh-schedule').default, {}).await()
}
async function observe(a) {
  const o = await ctx.sessionQuery.observeSession(a.session.id, { projectionMode: 'none' })
  try { return Array.from(o.events) } finally { o[Symbol.dispose]() }
}
async function say(a, text) {
  a.followup(createUserMessage({ content: [{ type: 'text', text }], source: { kind: 'user' } }))
  await a.whenIdle(); await ctx.sessions.flush(a.session)
}
async function task(target) {
  await ctx.schedule.create({ timing: { kind: 'after', after_seconds: 2 }, title: 'Routing fixture', prompt: 'LOCAL_ONLY', target })
}
async function createPhase() {
  for (const dir of ['runtime', 'memory/advisor']) fs.mkdirSync(path.join(ws, 'pa', dir), { recursive: true })
  write(path.join(ws, 'pa/runtime/host.json'), { harness: 'dsh' })
  write(path.join(ws, 'pa/profile.json'), { memory_enabled: true, memory_namespace: 'advisor', recall_enabled: false,
    timezone: '+08:00', extract: { enabled: true, provider: 'harness', min_turns: 1 }, handoff: { auto: true } })
  const a = await agent(); await say(a, 'main')
  assert.equal(active(), a.session.id)
  await task({ kind: 'new', create: { cwd: ws } })
  await until(() => handles.size === 2)
  const b = [...handles.values()][1].agent
  await until(async () => (await observe(b)).some(e => e.type === 'turn/end'))
  await b.whenIdle(); await ctx.sessions.flush(b.session)
  const messages = (await observe(b)).filter(e => e.type === 'user/message')
  assert.equal(messages[0].data.source.kind, 'schedule')
  assert.match(JSON.stringify(messages), /pa_time/)
  assert.doesNotMatch(JSON.stringify(messages), /pa_handoff/)
  assert.deepEqual(requests, ['turn', 'turn'])
  assert.equal(active(), a.session.id)
  if (probe) probeUnread(b.session.id, [...states, b.status === 'running'])
  if (process.env.ROUTING_QUIET === '1') await quietProbe(a)
  if (process.env.ROUTING_MEMORY_FOREGROUND) {
    const before = [active(), a.session.seq, created.length, requests.length]
    await require(process.env.ROUTING_MEMORY_FOREGROUND)({ load, Context, model, bridge, createUserMessage })
    assert.deepEqual([active(), a.session.seq, created.length, requests.length], before)
  }
  if (process.env.ROUTING_MEMORY_GOAL) {
    const before = [active(), a.session.seq, created.length, requests.length]
    await require(process.env.ROUTING_MEMORY_GOAL)({ load, Context, model, bridge, createUserMessage })
    assert.deepEqual([active(), a.session.seq, created.length, requests.length], before)
  }
  if (process.env.ROUTING_IN_SESSION_HANDOFF) {
    const before = [active(), a.session.seq, created.length, requests.length]
    await require(process.env.ROUTING_IN_SESSION_HANDOFF)({ load, Context, model, bridge, createUserMessage })
    assert.deepEqual([active(), a.session.seq, created.length, requests.length], before)
  }
  write(ids, { a: a.session.id, b: b.session.id })
  console.log('PASS scheduled creation, time injection, zero automatic inference')
}
// Test-only host tick. No schedule target, agent creation or implicit PA context.
async function quietProbe(a) {
  const sid = a.session.id
  const before = [...handles.keys()]
  assert.deepEqual(created, before)
  const seq = async () => (await observe(a)).at(-1).seq
  const baseline = await seq()
  const calls = requests.length
  async function tick(sample) {
    const response = ctx.llm.stream({ provider: model.provider, model: model.id,
      messages: [{ role: 'user', content: [{ type: 'text', text: `FIXTURE_TICK:${sample}` }] }],
      signal: AbortSignal.timeout(3000) })
    let text = '', finished = false
    for await (const chunk of response) {
      if (chunk.type === 'text-delta') text += chunk.text
      if (chunk.type === 'finish') finished = chunk.reason.kind === 'stop'
    }
    if (!finished) return
    let decision
    try { decision = JSON.parse(text) } catch { return }
    if (decision?.action !== 'share' || decision.item !== 'local-1') return
    // Select a known local item; no model-supplied destination or raw instructions.
    a.inject(createUserMessage({ source: { kind: 'pa-context' },
      content: [{ type: 'text', text: 'FIXTURE_SELECTED_NOTE' }] }))
  }
  // Simulate one bounded batch of host events, not a persistent timer.
  for (const sample of ['skip', 'invalid', 'aborted']) await tick(sample)
  assert.equal(await seq(), baseline)
  assert.equal(a.status, 'idle')
  await tick('share')
  await a.whenIdle(); await ctx.sessions.flush(a.session)
  assert.equal(a.status, 'idle')
  assert.deepEqual(requests.slice(calls), Array(4).fill('tick'))
  const pending = (await observe(a)).filter(e => e.seq > baseline)
  assert.ok(pending.some(e => e.type === 'agent/inbox/spliced' && e.data.target === 'next-step'))
  assert.ok(!pending.some(e => e.type === 'turn/start'))
  await say(a, 'human return')
  const notes = (await observe(a)).filter(e => e.type === 'user/message' && JSON.stringify(e.data).includes('FIXTURE_SELECTED_NOTE'))
  assert.equal(notes.length, 1); assert.equal(notes[0].data.source.kind, 'pa-context')
  a.followup(createUserMessage({ source: { kind: 'pa-context' }, content: [{ type: 'text', text: 'explicit wake control' }] }))
  await a.whenIdle(); await ctx.sessions.flush(a.session)
  assert.deepEqual(requests.slice(calls + 4), ['turn', 'turn'])
  assert.deepEqual(created, before)
  assert.deepEqual([...handles.keys()], before); assert.equal(active(), sid)
  console.log('PASS host-only ticks, quiet skip/invalid/abort, inject deferred, followup wakes')
}
async function resumePhase() {
  const saved = json(ids)
  const b = await agent(saved.b, true); await say(b, 'follow up after restart')
  assert.equal(active(), saved.a)
  const a = await agent(saved.a, true)
  const hold = gate = { started: Promise.withResolvers(), done: Promise.withResolvers() }
  const pending = say(a, 'busy')
  await hold.started.promise
  try {
    await task({ kind: 'session', sessionId: saved.a })
    await until(() => a.inbox.nextTurn.some(m => m.source.kind === 'schedule'))
    assert.equal(a.status, 'running'); assert.deepEqual(requests, ['turn', 'turn'])
  } finally { hold.done.resolve() }
  await pending; await a.whenIdle(); await ctx.sessions.flush(a.session)
  const events = await observe(a)
  const targets = events.filter(e => e.type === 'agent/inbox/spliced' && e.data.inserted?.some(m => m.source.kind === 'schedule'))
  assert.deepEqual(targets.map(e => e.data.target), ['next-step', 'next-turn'])
  const notices = events.filter(e => e.type === 'user/message' && e.data.source.kind === 'schedule')
  assert.equal(notices.length, 2)
  assert.ok(events.some(e => e.type === 'turn/start' && e.seq > notices[0].seq && e.seq < notices[1].seq))
  assert.equal(active(), saved.a)
  assert.deepEqual(requests, ['turn', 'turn', 'turn', 'turn'])
  const c = await agent(); await say(c, 'successor')
  assert.equal(active(), c.session.id)
  assert.deepEqual(requests.slice(4), ['summary', 'turn'])
  assert.match(JSON.stringify((await observe(c)).filter(e => e.type === 'user/message')), /OFFLINE_MAIN_HANDOFF/)
  const workerLog = () => fs.readFileSync(path.join(ws, 'pa/runtime/worker.log'), 'utf8')
  assert.ok(workerLog().includes(`event=injected from=${saved.a} to=${c.session.id}`))
  const mark = requests.length
  delayed = { attempts: 0, inputs: [] }
  process.env.PA_DSH_SETTLE_DEADLINE_MS = '150'
  const d = await agent(); await say(d, 'delayed test')
  assert.equal(delayed.inputs.length, 2)
  assert.match(delayed.inputs[0], /OFFLINE_MAIN_HANDOFF/)
  assert.match(delayed.inputs[1], /OFFLINE_MAIN_HANDOFF/)
  assert.deepEqual(requests.slice(mark), ['summary', 'summary', 'turn', 'turn'])
  const receipts = (await observe(d)).filter(e => e.type === 'user/message' && JSON.stringify(e.data).includes('OFFLINE_MAIN_HANDOFF'))
  assert.equal(receipts.length, 1)
  assert.ok(workerLog().includes(`event=injected from=${c.session.id} to=${d.session.id}`))
  delayed = null
  console.log('PASS blocking first step, stream truncation, one retry, committed handoff before inference')
  console.log('PASS restart, change notice vs delivery, busy queue, main handoff')
}
async function main() {
  await setup()
  try {
    await (process.env.ROUTING_PHASE === 'create' ? createPhase() : resumePhase())
    await until(async () => (await ctx.schedule.list({ active: true })).total === 0)
    assert.deepEqual(errors, [])
  } finally { for (const h of handles.values()) await h.dispose() }
}
setTimeout(() => { console.error('isolated test deadline'); process.exit(2) }, 35000).unref()
main().then(() => process.exit(0), e => { console.error(e); process.exit(1) })
