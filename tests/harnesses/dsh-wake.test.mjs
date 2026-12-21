// Offline only: real bridge + Python sidecar, fake DSH services and model.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, readFileSync, rmSync } from 'node:fs'
import { workRoot } from '../workspace.cjs'
import { join, dirname } from 'node:path'
import { randomUUID } from 'node:crypto'
import { setTimeout as sleep } from 'node:timers/promises'
import { apply } from '../../src/pa/harnesses/dsh/bundle/index.js'

function fixture(t, { withModel = true, failCreate = false } = {}) {
  const ws = mkdtempSync(join(workRoot(), 'continuum-wake-'))
  const runtime = join(ws, 'pa', 'runtime')
  const write = (path, value) => writeFileSync(path, JSON.stringify(value))
  mkdirSync(runtime, { recursive: true })
  mkdirSync(join(ws, 'pa', 'situation'), { recursive: true })
  mkdirSync(join(ws, 'pa', 'memory', 'advisor', 'profiles'), { recursive: true })
  write(join(runtime, 'host.json'), { harness: 'dsh' })
  write(join(ws, 'pa', 'profile.json'), {
    memory_enabled: true, memory_namespace: 'advisor', recall_enabled: false, timezone: '+08:00',
    handoff: { auto: true },
  })
  writeFileSync(join(ws, 'pa', 'situation', 'chat.md'), 'CHAT_STYLE_ONLY_MARKER')
  writeFileSync(join(ws, 'pa', 'memory', 'advisor', 'profiles', 'default.md'), 'DEFAULT_PROFILE_ONLY_MARKER')

  const hooks = {}
  const tools = new Map()
  const createdWakeAgents = []
  const followups = []
  let llmCalls = 0
  let personaSection = null
  const noop = () => {}

  const makeAgent = (id, modelSel = withModel ? { provider: 'fake', model: 'offline' } : null) => {
    let curModel = modelSel
    const history = []
    const agent = {
      id,
      status: 'idle',
      inbox: { nextTurn: [], nextStep: [] },
      model: {
        current: () => curModel,
        async select(sel) { curModel = sel },
      },
      async followup(msg) {
        followups.push({ sid: id, msg })
        history.push({ role: 'user', content: msg.content, source: msg.source })
        history.push({ role: 'assistant', content: [{ type: 'text', text: 'ok' }] })
      },
      async runMaintenance(task) {
        const controller = new AbortController()
        return task(controller.signal)
      },
      session: {
        id,
        header: { cwd: ws },
        deriveMessages: () => [...history],
        requestHeader: () => ({ config: curModel ? { ...curModel } : {}, tools: [] }),
        toolHistory: () => ({ entries: [] }),
      },
    }
    return agent
  }

  const services = {
    agentDefaultModel: { current: () => (withModel ? { provider: 'fake', model: 'offline' } : null) },
    llm: {
      async *stream() {
        llmCalls += 1
        yield {
          type: 'text',
          text: JSON.stringify({ title: 'Rollover', summary: 'ROLLOVER_SUMMARY_MARKER', brief: 'rollover brief' }),
        }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    },
  }

  apply({
    on: (event, fn) => { hooks[event] = fn },
    get: k => services[k],
    effect: fn => fn(),
    systemPrompt: {
      section(def) {
        if (def.name === 'deployment:persona-prefix') personaSection = def
      },
      suppressRuntimeContext: noop,
      getSectionOrder: () => 0,
    },
    tools: {
      register(def) {
        tools.set(def.name, def)
        return () => { tools.delete(def.name) }
      },
      restrict: () => noop,
    },
    commands: { register: noop },
    agents: {
      async create({ sessionId }) {
        if (failCreate) {
          throw new Error('simulated transient create failure')
        }
        const agent = makeAgent(sessionId)
        createdWakeAgents.push(agent)
        await hooks['agent/created']({ agent, source: 'startup' })
        return { agent, session: agent.session }
      },
    },
  })

  t.after(async () => {
    hooks.dispose()
    await sleep(60)
    if (dirname(ws) === workRoot() && ws.startsWith(join(workRoot(), 'continuum-wake-'))) {
      rmSync(ws, { recursive: true, force: true, maxRetries: 4, retryDelay: 100 })
    }
  })

  const createForeground = async (id = 'session-fg-1') => {
    const agent = makeAgent(id)
    await hooks['agent/created']({ agent, source: 'startup' })
    return agent
  }

  const triggerUserTurn = async (agent) => {
    const msg = {
      role: 'user',
      id: randomUUID(),
      source: { kind: 'user' },
      content: [{ type: 'text', text: 'hello' }],
    }
    const result = await hooks['agent/pre-step'](
      { agent, messages: [msg], step: 1, modelSelection: { provider: 'fake', model: 'offline' } },
      async () => ({ kind: 'enter', messages: [msg] }),
    )
    return result.messages.find(m => m.source?.kind === 'pa-context')?.content[0].text || ''
  }

  return {
    ws,
    runtime,
    hooks,
    tools,
    createdWakeAgents,
    followups,
    getLlmCalls: () => llmCalls,
    getPrompt: agent => personaSection.text({ agent }),
    createForeground,
    triggerUserTurn,
  }
}

async function waitFor(fn, timeoutMs = 4000) {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    if (await fn()) return
    await sleep(25)
  }
  throw new Error('timed out waiting for condition')
}

