// 插件索引的读写和校验。规则照 DeepSeek Harness 的索引格式 1 写的
// （它自己的校验器在 packages/util/plugin-market-index），这里不依赖 DSH。

const SEMVER = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/
const COMMIT = /^[0-9a-f]{40}$/
const DATA_ICON = /^data:(?:image\/svg\+xml|image\/png|image\/jpeg|image\/webp);base64,([A-Za-z0-9+/]*={0,2})$/
const PACKAGE_PATH = /^[A-Za-z0-9._@+-]+(?:\/[A-Za-z0-9._@+-]+)*$/
const MAX_ICON_BYTES = 32 * 1024
/** 公开 npm。DSH 自己会在 npmjs 和国内镜像 npmmirror 之间换着取，写哪个都行。 */
const REGISTRIES = new Set(['https://registry.npmjs.org/', 'https://registry.npmmirror.com/'])

const fail = (path, reason) => { throw new Error(`${path}: ${reason}`) }

function localized(value, path) {
  if (typeof value === 'string') return
  if (!value || typeof value !== 'object' || Array.isArray(value)) fail(path, '要是字符串，或按语言分的对象')
  if (typeof value.en !== 'string') fail(path, '按语言分时必须有 en')
  for (const [lang, text] of Object.entries(value)) if (typeof text !== 'string') fail(`${path}.${lang}`, '要是字符串')
}

/** 校验整份索引；有问题就抛错，错误信息里带出问题的位置。 */
export function validateIndex(index) {
  if (!index || typeof index !== 'object') fail('$', '要是一个对象')
  if (index.format !== 1) fail('$.format', '只认 1')
  localized(index.title, '$.title')
  if (!Array.isArray(index.plugins)) fail('$.plugins', '要是数组')
  const names = new Set()
  index.plugins.forEach((plugin, p) => {
    const at = `$.plugins[${p}]`
    if (typeof plugin.name !== 'string' || !plugin.name) fail(`${at}.name`, '要是包名')
    if (names.has(plugin.name)) fail(`${at}.name`, '包名重复')
    names.add(plugin.name)
    if (plugin.title !== undefined) localized(plugin.title, `${at}.title`)
    if (plugin.description !== undefined) localized(plugin.description, `${at}.description`)
    if (plugin.icon !== undefined) {
      const match = DATA_ICON.exec(plugin.icon)
      if (!match) fail(`${at}.icon`, '这份索引只用内联的 data: 图标')
      if (Buffer.from(match[1], 'base64').length > MAX_ICON_BYTES) fail(`${at}.icon`, '解码后不能超过 32 KiB')
    }
    if (!Array.isArray(plugin.versions) || plugin.versions.length === 0) fail(`${at}.versions`, '至少要有一个版本')
    const seen = new Set()
    plugin.versions.forEach((version, v) => {
      const vat = `${at}.versions[${v}]`
      if (typeof version.version !== 'string' || !SEMVER.test(version.version)) fail(`${vat}.version`, '要是确切的版本号')
      if (seen.has(version.version)) fail(`${vat}.version`, '版本号重复')
      seen.add(version.version)
      if (!Number.isInteger(version.publishTimestamp) || version.publishTimestamp < 0) fail(`${vat}.publishTimestamp`, '要是 Unix 秒')
      const source = version.source
      if (source?.type === 'npm') {
        if (source.registry !== undefined && !REGISTRIES.has(source.registry)) fail(`${vat}.source.registry`, '只用公开 npm，或者不写')
      } else {
        if (!source || source.type !== 'git') fail(`${vat}.source.type`, '这份索引只发 git 或 npm 来源')
        let url
        try {
          url = new URL(source.url)
        } catch {
          fail(`${vat}.source.url`, '要是网址')
        }
        if (url.protocol !== 'https:') fail(`${vat}.source.url`, '要是 https')
        if (!/^(?:\/[^/]+){2,}$/.test(url.pathname) || /\.git$/.test(url.pathname)) fail(`${vat}.source.url`, '写仓库页面的地址，不带 .git')
        if (typeof source.commit !== 'string' || !COMMIT.test(source.commit)) fail(`${vat}.source.commit`, '要是小写的 40 位提交号')
        if (source.path !== undefined && (typeof source.path !== 'string' || !PACKAGE_PATH.test(source.path) || /(^|\/)\.\.?(\/|$)/.test(source.path))) {
          fail(`${vat}.source.path`, '要是仓库里的相对目录')
        }
      }
      if (version.engines !== undefined && typeof version.engines?.dsh !== 'string') fail(`${vat}.engines.dsh`, '要是版本范围')
    })
  })
  return index
}

