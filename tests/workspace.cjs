// Generated workspaces only. The caller owns cleanup of its unique child.
const { join } = require('node:path')
const { mkdirSync } = require('node:fs')
exports.workRoot = () => {
  const root = join(__dirname, '.work')
  mkdirSync(root, { recursive: true })
  return root
}
