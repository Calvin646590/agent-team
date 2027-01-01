# agent-team

通用、配置驱动的 Claude Code agent 团队编排插件。用 `/agent-team:agent-team start <任务>` 启动：主会话拆任务，多个专业 agent 按依赖协作，最后给你一份经过核验、等你审核的候选。

## 哪些由代码保证，哪些靠模型

| 由代码保证（`scripts/dag.py` + hooks） | 取决于模型 |
|---|---|
| 依赖顺序、并发、失败后重试几次 | 任务怎么拆、派给谁 |
| 隔离工作区的创建、同步与合并 | 产物内容好不好 |
| 声明的产出真实存在、这次真的改过；strict 下没有越出写入范围 | 收尾校验的结论（由 Merger 给出） |
| development / content / research 在你 accept 之前不改你的分支和文件 | 主会话是否照内核的输出做 |
| office 覆盖已有文件前先存快照 | |
| agent 改动或弄丢 README 里的 `team-config` 会被退回（office 除外） | |

**边界**：写入守卫和快照只覆盖 `Write` / `Edit` / `NotebookEdit`，agent 用 `Bash` 写文件（`>`、`sed -i`、`cp`）不经过它们。
git-worktree 隔离下，合并前会按 git 里的真实改动复核，越界的不会合并；office 直接写主工作区，没有这道复核。需要硬隔离的 agent，请在其 `tools` 中去掉 `Bash`。
agent 执行任务时不能再派会写文件的 agent（git-worktree 除外，帮手也被关在同一个 worktree 里）；但带 `context: fork` 的 skill 会另起 agent，守卫管不到它。

