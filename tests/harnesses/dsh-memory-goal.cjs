// Real DSH core + goal-round-driver probe for goal-continuation memory maintenance tools:
// 1. Reproduces/verifies foreground human turn creating a goal (via real create_goal tool),
//    taking snapshot + list page 1 -> real DSH goal-round-driver automatic round 1 (list page 2)
//    -> automatic round 2 (memory_get + update_goal complete) -> post-complete wrap-up step has no residual tools.
// 2. Verifies pause/resume lifecycle, unprivileged source injection (schedule / spoofed goal) while goal is active,
//    normal human foreground recovery, cross-session isolation, dual-namespace isolation, zero outbound HTTP, and log sanitization.
const assert = require('node:assert/strict')
const { randomUUID } = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const path = require('node:path')

const MAINT_TOOLS = ['memory_snapshot', 'memory_list', 'memory_get']
const LEGACY_WRITE_TOOLS = ['memory_add', 'memory_update', 'memory_delete']

function seedEnabledWorkspace(ws, embeddingBaseUrl) {
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'self'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'events'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'daily'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'beta'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'runtime'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'persona', 'agency'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'persona', 'character'), { recursive: true })

  fs.writeFileSync(path.join(ws, 'pa', 'persona', 'agency', 'agency.md'), 'SYNTH_AGENCY_GOAL\n', 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'persona', 'character', 'character.md'), 'SYNTH_CHAR_GOAL\n', 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'alpha', 'profile.md'), 'SYNTH_ALPHA_PROFILE_MD\n', 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'alpha', 'daily', '2026-01-05.md'), 'SYNTH_ALPHA_DAILY_NOTE\n', 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'alpha', 'user.md'), [
    '### [mem_20260101_aaaaaa] Alpha Fact One',
    '- **type**: fact | **decay**: none | **status**: active',
    '- **occurred**: 2026-01-01 | **updated**: 2026-01-01 | **source**: manual',
    '',
    'SYNTH_ALPHA_BODY_ONE',
    '',
    '### [mem_20260102_bbbbbb] Alpha Fact Two',
    '- **type**: preference | **decay**: none | **status**: active',
    '- **occurred**: 2026-01-02 | **updated**: 2026-01-02 | **source**: manual',
    '',
    'SYNTH_ALPHA_BODY_TWO',
    '',
    '### [mem_20260103_cccccc] Alpha Fact Three',
    '- **type**: fact | **decay**: none | **status**: active',
    '- **occurred**: 2026-01-03 | **updated**: 2026-01-03 | **source**: manual',
    '',
    'SYNTH_ALPHA_BODY_THREE',
    '',
  ].join('\n'), 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'alpha', 'self', 'self.md'), [
    '### [mem_20260104_dddddd] Alpha Self Note',
    '- **type**: preference | **decay**: none | **status**: active',
    '- **occurred**: 2026-01-04 | **updated**: 2026-01-04 | **source**: manual',
    '',
    'SYNTH_ALPHA_SELF_BODY',
    '',
  ].join('\n'), 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'alpha', 'events', '2026-01.md'), [
    '### [mem_20260105_eeeeee] Alpha Old Event',
    '- **type**: event | **decay**: normal | **status**: superseded',
    '- **occurred**: 2026-01-05 | **updated**: 2026-01-06 | **source**: manual',
    '',
    'SYNTH_ALPHA_SUPERSEDED_BODY',
    '',
  ].join('\n'), 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'memory', 'beta', 'user.md'), [
    '### [mem_20260109_ffffff] Beta Secret',
    '- **type**: fact | **decay**: none | **status**: active',
    '- **occurred**: 2026-01-09 | **updated**: 2026-01-09 | **source**: manual',
    '',
    'BETA_CANARY_DO_NOT_LEAK',
    '',
  ].join('\n'), 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'profile.json'), JSON.stringify({
    memory_enabled: true,
    memory_namespace: 'alpha',
    recall_enabled: false,
    timezone: '+08:00',
    extract: { enabled: false, provider: 'harness' },
    embedding: { base_url: embeddingBaseUrl, model: 'fake-embed-trap' },
  }, null, 2), 'utf8')

  fs.writeFileSync(path.join(ws, 'pa', 'runtime', 'host.json'), JSON.stringify({ harness: 'dsh' }), 'utf8')
}

