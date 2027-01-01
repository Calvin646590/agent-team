---
description: agent-team 强制入口。/agent-team start <任务> 走 Coordinator → Scheduler → Merger 全流程（不许自己直接做）；还支持 init / status / mode / accept / reject / resume。
argument-hint: init [kind] | start <任务描述> | status | mode <commander|observer> | accept | reject | resume
allowed-tools: [Read, Glob, Grep, Agent, Skill, "Edit(.agent-team/**)"]
---

# /agent-team

用户**显式要求**用 agent-team 框架。本次参数：`$ARGUMENTS`，按第一个词处理。

下文的 `D` 代表 `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/dag.py"`，在项目目录内运行。它输出 `error` 时，把原因告诉用户并按它处理，不要绕过它手动操作。需要用户决定的命令（accept / reject / retry / skip / assign）会弹出授权提示，这是有意的。

## `init [kind]`
给还没配置的项目写好 `team-config` 和业务 agent。先看项目、再提方案，用户确认后才动手：

1. 先读 `${CLAUDE_PLUGIN_ROOT}/README.md` 的"快速开始"，了解配置和 agent 的写法；再读项目的 README、目录结构和 `package.json` 之类的文件，判断 `kind`（带了参数就用参数）：`development` 写代码 / `content` 写内容 / `research` 调研 / `office` 办公。
2. 提议 2–4 个角色，每个一句话职责和写入范围（`files_scope.write`）。范围按项目真实的目录来定，互不重叠，合起来覆盖要产出的文件；只读的角色写 `[]`。已有的 agent 直接沿用。
3. 用户确认后再写：
   - README 末尾追加 `team-config` 代码块，没有 README 就新建；已有 `team-config` 就不动
   - 每个角色一个 `.claude/agents/<name>.md`，`name` 和 `description` 必填，正文写清职责、风格和不做什么；同名文件不覆盖
4. 运行 `D check`，按 `problems` 修到没有为止。development 还要请用户先提交这些文件。
5. 告诉用户：**新开一个会话**后用 `start` 开始。新建的 agent 在当前会话里用不了。

## `start <任务描述>`

你**不得自己把任务做掉**，也不得跳过框架随手派几个 agent。依次：

1. `.agent-team/tasks/` 里已有任务文件，说明上一轮还没结束：先问用户要 `resume` 还是 `reject`，不要混在一起。
2. 用 Skill 工具加载 `coordinator`，按它的协议判断是否值得用 team、读配置、决定派哪些 agent。觉得单个 agent 更划算时**问用户**，不要默默自己干。
3. 用 Skill 工具加载 `scheduler`，拆任务并推进到 `present`。
4. 把候选交给用户。

## `status`
读 `.agent-team/tasks/index.md` 和 `.agent-team/log.md` 末尾，告诉用户进度、正在做什么、卡在哪里。没有任务文件就说明当前没有进行中的任务。

## `mode <commander|observer>`
用 Skill 工具加载 `mediator`，切换模式。

## `accept`
运行 `D accept`。

- 候选质量不是 `passed`，或会覆盖用户在运行期间改过的文件时，它会拒绝并列出全部原因。逐条讲清楚，用户**明确接受**后才能用 `D accept --force`。
- 成功后告诉用户改动去了哪里（`merged_into` / `applied`；dry-run 没有生效，成果在 `branch` / `outputs`）、旧版备份在哪（`backup`）、有什么被保留下来没清理（`kept`）。
- 有 `external_actions` 时照 `external_hint` 处理。

## `reject`
运行 `D reject`。它提示有 agent 可能还在运行时，先确认都已停止，再用 `D reject --force`。

主工作区回到开始前的状态，记录归档在 `history`。告诉用户放弃的成果怎么找回：内容类在 `discarded`，代码类按 `.agent-team/log.md` 里 `drop branch` 一行的提交号 `git branch <名字> <提交号>`。office 的产物本来就写在主工作区，按输出的 `snapshots` 告诉用户如何还原。

## `resume`
用 Skill 工具加载 `scheduler`，跳过拆任务，直接从 `next` 开始。`next` 若在等待上次会话派出的 agent，它们已经随会话结束，运行 `D retry <id>...` 重新派发。没有任务文件时，提示用户用 `start`。

---

无参数或无法识别时，提示用法：`/agent-team:agent-team init [kind] | start <任务> | status | mode <commander|observer> | accept | reject | resume`。
