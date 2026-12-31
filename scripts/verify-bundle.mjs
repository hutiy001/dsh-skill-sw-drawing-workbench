// DSH bundle 本地自测：五项检查，缺一不可。
// 用法：node verify-bundle.mjs <包目录>
//
// 检查项：
//   1. index.js 能被 Node 解析并 import
//   2. package.json / locale/*.json 是合法 JSON
//   3. *.svg 能被解析（结构完整）
//   4. 模拟 ctx 跑 apply()：list() 返回候选、get() 返回正文、resourceBase 正确、frontmatter 已剥离
//   5. 负路径：相对 assetRoot 被拒、不存在的 assetRoot 返回空候选而非抛错
//
// 退出码：0 全通过；1 有失败项。

import { readFile, readdir, stat, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { isAbsolute, join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { tmpdir } from 'node:os'

const pkgDir = resolve(process.argv[2] ?? '.')
const results = []
let failed = 0

function ok(name, detail = '') {
  results.push(['PASS', name, detail])
}
function bad(name, detail = '') {
  failed += 1
  results.push(['FAIL', name, detail])
}
function info(name, detail = '') {
  results.push(['INFO', name, detail])
}

async function walk(dir, out = []) {
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    if (entry.name === 'node_modules' || entry.name === '.git') continue
    const full = join(dir, entry.name)
    if (entry.isDirectory()) await walk(full, out)
    else out.push(full)
  }
  return out
}

// --- 1. manifest 与导出 ---
let manifest
try {
  manifest = JSON.parse(await readFile(join(pkgDir, 'package.json'), 'utf8'))
  ok('package.json 是合法 JSON', manifest.name)
} catch (error) {
  bad('package.json 读取或解析失败', String(error))
  console.log(render())
  process.exit(1)
}

if (manifest.private === true) {
  bad('package.json 含 "private": true', '会阻止 npm 发布；DSH 本地安装不读此字段，可删')
} else {
  ok('package.json 无 private 阻塞')
}

const patch = manifest?.dsh?.bundle?.patch
if (typeof patch === 'string' && existsSync(join(pkgDir, patch))) {
  ok('dsh.bundle.patch 存在', patch)
} else {
  bad('dsh.bundle.patch 缺失或文件不存在', String(patch))
}

// --- 2. 所有 JSON ---
const files = await walk(pkgDir)
const jsonFiles = files.filter((f) => f.endsWith('.json'))
for (const f of jsonFiles) {
  if (f.endsWith('package.json') && resolve(f) === resolve(join(pkgDir, 'package.json'))) continue
  try {
    JSON.parse(await readFile(f, 'utf8'))
    ok('JSON 合法', f.slice(pkgDir.length + 1))
  } catch (error) {
    bad('JSON 解析失败', `${f.slice(pkgDir.length + 1)}: ${error.message}`)
  }
}

// --- 3. SVG 结构 ---
const svgFiles = files.filter((f) => f.endsWith('.svg'))
for (const f of svgFiles) {
  const raw = await readFile(f, 'utf8')
  const rel = f.slice(pkgDir.length + 1)
  if (!/<svg[\s>]/.test(raw) || !/<\/svg>\s*$/.test(raw.trim())) {
    bad('SVG 结构不完整', rel)
  } else if (/<script|<foreignObject|<style[\s>]/i.test(raw)) {
    bad('SVG 含禁用元素（script/foreignObject/style）', rel)
  } else {
    ok('SVG 可解析', rel)
  }
}

// --- 显示元数据 ---
for (const loc of ['zh', 'en']) {
  const p = join(pkgDir, 'locale', `${loc}.json`)
  if (!existsSync(p)) {
    bad(`locale/${loc}.json 缺失`, '')
    continue
  }
  let parsed
  try {
    parsed = JSON.parse(await readFile(p, 'utf8'))
  } catch (error) {
    bad(`locale/${loc}.json 解析失败`, error.message)
    continue
  }
  const meta = parsed?.meta ?? {}
  if (typeof meta.title === 'string' && meta.title.length > 0) ok(`locale/${loc}.json 有 title`, meta.title)
  else bad(`locale/${loc}.json 缺 title`, '')
  if (typeof meta.description === 'string' && meta.description.length > 0) ok(`locale/${loc}.json 有 description`, `${meta.description.length} 字符`)
  else bad(`locale/${loc}.json 缺 description`, '')
  if (typeof meta.detail === 'string') {
    const d = join(pkgDir, meta.detail)
    if (existsSync(d)) ok(`locale/${loc}.json 的 detail 存在`, meta.detail)
    else bad(`locale/${loc}.json 的 detail 指向不存在的文件`, meta.detail)
  }
}

// --- 4. 模拟 ctx 跑 apply() ---
const entry = join(pkgDir, manifest.main ?? 'index.js')
let mod
try {
  mod = await import(pathToFileURL(entry).href)
  ok('index.js 可 import')
} catch (error) {
  bad('index.js import 失败', error.message)
  console.log(render())
  process.exit(1)
}

if (typeof mod.apply !== 'function') {
  bad('index.js 未导出 apply 函数', '')
} else {
  const providers = []
  const ctx = {
    logger: { warn() {}, info() {}, debug() {}, error() {} },
    skills: { registerProvider: (fn) => providers.push(fn) },
  }
  try {
    mod.apply(ctx, {})
    ok('apply() 执行成功', `注册 ${providers.length} 个 provider`)
  } catch (error) {
    bad('apply() 抛错', error.message)
  }

  const control = { invalidate() {} }

  if (providers.length === 0) {
    bad('未注册任何 skill provider', '')
  } else {
    const provider = providers[0](control)
    const listed = await provider.list({})
    if (listed.candidates.length > 0) {
      const c = listed.candidates[0]
      ok('list() 返回候选', `${c.name} (complete=${listed.complete})`)
      if (c.resourceBase?.path && existsSync(c.resourceBase.path)) {
        ok('resourceBase 路径存在', c.resourceBase.path)
      } else {
        bad('resourceBase 路径不存在', String(c.resourceBase?.path))
      }
      const loaded = await provider.get(c, {})
      if (loaded?.content?.length > 0) {
        ok('get() 返回正文', `${loaded.content.length} 字符`)
        if (loaded.content.trimStart().startsWith('---')) {
          bad('正文未剥离 frontmatter', '')
        } else {
          ok('正文已剥离 frontmatter')
        }
        if (/C:\\Users\\[^\\]+|\/Users\/[^/]+/.test(loaded.content)) {
          bad('正文含本机绝对路径', '换机器会失效')
        } else {
          ok('正文无本机绝对路径')
        }
      } else {
        bad('get() 正文为空', '')
      }
    } else {
      bad('list() 未返回候选', `complete=${listed.complete}`)
    }
  }

  // 负路径
  try {
    const p2 = []
    mod.apply({ logger: ctx.logger, skills: { registerProvider: (fn) => p2.push(fn) } }, { assetRoot: 'relative/path' })
    bad('相对 assetRoot 未被拒绝', '应当抛错')
  } catch {
    ok('相对 assetRoot 被正确拒绝')
  }

  try {
    const p3 = []
    mod.apply({ logger: ctx.logger, skills: { registerProvider: (fn) => p3.push(fn) } }, { assetRoot: 'C:/definitely-not-exist-xyz' })
    const r3 = await p3[0](control).list({})
    if (r3.candidates.length === 0) ok('不存在的 assetRoot 返回空候选而非崩溃')
    else bad('不存在的 assetRoot 仍返回了候选', '')
  } catch (error) {
    bad('不存在的 assetRoot 导致抛错', error.message)
  }
}

// --- 5. 技能本体 frontmatter ---
const skillMd = files.find((f) => f.endsWith('SKILL.md'))
if (skillMd) {
  const raw = await readFile(skillMd, 'utf8')
  const m = /^---\r?\n([\s\S]*?)\r?\n---/u.exec(raw)
  if (!m) {
    bad('SKILL.md 缺 frontmatter', skillMd.slice(pkgDir.length + 1))
  } else {
    const fm = m[1]
    if (!/^name:\s*\S/m.test(fm)) bad('SKILL.md frontmatter 缺 name', '')
    else if (!/^description:\s*\S/m.test(fm)) bad('SKILL.md frontmatter 缺 description', '')
    else ok('SKILL.md frontmatter 含 name 与 description')
    const ignored = fm.match(/^(display_name|description_zh|triggers|agent_created):/gm)
    if (ignored) info('frontmatter 含 DSH 会忽略的字段', ignored.join(', '))
  }
} else {
  info('包内没有 SKILL.md', '若是纯功能插件可忽略')
}

// --- V2.0.1 core foundation and version coherence ---
const coreRequired = [
  'assets/sw-drawing-workbench/scripts/swwb_core/__init__.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/protocol.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/errors.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/error_codes.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/schema_registry.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/legacy.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/store.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/projects.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/revisions.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/artifacts.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/evidence.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/dependencies.py',
  'assets/sw-drawing-workbench/scripts/swwb_core/asset_library.py',
  'assets/sw-drawing-workbench/scripts/asset_library.py',
  'assets/sw-drawing-workbench/schemas/context.v1.json',
  'assets/sw-drawing-workbench/schemas/module-result.v1.json',
  'assets/sw-drawing-workbench/schemas/project.v1.json',
  'assets/sw-drawing-workbench/schemas/revision.v1.json',
  'assets/sw-drawing-workbench/schemas/artifact.v1.json',
  'assets/sw-drawing-workbench/schemas/evidence.v1.json',
  'assets/sw-drawing-workbench/schemas/dependency-edge.v1.json',
  'assets/sw-drawing-workbench/schemas/event.v1.json',
  'assets/sw-drawing-workbench/schemas/asset.v1.json',
  'assets/sw-drawing-workbench/schemas/asset-revision.v1.json',
  'assets/sw-drawing-workbench/schemas/physical-file.v1.json',
  'assets/sw-drawing-workbench/schemas/asset-fingerprint.v1.json',
  'assets/sw-drawing-workbench/schemas/asset-dependency.v1.json',
  'assets/sw-drawing-workbench/schemas/derivation.v1.json',
  'assets/sw-drawing-workbench/tests/test_core.py',
  'assets/sw-drawing-workbench/tests/test_phase_b.py',
  'assets/sw-drawing-workbench/tests/test_phase_c.py',
]
for (const rel of coreRequired) {
  if (existsSync(join(pkgDir, rel))) ok('V2 core 文件存在', rel)
  else bad('V2 core 文件缺失', rel)
}

try {
  const configText = await readFile(join(pkgDir, 'assets/sw-drawing-workbench/config.yaml'), 'utf8')
  const skillText = await readFile(join(pkgDir, 'assets/sw-drawing-workbench/SKILL.md'), 'utf8')
  const configVersion = /^version:\s*["']?([^"'\r\n]+)["']?/m.exec(configText)?.[1]?.trim()
  const skillVersion = /^  version:\s*["']?([^"'\r\n]+)["']?/m.exec(skillText)?.[1]?.trim()
  if (manifest.version === '2.0.1' && configVersion === manifest.version && skillVersion === manifest.version) {
    ok('package/config/SKILL 版本一致', manifest.version)
  } else {
    bad('package/config/SKILL 版本不一致',
      `package=${manifest.version}, config=${configVersion}, skill=${skillVersion}`)
  }
} catch (error) {
  bad('V2 版本一致性检查失败', error.message)
}

// --- 入口异常 frontmatter：无效文件必须受控降级，不得 TypeError 崩溃 ---
try {
  const tempRoot = await mkdtemp(join(tmpdir(), 'swwb-frontmatter-'))
  const skillDir = join(tempRoot, 'sw-drawing-workbench')
  await mkdir(skillDir, { recursive: true })
  await writeFile(join(skillDir, 'SKILL.md'), 'this is not valid frontmatter\n', 'utf8')
  const invalidProviders = []
  mod.apply({
    skills: { registerProvider: (fn) => invalidProviders.push(fn) },
  }, { assetRoot: tempRoot })
  const invalidList = await invalidProviders[0]({ invalidate() {} }).list({})
  if (invalidList.candidates.length === 0 && invalidList.complete === true) {
    ok('损坏 frontmatter 受控降级为空候选')
  } else {
    bad('损坏 frontmatter 未按预期降级', JSON.stringify(invalidList))
  }
  await rm(tempRoot, { recursive: true, force: true })
} catch (error) {
  bad('损坏 frontmatter 路径触发未处理异常', error.message)
}

function render() {
  const width = Math.max(...results.map((r) => r[1].length), 10)
  const lines = results.map(([s, n, d]) => `${s}  ${n.padEnd(width)}  ${d}`)
  lines.push('')
  lines.push(failed === 0 ? `RESULT: PASS (${results.filter((r) => r[0] === 'PASS').length} 项通过)` : `RESULT: FAIL (${failed} 项失败)`)
  return lines.join('\n')
}

console.log(render())
process.exit(failed === 0 ? 0 : 1)