function seedDisabledWorkspace(ws) {
  fs.mkdirSync(path.join(ws, 'pa', 'runtime'), { recursive: true })
  fs.writeFileSync(path.join(ws, 'pa', 'profile.json'), JSON.stringify({
    memory_enabled: false,
    memory_namespace: 'alpha',
    recall_enabled: false,
    extract: { enabled: false, provider: 'harness' },
  }, null, 2), 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'runtime', 'host.json'), JSON.stringify({ harness: 'dsh' }), 'utf8')
}

function extractToolResultJson(messages, toolCallId) {
  for (const msg of messages || []) {
    if (msg.role === 'tool' || msg.role === 'toolResult') {
      const id = msg.toolCallId || msg.callId || msg.id
      if (toolCallId && id && id !== toolCallId) continue
      const text = typeof msg.content === 'string'
        ? msg.content
        : Array.isArray(msg.content)
          ? msg.content.map(b => (typeof b === 'string' ? b : b?.text || '')).join('\n')
          : ''
      if (text.trim().startsWith('{')) return JSON.parse(text)
    }
    if (Array.isArray(msg.content)) {
      for (const block of msg.content) {
        if (block && (block.type === 'tool-result' || block.type === 'tool_result')) {
          if (toolCallId && block.callId && block.callId !== toolCallId && block.toolCallId !== toolCallId) continue
          const txt = typeof block.content === 'string'
            ? block.content
            : Array.isArray(block.content)
              ? block.content.map(b => (typeof b === 'string' ? b : b?.text || '')).join('\n')
              : typeof block.text === 'string'
                ? block.text
                : ''
          if (txt.trim().startsWith('{')) return JSON.parse(txt)
        }
      }
    }
  }
  return null
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))

async function until(condition, label = 'condition', timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (await condition()) return
    await sleep(40)
  }
  throw new Error(`Timed out waiting for: ${label}`)
}

async function createGoalCoreContext({ load, Context, rootDir, defaultWs, model, streamFn }) {
  const ctx = new Context()
  const errors = []
  const config = {
    'storage-json': { root: path.join(rootDir, 'storages') },
    'storage-domain': { backend: 'json' },
    'session-persistence-jsonl': { root: path.join(rootDir, 'sessions') },
    'working-directory': { defaultDirectory: defaultWs },
  }
  for (const name of [
    'storage', 'storage-json', 'storage-domain', 'session-projection', 'session-store',
    'session-persistence-jsonl', 'session-data-persisted', 'session-query', 'llm', 'system-prompt', 'tools',
    'tool-registry-native', 'commands', 'fs-local', 'working-directory', 'agent', 'agent-loop',
    'goal', 'goal-round-driver', 'tool-goal', 'command-goal',
  ]) {
    const pkg = load('dsh-' + name)
    await ctx.plugin(pkg.default || pkg, config[name] || {}).await()
  }
  ctx.llm.registerAdapter([model.provider], {
    providerInfo: id => ({ id, name: 'LocalScriptedGoal' }),
    providerRetryPolicy: () => undefined,
    resolveModel: () => model,
    listModels: () => [model],
    prepareCall: () => ({ model, stream: streamFn }),
  })
  ctx.on('agent/error', e => errors.push(String(e.error)))
  return { ctx, errors }
}