test('wake session does not hijack boundAgent maintenance tools or leak chat prompt', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-main')
  await fx.triggerUserTurn(fg)
  assert.equal(fx.tools.has('memory_snapshot'), true)

  const createTool = fx.tools.get('pa_schedule_create')
  const created = JSON.parse((await createTool.execute({ kind: 'once', when: '+1s', note: 'check wake' }, { agent: fg })).json)
  assert.equal(created.schedule.status, 'active')
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wakeAgent = fx.createdWakeAgents[0]
  assert.ok(wakeAgent)
  const wakePrompt = fx.getPrompt(wakeAgent)
  assert.doesNotMatch(wakePrompt, /CHAT_STYLE_ONLY_MARKER/)
  assert.doesNotMatch(wakePrompt, /DEFAULT_PROFILE_ONLY_MARKER/)

  // End wake with brief only — no LLM handoff should run
  const yieldTool = fx.tools.get('wake_yield')
  const yieldRes = JSON.parse((await yieldTool.execute({ target: 'end', brief: 'finished quiet check' }, { agent: wakeAgent })).json)
  assert.equal(yieldRes.ok, true)
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await sleep(150)

  assert.equal(fx.getLlmCalls(), 0)
  const recentPath = join(fx.runtime, 'recent_activity.json')
  assert.equal(existsSync(recentPath), true)
  const recent = JSON.parse(readFileSync(recentPath, 'utf8'))
  assert.equal(recent.items[0].brief, 'finished quiet check')

  // Disposing the wake session must not revoke foreground boundAgent maintenance tools
  fx.hooks['agent/disposed']({ agent: wakeAgent })
  assert.equal(fx.tools.has('memory_snapshot'), true)
})

test('nullable optional schedule fields preserve cron and defaults', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const agent = await fx.createForeground('session-cron')
  const create = fx.tools.get('pa_schedule_create')
  const args = { kind: 'recurring', when: '0 9 * * *', interval_minutes: null,
    target_activity_id: null, note: null, max_rounds: null, force_new_session: false }
  const { schedule } = JSON.parse((await create.execute(args, { agent })).json)
  assert.equal(schedule.when, args.when)
  assert.equal(schedule.interval_minutes, null)
  assert.equal(schedule.note, '')
  assert.equal(schedule.force_new_session, false)
})

