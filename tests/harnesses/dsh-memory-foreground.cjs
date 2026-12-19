// Real DSH core foreground probe for memory maintenance tools (memory_snapshot, memory_list, memory_get):
// 1. Enabled PA foreground main session: scripted model invokes snapshot -> 2-page list -> batch get -> legacy profile_get;
//    verifies exact counts, no duplicates/gaps across pages, exact full text, cross-namespace missing_ids,
//    immutable snapshot on disk, untouched source Markdown, zero outbound HTTP/embedding calls, and sanitized worker.log.
// 2. Negative permission checks under real DSH core: subagent, scheduled (non-foreground), disabled memory, non-PA workspace.
const assert = require('node:assert/strict')
const { randomUUID } = require('node:crypto')
const fs = require('node:fs')
const http = require('node:http')
const path = require('node:path')

const MAINT_TOOLS = ['memory_snapshot', 'memory_list', 'memory_get']

function seedEnabledWorkspace(ws, embeddingBaseUrl) {
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'self'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'events'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'alpha', 'daily'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'memory', 'beta'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'runtime'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'persona', 'agency'), { recursive: true })
  fs.mkdirSync(path.join(ws, 'pa', 'persona', 'character'), { recursive: true })

  fs.writeFileSync(path.join(ws, 'pa', 'persona', 'agency', 'agency.md'), 'SYNTH_AGENCY_FG\n', 'utf8')
  fs.writeFileSync(path.join(ws, 'pa', 'persona', 'character', 'character.md'), 'SYNTH_CHAR_FG\n', 'utf8')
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

async function createCoreContext({ load, Context, rootDir, defaultWs, model, streamFn }) {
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
  ]) {
    const pkg = load('dsh-' + name)
    await ctx.plugin(pkg.default || pkg, config[name] || {}).await()
  }
  ctx.llm.registerAdapter([model.provider], {
    providerInfo: id => ({ id, name: 'LocalScripted' }),
    providerRetryPolicy: () => undefined,
    resolveModel: () => model,
    listModels: () => [model],
    prepareCall: () => ({ model, stream: streamFn }),
  })
  ctx.on('agent/error', e => errors.push(String(e.error)))
  return { ctx, errors }
}

