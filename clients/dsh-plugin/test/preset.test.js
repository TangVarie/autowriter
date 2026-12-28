// 「写作台」预设带哪些本机工具。清单是故意删过的：多一行，每个新对话就多带一截说明；
// 少一行，写手可能读不了本机的 Word / Excel 或看不了图；包名写错一行，整个预设起不来。
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const preset = readFileSync(new URL('../presets/writing-desk.patch.yml', import.meta.url), 'utf8')
const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'))
/** 预设里的每一行（连压缩组里的子行）的原文，不带注释。 */
const parts = preset.replace(/^\s*#.*\n/gm, '').split(/^(?= *- id: )/m).slice(1)
const field = (part, key) => part.match(new RegExp(`^ *${key}: (.+)$`, 'm'))?.[1] ?? ''
const row = id => parts.find(part => part.startsWith(part.match(/^ */)[0] + `- id: ${id}\n`)) ?? ''

test('一行不多、一行不少，包名和开关条件一个字不差', () => {
  const rows = parts.map(part => [field(part, '- id'), field(part, 'name').replace(/^'@deepseek-ai\/(.+)'$/, '$1'), field(part, 'disabled')])
  assert.deepEqual(rows, [
    ['preset-writing-desk', 'dsh-agent-preset', ''],
    ['persona', 'dsh-persona', ''],
    ['agent-instructions', 'dsh-agent-instructions', ''],
    ['time-context', 'dsh-time-context', ''],
    ['desk-mcp', 'dsh-mcp-client', ''],
    ['tool-bash', 'dsh-tool-bash', "!!js process.platform === 'win32'"],
    ['tool-pwsh', 'dsh-tool-pwsh', "!!js process.platform !== 'win32'"],
    ['tool-fs', 'dsh-tool-fs', ''],
    ['tool-fs-search', 'dsh-tool-fs-search', ''],
    ['tool-jobs', 'dsh-tool-jobs', ''],
    ['skill-filesystem', 'dsh-skill-filesystem', ''],
    ['tool-skill', 'dsh-tool-skill', ''],
    ['compaction', 'cordis:group', ''],
    ['compaction-basic', 'dsh-compaction-basic', ''],
    ['command-compact', 'dsh-command-compact', ''],
    ['tool-result-pruner', 'dsh-compaction-tool-result-pruner', ''],
    ['tool-ask-user', 'dsh-tool-ask-user', ''],
    ['tool-todo', 'dsh-tool-todo', ''],
    ['tool-web', 'dsh-tool-web', ''],
    ['present', 'dsh-tool-present', ''],
    // Office 工具两个包名各一行，条件正好相反：任何一版 DSH 上只开一行
    ['tool-office', 'dsh-tool-office', `!!js "typeof ctx.get('tools')?.include === 'function'"`],
    ['tool-document', 'dsh-tool-document', `!!js "typeof ctx.get('tools')?.include !== 'function'"`],
  ])
})

test('预设等 tools 起来再装：装早了 Office 那两行判反，整个预设起不来', () => {
  assert.equal(field(row('preset-writing-desk'), 'inject'), '[tools]')
})

test('连写作台那一行：等凭据库、地址和钥匙走模板，不写死在包里', () => {
  assert.equal(field(row('desk-mcp'), 'inject'), '[credentials]')
  assert.equal(field(row('desk-mcp'), 'expandTemplates'), 'true')
  assert.equal(field(row('desk-mcp'), 'url'), "'${credential:BYWOOD_DESK_URL}/mcp'")
  assert.equal(field(row('desk-mcp'), 'X-Deskcore-Key'), "'${credential:BYWOOD_DESK_KEY}'")
})

test('压缩那三个数没动：服务端回包的预算按它算（docs/deskcore.md §3.47）', () => {
  assert.deepEqual(['thresholdChars', 'headChars', 'tailChars'].map(key => field(row('tool-result-pruner'), key)), ['8192', '4096', '1024'])
})

test('版本范围：0.2.2-rc.1 上预设起不来（没有 Office 包）所以不盖；0.4 真起过才盖，0.5 没试过不盖', () => {
  assert.equal(manifest.engines.dsh, '>=0.2.2-rc.2 <0.5.0-0')
})
