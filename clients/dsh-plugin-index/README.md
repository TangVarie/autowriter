# 写作台插件的索引

DeepSeek Harness 桌面端的「插件索引」：一份 JSON，列出写作台插件有哪些版本、每个版本装哪次提交。运营的桌面端订阅这份索引之后，插件页上能直接安装写作台插件；这边登记了新版本，她那边就出现「有可用更新」，点一下就升级。

> **验证到哪一步**：2026-11-16 在负责人的 Windows 桌面端（0.2.2-rc.3）上走通过一次：添加索引源、认出之前用 Git 地址装的 1.0.0、点更新升到 1.0.1。没验证的是运营的网络读不读得到这个地址，以及 Mac 上的表现。

## 索引地址

**写手用这个**（2026-12-01 起，写作台服务器给的，国内连得上）：

```
https://autowriter-production.up.railway.app/dsh/index.json
```

它是一份合起来的索引：本目录的 `index.json`（随写作台部署走，合并后部署才生效）加上芭梧主题（服务器去 `TangVarie/dsh-bywood` 的 `index.json` 取，缓存 10 分钟，取不到就用上一次取到的，一次都没取到就只有写作台）。所以写手添加这一个地址，「发现」里写作台和芭梧主题都有。每个版本的 `source` 原样照抄，用 Git 地址装过的机器照样认得出更新。代码在 `deskcore/dshindex.py`，见 `docs/deskcore.md` §3.43。

原来的地址留着（GitHub 上的原件，负责人自己用、核对用）：

```
https://raw.githubusercontent.com/TangVarie/autowriter/claude/xhs-content-workstation-BSEuH/clients/dsh-plugin-index/index.json
```

地址里那段是默认分支的名字。默认分支改名，这个地址就失效。**GitHub 的这个域名国内常连不上**：2026-12-01 负责人在国内添加时「无法读取此索引」（Connect Timeout），所以才有上面那个地址。

**只解决「读索引」。** 装插件时 DeepSeek Harness 按每个版本的 `source` 去取代码：老版本是 GitHub 上那次提交，本仓转私有以后取不到；新版本发在 npm 上（DSH 找 npm 包时会退到国内镜像 `registry.npmmirror.com`）。芭梧主题 2.0.4 起也是 npm。

## 运营一次性要做的

1. 侧栏「插件」→「实验性插件」里把「自定义插件索引」打开。
2. 插件页出现「发现」页签 →「添加索引源」→ 粘贴上面写手用的那个地址。
3. 在「发现」里找到「写作台」→ 安装。已经用 Git 地址装过的，这里会直接显示已安装或有可用更新。

之后有新版，插件页上会提示，点「更新」即可。

## 发一版（负责人）

1. 改 `clients/dsh-plugin`，**把 `package.json` 的版本号加上去**，开 PR。
2. 合并之前，在那个分支上先发 npm（要 npm 登录；包是公开的，谁都能下，里面不能有项目代号、地址、钥匙，测试会拦）：

   ```bash
   cd clients/dsh-plugin && npm publish --access public
   ```

3. 回仓库根目录登记，把改过的 `index.json` 提交进同一个 PR：

   ```bash
   node clients/dsh-plugin-index/release.mjs --npm
   ```

   脚本去 npm 上核这一版真的在、包名和 `engines` 对得上，再写进 `index.json`。同一个版本号登记过就会拒绝，版本号没比现有的新也会拒绝。
4. 合并。写作台重启一次（`clients/` 不在部署排除名单里），放在写手下班后。部署完写手刷新插件页就能看到更新。

npm 上同一个版本号只能发一次，发错了只能加版本号重发。

老办法 `release.mjs <40 位提交号>`（从 GitHub 上那次提交装）还留着，本仓转私有以后装不上，别再用。

## 从 GitHub 装的换成从 npm 装（一次性，每位写手都要做）

DSH 只认同一个仓库里的更新：以前从 GitHub 装的那份，点「更新」换不到 npm 上的版本（照它 0.3.0-rc.5 的源码看的，没在真机上试过）。所以第一次发 npm 之后，每位写手要：

1. 插件页把「写作台」卸掉。
2. 「发现」里重新装「写作台」。
3. 完全退出 DSH 再打开，写作台对话里输入 `/desk-status`，看到「写作台连着」就成了。

地址和钥匙存在桌面端自己的凭据库里，卸载不会丢，不用重新配。以后就能正常点「更新」。**所有写手都换完，本仓才能转私有**：没换的眼下还能用，但哪天要重装就取不到代码了。负责人先在自己的机器上走一遍再通知。

Intel Mac 的兼容版（`clients/dsh-plugin-compat-021`）同一个包名，不进索引。要用的话单独发：在它的目录里 `npm publish --access public --tag compat021`，写手在「安装第三方插件」里填 `bywood-writing-desk-dsh@<版本号>`。0.2.1 收不收这种写法没试过；确认没人用就不用发。

发 1.1.0 时通知写手的话里带一句：以前让写作台建过定时任务的，去左侧栏的定时页删掉（更新后对话里没有管定时的工具了，建过的还会照样到点跑、照样花钱）；开着计划模式的老对话，重开一个。

登记过的版本不要改指向，也不要删：已经装了那个版本的机器靠它判断自己是不是最新。

## 测试

```bash
node --test clients/dsh-plugin-index/test/*.test.js
```

除了格式，还会对每个 git 来源的版本做一次 `git show <提交号>:clients/dsh-plugin/package.json`，核对那次提交里的包名、版本号和 `engines.dsh` 与索引里写的一致。
