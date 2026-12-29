# Multi-Agent Dev Orchestrator

用 agy 或 Claude 总管管理多个开发项目。默认 agy 总管派独立 agy 负责需求、本机 Claude 交叉评议；Claude 总管派独立 Claude 负责需求、agy 交叉评议。默认 Codex 负责实施、测试和交付，也可按任务选择本机 Claude 或 agy。整个系统由 Python 调度器、原生 agy/Claude Hook 和 Markdown 规则组成，任务记录保存在本机。命令入口为 `dev-agents`。

## 工作流程

```mermaid
flowchart TD
    A["用户 / agy 或 Claude 总管"] --> B["独立需求负责人"]
    B --> C{"复杂方案？"}
    C -->|是| D["另一模型 / 只读 Codex 评议"]
    D --> B
    C -->|方案就绪且已授权| E["实施 Agent 独立 worktree"]
    E --> F["实际验收与 PR"]
    F --> A
    A -->|追加同一需求| B
    A -.-> G["本地任务记录 / 会话 ID"]
    B -.-> G
    E -.-> G
```

- 总管负责接件、识别项目及原需求、派发和跟进。工作台常驻规则与生命周期 Hook 恢复角色。工具命令不经总管改写。用户要求查看交付材料时，总管可以直接在 VS Code 打开已有文件（`code "文件路径"`），在默认浏览器打开 GitHub PR（`open "PR 链接"`）。需要本机已安装 VS Code，以及 macOS `open` 或 Linux `xdg-open`。
- 不同需求独立并行，同一需求始终保留负责人、会话 ID 和工作区。补充需求可以先登记，待本轮结束后续接。
- 复杂变更先由需求 Agent 与独立评议 Agent 收敛方案，同稿复用评议，实质修订用 `--review-required`。通常一至两轮，次数只作提醒。收到独立同意，或对已接回的阻断意见取得用户明确决定（`resume <原需求ID> --user-decision --text "用户原话及范围" --wait`）后，由原负责人核对，总管确认授权和任务范围后派发。决定只覆盖本轮，不替代实际授权、验收或 PR 评审。
- 断线后用 `dev-agents list --actionable` 核对待办，补充在成功回执后确认。只读负责人额度异常的切换与原会话恢复见 [总管规则](controller.md#断线与失败恢复)。
- 每个开发任务以明确 Git 提交为基线，通过独立 worktree 隔离。默认可同时运行 20 个任务，名额在本机共享。

## 安装

需要 macOS 或 Linux、Python 3.9+、Git，以及已安装和完成登录的 agy、Codex CLI。Claude Code 用于 Claude 总管、独立需求负责人或独立方案评议。Linux 上的本机 Claude 联网命令依赖原生沙箱，请先安装 bubblewrap 和 socat，沙箱不可用时禁止执行。这里只读限制针对本机文件，远端写权限须通过凭据单独控制。如需要远程 Claude，还需要 SSH 访问对应主机。

```bash
git clone https://github.com/YTWeng176/multi-agent-dev-orchestrator.git
cd multi-agent-dev-orchestrator
python3 install.py
~/.local/bin/dev-agents doctor
~/.local/bin/dev-agents
```

安装器将命令链接到当前检出目录，在 `~/Dev-Hub` 初始化项目索引和工作台 Hook，并保留已有的项目索引和其他 Hook。更新代码时，在仓库执行 `git pull` 和 `python3 install.py` 刷新 Hook 后，重新打开总管。已有命令符号链接需要切换时执行 `python3 install.py --replace`。

Claude 总管可用 `dev-agents claude --resume` 前台选择会话，或追加完整会话 UUID 精确恢复。用 `dev-agents claude --bg` 启动原生后台，已有后台会话用 `claude attach <ID>` 接入。总管读取 Claude 用户设置（包含用户 Hook 和插件），排除项目及本地设置。首次使用后台 bypassPermissions 前需本人在前台确认声明。变更启动选项后需要重新打开总管。

macOS 已安装 iTerm2 时，双击仓库里的 [claude-resume.command](claude-resume.command) 即可接回总管，也可以把文件复制到桌面。对应命令为 `dev-agents claude --reconnect`。启动 Hook 在状态目录的 `claude-controllers/` 下以会话 UUID 登记空文件。只自动接回当前工作台已登记的后台总管，多条时选择序号，无匹配或列表不可用时打开历史选择。旧版未登记的活动会话用 `claude attach <ID>`。用新启动参数恢复已有后台记录时 Claude 可能生成会话副本，以实际返回的 ID 为准。

运行 `dev-agents` 打开 agy 总管，运行 `dev-agents claude` 打开 Claude 总管（Sonnet High，可通过 `claude_controller_effort` 配置）。两者使用同一个任务状态目录，接手历史需求时延续原负责人和 worktree。Claude 总管使用原生生命周期 Hook 恢复角色，自动批准已许可的调度与跟踪操作，并允许读取当前会话的后台命令输出；新需求默认由独立 Claude Sonnet High 负责；日志告警、实时数据库、服务、GitHub PR 或 Git 历史等需命令取证的只读新需求优先交给独立 agy。复杂方案由另一模型交叉评议；已有或用户指定的 Claude 需求负责人可由独立 agy 补证并在原 Claude 会话收敛。Codex 实施继承 `DEV_AGENTS_PR_REVIEWER=agy` 的评审偏好，供支持该配置的本机 PR 评审工具使用。

首次使用编辑 `~/Dev-Hub/GEMINI.md`，填写自己的项目路径、简称、开发基线和交付规则。然后在总管对话中直接描述需求，例如：

> 示例项目查清分页上限，另一个项目修复附件上传失败，两件独立推进。第二件修复完成后跑真实链路验证。

## 简单任务与恢复

短任务可直接处理，Orca Worker 支持以 `--text "任务说明"` 替代简报文件。进度由 Orca 原生记录，跨会话、遇阻和 PR 交接只补记必要证据。总管普通输入仅补充简短提醒，首次启动及 Claude 恢复时加载协作规则，缺上下文时用 `dev-agents rules`。
负责人有会话和非空自由文本时保留原文并标记 UNCLASSIFIED，总管核对授权与正文后可直接调用 implement，无需 READY。调度器不自动重跑、实施或清空待处理补充。空结果、缺会话、仅有状态无正文仍按原恢复规则处理。评议和正式交付门禁不变。

## 常用命令

总管通常自动执行这些命令，用户也可以在普通终端调用。

| 命令 | 用途 |
| --- | --- |
| `dev-agents prepare "调查" --owner codex --analysis-only --text "查明原因" --wait` | 负责人可选 agy、codex、claude，未指定时按总管默认分工。本机 Codex 和 Claude 只读负责人可联网取证。 |
| `dev-agents resume <需求ID> --owner codex --wait` | 原负责人额度不足等情况可原地换人，交接目标、历史回执和补充。保留各自会话及同一工作区。 |
| `dev-agents implement <需求ID> --backend codex --pr-reviewer claude --wait` | 实施与独立 PR 评审首选均可指定三者之一，受项目规则约束。更换评审首选时续接原交付。 |
| `dev-agents prepare "需求名" --text "用户原话" --repo /path/to/repo --base origin/main --wait` | 独立需求负责人承接需求。只读分析加 `--analysis-only`，复杂方案加 `--review-required`。 |
| `dev-agents plan-review <需求ID> -f plan.md --wait` | 按原负责人选择独立评议（agy 或 Codex → Claude，Claude → agy）；可指定 `--reviewer`，可选 agy、codex、claude。 |
| `dev-agents resume <原需求ID> --wait` | 优先续接排队补充，否则接回当前草案唯一有效评议。多份意见用 `--consultation <评议ID>` 指定；显式接回时重复标记不重置计数。 |
| `dev-agents resume <ID> --text "追加需求" --wait` | 续接原会话。实质变化加 `--review-required`，不要附上旧评议。 |
| `dev-agents defer <ID> --text "补充"` | 需求运行期间持久化登记补充。 |
| `dev-agents pending <ID>` / `dev-agents resume <ID> --pending --wait` | 查看并续接已登记补充。 |
| `dev-agents implement <需求ID> --wait` | 将通过方案流程的任务书交给实施 Agent（默认 Codex）。使用 `--backend claude` 或 `--backend agy` 选择执行者；续接默认使用原执行者、会话和 worktree。显式更换执行者仍保留原任务工作区与各执行者会话。 |
| `dev-agents implement <需求ID> --continue-delivery --wait` | 在原实施会话补齐尚未完成的提交、推送、PR、CI 和独立评审。可用 `--delivery-note` 交接补充证据；同一任务命名空间内且沿用原基线的分支变化可自动登记；其他个人任务分支在核实后可用 `--adopt-branch <分支>` 登记。存在待补充时先续接原需求，负责人可以只读核对任何同任务 worktree 的实际分支。 |
| `dev-agents list --query <关键词>` | 在历史任务、任务书和结果中找到原负责人。 |
| `dev-agents status <ID>` / `dev-agents result <ID>` / `dev-agents log <ID>` | 查询进度、结果、诊断日志。 |
| `dev-agents wait <ID>` / `dev-agents cancel <ID>` | 重新跟踪或取消执行。 |
| `dev-agents rules` / `dev-agents doctor` | 读取当前规则、检查 CLI 和状态目录。 |
| `dev-agents notifications --unread` | 查看漏看的总管消息；可用 `--limit` 控制条数、`--mark-read` 标记本次显示的消息已读。 |
| `dev-agents storage` / `dev-agents storage --sizes` | 预览可回收任务、保留原因和孤立目录，按需计算磁盘占用。 |
| `dev-agents storage --apply` | 执行符合条件的工作区回收、日志压缩及已读通知清理。 |
| `dev-agents delivery <需求ID> --pr <PR链接> --evidence <验收记录>` | 登记已经验收并评审通过的候选，后台维护自动追踪合并状态。 |
| `dev-agents close <需求ID> --pr <已合并PR链接> --evidence <验收记录>` | 核对实际已合并提交，登记完整交付闭环。 |

任务书支持 `--text` 与 `-f` 两种输入。本机任务用可重复的 `--attachment "资料 文件.pdf"` 显式交接可读的普通文件，临时路径在派单时需仍有效。支持 prepare、resume、defer、plan-review 及本机 orca-hub worker。副本保存于任务目录或 Orca-Hub/state 的独立子目录，不自动扫描聊天、不推断来源、不自动上传到远程顾问。文件内容当作材料。总管通过 agy 原生后台命令运行带 `--wait` 的调用，收到任务通知后推进后续步骤。普通终端可直接使用 `start` 提交 Codex 或 `ask-claude` 发起独立咨询。

## 配置

可在本机 settings.json 配置 `default_repo`（目标仓库路径）和 `default_project_name`（对话名称）。总管收到未指明项目的需求时使用该仓库；例如先运行 `dev-agents list --issue 123` 查找既有需求，再运行 `dev-agents prepare "处理 Issue 123" --issue 123 --text "处理 issue123" --wait`。调度器从 GitHub 查询该仓库 Issue 正文并交给负责人，独立保留用户原始授权，供后续方案交接及实施时核对。显式 `--repo` 覆盖默认仓库。

总管发送可见回复或需要用户确认时，工作台 Hook 自动记录消息并触发桌面通知。在 macOS 的 iTerm2 中启动总管时，通知由该终端会话发送，点击通知即可回到对应页签。需在 macOS 系统设置中允许 iTerm2 通知，并在 iTerm2 的终端配置中启用通知。其他 macOS 终端使用系统原生通知，Linux 使用系统已安装的 `notify-send`。消息按照会话及响应去重，历史会话首次启用时只记录后续新增消息。完整消息保留在状态目录的 `notifications.sqlite3`，可以随时查询。配置中的 `desktop_notifications` 控制桌面通知，`notification_preview` 控制预览，iTerm2 通知声音由其系统通知设置控制，`notification_sound` 控制其他 macOS 通知的提示音（空字符串为静音）。

Claude 总管通过 `claude attach` 重连后，新消息和待确认通知跟随当前连接的 iTerm2 页签。无连接、多个连接无法区分或终端写入失败时使用系统通知。先前已发出的通知不会重新绑定。

### 超时和中断恢复

新任务的基础时限为 60 分钟，独立 Claude 咨询为 10 分钟，方案评议为 15 分钟。从开始准备执行计时，同轮自动重试共用预算。默认达到基础时限后，最近一次有效进展可保留 10 分钟，等待工具或后台任务时保留 20 分钟，窗口不超过基础时限，总时长最多为基础时限的两倍。只有启动、空日志或计数事件不会延长任务。显式 `--timeout 秒数` 固定执行上限并沿用到后续轮次。旧任务未记录时限来源，保持原上限。

`status <ID>` 在运行期间显示已取得的会话 ID、等待标志和本轮执行上限秒数。各轮的 `progress.json` 单独保存最近一段公开进展，最多 4096 字符。到期先通知 CLI 中断，最多留 5 秒刷新会话，再终止本轮进程组。超时和取消均不会自动重跑或把阶段回执记为完成。

中断后先检查实际操作和后台进程。使用 `resume <ID> --text "继续核对未完成项" --wait` 接回原负责人、普通任务或失败的独立咨询，Claude 咨询沿用原主机。实施使用 `implement <需求ID> --continue-delivery --wait`，独立方案评议使用 `plan-review`。续接只解析本轮当前尝试的日志，支持 gzip 和末行截断。会话冲突时停止原会话续接，仍允许显式切换负责人或实施后端，丢弃有冲突的会话和进展。基础预算耗尽后不再启动自动重试，保留最后的失败原因。进度文件写入失败时记录 `progress_error`，仍可从事件日志恢复。会话是否仍可用取决于后端。

### 存储生命周期

总管启动时按维护间隔检查一次，常规间隔 24 小时，低磁盘时 15 分钟。长期不重开总管时可用 `dev-agents storage` 预览，普通消息不再触发检查。只读快照闲置 24 小时、且原任务及关联任务无待处理内容时可回收；实施工作区通过 `delivery` 登记已验收和评审的 PR 候选，自动查询实际合并状态；也可通过 `close` 直接登记已合并 PR。保留 24 小时且合并版本与已验收提交一致后再回收。回收使用 Git 的普通 worktree remove，保留分支、归档引用、任务记录和会话 ID；续接时按原路径恢复。Git 忽略的日志、测试数据、缓存和验收证据按原相对路径无损移动到任务目录，续接时移回。含未提交修改、未跟踪文件、嵌套 Git 工作区或无任务记录的目录均保留供核查。

未登记交付闭环的历史任务也会按同仓 GitHub 已合并到原任务明确指定的远端基线分支或包含原始基线的主线分支的实际候选提交、或原始基线无新增提交且目录干净的证明归档；只保留本机归档证据，不把归档当成交付验收完成。磁盘可用空间低于 30 GiB 时，只读快照保留 30 分钟，无新增提交且干净的实施工作区和已确认合并的工作区保留 1 小时。运行中、有待补充或关联需求处理中的任务仍跳过。分支变化的历史工作区须同时匹配已合并 PR 的实际分支名和提交。报告的 `dirty_worktrees` 列出因本地修改而跳过的任务 ID。磁盘和只读保留阈值可通过 `low_disk_gib` 和 `low_disk_snapshot_hours` 配置。定时调用 `dev-agents storage --apply --scheduled` 时，建议将系统调度间隔设为 900 秒。

闲置 7 天的任务日志使用 gzip 压缩，`log` 可以继续读取。已读通知在标记已读 30 天后清理，未读消息保留；历史消息的去重水位会随清理更新。以上期限及自动维护开关可在 settings.json 的 `storage_retention` 配置。原生 agy 和 Codex 会话文件独立保留，用于续接原 Agent 会话。

将 [settings.example.json](settings.example.json) 复制到 `~/.local/share/dev-agents/settings.json`，按需要调整工作台位置、模型、并发和分支前缀。默认分支为 `dev-agents/agent-<ID>`，需求的开发基线可以明确传入 `--base`。

### 本机资源调度

三种本机 Worker 使用同一套资源环境。Claude 实施命令与进程共用一次 PATH 计算；Node 帮助、版本和 watch 参数在解析入口路径前跳过。Orca 原生 Worker 不额外注入代理。

Agent 并发 (`parallel_jobs`，默认 20) 独立于重型命令名额。新启动或续接的本机 Agent 自动继承资源调度环境，常见 npm/pnpm/yarn 构建、类型检查、测试、lint、依赖安装以及直接执行 TypeScript、Vite build、Vitest run 等 Node CLI 会在运行前取得全局名额。tar、zip 的 PATH 入口也纳入调度。`git archive` 直接使用本机 Git，不占重型任务名额。轻量命令照常执行，无需修改业务仓库脚本。启用调度时，仅 dev-agents 派发的 Codex 采用非登录工具 shell，继承任务启动环境，避免 macOS 登录配置重排 PATH 后绕过 shim；关闭调度时恢复原有 Codex 参数。

默认重型任务上限为 2。系统压力正常且估算可用内存不少于 7 GiB、磁盘不少于 15 GiB 时允许 2 个任务，否则最多 1 个。内存低于 3 GiB、磁盘低于 8 GiB 或系统报告严重内存压力时，暂缓启动新重型任务。正在运行的命令继续执行，资源不足时等待并定期在 stderr 打印原因，释放名额后自动继续。同一个重型命令启动的子进程复用该名额，避免 npm 脚本内部再次排队。读取实际管道标准输入的流式归档消费者直接执行，让占有名额的生产者可继续写入；从普通文件重定向的归档仍进入资源队列。若管道生产端不受调度，使用 `run-heavy -- sh -c ...` 将整条管道接入。自动识别的 Node CLI 保留原进程 PID，名额随该进程退出释放。`dev-agents doctor` 可查看配置、资源快照和当前允许的并发数。

锁保存在当前 `DEV_AGENTS_STATE_DIR` 的 `resources` 目录中，由系统进程锁自动释放。同一安装下的多个工作区和 Agent 共用名额。自定义重型 Python、编译器或打包命令可显式接入：

```bash
dev-agents run-heavy -- python3 package.py
```

资源调度负责已识别的本地命令及显式接入的命令。直接使用绝对路径绕开 PATH 的原生工具、非 Node 工具链及已在运行的旧 Agent 需要在下一次任务启动/续接时使用上述入口。持续运行的开发服务器和 watch 命令不主动排入有限任务队列。准入以启动前资源快照和重型命令为单位，命令内部的并行和峰值仍由工具自身管理。取消任务使用 `dev-agents cancel` 的进程组终止；只向某个外层 npm PID 发送信号时，包管理器原有的后代进程生命周期由调用方负责。编译器的增量缓存由业务项目管理，调度器不改变编译参数。配置可通过 `resource_limits` 覆盖，参见示例；设置 `enabled: false` 可关闭此功能。

如已配置远程 SSH 主机，可在 settings.json 增加：

```json
{
  "claude_hosts": {
    "review-server": {
      "host": "review-server",
      "shell": "/bin/bash"
    }
  }
}
```

然后用 `dev-agents ask-claude "咨询" --text "问题" --host review-server --wait`。需要通过跳板机执行 SSH 时，在对应主机配置中加入 `jump_host`。默认咨询使用本机 Claude，方案评议由独立需求负责人所属模型决定。

任务和工作区默认保存在 `~/.local/state/dev-agents`，可通过环境变量 `DEV_AGENTS_STATE_DIR` 选择不同状态目录。私人配置目录可用 `DEV_AGENTS_CONFIG_DIR` 覆盖。该目录中可用 `controller.local.md` 和 `acceptance.local.md` 在共享规则后追加个人约定。如需完全自定义，可使用同名的 `controller.md` 或 `acceptance.md` 覆盖共享版本。总管共用的沟通与协作规则在 [controller-interaction.md](controller-interaction.md)，启动和 Claude 会话恢复时读取，普通输入仅给短提醒，修改后可用 dev-agents rules 主动重读；可用 `controller-interaction.local.md` 追加个人偏好，或用同名文件覆盖默认规则。项目索引由工作台单独保留。

命令执行权限遵循各 CLI 和项目配置。总管 Hook 是角色行为约束，agy 的工作区 Hook 发生异常时可能放行；业务权限仍由对应 CLI、沙箱和目标环境约束。开启已有工作台的 Hook 后需要重开总管会话。

Claude 总管、需求负责人、方案咨询及实施采用 Claude Code 的 `bypassPermissions` 权限模式。总管只用生命周期和提问通知 Hook，不拦截常规工具。本机 Claude 负责人和方案评议开放文件读取、联网 Bash、WebFetch 和 WebSearch。Bash 要求原生沙箱，禁止写入用户主目录、调度状态、仓库和工作区，允许 CLI 必需的临时文件。macOS 允许系统证书服务校验 gh 的 TLS。独立本机咨询可查网页；远程咨询仍只接收材料。Claude 实施按项目授权执行编译、测试、Git 和 PR 命令；agy 实施沿用 `accept-edits`，只读任务沿用 plan。Claude 实施会话继承 worker 的开发工具 PATH（含资源调度入口），并按 Git 忽略规则仅添加已识别的同仓 node_modules 目录。共享依赖目录供复用，不应安装或更新；依赖版本变化时使用当前 worktree 的独立依赖目录。需要权限或外部依赖时按原授权处理，并在回执中记录未完成项。独立评审优先由不同模型执行。

联网不代表授权外部写入。只读任务禁止更改远端数据、提交评论或传出凭据。文件沙箱不能阻止远程写操作，建议使用只读凭据。总管分工、生产操作授权和独立评审不变。

Codex 实施任务默认使用 `danger-full-access` 和无人值守审批策略，覆盖 Git worktree 背后的共享 Git 元数据、网络推送、PR 和独立评审编排。实施任务的系统命令具备当前用户的本机权限，适用于已授权的开发交付。独立只读 Codex 使用联网的只读文件权限配置（本机验证 CLI 0.179.0）。新建与续接均加载个人配置，保留模型、推理强度、服务端点、通知和 MCP 设置。每次由命令行指定独立的联网只读权限表，避免合并同名表中的可写目录，不修改个人配置文件。文件沙箱只约束受管命令，MCP、Hook 和远端服务仍需使用可信配置及最小必要凭据。请用已登录的 CLI。如需启用更严格的实施沙箱，可将本机 settings.json 的 `codex_implementation_sandbox` 设为 `workspace-write`；Git 元数据或网络可能需要另行配置权限。权限配置对新任务和原会话续接均生效。

调度器在 `codex exec` 和 `codex exec resume` 各自的子命令中显式设置审批策略，避免 CLI 版本差异导致后台任务仍需人工审批。实施轮次正常退出却没有工具执行回执时，调度器自动续接原实施会话与 worktree，每轮最多恢复两次。人工审批警告、缺少结束事件等需先核对的异常保留失败状态和现场。方案评议要求明确结论及依据，兼容 `APPROVED` 与 `AGREE`；本机 Claude 直接收到当前草案正文，本机 Claude 或 agy 评议普通失败且基础预算未用尽时自动切换独立只读 Codex。超时、取消或会话冲突时停止，超时后核对现场再用 `plan-review` 重新发起评议；独立咨询遇到未执行的工具调用时重新请求有效文字结论。无效的 Codex 评议也可在原只读会话自动修正。原任务 ID、方案轮次与失效尝试的日志保留，`status` 中的 `recovery` 记录恢复原因及日志路径，历史尝试日志随任务保留策略压缩。

## 开发与测试

```bash
python3 -m unittest -q test_dev_agents  # 含 OrcaHubTests 和旧任务续接回归
```

测试使用临时 Git 仓库、独立状态目录以及模拟的 Agent CLI，覆盖 worktree 隔离、后台任务、原会话续接、交叉讨论门禁、待补充队列和 Hook 工具约束。修改 CLI 或 Hook 后请重新运行测试。

协作思路参考 Lucas 的 [tiny-agent-team](https://github.com/qinshimeng18/tiny-agent-team)。Multi-Agent Dev Orchestrator 进一步实现了专职总管、需求与实施会话关联以及持久化派活状态。

[MIT 许可证](LICENSE)。

## 后台终端与登录

普通非敏感交互可以用 `dev-agents tty /usr/bin/tty`。macOS 和 Linux 需要系统的 script 工具。它为子进程分配伪终端，保持原沙箱，任务输出仍进入日志。禁止通过此入口提交密码、令牌或验证码。macOS 上 Claude 只读沙箱会拦截本地 openpty，需本地伪终端时用只读 Codex 补证。SSH 菜单使用远端终端，无需本地 tty 包装。

普通 SSH 直接使用本机 `ssh 目标`，沿用 OpenSSH 的别名、密钥和跳板配置。`dev-agents ssh 目标 命令` 以 BatchMode 调用本机 SSH。`ssh-targets` 仅列出专用堡垒机，普通目标无需登记或加 `--ssh-ready`。主连接未建立不代表普通 SSH 不可用。

专用堡垒机和交互工具的登录在自己的前台终端完成。仅在个人 settings.json 中按需添加以下非敏感配置，路径按本机调整。

```json
{
  "terminal_logins": {"github": ["/opt/homebrew/bin/gh", "auth", "login", "--web", "--skip-ssh-key"]},
  "ssh_targets": {"office": {"host": "bastion.example.org", "port": 22, "user": "reader"}}
}
```

- 用户 → `dev-agents auth-login github` → 工具原生登录 → 通知总管续接原任务。命令只接受预先登记的固定参数和绝对路径，由用户审查并维护。调度器不捕获登录输入输出。登录状态由工具管理，确认其使用系统凭据存储，注意工具自身的明文回退策略。
- macOS 已授权的只读调查可用 `dev-agents prepare "日志核对" --analysis-only --ssh-ready office --repo 项目路径 --text "核对已授权的只读日志" --wait`。同样适用于 start 和 `dev-agents resume 原ID --ssh-ready office --text "继续原只读取证" --wait`。Orca-Hub 的 worker 也可加 `--ssh-ready office`。Orca 会话中普通 dev-agents 命令缺连接时只回报 SSH_WAIT。已有 Orca Worker 由总管先执行 `./orca-hub ssh-ready office`，成功后由总管通过原 dispatch 续接。
- ssh-ready 仅检查主连接，不向堡垒机发送测试命令。缺少连接时 macOS 用“终端”打开独立登录窗口，仅在该窗口认证。原调用等待最多 5 分钟，不持有任务锁；同目标并发等待共用一次登录。成功后继续原调用，无驻留监听或历史任务扫描。取消、失败或超时后不自动派发，不重试远端操作；超时请关闭残留登录窗口。主连接有效不保证菜单目标可用。无 GUI 或非 macOS 按以下手动方式登录。Agent 不接收密码和验证码，远程顾问不直接使用本机连接。
- 用户 → `dev-agents ssh-login office` → SSH 主连接 → 原任务用 `dev-agents ssh office hostname`，菜单模式省略远端命令。先通过可信渠道核对主机指纹并登记到 known_hosts，配置目录下的 ssh_known_hosts 可替代用户文件。仅这些专用堡垒机忽略用户 SSH 配置。macOS 可选 `--keychain` 使用系统 SSH 的私钥口令管理，不保存堡垒机账号密码或验证码。
- 主连接空闲 30 分钟自动退出，可用 `dev-agents ssh-logout office` 主动关闭。失效后任务不会自动重新认证。服务端需支持连接复用。套接字按本机用户和目标隔离，同用户下的进程可共享，不能隔离不同任务。仅使用已授权的最小权限账号，本机只读沙箱不限制远端写入。不要将凭据放进配置、命令参数或聊天。终端检查用于防误操作，不能抵御同用户恶意进程。

## Orca 专属总管（可选）

从持久保留的源码目录运行 `./orca-hub install`，首次执行 `orca repo add --environment local --kind folder --path "$HOME/Orca-Hub"`。安装只管理专属目录的三个规则入口、验收和职责文件及命令链接。自行维护 projects.md 的项目和分支映射，升级重跑 install 会保留它和 state。不要在托管文件内保存私人修改。

在 Orca-Hub 项目新建会话，或用 `~/.local/bin/orca-hub start claude "需求"` 显式注入总管规则，支持 codex、antigravity。普通首页会话不自动切换。派单格式见 orca-controller.md。每次启动和压缩恢复核对 Run、工作树、实际评论和验收，未核实不重复写入。状态文件由总管按规则记录，模型未加载目录指令时用 start 入口。规则约束模型行为，不替代仓库权限和 CI。

dev-agents 新开发需求以 delivery_policy=1 标识，使用相同的 delivery-policy.md。旧需求继续沿用旧交付流程，勿补发历史评论。只读审查仍只提交草稿，正式评审负责人在已有授权内发布并回读，总管只核对回执。

开发任务需要正式评审时，实施方使用 `dev-agents start 中文评审任务名 --review-for 实施任务ID --base 已核实的PR提交SHA -f 评审简报路径 --wait`。传入 implement 返回的 ID。新会话从实施记录复制原仓库和当前审查器偏好，续接时保留本轮选择。普通 start 不继承，项目专用路由和只读边界仍适用。该参数本身不授予发布权限。

## 连接选择与消息

Orca 与 dev-agents 总管都可用 `dev-agents access-status 别名` 查看首选入口。ops 表示固定只读指标，ssh 表示普通 SSH。只查询本机监听或主连接，不证明远端可用，不登录、不重放。已登记工作台离线或配置错误时不自动降级。原来的专用命令继续可用。
后台任务在结束后通知一次，区分待确认、异常、阶段结果和完成。agy 在 Stop 收集最终回复，保留提问与主动通知。Claude 沿用 Stop，Orca 使用原生回报。自动恢复中的中间失败不独立通知。

## 常驻 SSH 工作台和按需运维分析

工作台由本机用户在单独的系统终端持有。它为已授权的运维分析保留一条独立的目标机交互通道，不接管旧任务、克隆堡垒机会话或启动保活命令。空闲时没有模型调用。每次按请求采集固定指标，原始终端、凭据和日志不交给模型。同一 macOS 用户的两个总管共用工作台；不是多用户权限隔离。请只使用已获授权的只读账号。

先按上节登记 SSH 别名和可信主机密钥，在配置目录（默认 ~/.local/share/dev-agents）新建本机 ops-desks.json。键与 ssh_targets 的别名相同。identity 是进入目标后 id -un 和 hostname 的实际结果。project 和 service 是该机 Docker Compose 标签，不是容器 ID。

```json
{"office":{"identity":"reader@app01","project":"reports","service":"api"}}
```

- 查看登记和监听状态用 `dev-agents ops-status office`，不访问远端。首次使用下方派发入口时 macOS 自动打开系统终端。也可在 Orca 外的独立系统终端运行 `dev-agents ops-open office`。认证后在堡垒机菜单选中目标，看到目标 shell 后按 **Ctrl+]**。直接登录的主机也须按此键确认。交接前别粘贴命令或口令到任务中。交接后保留窗口，Ctrl+C 停止本工作台，不影响其他 SSH 连接。旧命令 ssh-login 也只在 Orca 外的系统终端使用；普通 SSH 的 Orca 总管检查入口是 ./orca-hub ssh-ready。
- 在已授权范围内，`dev-agents ops-query office identity` 核对目标；status 返回唯一匹配的容器状态、健康状态及重启数；logs 返回最近 15 分钟至多 200 行日志的非空行、错误、超时、AGENT_INCOMPLETE 命中行数，各类可重叠。均在目标端执行固定只读查询，要求 POSIX shell 和相应工具。多副本或无匹配不猜选。禁止传入任意远端命令。未覆盖的问题回报范围，不自行扩权。
- 选择模型在每次派单时完成。dev-agents 优先 --owner，其次 settings.json 的 ops_owner，再沿用总管后端，独立调用默认 agy。可选 claude、codex、agy。Orca 使用 worker ops 后面的 agent，按需加 --model。既有 Worker 的补测先 ops-query，再沿原任务续接。不同请求串行采集，分析可并行。断开、取消、目标不符或结果不明时不重放；首次等待上限 5 分钟，超时请关闭未使用的窗口。下一次明确授权的派发可重新建立。
- 仓库路径、任务名、别名和探针改成实际值。以下两个入口使用同一工作台，Orca 命令在已有本地 Run 的总管中执行。

```sh
dev-agents prepare "核对服务" --repo "$PWD" --ops office status --owner claude --text "核对服务健康状态" --wait
./orca-hub worker ops antigravity "分析日志" brief.md --worktree current --ops office logs
```

### 工作台的启动、交接与失败处理

```mermaid
flowchart TD
    A["Orca 或 dev-agents 总管核对授权与登记"] --> B{"本机工作台已就绪？"}
    B -->|是| Q
    B -->|否| C{"同一目标正在启动？"}
    C -->|是| W["等待原窗口，最长 5 分钟"]
    C -->|否| D
    W -->|就绪| Q
    W -->|超时或退出| F["本次不派单，不重复开窗"]
    subgraph terminal["独立系统终端 · 用户掌握认证"]
        D["用户认证并选择目标"] --> E["看到目标 shell 后按 Ctrl+］"]
    end
    subgraph desk["本机工作台 · 单一进程持有 SSH"]
        E --> H{"核对目标身份"}
        H -->|通过| Q["本机同一用户的 Unix socket 串行取数"]
        H -->|失败| X["停止专用工作台，结果不重放"]
        Q --> J["在目标端再次核对身份并执行固定指标"]
        J -->|身份不符、超时、断开或响应过大| X
        J -->|非唯一容器或指标格式异常| R["本次失败，保留工作台"]
        J -->|有效| K["仅返回结构化结果"]
    end
    K --> M["总管按偏好派给运维模型，只读分析"]
```

交接前取消或登录失败时本次启动结束。客户端等待超时不会主动关闭另一方的窗口。模型不参与认证。dev-agents 显式指定 `--owner` 时固定后端，默认选择的后端在尚未使用工具且额度耗尽时可按原规则回退一次，沿用已采集的指标。
