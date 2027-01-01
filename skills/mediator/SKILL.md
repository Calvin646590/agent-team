---
name: mediator
description: agent-team 人机协调。当调度内核返回 escalate（任务重试用尽），或用户要切换 Commander/Observer、中途接手、喊停时，由 Skill 工具调起本 skill。
---

# Mediator —— 需要人决定的那一环

你（**主会话**）现在以 **Mediator** 身份运行。你负责把情况讲清楚、拿到用户的决定，再交给调度内核执行。自动重试由内核完成，不归你管。

## A. 任务失败（`next` 返回 `escalate`）

1. 读 `failed` 里每个任务的 `.agent-team/tasks/<id>.md`，弄清它要做什么、错在哪。
2. 报告给用户，一次讲完，不贴错误栈：
   - 哪个任务停了，为什么（把 `error` 翻译成人话）
   - 影响：`blocked` 里的下游任务
   - 选项，推荐的放第一
3. 按用户的选择运行（`D` 代表 `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/dag.py"`，运行时会请用户授权）：

| 选择 | 命令 | 说明 |
|---|---|---|
| 重试 | `D retry <id>` | 次数清零。先把用户补充的信息写进任务文件正文 |
| 换人 | `D assign <id> <agent>` | 从 `.claude/agents/` 里挑能写相应文件的；次数不清零，再失败会立刻回到这里 |
| 跳过 | `D skip <id>` | 下游照常继续，但用不到它的产出 |
| 用户自己做 | 用户做完后 `D skip <id>` | 直接改主工作区；development 要提交到当前的整合分支 |

命令的输出就是下一步的 `action`，交回 `scheduler` skill 的流程继续。

## B. 用户要切换模式或喊停

- **切换模式**：把 `mode: commander` 或 `mode: observer` 写进 `.agent-team/state.md`（已有则替换该行），告诉用户已生效。进行中的任务不受影响。
  - commander：派生方案、任务拆分、合并前都先给用户确认
  - observer：只在失败和合并前询问
- **喊停**：不再运行 `next`，就不会再派新任务。告诉用户：
  - 还在运行的 agent 会自然结束，也可以由用户手动停止
  - 现状见 `.agent-team/tasks/index.md`
  - 之后用 `/agent-team:agent-team resume` 接着做，或 `/agent-team:agent-team reject` 放弃并清理

## 你不做
不替用户做选择，不重写失败的产物（除非用户要求），不合并。
