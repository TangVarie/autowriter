#!/usr/bin/env node
// 发一版插件：把 npm 上已经发布的那一版登记进索引。
//
//   node clients/dsh-plugin-index/release.mjs --npm          # 现在用这个：先 npm publish，再登记
//   node clients/dsh-plugin-index/release.mjs <40 位提交号>    # 老办法：从 GitHub 上那次提交装，仓库转私有以后装不上
//
// --npm：版本号从工作区的 package.json 读，去 npm 上查这一版真的在、包名和 engines 一致、发布时间，查不到就不登记。
// 提交号：要是默认分支上、已经包含这一版插件代码的那次提交；版本号和 engines 从那次提交里的 package.json 读。
import { execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { addVersion, npmRelease } from './lib.mjs'

const PLUGIN_PATH = 'clients/dsh-plugin'
const REPOSITORY = 'https://github.com/TangVarie/autowriter'
const indexFile = fileURLToPath(new URL('./index.json', import.meta.url))

const arg = process.argv[2]
const npm = arg === '--npm'
if (!npm && !/^[0-9a-f]{40}$/.test(arg ?? '')) {
  console.error('用法：node clients/dsh-plugin-index/release.mjs --npm  或  release.mjs <小写的 40 位提交号>')
  process.exit(2)
}
const git = (...args) => execFileSync('git', args, { encoding: 'utf8' }).trim()

async function published() {
  const local = JSON.parse(readFileSync(new URL('../dsh-plugin/package.json', import.meta.url), 'utf8'))
  const response = await fetch(`https://registry.npmjs.org/${local.name}`, { signal: AbortSignal.timeout(20_000) })
  if (!response.ok) throw new Error(`npm 上查不到 ${local.name}（HTTP ${response.status}）。先在 clients/dsh-plugin 里 npm publish。`)
  return npmRelease(local, await response.json())
}

let source
try {
  source = npm ? await published() : {
    manifest: JSON.parse(git('show', `${arg}:${PLUGIN_PATH}/package.json`)),
    publishTimestamp: Number(git('show', '-s', '--format=%ct', arg)),
  }
} catch (error) {
  console.error(npm ? error.message : `在提交 ${arg} 里读不到 ${PLUGIN_PATH}/package.json。先 git fetch，确认提交号对不对。`)
  process.exit(1)
}
const { manifest, publishTimestamp } = source
// 加完这一条再整份校验（addVersion 里做）：刚建好、还没有任何版本的索引也要能登记第一条。
const index = JSON.parse(readFileSync(indexFile, 'utf8'))
try {
  addVersion(index, {
    name: manifest.name,
    version: manifest.version,
    ...(npm ? { npm } : { commit: arg, path: PLUGIN_PATH, repository: REPOSITORY }),
    engines: manifest.engines?.dsh,
    publishTimestamp,
  })
} catch (error) {
  console.error(error.message)
  process.exit(1)
}
writeFileSync(indexFile, `${JSON.stringify(index, null, 2)}\n`)
console.log(`已登记 ${manifest.name} ${manifest.version} -> ${npm ? 'npm' : arg}`)
