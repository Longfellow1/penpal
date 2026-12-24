# 更新日志

所有重要的项目变更都会记录在这个文件中。

格式基于 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.5.1] - Unreleased

### 安全

- 采集时先核对来源、权限分区及证据材料的一致性。无法确认是同一条原始记录时，不复用已有记录或追加证据；相关同步报告未完成并进行退避。
- 保留合法的重复采集，避免重复新增证据。本修补只预防新的错误关联，不会重新归属、删除或自动审计历史记录。

## [0.5.0] - 2026-12-24

完整说明见 `docs/releases/v0.5.0.md`。

### 新增

- 采集：自动读取另外 8 个 AI 工具的本地对话（Antigravity、Cursor、WorkBuddy、Kiro、OpenCode、Hermes、Pi、Cline），也能读 Codex 压缩存档的旧会话；`penpal sources coverage` 按工具显示磁盘上和已入库的会话数（#167）。
- 接入：安装时自动把 Penpal 接入本机已装、支持 MCP 的 AI 工具，`penpal disconnect --all` 一键撤销；同时写一份技能说明，教 AI 会话开始时取回要点、结束时写记忆（#178、#189）。
- 记忆：获得显式写入授权的 AI 工具可以通过 `commit_memory` / `update_memory` 写入提炼后的记忆；`search_context` 将命中的记忆与原始记录按关键词覆盖度排序，匹配的用户确认记忆保留首位；`penpal memory list/delete/confirm` 管理记忆，`penpal purge` 删除记录时连带删除由它提炼的记忆（#177、#181、#183）。
- MCP：`get_event_stats` 按授权范围、时间和来源统计可搜索的已存储记录，可按来源、事件类型、UTC 日期或脱敏文本长度分组；超限不返回部分总数，并非采集完整性或本人输入统计（#230）。
- MCP：`get_evidence` 区分已存储副本与当前出处状态；`search_context` / `get_timeline` 增加授权索引观测与来源探测状态，索引跨度不代表连续采集（#231）。
- MCP：实验性 `validate_judgment_draft` 校验客户端提供的单条可见脱敏证据锚点，`get_judgment_lineage` 回读该客户端的已知决策记忆及显式声明证据组/修订关系（#236）；均不写记忆、不判断作者身份或解释真伪，不自动发现跨源事件或完整修订链，不宣称召回率提升（自动索引与聚合仍属 #225）。
- 导入：`penpal import memmy` 只导入 Memmy 里已提炼过的记忆和技能，标题可读（#181、#184、#185、#186）。
- 数据源：内置清单外的 AI 工具，AI 可以提交读取配方，用户用 `penpal sources approve` 确认后才启用（#179、#188）。
- 菜单栏 HUD：崩溃或卡住时一分钟内自动重开；`penpal doctor --fix` 能修的直接修；面板支持中英文切换；被刘海挡住图标时给出提示（#166、#170、#190）。
- 分区：用户批准读取的 App 数据库，记录按该 App 归入对应分区（工作、财务、私密或个人），默认授权就能读到（#203）。
- 打包：`pip install penpal-mcp` / `uvx penpal-mcp` 有了 `penpal-mcp` 命令（等同 `penpal mcp serve`），正式发布后 MCP Registry 可按包名启动。仓库新增 `server.json`，版本精确锁定到这次发布。
- 打包：PyPI 包元数据已准备、Apache-2.0 许可和 macOS 分类；在 Mac 上直接 `pip install penpal-mcp` 就会带上采集需要的 pyobjc。
- CI：每个 PR 都会构建 sdist/wheel、跑 `twine check --strict`、校验 `server.json`（顶层版本和 penpal-mcp 包版本都要等于代码版本），并用非可编辑方式安装后启动 `penpal-mcp --help`（#208）。
- CI：升级演练加上"0.4.1 还用着 `~/.keypulse` 配置和 `keypulse.db`"的场景；发版后的干净安装会等 tap 更新到本次版本再核对装到的版本号（#208）。
- CI：测试和导入检查只在 PR 和 main 上跑，分支推送不再重复跑一遍，同一个失败不会报两次（#210）。
- CI：升级演练先装上一版做对照时，旧版安装在慢机器上超时会再试一次，第二次还失败才算失败（#211）。
- 发布：GitHub release 发布时用可信发布（OIDC）上传 PyPI，不存令牌；预发布版本不会上传，上传任务走 `pypi` 环境。

### 安全

