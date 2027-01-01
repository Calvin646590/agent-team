#!/usr/bin/env python3
"""agent-team 调度内核（ADR-0056）：依赖、状态、重试、工作区、核验与合并都由代码决定。

主会话只负责拆任务和派 agent。在项目目录内运行：

  dag.py next                 推进一步：收下已回报的任务、启动就绪的任务，输出接下来该做的事
  dag.py fail <id> <原因>      agent 已停止却没有有效回报：记一次失败，并自动重试
  dag.py retry <id>...        重试次数清零，重新排队
  dag.py skip <id>...         跳过；下游视为依赖已满足
  dag.py assign <id> <owner>  换人后重新排队（重试次数不清零）
  dag.py accept [--force]     接受候选：合并或覆盖到主工作区，并归档本轮记录
  dag.py reject               放弃候选：清理隔离工作区，并归档本轮记录

输出 JSON，其中 action 是下一步。拒绝执行时输出 error，退出码 1。
"""
import contextlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
from _common import (FRONTMATTER, append_line, config_value, copy_base, find_agent_frontmatter,  # noqa: E402
                     git_location, in_scope, is_within, project_candidates, read_text, safe_makedirs, split_items,
                     write_globs, yaml_items)

STATUSES = ("pending", "in_progress", "blocked", "done", "failed", "skipped")
SETTLED = ("done", "skipped")
EMOJI = dict(zip(STATUSES, "⏳ 🟡 ⏸️ ✅ ❌ ⤼".split()))
ISOLATION = {"development": "git-worktree", "content": "directory-fork", "research": "directory-fork",
             "office": "none"}
MERGE, MERGER = "zz-merge", "agent-team:merger"  # 收尾也是一个任务，由内核在其余任务结束后创建
EXTERNAL = "external-action:"  # outputs 里登记、留到 accept 之后才执行的外部动作
NOT_FORKED = (".git", ".agent-team", "node_modules")


class Refused(Exception):
    """拒绝执行；消息直接给主会话看。"""


class TaskFailed(Exception):
    """本次尝试不合格；消息会带给下一次尝试。"""


def now():
    return datetime.now().isoformat(timespec="microseconds")


# ── 任务文件 ────────────────────────────────────────────────