test('pollDueSchedules defers claiming once schedule when no model is available', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t, { withModel: false })
  const fg = await fx.createForeground('session-fg-nomodel')
  const createTool = fx.tools.get('pa_schedule_create')
  await createTool.execute({ kind: 'once', when: '+1s', note: 'must not be swallowed' }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await sleep(150)

  const listTool = fx.tools.get('pa_schedule_list')
  const listed = JSON.parse((await listTool.execute({}, { agent: fg })).json)
  assert.equal(listed.schedules.length, 1)
  assert.equal(listed.schedules[0].status, 'active')
  assert.equal(fx.createdWakeAgents.length, 0)
})

test('router rollover only triggers at >=200K tokens and preserves inlineHandoff', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-rollover')
  const createTool = fx.tools.get('pa_schedule_create')
  await createTool.execute({ kind: 'once', when: '+1s', note: 'router rollover test' }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wake1 = fx.createdWakeAgents[0]
  // Below 200K: should continue in same session without handoff rollover
  fx.hooks['session/event'](wake1.session, { type: 'tool/call', data: {} })
  fx.hooks['session/event'](wake1.session, { type: 'step/end', data: { usage: { totalTokens: 150000 } } })
  fx.hooks['session/event'](wake1.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.followups.length >= 2)
  assert.equal(fx.createdWakeAgents.length, 1)
  assert.equal(fx.getLlmCalls(), 0)

  // At 200K: should rollover into a new router session carrying inlineHandoff
  fx.hooks['session/event'](wake1.session, { type: 'step/end', data: { usage: { totalTokens: 200000 } } })
  fx.hooks['session/event'](wake1.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.createdWakeAgents.length >= 2 && fx.followups.length >= 3)
  assert.equal(fx.getLlmCalls(), 1)
  const rolloverMsg = fx.followups[2].msg.content[0].text
  assert.match(rolloverMsg, /ROLLOVER_SUMMARY_MARKER/)
})

test('continuity: active autonomous wake_yield(end) consolidates handoff', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-yield-end')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-reading',
    title: 'Reading',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-reading',
    note: 'continue reading',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wakeAgent = fx.createdWakeAgents[0]
  await fx.tools.get('wake_yield').execute({ target: 'end', brief: 'read chapter 1' }, { agent: wakeAgent })
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await sleep(250)

  assert.equal(fx.getLlmCalls(), 1, 'expected one handoff consolidation for active activity on wake_yield(end)')
})

test('continuity: ended autonomous wake_yield(end) skips handoff and records brief', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-yield-ended')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-done',
    title: 'Finished Task',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-done',
    note: 'wrap up',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wakeAgent = fx.createdWakeAgents[0]
  await fx.tools.get('activity_update').execute({ activity_id: 'act-done', status: 'ended' }, { agent: wakeAgent })
  await fx.tools.get('wake_yield').execute({ target: 'end', brief: 'completely finished act-done' }, { agent: wakeAgent })
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await sleep(250)

  assert.equal(fx.getLlmCalls(), 0, 'ended activity must skip handoff consolidation')
  const recent = JSON.parse(readFileSync(join(fx.runtime, 'recent_activity.json'), 'utf8'))
  assert.equal(recent.items[0].brief, 'completely finished act-done')
})

test('continuity: budget_exhausted on active autonomous activity consolidates handoff', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-budget')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-budget',
    title: 'Budget Test',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-budget',
    max_rounds: 1,
    note: 'single round budget',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wakeAgent = fx.createdWakeAgents[0]
  fx.hooks['session/event'](wakeAgent.session, { type: 'tool/call', data: {} })
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await sleep(250)

  assert.equal(fx.getLlmCalls(), 1, 'expected one handoff consolidation on budget_exhausted exit')
})

test('continuity: empty_circuit_breaker on active autonomous activity consolidates handoff', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-empty')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-empty',
    title: 'Empty Circuit Breaker',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-empty',
    max_rounds: 5,
    note: 'idle rounds',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wakeAgent = fx.createdWakeAgents[0]
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.followups.length >= 2)
  fx.hooks['session/event'](wakeAgent.session, { type: 'turn/end', data: {} })
  await sleep(250)

  assert.equal(fx.getLlmCalls(), 1, 'expected one handoff consolidation on empty_circuit_breaker exit')
})

