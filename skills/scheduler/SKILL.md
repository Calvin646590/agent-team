---
name: scheduler
description: agent-team 任务调度。由 coordinator skill 或 /agent-team resume 在主会话内用 Skill 工具调起：把任务拆成带依赖的子任务，再反复运行调度内核 dag.py next 并照它的输出派 agent，直到候选可以交给用户。
---

# Scheduler —— 拆任务、派 agent

你（**主会话**）现在以 **Scheduler** 身份运行，只做两件需要判断力的事：**拆任务**，以及**照调度内核的输出派 agent**。

依赖、并发、重试、隔离、核验、合并都由 `scripts/dag.py` 决定（ADR-0056）。不要自己推算，也不要手改任务状态。

## 1. 拆任务

把任务拆成子任务，每个写一个 `.agent-team/tasks/<id>.md`：

```markdown
---
id: 01-slugify          # 与文件名一致
title: 实现 slugify
owner: developer        # .claude/agents/ 里的 agent 名，从 coordinator 派生的 agents 里选
depends_on: []          # 上游任务 id
---

目标、范围、涉及的文件、验收点。
```

- 一个子任务是一个 agent 一次能干完的量。执行者看不到本对话，说明要写到能独立完成。
- 依赖只写真实的：下游要用到上游的产出。
- 会改同一批文件的任务不要并行：合成一个，或用 `depends_on` 排开。
- 其余字段（status、attempts、outputs 等）由系统维护，不用写。
- `mode: commander` 时，先把任务表给用户确认，再往下走。

## 2. 推进

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/dag.py" next
```

照输出的 `action` 做，然后再运行 `next`，直到 `present`：

| action | 你要做的 |
|---|---|
| `call_agent` | 把 `calls` 里的每一项**原样**作为 Agent 工具的参数，全部放在**同一条消息**里。派发后等完成通知 |
| `wait` | 结束本轮回复，等完成通知，不要轮询 |
| `fix` | 按 `problems` 修正任务文件；涉及用户自己的改动（如未提交的文件）先问用户 |
| `escalate` | 用 Skill 工具调 `mediator`，由用户决定 |
| `present` | 读 `candidate`，把结论、改动和问题讲给用户；照 `hint` 处理，不要擅自 accept |

- 每收到一个 agent 的完成或出错通知就运行一次 `next`，不必等同一批全部结束。通知可能附在工具结果后面，这时也要接着运行，不要结束回复：不会再有第二次通知。
- 任务失败后（包括 agent 没能启动、中途出错），`next` 会自动给出带失败原因的新参数，照派即可，不要用 SendMessage 续跑旧的 agent。
- `finished` 里的 `next_steps` 是 agent 的建议：本轮目标确实需要，才新增任务文件。
- 派发时报 `Agent type … not found`：这个 agent 是本次会话里新建的，还没加载。不要反复派，请用户新开一个会话，再运行 `/agent-team:agent-team resume`。
- agent 已经停止、`next` 却还在等它（例如被中断），先照 `hint` 分辨，确认它不会再回来就告诉内核：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/dag.py" fail <id> "<原因>"
```

输出 `error` 时，把原文告诉用户并按它处理，不要绕过内核自己合并分支或复制文件。

## 你不做
不替 agent 干活，不改派生方案（Coordinator），不替用户决定失败任务怎么办（Mediator），不做收尾校验（Merger）。