class Task:
    """一个任务文件。只改写被赋值的 frontmatter 顶层键，其余原文不动。"""

    def __init__(self, path):
        self.path, self.id = path, os.path.basename(path)[:-3]
        text = read_text(path) or ""
        found = FRONTMATTER.match(text)
        self.body = text[found.end():] if found else text
        self.blocks, key = {}, None
        for line in found.group(1).splitlines() if found else []:
            start = re.match(r"([A-Za-z_][\w-]*):", line)
            if start:
                key = start.group(1)
                self.blocks[key] = line
            elif key:
                self.blocks[key] += "\n" + line

    def raw(self, key):
        return self.blocks.get(key, "").partition(":")[2]

    def text(self, key):
        value = self.raw(key).partition("\n")[0].strip()
        quoted = re.match(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'", value)
        return split_items(quoted.group(0))[0] if quoted else re.sub(r"(^|\s+)#.*", "", value)

    def items(self, key):
        return yaml_items(self.raw(key))

    status = property(lambda self: self.text("status") or "pending")
    owner = property(lambda self: self.text("owner"))
    deps = property(lambda self: self.items("depends_on"))
    attempts = property(lambda self: int(self.text("attempts") or 0))
    dispatched = property(lambda self: self.text("dispatched") == "true")
    notes = property(lambda self: yaml_items(self.raw("quality_gate").partition("notes:")[2]))

    @property
    def quality(self):
        found = re.search(r"\bstatus:\s*[\"']?(\w+)", self.raw("quality_gate"))
        return found.group(1) if found else "pending"

    @property
    def files(self):
        return [item for item in self.items("outputs") if not item.startswith(EXTERNAL)]

    @property
    def external(self):
        return [item for item in self.items("outputs") if item.startswith(EXTERNAL)]

    def set(self, **values):
        for key, value in values.items():
            self.blocks[key] = f"{key}:{to_yaml(value)}"

    def report(self, quality, outputs=(), notes=(), next_steps=()):
        self.set(outputs=list(outputs), next_steps=list(next_steps),
                 quality_gate={"status": quality, "notes": list(notes)})

    def save(self):
        write_text(self.path, "---\n" + "\n".join(self.blocks.values()) + "\n---\n" + self.body)


def to_yaml(value, indent="  "):
    if isinstance(value, dict):
        return "".join(f"\n{indent}{k}:{to_yaml(v, indent + '  ')}" for k, v in value.items())
    if isinstance(value, list):
        return "".join(f"\n{indent}- {scalar(v)}" for v in value) or " []"
    return f" {scalar(value)}"


def scalar(value):
    plain = isinstance(value, str) and re.fullmatch(r"(?!(true|false|null|yes|no|on|off)$)[^\W\d][\w./@-]*", value, re.I)
    return value if plain else json.dumps(value, ensure_ascii=False)


def write_text(path, text):
    """原子替换；目标若是符号链接，替换的是链接本身。"""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


# ── 项目 ───────────────────────────────────────────────────


class Project:
    def __init__(self, root):
        self.root = os.path.realpath(root)
        self.dir = os.path.join(self.root, ".agent-team")
        self.integrated = os.path.join(self.dir, "forks", "integrated")  # 已完成任务的产出，按项目路径存放
        readme = read_text(os.path.join(self.root, "README.md"))
        self.kind = config_value(readme, "kind")
        self.isolation = config_value(readme, "isolation") or ISOLATION.get(self.kind)
        if self.isolation not in ISOLATION.values():
            raise Refused(f"README 的 team-config 里 kind / isolation 无效：{self.kind} / {self.isolation}")
        self.apply_policy = config_value(readme, "apply_policy") or "require-review"
        self.strict = config_value(readme, "files_scope_enforcement") == "strict"
        self.serial = self.isolation == "none" and config_value(readme, "none_concurrency") != "file-parallel"
        self.ignore_deps = config_value(readme, "scheduling") == "parallel-force"
        limit = config_value(readme, "max_attempts") or ""
        self.max_attempts = int(limit) if limit.isdigit() else 3
        folder = os.path.join(self.dir, "tasks")
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        self.tasks = {n[:-3]: Task(os.path.join(folder, n)) for n in names if n.endswith(".md") and n != "index.md"}
        self.run = json.loads(read_text(os.path.join(self.dir, "run.json")) or "{}")

    def with_status(self, *statuses):
        return [t for t in self.tasks.values() if t.status in statuses]

    def ready(self):
        if self.serial and self.with_status("in_progress"):
            return []
        ready = [t for t in self.with_status("pending")
                 if self.ignore_deps or all(self.tasks[d].status in SETTLED for d in t.deps)]
        return ready[:1] if self.serial else ready

    def upstream(self, task):
        """全部上游，先做的在前。"""
        found = {}

        def visit(t):
            for dep in t.deps:
                if dep not in found:
                    visit(self.tasks[dep])
                    found[dep] = self.tasks[dep]
        visit(task)
        return list(found.values())

    def save_run(self, **values):
        self.run.update(values)
        write_text(os.path.join(self.dir, "run.json"), json.dumps(self.run, ensure_ascii=False, indent=1))

    def log(self, message):
        append_line(self.dir, "log.md", f"[{datetime.now().isoformat(timespec='seconds')}] {message}")


def find_project(cwd):
    """cwd 所属的项目；有多个候选时取已有任务的那个。找不到或配置无效时抛 Refused。"""
    roots = project_candidates(cwd)
    if not roots:
        raise Refused("找不到项目：当前目录及上级目录里没有含 team-config 的 README.md")
    return Project(next((r for r in roots if os.path.isdir(os.path.join(r, ".agent-team", "tasks"))), roots[0]))


@contextlib.contextmanager
def locked(cwd):
    """独占打开项目。多个 agent 可能同时结束，状态与 git 操作必须串行；结束时刷新看板。"""
    tasks = safe_makedirs(find_project(cwd).root, ".agent-team", "tasks")
    lock = os.open(os.path.join(os.path.dirname(tasks), ".lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(lock):
        with contextlib.suppress(ImportError):  # Windows 没有 fcntl
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        project = find_project(cwd)  # 拿到锁之后再读状态
        yield project
        if os.path.isdir(os.path.join(project.dir, "tasks")):
            render_index(project)


def render_index(p):
    rows = [f"| {EMOJI.get(t.status, '❓')} {t.status} | {t.id} | {t.text('title')} | {t.owner} | "
            f"{', '.join(t.deps) or '—'} | {t.text('attempts') or 0} | {t.quality} |" for t in p.tasks.values()]
    write_text(os.path.join(p.dir, "tasks", "index.md"),
               "# 任务看板\n\n> 由 scripts/dag.py 生成，请勿手改；以各任务文件为准。\n\n"
               "| 状态 | 任务 | 标题 | 负责 | 依赖 | 尝试 | 质量 |\n|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")


# ── git ────────────────────────────────────────────────────


def git(cwd, *args, check=True):
    done = subprocess.run(["git", "-C", cwd, *args], stdin=subprocess.DEVNULL, capture_output=True,
                          encoding="utf-8", errors="replace")
    if not check:
        return done
    if done.returncode:
        raise Refused(f"git {' '.join(args[:3])} 失败：{(done.stderr or done.stdout).strip()}")
    return done.stdout.rstrip("\n")


def git_commit(cwd, *args, check=True):
    """会产生提交的 git 命令；没有配置身份时用占位身份。"""
    known = git(cwd, "config", "user.email", check=False).returncode == 0
    return git(cwd, *(() if known else ("-c", "user.name=agent-team", "-c", "user.email=agent-team@localhost")),
               *args, check=check)


def branch_exists(cwd, name):
    return git(cwd, "rev-parse", "-q", "--verify", f"refs/heads/{name}", check=False).returncode == 0


def uncommitted(tree):
    """worktree 里未提交的文件（含未跟踪），相对仓库根。"""
    entries = iter(git(tree, "status", "--porcelain", "-z", "--untracked-files=all").split("\0"))
    for entry in entries:
        if entry:
            yield entry[3:]
            if entry[0] in "RC":  # 改名 / 复制会多带一个原路径
                next(entries, None)


def checkout_problem(p):
    """git-worktree 模式下主工作区必须干净且停在整合分支，否则 subagent 看到的不是同一份代码。"""
    if not git_location(p.root) or git(p.root, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode:
        return "git-worktree 隔离需要一个至少有一次提交的 git 仓库"
    current, integration = git(p.root, "branch", "--show-current"), p.run.get("integration")
    if integration and not branch_exists(p.root, integration):
        return f"本轮的整合分支 {integration} 已不存在，请用 reject 结束本轮"
    if integration and current != integration:
        return f"主工作区当前在 {current or '游离状态'}，请先切回本轮的整合分支 {integration}"
    if not current:
        return "主工作区处于 detached HEAD，请先切到一个分支"
    if git(p.root, "status", "--porcelain", "--untracked-files=no", "--", ":/", ":(exclude).agent-team"):
        return "主工作区有未提交的改动，subagent 的 worktree 看不到它们；请先让用户提交或 stash"
    return None


def sync_worktree(p, tree):
    """让新建的 worktree 从主工作区当前提交出发（Claude Code 在有远端时会从 origin 的默认分支派生）。

    只在 worktree 没有自己的提交时才移动，--keep 保证不丢未提交的改动。
    """
    head = git(p.root, "rev-parse", "HEAD")
    if not git(tree, "rev-list", "-n1", "HEAD", "--not", "--remotes", head):
        git(tree, "reset", "-q", "--keep", head)


# ── 推进 ───────────────────────────────────────────────────


def problems(p):
    found = []
    for t in p.tasks.values():
        if not re.fullmatch(r"[\w.-]+", t.id):
            found.append(f"{t.id}: 文件名只能含字母、数字、点、横线、下划线")
        if t.text("id") != t.id:
            found.append(f"{t.id}: id 字段是 {t.text('id')!r}，须与文件名一致")
        if t.status not in STATUSES:
            found.append(f"{t.id}: 未知 status {t.status!r}")
        if not (t.text("attempts") or "0").isdigit():
            found.append(f"{t.id}: attempts 不是数字")
        if ":" not in t.owner and not (t.owner and any(  # 含冒号的是插件自带 agent
                find_agent_frontmatter(root, t.owner) is not None for root in (p.root, os.path.expanduser("~")))):
            found.append(f"{t.id}: owner {t.owner!r} 在 .claude/agents/ 里没有定义")
        found += [f"{t.id}: 依赖的 {d} 不存在" for d in t.deps if d not in p.tasks]
    if found:
        return found
    done, path = set(), []

    def visit(task_id):
        if task_id in path:
            found.append("循环依赖: " + " → ".join(path[path.index(task_id):] + [task_id]))
        elif task_id not in done:
            path.append(task_id)
            for dep in p.tasks[task_id].deps:
                visit(dep)
            done.add(path.pop())
    for task_id in p.tasks:
        visit(task_id)
    checkout = checkout_problem(p) if p.isolation == "git-worktree" and p.tasks else None
    return found + [checkout] if checkout else found


def advance(p):
    """推进一步。反复运行是安全的：已启动未派发的任务会重新给出调用参数，不会重复计数。"""
    found = problems(p)
    if found:
        return {"action": "fix", "problems": found}
    if not p.tasks:
        return {"action": "plan", "hint": "还没有任务，先拆任务写入 .agent-team/tasks/<id>.md"}
    finished = [finish(p, t) for t in p.with_status("in_progress") if t.quality != "pending"]
    add_merge_task(p)
    missed = [t.id for t in p.with_status("in_progress") if not t.dispatched]
    for t in p.ready():
        start(p, t)
    running = p.with_status("in_progress")
    result = {"progress": f"{len(p.with_status(*SETTLED))}/{len(p.tasks)}"}
    if finished:
        result["finished"] = finished
    calls = [dispatch_call(p, t) for t in running if not t.dispatched]
    if calls:
        result.update(action="call_agent", calls=calls,
                      hint="每个 call 原样作为 Agent 工具的参数，多个放在同一条消息里；收到完成通知后再运行 next")
        if missed:
            result["warning"] = (f"{'、'.join(missed)} 之前给过参数但没有派发记录。如果你已经派发过，"
                                 "说明插件的 hook 没有运行，先停下告诉用户")
    elif running:
        result.update(action="wait", running=[t.id for t in running],
                      hint="等完成通知，不要轮询。agent 已结束却还在这里 → fail <id> <原因>；会话重启过 → retry <id>")
    elif len(p.with_status(*SETTLED)) < len(p.tasks):
        result.update(action="escalate", blocked=[t.id for t in p.with_status("pending")],
                      failed=[{"id": t.id, "owner": t.owner, "attempts": t.attempts, "error": t.text("last_error")}
                              for t in p.with_status("failed", "blocked")],
                      hint="用 mediator skill 让用户决定：retry / assign / skip / 手动接手")
    else:
        quality = candidate_quality(p)
        auto = p.apply_policy == "auto-apply" and quality == "passed"
        result.update(action="present", quality=quality, apply_policy=p.apply_policy,
                      candidate=os.path.join(p.dir, "candidate.md"),
                      hint="直接运行 accept" if auto else "把候选交给用户；用户明确同意后才运行 accept")
    return result


def start(p, t):
    if t.id != MERGE and p.isolation == "git-worktree" and not p.run.get("integration"):
        base, name = git(p.root, "branch", "--show-current"), f"agent-team/integration-{datetime.now():%Y%m%d-%H%M%S}"
        git(p.root, "switch", "-q", "-c", name)
        p.save_run(base=base, integration=name)
        p.log(f"integration {name} from {base}")
    fork = make_fork(p, t) if t.id != MERGE and p.isolation == "directory-fork" else None
    t.report("pending")
    t.set(status="in_progress", attempts=t.attempts + 1, dispatched=False, agent="",
          workspace=fork or ("" if needs_worktree(p, t) else p.root), started_at=now())
    t.save()
    p.log(f"start {t.id} owner={t.owner} attempt={t.attempts}")


def make_fork(p, t):
    """项目副本 + 已完成任务的产出。旧的一次尝试改名保留，不删。"""
    fork = os.path.join(safe_makedirs(p.root, ".agent-team", "forks"), re.sub(r"[^\w.-]", "-", f"{t.owner}-{t.id}"))
    if os.path.lexists(fork):
        os.rename(fork, f"{fork}.old-{datetime.now():%H%M%S%f}")
    worktrees = os.path.join(p.root, ".claude", "worktrees")
    try:
        shutil.copytree(p.root, fork, symlinks=True, ignore=lambda folder, names: [
            n for n in names if n in NOT_FORKED or os.path.join(folder, n) == worktrees])
    except shutil.Error as e:
        raise Refused(f"复制项目到 {fork} 失败：{e.args[0][:3]}")
    for rel in files_under(p.integrated):
        copy_into(p.integrated, fork, rel)
    return fork


def dispatch_call(p, t):
    worktree = needs_worktree(p, t)
    lines = [f"你负责 agent-team 子任务 {t.id}：{t.text('title')}",
             f"任务说明（先完整读一遍）：{t.path}",
             "工作区：" + ("当前目录（独立的 git worktree，已包含上游成果）" if worktree else t.text("workspace"))]
    upstream = list(dict.fromkeys(rel for up in p.upstream(t) for rel in up.files))
    if upstream and t.id != MERGE:
        lines += ["上游产物（已在工作区里）：", *(f"- {rel}" for rel in upstream)]
    if t.text("last_error"):
        lines.append(f"上一次尝试失败的原因：{t.text('last_error')}")
    lines += ["", "要求：", "- 只改工作区里的文件；任务文件由系统更新，不要改。"]
    if worktree:
        lines.append("- 完成后把改动 git commit 到当前分支，不要切换或合并分支。")
    if p.isolation == "none" and t.id != MERGE:
        lines.append(f'- 不要执行发邮件、写日历等对外动作，在 outputs 里登记为 "{EXTERNAL} 说明"。')
    lines += ["- 最后一条消息以这个结果块结尾，outputs 逐个列出你新建或修改的文件（相对工作区的路径）：", result_format(t.id)]
    call = {"description": t.id, "subagent_type": t.owner, "prompt": "\n".join(lines)}
    return {**call, "isolation": "worktree"} if worktree else call


def needs_worktree(p, t):
    return p.isolation == "git-worktree" and t.id != MERGE


def result_format(task_id):
    example = {"task": task_id, "outputs": ["path/to/file"], "quality": "passed", "notes": [], "next_steps": []}
    return (f"```agent-team-result\n{json.dumps(example)}\n```\n"
            "quality 填 passed 或 failed，failed 时在 notes 写明原因；没有文件产出时 outputs 为 []。")


def add_merge_task(p):
    """其余任务全部结束后，创建（或在任务变化后重开）收尾任务。"""
    others = [t for t in p.tasks.values() if t.id != MERGE]
    merge = p.tasks.get(MERGE)
    ids = [t.id for t in others]
    if any(t.status not in SETTLED for t in others) or not any(t.status == "done" for t in others) \
            or merge and (merge.deps == ids or merge.status == "in_progress"):
        return
    where = {"git-worktree": f"主工作区，当前分支 {p.run.get('integration')}（基线 {p.run.get('base')}，"
                             "用 `git diff 基线...HEAD` 看全部改动）",
             "directory-fork": f"{p.integrated}（只含产出文件，路径与项目内一致）",
             "none": "主工作区"}[p.isolation]
    lines = [f"整合结果：{where}", f"候选写到：{os.path.join(p.dir, 'candidate.md')}", "", "各任务的回报："]
    for t in others:
        detail = "；".join([*t.items("outputs"), *(f"问题：{n}" for n in t.notes)])
        lines.append(f"- {t.id}（{t.owner}）{t.text('title')}：" +
                     (f"自评 {t.quality}；{detail or '无文件产出'}" if t.status == "done" else "已跳过"))
    path = os.path.join(p.dir, "tasks", f"{MERGE}.md")
    write_text(path, f"---\nid: {MERGE}\ntitle: 收尾：独立校验并写出候选\nowner: {MERGER}\n"
                     f"depends_on:{to_yaml(ids)}\nstatus: pending\n---\n\n" + "\n".join(lines) + "\n")
    p.tasks[MERGE] = Task(path)


def candidate_quality(p):
    """收尾任务给出的结论；没跑过，或之后任务又有变化，都是 unknown。"""
    merge = p.tasks.get(MERGE)
    current = merge and merge.status == "done" and merge.deps == [i for i in p.tasks if i != MERGE]
    return merge.quality if current else "unknown"


# ── 回报与核验 ──────────────────────────────────────────────


def collect(p, owner, agent_id, message, last_chance):
    """把 subagent 最后一条消息里的结果块写进任务文件。

    返回需要它补正的问题；last_chance 时照单全收，由 finish 判失败并重试。
    """
    mine = [t for t in p.with_status("in_progress")
            if t.owner == owner and t.text("agent") in ("", agent_id)]
    if not mine:
        return None
    ids = "、".join(t.id for t in mine)
    blocks = re.findall(r"```agent-team-result[ \t]*\r?\n(.*?)```", message or "", re.S)
    if not blocks:
        return (f"缺少结果块。如果你负责的是 agent-team 子任务（{ids}），"
                f"请按这个格式在回复末尾给出结果：\n{result_format(mine[0].id)}")
    try:
        result = json.loads(blocks[-1])
        t = next(t for t in mine if t.id == result["task"])
        lists = [result.get(key) or [] for key in ("outputs", "notes", "next_steps")]
        if result["quality"] not in ("passed", "failed") or not all(isinstance(v, list) for v in lists):
            raise ValueError
    except (ValueError, KeyError, TypeError, StopIteration):
        return f"结果块无效，task 应为 {ids}，格式：\n{result_format(mine[0].id)}"
    t.report(result["quality"], *([v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in values]
                                  for values in lists))
    t.set(agent=agent_id)
    if needs_worktree(p, t):
        t.set(workspace=p.run.get("worktrees", {}).get(agent_id, ""))
    if not last_chance:
        try:
            t.set(outputs=verify(p, t))
            left = undeclared(p, t)
        except TaskFailed as e:
            return f"{e}\n请修正后重新给出结果块。"
        if left:
            return (f"这些文件有改动但没有列进 outputs：{shorten(left)}\n"
                    "属于成果就补进 outputs，不是就还原或删除，然后重新给出结果块。")
    t.save()
    p.log(f"report {t.id} quality={t.quality} outputs={len(t.items('outputs'))}")
    return None


def finish(p, t):
    """核验并整合一个已回报的任务；不合格则记一次失败。"""
    try:
        t.set(outputs=verify(p, t))
        left = undeclared(p, t)
        if needs_worktree(p, t):
            merge_worktree(p, t)
        elif t.id != MERGE and p.isolation == "directory-fork":
            for rel in t.files:
                copy_into(t.text("workspace"), p.integrated, rel)
    except TaskFailed as e:
        return fail(p, t, str(e))
    t.set(status="done", finished_at=now(), last_error="")
    t.save()
    p.log(f"done {t.id} quality={t.quality}")
    return {"id": t.id, "status": "done", "quality": t.quality, **({"undeclared": left} if left else {})}


def fail(p, t, reason):
    t.report("pending")
    t.set(status="failed" if t.attempts >= p.max_attempts else "pending", last_error=reason)
    t.save()
    p.log(f"fail {t.id} attempt={t.attempts} status={t.status} error={json.dumps(reason, ensure_ascii=False)}")
    return {"id": t.id, "status": t.status, "attempts": t.attempts, "error": reason}


def verify(p, t):
    """核验回报，返回规范化后的 outputs：文件真实存在且在工作区内、不越界、没有覆盖并行任务的成果。"""
    workspace = t.text("workspace")
    if needs_worktree(p, t) and not workspace:
        raise TaskFailed("没有在独立的 worktree 里运行")
    if not os.path.isdir(workspace):
        workspace = p.root  # 没有改动的 worktree 会被 Claude Code 自动移除，内容与主工作区一致
    files = []
    for item in t.files:
        # 正常写相对工作区的路径；也接受绝对路径和相对项目根的写法
        options = [os.path.realpath(os.path.join(base, item)) for base in (workspace, p.root)]
        inside = [path for path in options if is_within(path, workspace) and path != workspace]
        path = next((path for path in inside if os.path.exists(path)), None)
        if not path:
            raise TaskFailed(f"声明的产出不存在：{item}" if inside else f"声明的产出不在工作区内：{item}")
        found = [path] if os.path.isfile(path) else [os.path.join(path, rel) for rel in files_under(path)]
        if p.isolation != "git-worktree" and not all(os.path.getsize(f) for f in found):
            raise TaskFailed(f"声明的产出是空文件：{item}")
        files += [os.path.relpath(f, workspace).replace(os.sep, "/") for f in found]
    changed = committed(p, workspace) if needs_worktree(p, t) else []
    globs = write_globs(find_agent_frontmatter(p.root, t.owner) or "") if p.strict else None
    outside = [f for f in dict.fromkeys(files + changed) if globs is not None and not in_scope(f, globs)]
    if outside:
        raise TaskFailed(f"改动超出 {t.owner} 的 files_scope.write（{', '.join(globs) or '只读'}）：{shorten(outside)}")
    if not needs_worktree(p, t):  # git 合并时自然会发现冲突
        for other in p.with_status("done"):
            clash = set(files) & set(other.files) if other.text("finished_at") > t.text("started_at") else None
            if clash:
                raise TaskFailed(f"{shorten(sorted(clash))} 已由并行任务 {other.id} 产出；"
                                 "新的工作区里有它的版本，请在其基础上修改")
    alive = [f for f in changed if os.path.lexists(os.path.join(workspace, f))]
    return list(dict.fromkeys(files + alive)) + t.external


def committed(p, workspace):
    """任务分支相对整合分支改过的文件（含删除），相对项目根。"""
    names = git(workspace, "diff", "--name-only", "-z", f"{git(p.root, 'rev-parse', 'HEAD')}...HEAD").split("\0")
    top = git_location(workspace).top
    return [os.path.relpath(os.path.join(top, n), workspace).replace(os.sep, "/") for n in names if n]


def undeclared(p, t):
    """工作区里改过、却不会进入整合结果的文件。"""
    workspace = t.text("workspace")
    if needs_worktree(p, t):
        if not os.path.isdir(workspace):
            return []
        top = git_location(workspace).top
        changed = [os.path.relpath(os.path.join(top, n), workspace).replace(os.sep, "/") for n in uncommitted(workspace)]
    elif t.id != MERGE and p.isolation == "directory-fork":
        since = datetime.fromisoformat(t.text("started_at")).timestamp()
        stats = ((rel, os.lstat(os.path.join(workspace, rel))) for rel in files_under(workspace, NOT_FORKED))
        changed = [rel for rel, st in stats if max(st.st_mtime, st.st_ctime) > since]
    else:
        return []
    return sorted(set(changed) - set(t.files))


def merge_worktree(p, t):
    """补交 agent 没提交的产出，再并入整合分支；冲突则撤销合并并判失败。"""
    tree = t.text("workspace")
    if not os.path.isdir(tree):
        return
    if t.files:
        added = git(tree, "add", "-A", "--", *t.files, check=False)
        if added.returncode:
            raise TaskFailed(f"产出无法提交：{added.stderr.strip()}")
    if git(tree, "diff", "--cached", "--quiet", check=False).returncode:
        done = git_commit(tree, "commit", "-q", "-m", f"{t.id}: {t.text('title')}", check=False)
        if done.returncode:
            raise TaskFailed(f"产出无法提交：{(done.stderr or done.stdout).strip()}")
    merged = git_commit(p.root, "merge", "--no-ff", "-q", "-m", f"agent-team: {t.id} {t.text('title')}",
                        git(tree, "rev-parse", "HEAD"), check=False)
    if merged.returncode:
        clash = git(p.root, "diff", "--name-only", "--diff-filter=U").splitlines()
        git(p.root, "merge", "--abort", check=False)
        if not clash:  # 不是 agent 的错，不消耗重试次数
            raise Refused(f"{t.id} 并入整合分支失败：{(merged.stderr or merged.stdout).strip()}")
        raise TaskFailed(f"与并行任务的改动冲突：{shorten(clash)}；新的工作区里有对方的版本，请在其基础上重做")


def files_under(folder, skip=()):
    """目录下全部文件的相对路径，已排序。"""
    found = []
    for base, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in skip]
        found += [os.path.relpath(os.path.join(base, n), folder).replace(os.sep, "/") for n in names]
    return sorted(found)


def copy_into(source, root, rel):
    target = plain_path(root, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copy2(os.path.join(source, rel), target)


def plain_path(root, rel):
    """root 下的路径；途经符号链接就拒绝，防止写到项目外。"""
    target = os.path.normpath(os.path.join(root, rel))
    if not is_within(target, root) or os.path.realpath(target) != target:
        raise Refused(f"拒绝经符号链接或越界写入：{rel}")
    return target


def shorten(names, limit=10):
    return "、".join(names[:limit]) + (f" 等 {len(names)} 个" if len(names) > limit else "")


# ── 用户决定 ────────────────────────────────────────────────


def reset(p, ids, status, **values):
    for task_id in ids:
        if task_id not in p.tasks:
            raise Refused(f"没有任务 {task_id}")
        if p.tasks[task_id].status == "done":
            raise Refused(f"{task_id} 已完成；需要返工时新建一个依赖它的任务")
    for task_id in ids:
        t = p.tasks[task_id]
        t.report("pending")
        t.set(status=status, **values)
        t.save()
        p.log(f"{status} {task_id} " + " ".join(f"{k}={v}" for k, v in values.items()))
    return advance(p)


def accept(p, force):
    if not p.tasks or any(t.status not in SETTLED for t in p.tasks.values()):
        raise Refused("没有可接受的候选：先运行 next 完成本轮任务")
    quality = candidate_quality(p)
    if quality != "passed" and not force:
        raise Refused(f"候选质量是 {quality}；用户看过问题并明确接受后，才能加 --force")
    history = new_history(p)
    result = {"git-worktree": accept_branch, "directory-fork": accept_files}.get(
        p.isolation, lambda *args: {})(p, force, history)
    external = [item for t in p.with_status("done") for item in t.external]
    if external:
        result.update(external_actions=external, apply_policy=p.apply_policy,
                      hint="apply_policy 为 dry-run 时只列给用户看；否则逐条征得用户同意后执行")
    return close(p, history, "accept", result)


def accept_branch(p, force, history):
    problem = checkout_problem(p)
    if problem:
        raise Refused(problem)
    base, integration = p.run.get("base"), p.run.get("integration")
    if not integration:
        return {}
    titles = "\n".join(f"- {t.id} {t.text('title')}" for t in p.with_status("done") if t.id != MERGE)
    git(p.root, "switch", "-q", base)
    merged = git_commit(p.root, "merge", "--no-ff", "-q", "-m", f"agent-team: 合并本轮成果\n\n{titles}", integration,
                        check=False)
    if merged.returncode:
        clash = git(p.root, "diff", "--name-only", "--diff-filter=U").splitlines()
        git(p.root, "merge", "--abort", check=False)
        git(p.root, "switch", "-q", integration)
        raise Refused(f"{base} 在此期间有了新提交，合并冲突：{shorten(clash)}。请在整合分支上合并 {base} 并解决冲突、"
                      "重新验证后再 accept" if clash else f"合并到 {base} 失败：{(merged.stderr or merged.stdout).strip()}")
    git(p.root, "branch", "-q", "-d", integration, check=False)
    return {"merged_into": base, **remove_worktrees(p, "-d")}


def accept_files(p, force, history):
    files = files_under(p.integrated)
    replaced = [rel for rel in files if os.path.lexists(plain_path(p.root, rel))]  # 先全部检查，再动手
    started = min((t.text("started_at") for t in p.with_status("done") if t.files), default="")
    edited = [rel for rel in replaced
              if datetime.fromtimestamp(os.stat(os.path.join(p.root, rel)).st_mtime).isoformat() > started]
    if edited and not force:
        raise Refused(f"主工作区的这些文件在本轮开始后被改过：{shorten(edited)}。"
                      "用户确认覆盖后加 --force（旧版会备份）")
    for rel in replaced:
        copy_into(p.root, os.path.join(history, "replaced"), rel)
    for rel in files:
        copy_into(p.integrated, p.root, rel)
    remove_forks(p)
    return {"applied": files, **({"backup": os.path.join(history, "replaced")} if replaced else {})}


def reject(p):
    result, base, integration = {}, p.run.get("base"), p.run.get("integration")
    if integration:
        if branch_exists(p.root, integration):
            if git(p.root, "branch", "--show-current") == integration:
                problem = checkout_problem(p)
                if problem:
                    raise Refused(problem)
                git(p.root, "switch", "-q", base)
            git(p.root, "branch", "-q", "-D", integration)
        result = {"back_on": base, **remove_worktrees(p, "-D")}
    remove_forks(p)
    snapshots = os.path.join(p.dir, "snapshots")
    if p.isolation == "none" and os.path.isdir(snapshots):
        result.update(snapshots=snapshots, hint="产物已写在主工作区；要还原请按各目录的 MANIFEST.jsonl 复制回去")
    return close(p, new_history(p), "reject", result)


def remove_worktrees(p, flag):
    """移除本轮的 worktree 和分支；有未提交内容的、未合并的都保留并报告。"""
    kept = []
    for tree in p.run.get("worktrees", {}).values():
        if not os.path.isdir(tree):
            continue
        branch = git(tree, "branch", "--show-current", check=False).stdout.strip()
        if git(p.root, "worktree", "remove", git_location(tree).top, check=False).returncode:
            kept.append(tree)
        elif branch and git(p.root, "branch", "-q", flag, branch, check=False).returncode:
            kept.append(branch)
    return {"kept": kept} if kept else {}


def remove_forks(p):
    forks = os.path.join(p.dir, "forks")
    if os.path.lexists(forks):
        shutil.rmtree(forks)


def new_history(p):
    """本轮的归档目录：按时间排序，且不与已有的重名。"""
    base = os.path.join(p.dir, "history", f"{datetime.now():%Y%m%d-%H%M%S}")
    return next(path for path in itertools.chain([base], (f"{base}-{n}" for n in itertools.count(2)))
                if not os.path.lexists(path))


def close(p, history, decision, result):
    """归档本轮记录，让下一轮从空白开始；evidence / snapshots / log 保留在原处。"""
    safe_makedirs(p.root, *os.path.relpath(history, p.root).split(os.sep))
    p.save_run(decision=decision)
    for name in ("tasks", "candidate.md", "run.json"):
        if os.path.lexists(os.path.join(p.dir, name)):
            os.rename(os.path.join(p.dir, name), os.path.join(history, name))
    p.log(f"{decision} → {os.path.relpath(history, p.root)}")
    return {"action": "closed", "decision": decision, "history": history, **result}


# ── 命令行 ─────────────────────────────────────────────────


def main(argv):
    command, *args = argv or [""]
    with locked(os.getcwd()) as p:
        if command == "next" and not args:
            return advance(p)
        if command == "fail" and len(args) >= 2:
            t = p.tasks.get(args[0])
            if not t or t.status != "in_progress":
                raise Refused(f"{args[0]} 不在进行中")
            failed = fail(p, t, " ".join(args[1:]))
            result = advance(p)
            return {**result, "finished": [failed, *result.get("finished", [])]}
        if command == "retry" and args:
            return reset(p, args, "pending", attempts=0)
        if command == "skip" and args:
            return reset(p, args, "skipped")
        if command == "assign" and len(args) == 2:
            return reset(p, args[:1], "pending", owner=args[1])
        if command == "accept" and args in ([], ["--force"]):
            return accept(p, bool(args))
        if command == "reject" and not args:
            return reject(p)
    raise Refused(__doc__)


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=False, indent=1))
    except (Refused, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False, indent=1))
        sys.exit(1)
