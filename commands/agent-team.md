---
description: agent-team 强制入口。/agent-team start <任务> 走 Coordinator → Scheduler → Merger 全流程（不许自己直接做）；还支持 status / mode / accept / reject / resume。
argument-hint: start <任务描述> | status | mode <commander|observer> | accept | reject | resume
allowed-tools: [Read, Write, Edit, Bash, Glob, Grep, Agent, Skill]
---

# /agent-team

用户**显式要求**用 agent-team 框架。本次参数：`$ARGUMENTS`，按第一个词处理。

下文的 `D` 代表 `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/dag.py"`，在项目目录内运行。它输出 `error` 时，把原因告诉用户并按它处理，不要绕过它手动操作。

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

- 候选质量不是 `passed`，或主工作区的文件在运行期间被改过时，它会拒绝并说明原因。把原因讲清楚，用户**明确接受**后才能用 `D accept --force`。
- 成功后告诉用户改动去了哪里（`merged_into` / `applied`）、旧版备份在哪（`backup`）、有什么被保留下来没清理（`kept`）。
- 有 `external_actions` 时：`apply_policy` 是 `dry-run` 就只列出来；否则逐条征得用户同意后再执行。

## `reject`
确认没有 agent 还在运行，然后运行 `D reject`。主工作区回到开始前的状态，隔离工作区被清理，记录归档在 `history`。office 的产物本来就写在主工作区，按输出的 `snapshots` 告诉用户如何还原。

## `resume`
用 Skill 工具加载 `scheduler`，跳过拆任务，直接从 `next` 开始。`next` 若在等待上次会话派出的 agent，它们已经随会话结束，运行 `D retry <id>...` 重新派发。没有任务文件时，提示用户用 `start`。

---

无参数或无法识别时，提示用法：`/agent-team start <任务> | status | mode <commander|observer> | accept | reject | resume`。
