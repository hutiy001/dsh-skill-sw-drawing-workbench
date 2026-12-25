// SW工作台技能插件（Host half）
// 把 SKILL.md 作为 ctx.skills 运行时技能注册，任何智能体/会话/预设都能在技能目录中发现并加载它。
// 设计要点：
//  - 技能正文从 assets/sw-drawing-workbench/SKILL.md 读取（与 @deepseek-ai/dsh-skill-office 同一做法），
//    每次加载都重读文件，改 SKILL.md 无需重启、无需改版本号；
//  - resourceBase 指向 assets/sw-drawing-workbench/，技能里引用的 scripts/、references/、
//    partlib/ 等相对资源可据此解析；
//  - 只依赖 Node 内置模块，无第三方依赖、无构建步骤、无网络访问。

import { readFile } from 'node:fs/promises'
import { isAbsolute, join, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'skill-sw-drawing-workbench'
export const inject = ['skills']

const SKILL_NAME = 'sw-drawing-workbench'
const DEFAULT_ASSET_ROOT = fileURLToPath(new URL('./assets/', import.meta.url))

/** 解析 SKILL.md 的 YAML frontmatter，只取 description（支持单行与块标量）。 */
function parseFrontmatter(raw, path) {
  const m = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/u.exec(raw)
  if (m === undefined) throw new Error(`skill-sw-drawing-workbench: ${path} 缺少 YAML frontmatter`)
  const lines = m[1].split(/\r?\n/)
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
  return { description, content: raw.slice(m[0].length).trim() }
}

function persistentReadFailure(error) {
  const code = error instanceof Error && 'code' in error ? error.code : undefined
  return code === 'ENOENT' || code === 'ENOTDIR'
}

export function apply(ctx, config = {}) {
  const root = typeof config.assetRoot === 'string' && config.assetRoot !== '' ? config.assetRoot : DEFAULT_ASSET_ROOT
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
        ctx.logger.warn(`skill-sw-drawing-workbench: 技能不可用：${failure}`)
      }
      return { kind: 'failed', error, persistent: persistentReadFailure(error) }
    }
    try {
      lastFailure = ''
      return { kind: 'loaded', ...parseFrontmatter(raw, file) }
    } catch (error) {
      lastFailure = String(error)
      ctx.logger.warn(`skill-sw-drawing-workbench: ${String(error)}`)
      return { kind: 'failed', error, persistent: true }
    }
  }

  ctx.skills.registerProvider((control) => ({
    name: 'dsh-skill-sw-drawing-workbench',
    async list(options) {
      const read = await readSkill(options.signal)
      if (read.kind === 'failed') return { candidates: [], complete: read.persistent }
      return {
        candidates: [
          {
            name: SKILL_NAME,
            description: read.description,
            invocation: { modelInvocable: true, userInvocable: true },
            provider: 'dsh-skill-sw-drawing-workbench',
            source: 'bundled',
            rank: 600,
            resourceBase: { kind: 'directory', path: dir.split(sep).join('/') },
            locator: file,
          },
        ],
        complete: true,
      }
    },
    async get(candidate, options) {
      const { rank: _rank, locator: _locator, ...summary } = candidate
      const read = await readSkill(options.signal)
      if (read.kind === 'failed') {
        if (!read.persistent) throw read.error
        control.invalidate()
        return undefined
      }
      return { ...summary, content: read.content }
    },
  }))
}