- AI 写的"操作步骤"类记忆需要用户确认后，其他 AI 工具才看得到；每个 AI 只能修改、撤销自己写的记忆（#188）。
- 从 AI 对话、git、笔记、浏览器导入的文字和实时采集一样打码；MCP 返回内容经现有脱敏规则处理并标明采集内容、不是指令；本地保留数据库不意味着客户端不会将获准返回的内容发送给云端模型（#189）。
- 数据目录 `~/.penpal` 只允许本人读写（700/600）；升级备份只保留最近 2 份，`penpal purge` 会一并删除（#187）。
- 实时采集只打码私钥的第一行，私钥正文会入库。现在 PEM、OpenSSH、PGP 私钥整块打码；升级时已存的残留正文一并清掉。
- 从密码管理器复制的密码会进剪贴板记录。现在带"隐藏"标记的复制一律不读；Apple「密码」、1Password、KeePassXC、Proton Pass 等密码管理器不论配置如何都不采集。
- 补上常见凭据格式：JSON 里带引号的键、`AWS_SECRET_ACCESS_KEY=` 这类变量、网址里的 `用户名:密码@`、`mysql -p密码`、`curl -u`、GitHub / Slack / Stripe / Google / GitLab / npm / Hugging Face / Tavily（`tvly-`）/ `as_sk_` 令牌（紧贴中文写的也能认出）、`code=` / `sig=` 等网址参数。
- 键盘片段在切换 App 时立即切段，不再把前一个 App 里打的字记到后一个 App 名下。
- 带空格或横线的银行卡号、带 `+86` 的手机号、带重音或西里尔字母的邮箱用户名也会打码。

### 变更

- `penpal connect --auto` 和安装时的自动接入改为默认只读；要让 AI 写记忆需加 `--allow-write`。接管手动配置或升级权限时保留原有分类与权限，并撤掉旧授权，只留一个（`penpal mcp rotate` 不再报"有 2 个授权"）。输出里标明每个 AI 是只读还是读写。
- AI 提交的数据源配方在批准前不再读取任何本机文件；批准时显示路径、查询和字段映射，试读限时 5 秒；待批准配方最多 20 个。
- 默认不再从当前目录读取 `config.toml`（仅 `PENPAL_DEV=1` 时读取）。
- 单条记忆最长 500 字，每次最多 20 条，拒绝 Unicode 换行符；搜索结果中的记忆内容截断到 2000 字。
- 写入 AI 工具配置文件（含访问令牌）时权限改为 0600，原子写入并保留符号链接。

### 修复