/**
 * 按 SemVer 的先后比两个版本号：负数是 a 旧，正数是 a 新，0 是一样。
 * 预发布版排在同号正式版之前（1.1.0-rc.1 < 1.1.0-rc.2 < 1.1.0）；`+构建号` 不参与比较。
 */
export function compareVersions(a, b) {
  const split = (version) => {
    const [core, ...pre] = version.split('+')[0].split('-')
    return { core: core.split('.').map(Number), pre: pre.length ? pre.join('-').split('.') : [] }
  }
  const [x, y] = [split(a), split(b)]
  for (let i = 0; i < 3; i++) if (x.core[i] !== y.core[i]) return x.core[i] - y.core[i]
  if (!x.pre.length || !y.pre.length) return (x.pre.length ? 0 : 1) - (y.pre.length ? 0 : 1)
  for (let i = 0; i < Math.max(x.pre.length, y.pre.length); i++) {
    const [p, q] = [x.pre[i], y.pre[i]]
    if (p === undefined) return -1
    if (q === undefined) return 1
    const [pn, qn] = [/^\d+$/.test(p), /^\d+$/.test(q)]
    if (pn && qn) {
      if (Number(p) !== Number(q)) return Number(p) - Number(q)
    } else if (pn !== qn) {
      return pn ? -1 : 1 // 纯数字的标识排在带字母的前面
    } else if (p !== q) {
      return p < q ? -1 : 1
    }
  }
  return 0
}

/**
 * 给一个插件加一条版本记录，新的排在最前面。
 * 同一个版本号已经在了就报错：发过的版本不能改指向。
 * 来源两种：npm（传 `npm: true`，DSH 安装时拼成 `包名@版本`）；git（传 `commit`、`path`、`repository`）。
 */
export function addVersion(index, { name, version, npm, commit, path, repository, engines, publishTimestamp }) {
  const plugin = index.plugins.find(entry => entry.name === name)
  if (!plugin) throw new Error(`索引里没有 ${name} 这个插件`)
  if (plugin.versions.some(entry => entry.version === version)) throw new Error(`${name} 的 ${version} 已经在索引里了；要发新版先改 package.json 的版本号`)
  const highest = plugin.versions.map(entry => entry.version).sort((a, b) => compareVersions(b, a))[0]
  if (highest && compareVersions(version, highest) <= 0) throw new Error(`${version} 不比索引里最高的 ${highest} 新`)
  plugin.versions.unshift({
    version,
    publishTimestamp,
    source: npm === true ? { type: 'npm' } : { type: 'git', url: repository, commit, path },
    ...(engines ? { engines: { dsh: engines } } : {}),
  })
  return validateIndex(index)
}

/**
 * 从 npm 的包文档里取出工作区这一版：没发布、被撤下、或者发布的那份和工作区对不上，都抛错（登记了也装不上）。
 * @returns {{ manifest: object, publishTimestamp: number }}
 */
export function npmRelease(local, doc) {
  const manifest = doc?.versions?.[local.version]
  if (!manifest) throw new Error(`npm 上还没有 ${local.name} ${local.version}。先在 clients/dsh-plugin 里 npm publish，过一两分钟再跑。`)
  if (manifest.name !== local.name) throw new Error(`npm 上那一版的包名是 ${manifest.name}，工作区是 ${local.name}`)
  if (manifest.deprecated) throw new Error(`npm 上的 ${local.version} 标了弃用，不登记`)
  if (manifest.engines?.dsh !== local.engines?.dsh) throw new Error(`npm 上那一版要的 DSH 版本是 ${manifest.engines?.dsh}，工作区写的是 ${local.engines?.dsh}`)
  if (!manifest.dsh?.bundle) throw new Error('npm 上那一版不是一个 DSH bundle')
  const publishTimestamp = Math.floor(Date.parse(doc.time?.[local.version]) / 1000)
  if (!Number.isInteger(publishTimestamp)) throw new Error('npm 没给这一版的发布时间')
  return { manifest, publishTimestamp }
}
