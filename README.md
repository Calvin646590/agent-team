# agent-team

通用、配置驱动的 Claude Code agent 团队编排插件。用 `/agent-team:agent-team start <任务>` 启动：主会话拆任务，多个专业 agent 按依赖协作，最后给你一份经过核验、等你审核的候选。

## 哪些由代码保证，哪些靠模型

| 由代码保证（`scripts/dag.py` + hooks） | 取决于模型 |
|---|---|
| 依赖顺序、并发、重试次数 | 任务怎么拆、派给谁 |
| 隔离工作区的创建、同步与合并 | 产物内容好不好 |
| 声明的产出真实存在；strict 下没有越出写入范围 | 收尾校验的结论（由 Merger 给出） |
| development / content / research 在你 accept 之前不改你的分支和文件 | 主会话是否照内核的输出做 |
| office 覆盖已有文件前先存快照 | |

**边界**：写入守卫和快照只覆盖 `Write` / `Edit` / `NotebookEdit`，agent 用 `Bash` 写文件（`>`、`sed -i`、`cp`）不经过它们。
git-worktree 隔离下，合并前会按 git 里的真实改动复核，越界的不会合并；office 直接写主工作区，没有这道复核。需要硬隔离的 agent，请在其 `tools` 中去掉 `Bash`。

以上都有自动测试，见 [agent-team-dev](https://github.com/Calvin646590/agent-team-dev) 仓库的 `pressure-test/verify/run-all.sh`（退出码 0 才算数）。

## 核心特性

- **4 种项目场景**：软件开发 / 内容创作 / 调研 / 办公
- **按依赖自动并发**：没有依赖的任务同时进行，上游完成后下游立即开始
- **三种隔离**：git-worktree（代码）/ directory-fork（内容、调研）/ none（办公）
- **失败自动重试**：带着失败原因重派，用尽后由你决定重试、换人、跳过或自己接手
- **审核后才生效**：你 accept 之后才合并或覆盖，旧版有备份

---

## 安装

需要 `git` 和 Python 3.9 以上（只用标准库）。

将 `agent-team.zip` 上传到 Claude Code 插件管理界面（本地上传）。安装后通过以下入口使用：

```
/agent-team:agent-team start <任务描述>
```

或通过用户级 `/team` 快捷命令（若已配置 `~/.claude/commands/team.md`）：

```
/team start <任务描述>
```

---

## 快速开始

### 1. 配置项目

在项目根目录 `README.md` 中添加 `team-config` 块：

````markdown
## team-config

```yaml
kind: development          # development | content | research | office
mode_default: commander    # commander | observer
isolation: git-worktree    # 由 kind 决定，可显式覆盖：git-worktree | directory-fork | none
apply_policy: require-review # require-review | auto-apply | dry-run
files_scope_enforcement: strict # strict | advisory（缺省 advisory，不拦截越界写入）

derivation_rules:
  - pattern: "feat|add|impl"
    roles: [developer]
  - pattern: "test|spec"
    roles: [tester]
  - fallback: coordinator

retry:
  max_attempts: 3          # 每个任务最多尝试几次
```
````

### 2. 定义业务 agent

在 `.claude/agents/` 目录下为每个角色建一个 md 文件：

```markdown
---
name: developer
description: TypeScript 开发者，实现功能代码
capabilities: [typescript, node]
files_scope:
  write: ["src/**/*.ts"]
  read: ["src/**", "package.json"]
triggers:
  - "implement"
  - "create"
---

你是项目的 TypeScript 开发者。[具体职责说明...]
```

strict 模式下 `write: []` 表示只读；完全不写 `files_scope.write` 则不限制。

### 3. 启动任务

```
/agent-team:agent-team start 为 string-utils 库添加 slugify 和 truncate 函数，含单测和文档
```

development 项目开始前请先提交或 stash 手头的改动：agent 在独立的 worktree 里工作，看不到未提交的内容。运行期间主工作区会停在 `agent-team/integration-<时间>` 分支，请不要切走。

### 4. 审核产物

全部任务完成后，Merger 对整合结果做一次独立校验，写出 `.agent-team/candidate.md`：

```
/agent-team:agent-team accept   ← 合并到原分支，或覆盖到主工作区（旧版备份）
/agent-team:agent-team reject   ← 放弃，回到开始前的状态
```

---

## 命令参考

| 命令 | 说明 |
|------|------|
| `/agent-team:agent-team start <任务>` | 启动完整流程：拆任务 → 派 agent → 收尾校验 |
| `/agent-team:agent-team status` | 查看各任务进度 |
| `/agent-team:agent-team accept` | 接受候选，让改动生效 |
| `/agent-team:agent-team reject` | 放弃候选并清理隔离工作区，记录归档 |
| `/agent-team:agent-team resume` | 会话中断后接着做 |
| `/agent-team:agent-team mode commander` | 派生方案、任务拆分、合并前都先给你确认 |
| `/agent-team:agent-team mode observer` | 仅失败和合并前询问 |

> 若已配置 `~/.claude/commands/team.md` 快捷入口，可用 `/team <子命令>` 替代上述所有命令。

### 权限

插件会自动放行推进任务的命令（`dag.py next` / `fail` / `retry` / `skip` / `assign`），否则每完成一个任务都要你点一次允许。它们只改动本轮的隔离工作区和状态。`accept` / `reject` 不自动放行；你自己设置的 deny / ask 规则始终优先。

---

## 4 种场景默认配置

| kind | isolation | apply_policy | 特性 |
|------|-----------|-------------|------|
| **development** | git-worktree | require-review | 每个任务一个 worktree 和分支，完成即并入整合分支；accept 时合并到原分支 |
| **content** | directory-fork | require-review | 每个任务一份项目副本；accept 时把产出覆盖到主工作区 |
| **research** | directory-fork | require-review | 与 content 相同，差异在业务配置 |
| **office** | none | dry-run | 直接写主工作区，默认一次一个任务；对外动作（发邮件等）只登记不执行 |

---

## 项目工作目录

运行时的文件都在 `.agent-team/` 下，建议加进 `.gitignore`：

```
.agent-team/
  tasks/<id>.md       ← 任务说明和状态（由内核维护）
  tasks/index.md      ← 任务看板（自动生成）
  candidate.md        ← 给你审核的候选
  log.md              ← 每次启动、回报、完成、失败各一行
  decisions.md        ← 派生决策缓存
  state.md            ← 当前模式（commander / observer）
  run.json            ← 本轮的分支和 worktree
  forks/              ← directory-fork 的工作区
  snapshots/          ← office 的写前快照（含被覆盖文件的原文，提交前请确认无敏感内容）
  evidence/           ← 隔离留痕，长期保留
  history/<时间>/      ← 已结束轮次的任务记录，以及 accept 时被覆盖文件的备份
```

---

## 失败处理

产出不合格、与并行任务冲突、agent 中途停止，都算一次失败。内核带着原因重派，次数用尽后交给你决定：

| 选项 | 行为 |
|------|------|
| 重试 | 次数清零，可补充信息 |
| 换人 | 交给另一个 agent |
| 跳过 | 下游照常继续，但用不到它的产出 |
| 自己做 | 你做完后标记跳过 |

---

## 许可证

MIT
