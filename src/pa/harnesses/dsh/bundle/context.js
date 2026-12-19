import { createHash } from 'node:crypto'

// Only committed, still-visible messages count. A proposed step may be rejected,
// and compaction can remove just one module's last delivery.
export function materialDelta(session, snapshot) {
  const previous = new Map()
  for (const message of session.deriveMessages?.() ?? []) {
    if (message.role !== 'user' || message.source?.kind !== 'pa-context') continue
    for (const [key, digest] of Object.entries(message.source.paMaterials ?? {})) {
      if (digest) previous.set(key, digest)
      else previous.delete(key)
    }
  }
  const changes = Object.create(null)
  const blocks = []
  const scope = [snapshot.namespace, snapshot.activity_id, snapshot.activity_class]
  const keys = new Set([...Object.keys(snapshot.modules), ...previous.keys()])
  for (const key of keys) {
    const text = Object.hasOwn(snapshot.modules, key) ? snapshot.modules[key] : ''
    const digest = text ? createHash('sha256').update(JSON.stringify([scope, text])).digest('hex') : null
    if (digest === (previous.get(key) ?? null)) continue
    changes[key] = digest
    const label = encodeURIComponent(key)
    blocks.push(text
      ? `<pa_material key="${label}">\n${text}\n</pa_material>`
      : `<pa_material key="${label}">先前同名资料已失效，不再使用。</pa_material>`)
  }
  // Each rendered module contributes one nonempty manifest row in render order.
  // Preserve the original diagnostic names, not profile IDs or text.
  const rendered = Object.keys(snapshot.modules).filter(key => snapshot.modules[key]).values()
  const manifest = snapshot.manifest.map(row => {
    if (!row.chars || Object.hasOwn(changes, rendered.next().value)) return row
    return { ...row, status: 'unchanged', chars: 0 }
  })
  if (manifest.some(row => ['error', 'budget'].includes(row.status))) {
    blocks.push('<pa_context_status>部分资料读取失败或超出预算，不要把缺失内容视为已核实的事实。</pa_context_status>')
  }
  return { blocks, changes, manifest }
}

// DSH captures complete sections synchronously before pre-step. Refresh on
// bind/write, coalesce readers and discard results superseded during the RPC.
export async function refreshPrefix(state, client) {
  for (let attempt = 0; attempt < 3; attempt++) {
    if (state.zone && state.version === state.revision) return
    if (!state.pending) {
      const version = state.revision
      state.pending = client.call('zone_a', { ...state.params, layer: 'stable' }, 3000).then(zone => {
        if (!zone?.text?.trim()) throw new Error('empty zone_a')
        if (state.revision !== version) return
        state.zone = zone
        state.version = version
        state.failed = false
      }).catch(err => {
        state.failed = true
        const reason = err?.code === 'SIDECAR_TIMEOUT' ? '超时（3 秒）' : '失败'
        throw new Error(`PA 系统前缀装配${reason}，请检查 Sidecar 和工作区配置后重试。`, { cause: err })
      }).finally(() => { state.pending = null })
    }
    await state.pending
    if (state.zone && state.version === state.revision) return
  }
  throw new Error('PA 系统前缀持续变化，请重试。')
}