module.exports = async function runGoalMemoryProbe({ load, Context, model, bridge, createUserMessage }) {
  const probeRoot = path.resolve('goal-probe')
  const wsEnabled = path.join(probeRoot, 'e')
  const wsDisabled = path.join(probeRoot, 'd')
  const wsNonPa = path.join(probeRoot, 'n')
  fs.mkdirSync(wsNonPa, { recursive: true })

  let outboundRequests = 0
  const trapServer = http.createServer((_req, res) => {
    outboundRequests += 1
    res.statusCode = 500
    res.end('unexpected outbound request')
  })
  await new Promise(resolve => trapServer.listen(0, '127.0.0.1', resolve))
  const embeddingBaseUrl = `http://127.0.0.1:${trapServer.address().port}/v1`

  seedEnabledWorkspace(wsEnabled, embeddingBaseUrl)
  seedDisabledWorkspace(wsDisabled)

  const userMdBefore = fs.readFileSync(path.join(wsEnabled, 'pa', 'memory', 'alpha', 'user.md'))
  const handles = []
  const sessionScenarios = new Map()

  const { ctx, errors } = await createGoalCoreContext({
    load,
    Context,
    rootDir: path.join(probeRoot, 'c'),
    defaultWs: wsEnabled,
    model,
    streamFn: async function *stream(opts) {
      const sid = opts.sessionId
      const fn = sessionScenarios.get(sid)
      if (!fn) throw new Error(`No scenario registered for session ${sid}`)
      yield* fn(opts)
    },
  })

  async function spawnAgent({ cwd, agentOptions = {}, scenario }) {
    const sessionId = `goal-probe-${randomUUID()}`
    sessionScenarios.set(sessionId, scenario)
    const h = await ctx.agents.create({
      sessionId,
      meta: { cwd },
      agentOptions: { provider: model.provider, model: model.id, ...agentOptions },
      setup: async scoped => {
        await scoped.plugin(bridge, {}).await()
      },
    })
    handles.push(h)
    return h
  }

  async function observe(agent) {
    const o = await ctx.sessionQuery.observeSession(agent.session.id, { projectionMode: 'none' })
    try { return Array.from(o.events) } finally { o[Symbol.dispose]() }
  }

  try {
    // -----------------------------------------------------------------------
    // 1. Main goal flow:
    //    Human turn: create_goal + memory_snapshot + memory_list(page 1)
    //    -> Real DSH goal-round-driver auto round 1: memory_list(page 2)
    //    -> Real DSH goal-round-driver auto round 2: memory_get + update_goal(complete)
    //    -> Post-complete wrap-up step: maintenance tools MUST NOT be exposed
    // -----------------------------------------------------------------------
    const results = {}
    const seenToolsByCall = []
    let callIdx = 0
    let goalRef = null

    const hMain = await spawnAgent({
      cwd: wsEnabled,
      scenario: async function *(opts) {
        callIdx += 1
        const toolNames = (opts.tools || []).map(t => t.name)
        seenToolsByCall.push({ callIdx, toolNames })

        // Human turn step 1: create_goal
        if (callIdx === 1) {
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_create', name: 'create_goal',
            argumentsDelta: JSON.stringify({ objective: 'Audit alpha memories across rounds', max_goal_rounds: 5 }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Human turn step 2: memory_snapshot
        if (callIdx === 2) {
          const created = extractToolResultJson(opts.messages, 'g_create')
          assert.ok(created?.goal?.id, 'create_goal must succeed in human turn')
          goalRef = { id: created.goal.id, revision: created.goal.revision }
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_snap', name: 'memory_snapshot',
            argumentsDelta: JSON.stringify({ label: 'goal-audit' }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Human turn step 3: memory_list page 1
        if (callIdx === 3) {
          results.snapshot = extractToolResultJson(opts.messages, 'g_snap')
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_list1', name: 'memory_list',
            argumentsDelta: JSON.stringify({ limit: 2, include_superseded: true }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Human turn step 4: finish human turn so DSH goal-round-driver triggers automatic round 1
        if (callIdx === 4) {
          results.list1 = extractToolResultJson(opts.messages, 'g_list1')
          yield { type: 'text-delta', index: 0, text: 'Foreground setup done: goal created, snapshot & page 1 read.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        // Automatic Goal Round 1 step 1: memory_list page 2
        if (callIdx === 5) {
          results.round1Tools = toolNames
          if (process.env.REPRO_ONLY === '1') {
            yield { type: 'text-delta', index: 0, text: 'REPRO: stopping in round 1' }
            yield { type: 'finish', reason: { kind: 'stop' } }
            return
          }
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_list2', name: 'memory_list',
            argumentsDelta: JSON.stringify({
              limit: 5,
              cursor: results.list1.next_cursor,
              include_superseded: true,
            }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Automatic Goal Round 1 step 2: finish round 1 so driver triggers round 2
        if (callIdx === 6) {
          results.list2 = extractToolResultJson(opts.messages, 'g_list2')
          yield { type: 'text-delta', index: 0, text: 'Goal round 1 done: page 2 listed.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        // Automatic Goal Round 2 step 1: memory_get full text
        if (callIdx === 7) {
          results.round2Tools = toolNames
          const firstId = results.list1.entries[0].id
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_get1', name: 'memory_get',
            argumentsDelta: JSON.stringify({
              ids: [firstId, 'mem_20260109_ffffff', 'mem_20260101_000000'],
            }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Automatic Goal Round 2 step 2: update_goal(complete)
        if (callIdx === 8) {
          results.get = extractToolResultJson(opts.messages, 'g_get1')
          yield {
            type: 'tool-call-delta', index: 0, id: 'g_complete', name: 'update_goal',
            argumentsDelta: JSON.stringify({
              goal_id: goalRef.id,
              revision: goalRef.revision,
              action: 'complete',
            }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        // Automatic Goal Round 2 step 3 (post-complete wrap-up): tools MUST NOT contain maintenance tools
        if (callIdx === 9) {
          results.postCompleteWrapupTools = toolNames
          yield { type: 'text-delta', index: 0, text: 'Goal audit completed.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        // Subsequent turns on hMain (post-complete schedule, then human recovery)
        results.extraTurns = results.extraTurns || []
        results.extraTurns.push(toolNames)
        yield { type: 'text-delta', index: 0, text: `Extra turn ${callIdx}` }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    })

    hMain.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Please create a goal and audit all alpha memories.' }],
      source: { kind: 'user' },
    }))

    if (process.env.REPRO_ONLY === '1') {
      await until(() => callIdx >= 5, 'repro round 1')
      await hMain.agent.whenIdle()
      const missingMaint = MAINT_TOOLS.filter(t => !results.round1Tools.includes(t))
      const presentLegacy = LEGACY_WRITE_TOOLS.filter(t => results.round1Tools.includes(t))
      console.log(`REPRO_EVIDENCE round1_missing_maint=${JSON.stringify(missingMaint)} round1_present_legacy=${JSON.stringify(presentLegacy)}`)
      assert.deepEqual(missingMaint, MAINT_TOOLS, 'REPRO expects all 3 maintenance tools missing in goal round 1 on old code')
      assert.deepEqual(presentLegacy, LEGACY_WRITE_TOOLS, 'REPRO expects legacy write/delete tools present in goal round 1')
      return
    }

    // Wait for automatic goal rounds 1 & 2 to finish and goal to reach 'complete'
    await until(() => ctx.goals.get(hMain.agent)?.phase === 'complete' && hMain.agent.status === 'idle', 'goal complete & idle')
    await ctx.sessions.flush(hMain.agent.session)

    // Verify real DSH goal-round-driver emitted genuine goal user/messages (rounds 1 and 2)
    const mainEvents = await observe(hMain.agent)
    const goalUserMsgs = mainEvents.filter(e => e.type === 'user/message' && e.data?.source?.kind === 'goal')
    assert.deepEqual(goalUserMsgs.map(e => e.data.source.round), [1, 2], 'DSH goal-round-driver must have driven rounds 1 and 2')
    assert.ok(goalUserMsgs.every(e => e.data.source.goalId === goalRef.id && e.data.source.revision === 1))

    // Verify maintenance tools visible in foreground + round 1 + round 2, and NOT in post-complete wrap-up
    for (const t of MAINT_TOOLS) {
      assert.ok(seenToolsByCall[0].toolNames.includes(t), `foreground turn must expose ${t}`)
      assert.ok(results.round1Tools.includes(t), `goal round 1 must expose ${t}`)
      assert.ok(results.round2Tools.includes(t), `goal round 2 must expose ${t}`)
      assert.ok(!results.postCompleteWrapupTools.includes(t), `post-complete wrap-up must NOT expose ${t}`)
    }

    // Verify data integrity across foreground -> round 1 -> round 2
    assert.equal(results.snapshot?.status, 'created')
    assert.equal(results.snapshot?.namespace, 'alpha')
    assert.equal(results.snapshot?.counts?.total, 5)
    assert.equal(results.list1?.returned, 2)
    assert.equal(results.list1?.has_more, true)
    assert.equal(results.list2?.returned, 3)
    assert.equal(results.list2?.has_more, false)
    assert.equal(results.list2?.next_cursor, null)
    assert.ok(results.list1?.corpus_version, 'list1 must return a non-empty corpus_version')
    assert.equal(results.list1.corpus_version, results.list2?.corpus_version, 'list pages across foreground and goal round 1 must have consistent corpus_version')
    const allIds = [...results.list1.entries, ...results.list2.entries].map(e => e.id)
    assert.equal(allIds.length, 5)
    assert.equal(new Set(allIds).size, 5, 'two pages across foreground + goal round 1 must have no duplicates or gaps')
    assert.ok(!allIds.includes('mem_20260109_ffffff'), 'beta ID must not appear in alpha list')
    assert.equal(results.get?.returned_count, 1)
    assert.equal(results.get?.entries?.[0]?.content, 'SYNTH_ALPHA_BODY_ONE')
    assert.deepEqual(results.get?.missing_ids, ['mem_20260109_ffffff', 'mem_20260101_000000'])

    // Post-complete: schedule turn must NOT expose maintenance tools; human turn MUST recover them
    hMain.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Scheduled ping after goal complete' }],
      source: { kind: 'schedule' },
    }))
    await hMain.agent.whenIdle()
    for (const t of MAINT_TOOLS) {
      assert.ok(!results.extraTurns[0].includes(t), `post-complete schedule must NOT expose ${t}`)
    }

    hMain.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Normal human foreground after goal complete' }],
      source: { kind: 'user' },
    }))
    await hMain.agent.whenIdle()
    for (const t of MAINT_TOOLS) {
      assert.ok(results.extraTurns[1].includes(t), `normal human foreground must still expose ${t}`)
    }

    // -----------------------------------------------------------------------
    // 2. Active goal + unprivileged source injection (schedule & spoofed goal)
    //    + pause revokes + resume restores + cross-session isolation
    // -----------------------------------------------------------------------
    let pauseTools = []
    let pauseStep = 0
    let pausedSchedDone = false
    let resumedRoundTools = null
    let resumedListResult = null
    let round1ActiveGate = null

    const hPause = await spawnAgent({
      cwd: wsEnabled,
      scenario: async function *(opts) {
        pauseStep += 1
        const names = (opts.tools || []).map(t => t.name)
        pauseTools.push({ step: pauseStep, names })
        if (pauseStep === 1) {
          yield {
            type: 'tool-call-delta', index: 0, id: 'p_create', name: 'create_goal',
            argumentsDelta: JSON.stringify({ objective: 'Pause and isolation test', max_goal_rounds: 5 }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (pauseStep === 2) {
          // Queue a schedule message into next-turn BEFORE human turn ends so it runs while goal is active & armed!
          hPause.agent.followup(createUserMessage({
            content: [{ type: 'text', text: 'Injected schedule turn while goal is active' }],
            source: { kind: 'schedule' },
          }))
          yield { type: 'text-delta', index: 0, text: 'Goal created.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        if (pauseStep === 3) {
          // This is the injected schedule turn while goal is active & armed!
          yield { type: 'text-delta', index: 0, text: 'Schedule turn done.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        if (pauseStep === 4) {
          // Automatic goal round 1! Hold here so we can test cross-session isolation simultaneously
          if (round1ActiveGate) {
            round1ActiveGate.started.resolve()
            await round1ActiveGate.release.promise
          }
          yield { type: 'text-delta', index: 0, text: 'Goal round 1 done.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        if (!pausedSchedDone) {
          // Schedule turn while goal is paused
          pausedSchedDone = true
          yield { type: 'text-delta', index: 0, text: 'Paused schedule turn done.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        if (!resumedRoundTools) {
          // After host pause + resume, automatic goal round 2!
          resumedRoundTools = names
          yield {
            type: 'tool-call-delta', index: 0, id: 'p_list', name: 'memory_list',
            argumentsDelta: JSON.stringify({ limit: 1 }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (!resumedListResult) {
          resumedListResult = extractToolResultJson(opts.messages, 'p_list')
          yield { type: 'text-delta', index: 0, text: 'Resumed round done.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        yield { type: 'text-delta', index: 0, text: 'Done.' }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    })

    // Cross-session peer (Session B) running a schedule turn while Session A (hPause) is inside active goal round 1
    let crossPeerTools = null
    const hCrossPeer = await spawnAgent({
      cwd: wsEnabled,
      scenario: async function *(opts) {
        crossPeerTools = (opts.tools || []).map(t => t.name)
        yield { type: 'text-delta', index: 0, text: 'Peer schedule done.' }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    })

    round1ActiveGate = { started: Promise.withResolvers(), release: Promise.withResolvers() }
    hPause.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Create goal for pause/isolation test' }],
      source: { kind: 'user' },
    }))

    // Wait until hPause enters automatic goal round 1 (step 4)
    await round1ActiveGate.started.promise

    // Verify step 3 (schedule turn while goal was active & armed) had NO maintenance tools!
    for (const t of MAINT_TOOLS) {
      assert.ok(!pauseTools[2].names.includes(t), `schedule turn during active armed goal must NOT expose ${t}`)
      assert.ok(pauseTools[3].names.includes(t), `auto goal round 1 must expose ${t}`)
    }

    // While hPause is actively inside goal round 1, run a schedule turn on hCrossPeer
    hCrossPeer.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Cross-session schedule turn' }],
      source: { kind: 'schedule' },
    }))
    await hCrossPeer.agent.whenIdle()
    for (const t of MAINT_TOOLS) {
      assert.ok(!crossPeerTools.includes(t), `cross-session peer schedule must NOT borrow ${t}`)
    }

    // Pause the goal while round 1 is finishing (host-initiated pause aborts/pauses)
    const gBeforePause = ctx.goals.get(hPause.agent)
    ctx.goals.pause(hPause.agent, { id: gBeforePause.id, revision: gBeforePause.revision })
    round1ActiveGate.release.resolve()
    await hPause.agent.whenIdle()
    assert.equal(ctx.goals.get(hPause.agent)?.phase, 'paused')
    assert.equal(ctx.goals.get(hPause.agent)?.activation, 'disarmed')

    // Send a schedule turn while paused -> must NOT expose maintenance tools
    const stepBeforePausedSched = pauseStep
    hPause.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Schedule while paused' }],
      source: { kind: 'schedule' },
    }))
    await hPause.agent.whenIdle()
    assert.ok(pauseStep > stepBeforePausedSched)
    for (const t of MAINT_TOOLS) {
      assert.ok(!pauseTools.at(-1).names.includes(t), `schedule while paused must NOT expose ${t}`)
    }

    // Resume via host/human goal resume -> automatic round 2 runs with maintenance tools restored!
    const gPaused = ctx.goals.get(hPause.agent)
    ctx.goals.resume(hPause.agent, { id: gPaused.id, revision: gPaused.revision })
    await until(() => resumedListResult !== null && hPause.agent.status === 'idle', 'resumed goal round executes memory_list')
    for (const t of MAINT_TOOLS) {
      assert.ok(resumedRoundTools.includes(t), `resumed goal round must restore ${t}`)
    }
    assert.equal(resumedListResult?.returned, 1, 'resumed goal round memory_list must succeed')

    // Clear goal so driver stops cleanly, then verify no residual authorization
    const gToClear = ctx.goals.get(hPause.agent)
    if (gToClear) ctx.goals.clear(hPause.agent, { id: gToClear.id, revision: gToClear.revision })
    await hPause.agent.whenIdle()
    hPause.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Schedule after clear' }],
      source: { kind: 'schedule' },
    }))
    await hPause.agent.whenIdle()
    for (const t of MAINT_TOOLS) {
      assert.ok(!pauseTools.at(-1).names.includes(t), `schedule after goal clear must NOT expose ${t}`)
    }

    // -----------------------------------------------------------------------
    // 3. Negative checks: subagent, disabled memory, non-PA workspace even with a goal,
    //    plus forged goal source without matching live goal.
    // -----------------------------------------------------------------------
    async function checkDeniedWithGoal(label, opts) {
      let seen = null
      const h = await spawnAgent({
        ...opts,
        scenario: async function *(req) {
          seen = (req.tools || []).map(t => t.name)
          yield { type: 'text-delta', index: 0, text: `denied:${label}` }
          yield { type: 'finish', reason: { kind: 'stop' } }
        },
      })
      ctx.goals.create(h.agent, { objective: `Denied test ${label}`, maxGoalRounds: 1 })
      await until(() => seen !== null && h.agent.status === 'idle', `denied goal round ${label}`)
      const latest = ctx.goals.get(h.agent)
      if (latest) ctx.goals.clear(h.agent, { id: latest.id, revision: latest.revision })
      await h.agent.whenIdle()
      for (const t of MAINT_TOOLS) {
        assert.ok(!seen.includes(t), `${label} goal round must NOT expose ${t}`)
      }
    }

    await checkDeniedWithGoal('subagent', { cwd: wsEnabled, agentOptions: { subagentDepth: 1 } })
    await checkDeniedWithGoal('disabled', { cwd: wsDisabled })
    await checkDeniedWithGoal('non-pa', { cwd: wsNonPa })

    // Spoofed goal source on an enabled PA main session with no active goal:
    // goal-round-driver rejects unreserved goal messages in pre-step (so no model call),
    // and pa-bridge must never register maintenance tools for it.
    let spoofedSeen = null
    const hSpoof = await spawnAgent({
      cwd: wsEnabled,
      scenario: async function *(req) {
        spoofedSeen = (req.tools || []).map(t => t.name)
        yield { type: 'text-delta', index: 0, text: 'spoofed' }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    })
    hSpoof.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Forged goal round without live goal' }],
      source: { kind: 'goal', goalId: 'goal-forged', revision: 1, round: 1 },
    }))
    await hSpoof.agent.whenIdle()
    assert.equal(spoofedSeen, null, 'forged goal source without live reservation must be rejected before model call')
    assert.equal(ctx.tools.get('memory_list', hSpoof.agent), undefined, 'forged goal source must leave memory_list unregistered')

    // -----------------------------------------------------------------------
    // 4. Invariants: source untouched, zero outbound HTTP, no SQLite, sanitized worker.log
    // -----------------------------------------------------------------------
    assert.deepEqual(
      fs.readFileSync(path.join(wsEnabled, 'pa', 'memory', 'alpha', 'user.md')),
      userMdBefore,
      'source Markdown must remain unmodified',
    )
    assert.ok(!fs.existsSync(path.join(wsEnabled, 'pa', 'memory', '_state', 'index.sqlite')), 'must not build SQLite index')
    assert.equal(outboundRequests, 0, 'maintenance tools must not trigger outbound embedding requests')
    assert.deepEqual(errors, [])

    const workerLogPath = path.join(wsEnabled, 'pa', 'runtime', 'worker.log')
    if (fs.existsSync(workerLogPath)) {
      const logText = fs.readFileSync(workerLogPath, 'utf8')
      for (const secret of [
        'SYNTH_ALPHA_BODY_ONE',
        'SYNTH_ALPHA_SELF_BODY',
        'SYNTH_ALPHA_PROFILE_MD',
        'BETA_CANARY_DO_NOT_LEAK',
      ]) {
        assert.ok(!logText.includes(secret), `worker.log must not contain raw memory text: ${secret}`)
      }
    }

    console.log('PASS real DSH core goal-continuation memory bridge (create_goal + auto rounds 1&2 + pause/resume + schedule/spoof/cross-session/negative guards + dual-ns + zero outbound + log sanitization)')
  } finally {
    for (const h of handles) await h.dispose()
    await ctx.fiber.dispose()
    await new Promise(resolve => trapServer.close(resolve))
  }
}