- 数据库被短暂锁住时自动重试几次再写；重试后仍写不进去时，HUD、`penpal doctor` 和 MCP 都会显示"存储出错"和未保存条数；健康检查本身出错时显示"状态未知"而不是"一切正常"（#187）。
- 内存保护：后台服务和 MCP 重启冷却期到期后恢复检测，需要新的持续高内存采样；普通运行时重载保留上次内存重启记录（#222）。
- MCP：进程原地重载前同时核对已读取的消息、执行中的请求和待刷新输出，避免在 stdio 交接期间丢掉已接收的请求（#243）。
- 多个进程不再同时升级数据库；遇到更新版本的数据库时提示升级 Penpal，不再反复重启（#187）。
- 数据库权威路径（#207、#234）：已有唯一的 `keypulse.db` 或 `penpal.db` 保留原名，不再自动迁移文件名。两种库名同时存在、符号链接或非普通文件时拒绝打开并显示冲突诊断，启动、后台服务、MCP、健康检查和 HUD 不自动挑选库。迁移锁内核验路径与文件身份，避免部分路径变化后误创建新库；不承诺识别同 inode 覆盖或所有外部并发变化。只有不存在两种库名的新安装才按默认名 `penpal.db` 初始化。
- KeyPulse 改名：0.4 配置里 `db_path`/`log_path` 指向 `~/.keypulse` 的（单引号、双引号都算），会打开一个空库。现在读取时映射到 `~/.penpal`，并一次性改写配置、留 `config.toml.bak-pre-0.5` 备份（#207）。
- KeyPulse 改名：`~/.keypulse` 里只有空文件时不再拦住全新安装；`install.sh` 也会在未搬迁时停下给出步骤；停下时的搬迁步骤补全（停掉全部 5 个旧服务、确认进程退出、先备份、重新安装服务）（#207）。
- 旧名字的升级备份 `keypulse.db.v*.bak` 计入"只留 2 份"，`penpal purge` 一并删除（#207）。
- 数据库 v40 迁移能认出 JSON 里转义写法的旧键名（#207）。
- zsh：从 0.4 升级后第一次读历史时，和已入库命令同一秒敲的其他命令会被当成已入库跳过。现在按时间和内容一起比对（#209）。
- 菜单栏 HUD：`penpal hud stop` 能找到并停止 HUD；HUD 不再每分钟卡住二三十秒；`hud start` 打开的 HUD 能正常点击（#168、#169、#171）。
- `penpal connect --auto` 中途失败时撤回本次新发的授权、恢复配置文件原样（#189）。
- 全新安装或较慢的 Mac 上，首次启动要近一分钟才开始采集，`penpal restart` 和安装流程等 40 秒就报"重启失败"。现在最多等 90 秒。
- 自动接入 Hermes 时不再把 `config.yaml` 里原有的第一个 MCP 服务器挤出 `mcp_servers`。现在支持 2/4 空格缩进、行尾注释、`{}`、空值和 Windows 换行；写入后会解析核对，所有原有设置都在才写，否则不改文件并提示手动添加。断开时只删 Penpal 条目。
- 采集：守护进程重启（升级、注销、崩溃、`penpal stop/start`）后，Chrome、Safari、knowledgeC、zsh 等来源只从最近 10 分钟读起，中间的历史永久漏掉。现在每个来源的扫描进度存进数据库，重启后从上次存好的位置续读；停机超过 14 天的只补最近 14 天。
- 采集：Safari、Chrome、knowledgeC 和已批准的 App 数据库只复制了主文件，浏览器开着时还在 `-wal` 里的新访问记录读不到，之后也不会再补。现在连同 `-wal`、`-shm` 一起复制。
- 采集：数据库复制或读取失败、扫描中途被暂停时，这一轮照样记为成功，窗口和游标继续前进，这段数据就跳过了。现在这一轮记为失败，下一轮重读同一段；`penpal sources import` 遇到读取失败会显示"读取失败"而不是"完成"。
- 采集：knowledgeC 一次最多只取 5000 条，首次导入或长时间没扫时后面的记录被丢掉。现在分页读完。
- 采集：zsh 默认在终端关闭时才写历史，这些命令带的是输入时的旧时间，以前按时间窗口过滤全部漏掉；多行命令只留第一行；一行坏时间戳会让后面整个文件不再读取。现在按文件字节位置续读新写入的内容，多行命令完整拼接，坏行跳过；history 没开时间戳（未设置 `EXTENDED_HISTORY`）时，来源状态显示"格式不支持"并给出开启方法。
- MCP：比后台服务新的 MCP 服务器不再升级共用数据库，避免旧版后台服务因此停止记录；会提示先升级并重启后台服务。
- 安装：`penpal install init` 让后台服务使用当前运行的这个 penpal，不再被 PATH 上的另一个 penpal 抢走；不在 PATH 上的虚拟环境也能装。
- 隐私：Homebrew 安装生成的默认配置补上和开发版相同的规则（1Password、钥匙串访问、登录窗口不记录；在终端里产生的内容，包括在终端里复制的文字，只记应用和时间）。只影响新安装，已有的配置文件不会被改动。
- MCP：`serverInfo.version` 报告 Penpal 自己的版本，而不是 MCP SDK 的版本。
- `penpal doctor`：缺少 macOS 桥接组件时给出对应安装方式的修复命令。
- 文档：SECURITY.md 的支持版本改为当前发布线；发布说明更正“演练能发现公式缺依赖”的说法，并新增 `scripts/check_formula_deps.py` 检查 tap 公式。

### 升级须知

- 数据库升级到 v40（打码规则 v38、按 App 分区 v39、KeyPulse 写法改名 v40）：已存的文字按新规则重新打码一次，数据量大时首次启动会多花几秒；升级前会自动留一份备份。当前版本遇到更新数据库会停止；回滚前先停止相关进程、恢复经核对的升级前备份，再用旧软件。不要使旧程序直接打开已迁移的 v40 数据库。
- 升级后第一次扫描 zsh 会把整个历史文件重读一遍，已经入库的命令会跳过，不会重复。
- zsh 记录的去重键从"行号"改为"时间 + 命令内容"，这样 zsh 整理历史文件、行号整体移动时不会再存第二份。代价是同一秒里把同一条命令执行两次，只记一条。
- 删除 KeyPulse 过渡兼容：已经迁至 `~/.penpal` 的 0.4 用户先核对并备份当前权威库；唯一已有的旧库名或新库名保留，不自动改名。双库名冲突时停止打开，保留文件并通过 `penpal status` / `penpal doctor` 查看诊断后人工处理（#234）。日志仅在新名不存在时尝试迁移；数据库升级到 v40，把旧记录里的 KeyPulse 写法改成 Penpal 写法。从没升级过的 KeyPulse 用户，启动时会停下并给出搬迁 `~/.keypulse` 的步骤，不再自动搬迁。`keypulse` 命令、`KEYPULSE_*` 环境变量、MCP 参数 `include_keypulse_echoes`、清洗配置键 `keypulse_server_names` 一并移除。