test('schedule reliability: wake startup exception retries instead of silently completing once schedule', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t, { failCreate: true })
  const fg = await fx.createForeground('session-fg-fail-create')
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    note: 'should retry or report failure',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await sleep(250)

  const listed = JSON.parse((await fx.tools.get('pa_schedule_list').execute({}, { agent: fg })).json)
  assert.equal(listed.schedules.length, 1)
  assert.equal(listed.schedules[0].status, 'active')
  assert.equal(listed.schedules[0].retry_count, 1)
  assert.match(listed.schedules[0].last_error, /simulated transient create failure/)
})

test('router yield(activity) reuses under-200K autonomous session and carries long thought note', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-reuse')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-reuse',
    title: 'Reusable Activity',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-reuse',
    note: 'first directed wake',
  }, { agent: fg })
  await sleep(1100)

  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const actAgent = fx.createdWakeAgents[0]
  fx.hooks['session/event'](actAgent.session, { type: 'step/end', data: { usage: { totalTokens: 12000 } } })
  // Yield to router (ephemeral router session created)
  await fx.tools.get('wake_yield').execute({ target: 'router', note: 'step back to think' }, { agent: actAgent })
  fx.hooks['session/event'](actAgent.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.createdWakeAgents.length >= 2 && fx.followups.length >= 2)

  const routerAgent = fx.createdWakeAgents[1]
  const longThought = 'ROUTER_THOUGHT_START ' + '我刚才查看了一圈近况，觉得还是先回到这个活动继续把细节补齐。'.repeat(10) + ' ROUTER_THOUGHT_END'
  await fx.tools.get('wake_yield').execute({
    target: 'activity',
    activity_id: 'act-reuse',
    note: longThought,
  }, { agent: routerAgent })
  fx.hooks['session/event'](routerAgent.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.followups.length >= 3)

  // Should reuse the existing actAgent instead of creating a 3rd wake agent
  assert.equal(fx.createdWakeAgents.length, 2)
  assert.equal(fx.followups[2].sid, actAgent.id)
  const freshText = fx.followups[0].msg.content[0].text
  assert.match(freshText, /<pa_situation class="autonomous" part="identity">/)
  assert.match(freshText, /activity_id: act-reuse/)
  assert.match(freshText, /title: Reusable Activity/)
  assert.match(freshText, /entry: fresh/)
  const routerText = fx.followups[1].msg.content[0].text
  assert.match(routerText, /<pa_situation class="router" part="identity">/)
  assert.doesNotMatch(routerText, /activity_id: act-reuse/)
  const resumedText = fx.followups[2].msg.content[0].text
  assert.match(resumedText, /reused="true"/)
  assert.match(resumedText, /<pa_situation class="autonomous" part="identity">/)
  assert.match(resumedText, /activity_id: act-reuse/)
  assert.match(resumedText, /title: Reusable Activity/)
  assert.match(resumedText, /entry: reused/)
  assert.match(resumedText, /ROUTER_THOUGHT_START/)
  assert.match(resumedText, /ROUTER_THOUGHT_END/)
})

test('failed schedules surface in global situation schedule_alerts and pa_schedule_list(status=failed)', async (t) => {
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-alerts')
  writeFileSync(join(fx.runtime, 'schedules.json'), JSON.stringify({
    version: 1,
    schedules: [{
      id: 'sch-dead1',
      kind: 'once',
      status: 'failed',
      target_activity_id: 'act-missing',
      note: 'morning check',
      retry_count: 3,
      last_error: 'simulated fatal startup error',
      created_at: new Date().toISOString(),
      updated_at: new Date().toISOString(),
    }],
  }))

  const listed = JSON.parse((await fx.tools.get('pa_schedule_list').execute({ status: 'failed' }, { agent: fg })).json)
  assert.equal(listed.schedules.length, 1)
  assert.equal(listed.schedules[0].id, 'sch-dead1')

  assert.doesNotMatch(fx.getPrompt(fg), /schedule_alerts/)
  const prompt = await fx.triggerUserTurn(fg)
  assert.match(prompt, /<pa_situation class="global" part="schedule_alerts">/)
  assert.match(prompt, /sch-dead1/)
  assert.match(prompt, /simulated fatal startup error/)
})