以上都有自动测试，见 [agent-team-dev](https://github.com/Calvin646590/agent-team-dev) 仓库的 `pressure-test/verify/run-all.sh`（退出码 0 才算数）。

## 核心特性

- **4 种项目场景**：软件开发 / 内容创作 / 调研 / 办公
- **按依赖自动并发**：没有依赖的任务同时进行，上游完成后下游立即开始
- **三种隔离**：git-worktree（代码）/ directory-fork（内容、调研）/ none（办公）
- **失败自动重试**：带着失败原因重派，用尽后由你决定重试、换人、跳过或自己接手
- **审核后才生效**：你 accept 之后才合并或覆盖，旧版有备份

---

## 安装

需要 `git`、Python 3.9 以上（只用标准库）和较新的 Claude Code。测试用的是 2.1.358；2.1.119 之前的版本会复用旧的 worktree，不要用。

在 Claude Code 里依次运行：

```
/plugin marketplace add Calvin646590/agent-team
/plugin install agent-team@agent-team
```

装好后新开一个会话即可使用。

---

## 快速开始

### 1. 配置项目

```
/agent-team:agent-team init
```

它会看一遍项目，提议场景和角色，你确认后写好 `team-config` 和业务 agent，再检查一遍。完成后**新开一个会话**，新建的 agent 才会生效。

也可以手动配置。在项目根目录 `README.md` 中添加 `team-config` 块：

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

# test_command: npm test          # 收尾校验运行的命令，不写则自动判断
# none_concurrency: file-parallel # office 允许并发；只在 strict 且写入范围不重叠时生效
```
````

`apply_policy` 决定成果怎么生效：

- `require-review`：你确认后才合并到原分支，或覆盖到主工作区
- `auto-apply`：校验通过就自动生效；没通过、或会覆盖你改过的文件时仍然问你
- `dry-run`：只出成果，不生效。development 留在整合分支，content / research 留在 `history/<时间>/outputs/`，对外动作只列出来

设置写错会直接报错，不会悄悄当成缺省值。

### 2. 定义业务 agent

在 `.claude/agents/` 目录下为每个角色建一个 md 文件，`name` 和 `description` 必填：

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
不用写怎么汇报：派发时会附上结果格式。也不要让 agent 自己改 `.agent-team/tasks/` 里的任务文件，那由系统维护。

### 3. 启动任务

```
/agent-team:agent-team start 为 string-utils 库添加 slugify 和 truncate 函数，含单测和文档
```

development 项目开始前请先提交或 stash 手头的改动：agent 在独立的 worktree 里工作，看不到未提交的内容。运行期间主工作区会停在 `agent-team/integration-<时间>` 分支，请不要切走。

### 4. 审核产物

全部任务完成后，Merger 对整合结果做一次独立校验，写出 `.agent-team/candidate.md`：

```
/agent-team:agent-team accept   ← 合并到原分支，或覆盖到主工作区（旧版备份）；dry-run 时只结束本轮
/agent-team:agent-team reject   ← 放弃，回到开始前的状态
```

---

## 命令参考

| 命令 | 说明 |
|------|------|
| `/agent-team:agent-team init [场景]` | 给新项目写好配置和业务 agent |
| `/agent-team:agent-team start <任务>` | 启动完整流程：拆任务 → 派 agent → 收尾校验 |
| `/agent-team:agent-team status` | 查看各任务进度 |
| `/agent-team:agent-team accept` | 接受候选，让改动生效 |
| `/agent-team:agent-team reject` | 放弃本轮并清理隔离工作区；放弃的成果仍可找回 |
| `/agent-team:agent-team resume` | 会话中断后接着做 |
| `/agent-team:agent-team mode commander` | 派生方案、任务拆分、合并前都先给你确认 |
| `/agent-team:agent-team mode observer` | 仅失败和合并前询问 |

### 权限

- **自动放行**：推进任务的 `dag.py next` 和 `dag.py fail`（只改动本轮的隔离工作区和状态），以及只读的 `dag.py check`。否则每完成一个任务都要你点一次允许
- **不自动放行**：`accept` / `reject` / `retry` / `skip` / `assign`，这些该由你决定，default 和 acceptEdits 模式下会弹出授权提示。例外：你设置了 `apply_policy: auto-apply` 时，`accept` 也自动放行
- **直接拦下**：子 agent 运行调度命令，或修改 `.agent-team/` 里的任务和状态文件
- **照你的设置**：agent 写文件、跑命令，和平时一样按你的权限模式询问。任务多时建议用 acceptEdits 或 auto 模式

你自己设置的 deny / ask 规则始终优先。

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

运行时的文件都在 `.agent-team/` 下。里面有快照和项目副本，所以首次创建时会放一个忽略全部内容的 `.gitignore`；想把记录提交进仓库，删掉它并提交一次即可，之后不会再加回来。

```
.agent-team/
  tasks/<id>.md       ← 任务说明和状态（由内核维护）
  tasks/index.md      ← 任务看板（自动生成）
  candidate.md        ← 给你审核的候选
  log.md              ← 每次启动、回报、完成、失败各一行
  decisions.md        ← 派生决策缓存
  state.md            ← 当前模式（commander / observer）
  run.json            ← 本轮的分支、agent 和 worktree
  forks/              ← directory-fork 的工作区
  snapshots/          ← office 的写前快照（含被覆盖文件的原文）
  evidence/           ← 隔离留痕，长期保留
  history/<时间>/      ← 已结束轮次的记录，以及：被覆盖文件的备份（replaced/）、放弃的产出（discarded/）、dry-run 的成果（outputs/）
```

---

## 失败处理

产出不存在或没有改动、越出写入范围、与并行任务冲突、agent 没能启动、中途出错或始终没给出结果，都算一次失败。内核带着原因重派，次数用尽后交给你决定：

| 选项 | 行为 |
|------|------|
| 重试 | 次数清零，可补充信息 |
| 换人 | 交给另一个 agent |
| 跳过 | 下游照常继续，但用不到它的产出 |
| 自己做 | 你做完后标记跳过 |

---

## 仓库结构

```
.claude-plugin/       ← 插件清单 plugin.json、安装源清单 marketplace.json
commands/             ← 斜杠命令 /agent-team:agent-team
skills/               ← 主会话的三个角色：coordinator 决定派谁，scheduler 拆任务并推进，mediator 在卡住时请你决定
agents/               ← 两个框架 agent：requirement-gatherer 澄清需求，merger 做收尾校验
hooks/                ← 派发守卫、结果回收、写入守卫、office 快照、隔离留痕
scripts/dag.py        ← 调度内核
.github/workflows/    ← CI
```

版本历史、设计决策和全部测试在 [agent-team-dev](https://github.com/Calvin646590/agent-team-dev)，更新内容见它的 [CHANGELOG](https://github.com/Calvin646590/agent-team-dev/blob/main/docs/13-CHANGELOG.md)。

---

## 许可证

MIT