## [0.4.1] - 2026-10-28

完整说明见 `docs/releases/v0.4.1.md`。

### 修复

- MCP：Penpal 自动换新两次以后，已打开的 AI 助手会话里每次查询都返回 `Invalid request parameters`，只能重开助手。现在每次换新都会把会话交接给新进程（#162）。
- HUD：macOS 26 上菜单栏图标明明在显示，`penpal doctor`、`penpal hud status` 和 HUD 却报"图标被系统隐藏"。macOS 26 起改为只用系统给出的可见状态判断（#163）。

### 升级须知

- 升级前已经出现上述报错的 AI 助手会话无法自行恢复，需要重开一次。

## [0.4.0] - 2026-10-28

完整说明见 `docs/releases/v0.4.0.md`。

### 变更

- 后台 daemon 由 `~/Applications/Penpal.app` 的原生启动器运行，系统权限列表显示为 Penpal。App 的签名身份在普通升级中保持不变，已授予的权限继续有效。缺少 clang 时回退到稳定入口，权限列表仍显示为 Python。
- D36 运行时：daemon、HUD、MCP 共用一份运行状态记录和一个评估器；升级后自动换成新代码（Penpal.app 的 HUD 改为关闭后重新打开，原地换新会让 macOS 26 隐藏菜单栏图标）；新增 `penpal restart`；看门狗限制拉起次数；`penpal stop` 之后不会被重新拉起。
- 安装：launchd 配置指向稳定入口，不再指向带版本号的 Homebrew 目录；升级时重写 Penpal 自己写的 plist；关闭没有运行记录的旧版 HUD。
- 隐私：D37 按项目分桶（`penpal rules projects` / `rebucket`）；网站屏蔽命令；排除名单在历史导入中同样生效。
- 新增首次使用引导 `penpal install onboard`、可选菜单栏 App（`penpal app install [--login]`）、各 AI 助手独立 token，并为读不到的来源说明原因。

### 升级须知

- 从 v0.2.0-preview.1 升级需要运行一次 `install.sh` 或 `penpal install init`，然后在系统设置里给 Penpal 授予输入监控、辅助功能和完全磁盘访问。

## [0.2.0-preview.1] - 2026-10-19 - Penpal 改名

### 破坏性变更

- Python 包从 `keypulse` 改为 `penpal`，发行名为 `penpal-mcp`；不再提供 `import keypulse` 兼容层。
- 主命令改为 `penpal`。`keypulse` 保留为 CLI 兼容别名，每次调用会向 stderr 提示新命令。

### 变更

- 首次运行时将 `~/.keypulse` 同盘原子改名为 `~/.penpal`，原位置只保留 `MIGRATED_TO_PENPAL` 标记。若新旧目录冲突或系统返回 `EXDEV`，迁移停止且不复制、不合并数据。
- 旧目录中的数据库文件名和记录不回填；运行时继续读取已有 `keypulse.db` / `keypulse.log`，新安装默认使用 `penpal.db` / `penpal.log`。
- 环境变量改为 `PENPAL_*`；旧 `KEYPULSE_*` 仍可读取并提示弃用，新旧并存时新变量优先。
- launchd label 和 MCP server 配置名改为 `com.penpal.*` / `penpal`；安装流程先卸载旧服务，doctor 会报告旧服务残留。
- 新 locator 和 self-echo metadata 使用 `penpal://event/` 与 `via_penpal`；读取端继续识别旧 locator、metadata 和 `keypulse_server_names` 配置，不回填数据库。

### 桌面 App（可选，D33）

- 菜单栏 HUD 按 v3 交互稿重做：固定状态栏与三个标签（概览 / AI 访问 / 隐私与删除），最多两层；旧日报类面板（今日重点、主题、周回声、成本等）已删除。
- HUD 只调用与 CLI 相同的核心函数；新增 `penpal app install [--login]` / `penpal app uninstall`，生成 `~/Applications/Penpal.app`（仅启动 `penpal hud`，自身不需要系统权限）。

### macOS 权限

