// SW工作台技能插件（Host half）
// 将 SKILL.md 注册为运行时技能；资源路径保持与历史 bundle 兼容。

import { readFile } from 'node:fs/promises'
import { isAbsolute, join, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'skill-sw-drawing-workbench'
export const inject = ['skills']

const SKILL_NAME = 'sw-drawing-workbench'
const DEFAULT_ASSET_ROOT = fileURLToPath(new URL('./assets/', import.meta.url))

/** 解析 SKILL.md frontmatter，只读取 description（支持单行与块标量）。 */
function parseFrontmatter(raw, path) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/u.exec(raw)
  // RegExp.exec() 返回 null，而不是 undefined。
  if (!match) throw new Error(`skill-sw-drawing-workbench: ${path} 缺少 YAML frontmatter`)

  const lines = match[1].split(/\r?\n/)
  const start = lines.findIndex((line) => /^description:/.test(line))
  if (start < 0) throw new Error(`skill-sw-drawing-workbench: ${path} 缺少 description`)

  const inline = lines[start].replace(/^description:\s*/, '').trim()
  let description = inline
  if (inline === '' || inline === '>-' || inline === '>' || inline === '|' || inline === '|-') {
    const body = []
    for (const line of lines.slice(start + 1)) {
      if (!/^\s+\S/.test(line)) break
      body.push(line.trim())
    }
    description = body.join('')
  }
  if (description.length === 0) throw new Error(`skill-sw-drawing-workbench: ${path} 的 description 为空`)
  return { description, content: raw.slice(match[0].length).trim() }
}

function persistentReadFailure(error) {
  const code = error instanceof Error && 'code' in error ? error.code : undefined
  return code === 'ENOENT' || code === 'ENOTDIR'
}

export function apply(ctx, config = {}) {
  if (!config || typeof config !== 'object' || Array.isArray(config)) {
    throw new TypeError('skill-sw-drawing-workbench: config 必须是对象')
  }
  if (!ctx?.skills || typeof ctx.skills.registerProvider !== 'function') {
    throw new TypeError('skill-sw-drawing-workbench: ctx.skills.registerProvider 不可用')
  }

  const logger = ctx.logger && typeof ctx.logger.warn === 'function'
    ? ctx.logger
    : { warn() {} }
  const root = typeof config.assetRoot === 'string' && config.assetRoot !== ''
    ? config.assetRoot
    : DEFAULT_ASSET_ROOT
  if (!isAbsolute(root)) throw new Error('skill-sw-drawing-workbench: assetRoot 必须是绝对路径')

  const dir = join(root, SKILL_NAME)
  const file = join(dir, 'SKILL.md')
  let lastFailure = ''

  async function readSkill(signal) {
    let raw
    try {
      raw = await readFile(file, { encoding: 'utf8', signal })
    } catch (error) {
      if (signal?.aborted === true) throw error
      const failure = String(error)
      if (failure !== lastFailure) {
        lastFailure = failure
        logger.warn(`skill-sw-drawing-workbench: 技能不可用：${failure}`)
      }
      return { kind: 'failed', error, persistent: persistentReadFailure(error) }
    }

    try {
      const parsed = parseFrontmatter(raw, file)
      lastFailure = ''
      return { kind: 'loaded', ...parsed }
    } catch (error) {
      lastFailure = String(error)
      logger.warn(`skill-sw-drawing-workbench: ${String(error)}`)
      return { kind: 'failed', error, persistent: true }
    }
  }

  ctx.skills.registerProvider((control = {}) => ({
    name: 'dsh-skill-sw-drawing-workbench',
    async list(options = {}) {
      const read = await readSkill(options?.signal)
      if (read.kind === 'failed') return { candidates: [], complete: read.persistent }
      return {
        candidates: [{
          name: SKILL_NAME,
          description: read.description,
          invocation: { modelInvocable: true, userInvocable: true },
          provider: 'dsh-skill-sw-drawing-workbench',
          source: 'bundled',
          rank: 600,
          resourceBase: { kind: 'directory', path: dir.split(sep).join('/') },
          locator: file,
        }],
        complete: true,
      }
    },
    async get(candidate, options = {}) {
      const { rank: _rank, locator: _locator, ...summary } = candidate
      const read = await readSkill(options?.signal)
      if (read.kind === 'failed') {
        if (!read.persistent) throw read.error
        if (typeof control.invalidate === 'function') control.invalidate()
        return undefined
      }
      return { ...summary, content: read.content }
    },
  }))
}