test('schedule force_new_session starts a fresh session and consumes handoff instead of reusing', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-forcenew')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-forcenew',
    title: 'Force New Session Test',
    status: 'active',
  }, { agent: fg })
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-forcenew',
    note: 'first run',
  }, { agent: fg })
  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.followups.length >= 1)

  const wake1 = fx.createdWakeAgents[0]
  await fx.tools.get('wake_yield').execute({ target: 'end', brief: 'first run done' }, { agent: wake1 })
  fx.hooks['session/event'](wake1.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.getLlmCalls() === 1)
  await sleep(150)

  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-forcenew',
    force_new_session: true,
    note: 'verify handoff without reuse',
  }, { agent: fg })
  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.createdWakeAgents.length >= 2 && fx.followups.length >= 2)

  const wake2 = fx.createdWakeAgents[1]
  assert.notEqual(wake2.id, wake1.id)
  const msg2 = fx.followups[1].msg.content[0].text
  assert.doesNotMatch(msg2, /reused="true"/)
  assert.match(msg2, /ROLLOVER_SUMMARY_MARKER/)
})

test('router yield(activity, activity_id="roam") enters roam mode without crashing', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-roam')
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    note: 'free evening',
  }, { agent: fg })
  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.createdWakeAgents.length >= 1 && fx.followups.length >= 1)

  const router = fx.createdWakeAgents[0]
  await fx.tools.get('wake_yield').execute({
    target: 'activity',
    activity_id: 'roam',
    note: 'just wandering',
  }, { agent: router })
  fx.hooks['session/event'](router.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.createdWakeAgents.length >= 2 && fx.followups.length >= 2)

  const roamText = fx.followups[1].msg.content[0].text
  assert.match(roamText, /mode="roam"/)
  assert.match(roamText, /自由漫游（roam/)
  assert.match(roamText, /just wandering/)
})

test('schedule reasoning_effort applies on wake and is inherited across router -> roam', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-effort')

  const createdRaw = await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    note: 'effort test',
    reasoning_effort: 'high',
  }, { agent: fg })
  const created = JSON.parse(createdRaw.json).schedule
  assert.equal(created.reasoning_effort, 'high')

  const updatedRaw = await fx.tools.get('pa_schedule_update').execute({
    schedule_id: created.id,
    reasoning_effort: 'low',
  }, { agent: fg })
  const updated = JSON.parse(updatedRaw.json).schedule
  assert.equal(updated.reasoning_effort, 'low')
  assert.equal(updated.next_run_at, created.next_run_at)

  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.createdWakeAgents.length >= 1 && fx.followups.length >= 1)

  const router = fx.createdWakeAgents[0]
  assert.equal(router.model.current().reasoningEffort, 'low')

  await fx.tools.get('wake_yield').execute({
    target: 'activity',
    activity_id: 'roam',
    note: 'inherit effort',
  }, { agent: router })
  fx.hooks['session/event'](router.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.createdWakeAgents.length >= 2 && fx.followups.length >= 2)

  const roam = fx.createdWakeAgents[1]
  assert.equal(roam.model.current().reasoningEffort, 'low')
})

test('schedule max_rounds (up to 20) and max_duration_minutes (up to 120) apply on wake', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-budget')

  const createdRaw = await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    note: 'long run',
    max_rounds: 20,
    max_duration_minutes: 90,
  }, { agent: fg })
  const created = JSON.parse(createdRaw.json).schedule
  assert.equal(created.max_rounds, 20)
  assert.equal(created.max_duration_minutes, 90)

  const updatedRaw = await fx.tools.get('pa_schedule_update').execute({
    schedule_id: created.id,
    max_duration_minutes: 120,
  }, { agent: fg })
  const updated = JSON.parse(updatedRaw.json).schedule
  assert.equal(updated.max_rounds, 20)
  assert.equal(updated.max_duration_minutes, 120)

  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.createdWakeAgents.length >= 1 && fx.followups.length >= 1)

  const header = fx.followups[0].msg.content[0].text
  assert.match(header, /round="1\/20"/)
})