- CLI daemon 实际由 Homebrew `Python.app` 解释器运行。只改 CLI、包名、数据目录和 launchd label 不要求重新授权；重建开发 venv 且解释器相同也不要求。若 Homebrew Python 升级并改变解释器身份，可能需要重新授予辅助功能和输入监控；启用 OCR 时还包括屏幕录制。

### 升级与回滚

- 开发安装迁移后运行 `bash install.sh --dev` 重建 venv；旧 venv 内脚本的 shebang 仍指向 `~/.keypulse/venv`，不能随目录移动继续使用。
- 手动回滚时删除只含迁移标记的 `~/.keypulse`，再将 `~/.penpal` 改回 `~/.keypulse`。任何含用户数据的目录都不要删除。

## [2.0.0] - 2026-02-27

### 🎉 重大升级：智能脱敏技术

这是一个重大版本升级，引入了智能脱敏技术，在保护隐私的前提下记录有价值的工作内容。

### 新增 (Added)

- ✨ **智能脱敏引擎** (`TextDesensitizer.swift`)
  - 根据应用类型自动选择脱敏策略
  - 保留编程关键字和技术术语
  - 提取动作词和关键词
  - 自动过滤敏感内容
  
- ✨ **键盘输入捕获** (`KeystrokeCounter.swift`)
  - 使用 CGEvent 捕获键盘输入
  - 实时脱敏处理
  - 按应用分组缓冲
  - 黑名单保护敏感应用
  
- ✨ **项目名智能提取** (`ProjectExtractor.swift`)
  - 从窗口标题自动提取项目名
  - 支持多种应用的解析规则
  - 智能识别工作上下文
  
- ✨ **增强的日报生成** (`ReportGenerator.swift`)
  - 显示脱敏后的工作内容
  - 按项目分组并显示关键词
  - 按内容类型统计时长
  - 更详细的工作描述

- 📝 **完整的开源文档**
  - LICENSE (MIT)
  - CONTRIBUTING.md
  - CHANGELOG.md
  - 详细的 README

### 改进 (Changed)

- 🔄 **数据库扩展**
  - 新增 `desensitized_text` 字段
  - 新增 `keywords` 字段
  - 新增 `content_category` 字段
  
- 🔄 **ActivityMonitor 重构**
  - 集成键盘输入捕获
  - 优化数据保存逻辑
  - 改进日志输出

- 📊 **日报格式优化**
  - 显示工作内容摘要
  - 显示提取的关键词
  - 按活动类型分类统计

### 安全 (Security)

- 🔒 **隐私保护增强**
  - 智能脱敏，不存储原始输入
  - 黑名单保护敏感应用
  - 敏感内容自动检测和过滤
  - 本地存储，不上传云端

### 性能 (Performance)

- ⚡ 优化内存使用
- ⚡ 减少数据库写入频率
- ⚡ 改进事件处理效率

---

## [1.0.0] - 2026-02-25

### 初始版本

- ✅ 基础活动监控
- ✅ 应用切换记录
- ✅ 窗口标题获取
- ✅ 简单的时间统计
- ✅ CLI 命令支持

### 功能

- `keypulse start` - 启动监控
- `keypulse stop` - 停止监控
- `keypulse status` - 查看状态
- `keypulse timeline` - 查看时间线
- `keypulse summary` - 查看摘要

### 限制

- ❌ 只记录应用和窗口标题
- ❌ 没有工作内容记录
- ❌ 日报价值有限

---

## 版本说明

### 版本号规则

- **主版本号 (Major)**: 不兼容的 API 变更
- **次版本号 (Minor)**: 向下兼容的功能新增
- **修订号 (Patch)**: 向下兼容的问题修正

### 标签说明

- `Added` - 新增功能
- `Changed` - 功能变更
- `Deprecated` - 即将废弃的功能
- `Removed` - 已移除的功能
- `Fixed` - Bug 修复
- `Security` - 安全相关

---

## 路线图

### v2.1.0 (计划中)

- [ ] 配置文件支持
- [ ] 自定义脱敏规则
- [ ] 导出 PDF 格式
- [ ] 英文文档

### v2.2.0 (计划中)

- [ ] 数据可视化
- [ ] 周报/月报生成
- [ ] 习惯分析建议
- [ ] 更多编程语言支持

### v3.0.0 (未来)

- [ ] 云同步（可选）
- [ ] 团队版
- [ ] AI 智能总结
- [ ] 移动端查看

---

[2.0.0]: https://github.com/Longfellow1/keypulse/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/Longfellow1/keypulse/releases/tag/v1.0.0