module.exports = async function runForegroundMemoryProbe({ load, Context, model, bridge, createUserMessage }) {
  const probeRoot = path.resolve('fg')
  const wsEnabled = path.join(probeRoot, 'e')
  const wsDisabled = path.join(probeRoot, 'd')
  const wsNonPa = path.join(probeRoot, 'n')
  fs.mkdirSync(wsNonPa, { recursive: true })

  // Local HTTP trap to prove zero outbound/embedding calls.
  let outboundRequests = 0
  const trapServer = http.createServer((_req, res) => {
    outboundRequests += 1
    res.statusCode = 500
    res.end('unexpected outbound request')
  })
  await new Promise(resolve => trapServer.listen(0, '127.0.0.1', resolve))
  const trapPort = trapServer.address().port
  const embeddingBaseUrl = `http://127.0.0.1:${trapPort}/v1`

  seedEnabledWorkspace(wsEnabled, embeddingBaseUrl)
  seedDisabledWorkspace(wsDisabled)

  const userMdBefore = fs.readFileSync(path.join(wsEnabled, 'pa', 'memory', 'alpha', 'user.md'))
  const handles = []
  let activeScenario = null
  const results = {}

  const { ctx, errors } = await createCoreContext({
    load,
    Context,
    rootDir: path.join(probeRoot, 'c'),
    defaultWs: wsEnabled,
    model,
    streamFn: async function *stream(opts) {
      yield* activeScenario(opts)
    },
  })

  async function spawnAndRun({ cwd, sourceKind, agentOptions = {}, scenario }) {
    activeScenario = scenario
    const h = await ctx.agents.create({
      sessionId: `fg-probe-${randomUUID()}`,
      meta: { cwd },
      agentOptions: { provider: model.provider, model: model.id, ...agentOptions },
      setup: async scoped => {
        await scoped.plugin(bridge, {}).await()
      },
    })
    handles.push(h)
    h.agent.followup(createUserMessage({
      content: [{ type: 'text', text: 'Run memory probe.' }],
      source: { kind: sourceKind },
    }))
    await h.agent.whenIdle()
    await ctx.sessions.flush(h.agent.session)
    return h
  }

  try {
    // 1. Enabled PA foreground main session: snapshot -> 2-page list -> batch get -> legacy profile_get
    let fgStep = 0
    let fgToolNames = []
    await spawnAndRun({
      cwd: wsEnabled,
      sourceKind: 'user',
      scenario: async function *(opts) {
        fgStep += 1
        if (fgStep === 1) {
          fgToolNames = (opts.tools || []).map(t => t.name)
          const list = opts.tools.find(t => t.name === 'memory_list').parameters
          const schedule = opts.tools.find(t => t.name === 'pa_schedule_create').parameters
          assert.deepEqual(list.required, [])
          assert.deepEqual(schedule.required, ['kind'])
          assert.deepEqual(list.properties.cursor.type, ['string', 'null'])
          assert.ok(list.properties.side.enum.includes(null))
          assert.deepEqual(schedule.properties.interval_minutes.type, ['integer', 'null'])
          yield {
            type: 'tool-call-delta',
            index: 0,
            id: 'fg_snap_1',
            name: 'memory_snapshot',
            argumentsDelta: JSON.stringify({ label: 'before-audit' }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (fgStep === 2) {
          results.snapshot = extractToolResultJson(opts.messages, 'fg_snap_1')
          yield {
            type: 'tool-call-delta',
            index: 0,
            id: 'fg_list_1',
            name: 'memory_list',
            argumentsDelta: JSON.stringify({ limit: 2, include_superseded: true, cursor: '', side: null }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (fgStep === 3) {
          results.list1 = extractToolResultJson(opts.messages, 'fg_list_1')
          yield {
            type: 'tool-call-delta',
            index: 0,
            id: 'fg_list_2',
            name: 'memory_list',
            argumentsDelta: JSON.stringify({
              limit: 5,
              cursor: results.list1.next_cursor,
              include_superseded: true,
            }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (fgStep === 4) {
          results.list2 = extractToolResultJson(opts.messages, 'fg_list_2')
          const firstId = results.list1.entries[0].id
          yield {
            type: 'tool-call-delta',
            index: 0,
            id: 'fg_get_1',
            name: 'memory_get',
            argumentsDelta: JSON.stringify({
              ids: [firstId, 'mem_20260109_ffffff', 'mem_20260101_000000'],
            }),
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (fgStep === 5) {
          results.get = extractToolResultJson(opts.messages, 'fg_get_1')
          yield {
            type: 'tool-call-delta',
            index: 0,
            id: 'fg_legacy_profile',
            name: 'memory_profile_get',
            argumentsDelta: '{}',
          }
          yield { type: 'finish', reason: { kind: 'tool-calls' } }
          return
        }
        if (fgStep === 6) {
          results.profile = extractToolResultJson(opts.messages, 'fg_legacy_profile')
          yield { type: 'text-delta', index: 0, text: 'Foreground memory audit complete.' }
          yield { type: 'finish', reason: { kind: 'stop' } }
          return
        }
        yield { type: 'text-delta', index: 0, text: 'Done.' }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    })

    // Assert foreground tool exposure (new + legacy)
    for (const name of [...MAINT_TOOLS, 'memory_search', 'memory_profile_get']) {
      assert.ok(fgToolNames.includes(name), `foreground main session must expose ${name}`)
    }

    // Assert snapshot result and on-disk invariants
    assert.equal(results.snapshot?.status, 'created')
    assert.equal(results.snapshot?.namespace, 'alpha')
    assert.equal(results.snapshot?.counts?.total, 5)
    assert.equal(results.snapshot?.counts?.active, 4)
    assert.equal(results.snapshot?.counts?.superseded, 1)
    assert.equal(results.snapshot?.profile_included, true)
    assert.equal(results.snapshot?.daily_file_count, 1)
    assert.ok(!JSON.stringify(results.snapshot).includes('BETA_CANARY_DO_NOT_LEAK'))

    const snapDir = path.join(wsEnabled, 'pa', 'memory', '_snapshots', 'alpha', results.snapshot.snapshot_id)
    assert.ok(fs.existsSync(path.join(snapDir, 'manifest.json')), 'snapshot manifest must exist')
    assert.ok(!fs.existsSync(path.join(snapDir, 'files', 'beta')), 'snapshot must not include beta namespace')
    assert.ok(!fs.existsSync(path.join(wsEnabled, 'pa', 'memory', '_state', 'index.sqlite')), 'must not build SQLite index')
    assert.deepEqual(
      fs.readFileSync(path.join(wsEnabled, 'pa', 'memory', 'alpha', 'user.md')),
      userMdBefore,
      'source Markdown must remain unmodified',
    )

    // Assert two-page pagination without duplicates or gaps
    assert.equal(results.list1?.returned, 2)
    assert.equal(results.list1?.has_more, true)
    assert.ok(results.list1?.next_cursor)
    assert.equal(results.list1?.counts?.total, 5)
    assert.equal(results.list1?.counts?.active, 4)
    assert.equal(results.list1?.counts?.superseded, 1)

    assert.equal(results.list2?.returned, 3)
    assert.equal(results.list2?.has_more, false)
    assert.equal(results.list2?.next_cursor, null)
    const allListedIds = [...results.list1.entries, ...results.list2.entries].map(e => e.id)
    assert.equal(allListedIds.length, 5)
    assert.equal(new Set(allListedIds).size, 5, 'two pages must have no duplicates or gaps')
    assert.ok(!allListedIds.includes('mem_20260109_ffffff'), 'beta ID must not appear in alpha list')

    // Assert batch get full text and cross-namespace missing_ids
    assert.equal(results.get?.returned_count, 1)
    assert.equal(results.get?.entries?.[0]?.content, 'SYNTH_ALPHA_BODY_ONE')
    assert.deepEqual(results.get?.missing_ids, ['mem_20260109_ffffff', 'mem_20260101_000000'])

    // Assert legacy tool regression
    assert.ok(String(results.profile?.content || '').includes('SYNTH_ALPHA_PROFILE_MD'))

    // 2. Negative permission checks
    async function captureTools(label, opts) {
      let seen = null
      await spawnAndRun({
        ...opts,
        scenario: async function *(req) {
          seen = (req.tools || []).map(t => t.name)
          yield { type: 'text-delta', index: 0, text: `ok:${label}` }
          yield { type: 'finish', reason: { kind: 'stop' } }
        },
      })
      assert.ok(Array.isArray(seen), `${label}: model must have been invoked`)
      for (const name of MAINT_TOOLS) {
        assert.ok(!seen.includes(name), `${label} must NOT expose ${name}`)
      }
    }

    await captureTools('subagent', {
      cwd: wsEnabled,
      sourceKind: 'user',
      agentOptions: { subagentDepth: 1 },
    })
    await captureTools('scheduled', {
      cwd: wsEnabled,
      sourceKind: 'schedule',
    })
    await captureTools('disabled', {
      cwd: wsDisabled,
      sourceKind: 'user',
    })
    await captureTools('non-pa', {
      cwd: wsNonPa,
      sourceKind: 'user',
    })

    // Assert zero outbound/embedding traffic and sanitized logs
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

    console.log('PASS real DSH core foreground memory bridge (snapshot/list/get + legacy + negative guards + zero outbound + log sanitization)')
  } finally {
    for (const h of handles) await h.dispose()
    await ctx.fiber.dispose()
    await new Promise(resolve => trapServer.close(resolve))
  }
}