test('same activity queues second once schedule and drains after first yield; run & schedule history tools', async (t) => {
  t.mock.timers.enable({ apis: ['setInterval'] })
  const fx = fixture(t)
  const fg = await fx.createForeground('session-fg-queue')
  await fx.tools.get('activity_create').execute({
    activity_class: 'autonomous',
    activity_id: 'act-serial',
    title: 'Serial Test',
    status: 'active',
  }, { agent: fg })

  // Create and start first schedule.
  const s1Raw = await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-serial',
    note: 'first task',
  }, { agent: fg })
  const s1 = JSON.parse(s1Raw.json).schedule
  await sleep(1100)
  t.mock.timers.tick(30000)
  await waitFor(() => fx.createdWakeAgents.length === 1 && fx.followups.length === 1)

  // While first wake is still running, trigger a second once schedule for the same Activity.
  await fx.tools.get('pa_schedule_create').execute({
    kind: 'once',
    when: '+1s',
    target_activity_id: 'act-serial',
    note: 'second task queued',
  }, { agent: fg })
  await sleep(1100)
  t.mock.timers.tick(30000)
  await sleep(300)

  // Must NOT spawn a second concurrent session.
  assert.equal(fx.createdWakeAgents.length, 1, 'second schedule must wait while first wake holds Activity lock')
  const midRuns = JSON.parse((await fx.tools.get('pa_run_list').execute({ activity_id: 'act-serial' }, { agent: fg })).json)
  assert.equal(midRuns.total, 2)
  assert.deepEqual(new Set(midRuns.runs.map(r => r.status)), new Set(['running', 'queued']))

  // pa_schedule_list defaults to active/paused only; completed schedules are hidden unless include_inactive=true.
  const activeOnly = JSON.parse((await fx.tools.get('pa_schedule_list').execute({}, { agent: fg })).json)
  assert.equal(activeOnly.schedules.length, 0)
  const withInactive = JSON.parse((await fx.tools.get('pa_schedule_list').execute({ include_inactive: true }, { agent: fg })).json)
  assert.equal(withInactive.schedules.length, 2)
  const s1Detail = JSON.parse((await fx.tools.get('pa_schedule_get').execute({ schedule_id: s1.id }, { agent: fg })).json)
  assert.equal(s1Detail.schedule.id, s1.id)

  // Finish first wake -> queued second task drains automatically.
  const wake1 = fx.createdWakeAgents[0]
  await fx.tools.get('wake_yield').execute({ target: 'end', brief: 'first done' }, { agent: wake1 })
  fx.hooks['session/event'](wake1.session, { type: 'turn/end', data: {} })
  await waitFor(() => fx.followups.length >= 2)
  assert.match(fx.followups[1].msg.content[0].text, /second task queued/)

  // Verify first Run recorded succeeded + yield + brief, and full note via pa_run_get.
  const afterRuns = JSON.parse((await fx.tools.get('pa_run_list').execute({ activity_id: 'act-serial' }, { agent: fg })).json)
  const firstSummary = afterRuns.runs.find(r => r.schedule_id === s1.id)
  assert.ok(firstSummary)
  assert.equal(firstSummary.status, 'succeeded')
  assert.equal(firstSummary.stop_reason, 'yield')
  assert.equal(firstSummary.brief, 'first done')
  assert.equal(firstSummary.note, undefined)

  const firstDetail = JSON.parse((await fx.tools.get('pa_run_get').execute({ run_id: firstSummary.run_id }, { agent: fg })).json)
  assert.equal(firstDetail.run.note, 'first task')
})
