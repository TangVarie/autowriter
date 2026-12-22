// 「写作台」预设带哪些本机工具。清单是故意删过的：多一行，每个新对话就多带一截说明；
// 少一行，写手可能读不了本机的 Word / Excel 或看不了图；包名写错一行，整个预设起不来。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const preset = readFileSync(new URL('../presets/writing-desk.patch.yml', import.meta.url), 'utf8')
const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'))
const rows = [...preset.matchAll(/^ {10}- id: (\S+)$/gm)].map(match => match[1])
/** 某一行（到下一行同级 id 之前）的原文。 */
const row = id => preset.split(/^(?= {10}- id: )/m).find(part => part.startsWith(`          - id: ${id}\n`)) ?? ''

test('工具清单就是这些，一行不多一行不少', () => {
  assert.deepEqual(rows, [
    'persona', 'agent-instructions', 'time-context', 'desk-mcp',
    'tool-bash', 'tool-pwsh', 'tool-fs', 'tool-fs-search', 'tool-jobs',
    'skill-filesystem', 'tool-skill', 'compaction',
    'tool-ask-user', 'tool-todo', 'tool-web', 'present', 'tool-office', 'tool-document',
  ])
})

test('写稿用不到的没有混回来', () => {
  for (const name of [
    'dsh-tool-schedule', 'dsh-tool-goal', 'dsh-command-goal', 'dsh-plan-mode', 'dsh-subagent',
    'dsh-tool-subagent', 'dsh-tool-workflow', 'dsh-workflow', 'dsh-plugin-manager', 'dsh-plugin-market',
  ]) assert.ok(!preset.includes(`@deepseek-ai/${name}`), `${name} 又回来了`)
})

test('Office 工具两个包名各一行，条件正好相反：任何一版 DSH 上只开一行', () => {
  assert.match(row('tool-office'), /name: '@deepseek-ai\/dsh-tool-office'\n\s+disabled: !!js "typeof ctx\.get\('tools'\)\?\.include === 'function'"/)
  assert.match(row('tool-document'), /name: '@deepseek-ai\/dsh-tool-document'\n\s+disabled: !!js "typeof ctx\.get\('tools'\)\?\.include !== 'function'"/)
})

test('压缩那三个数没动：服务端回包的预算按它算（docs/deskcore.md §3.47）', () => {
  assert.deepEqual([...preset.matchAll(/^\s+(\w+): (8192|4096|1024)$/gm)].map(match => Number(match[2])), [8192, 4096, 1024])
})

test('版本范围盖住 0.2.2 和 0.3，不盖没试过的 0.4', () => {
  assert.equal(manifest.engines.dsh, '>=0.2.2-rc.1 <0.4.0-0')
})
