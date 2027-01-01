#!/usr/bin/env python3
"""agent-team 调度内核（ADR-0056）：依赖、状态、重试、工作区、核验与合并都由代码决定。

主会话只负责拆任务和派 agent。在项目目录内运行：

  dag.py check                开工前检查配置、git 状态和业务 agent 定义；只读
  dag.py next                 推进一步：收下已回报的任务、启动就绪的任务，输出接下来该做的事
  dag.py fail <id> <原因>      agent 已停止却没有有效回报：记一次失败，并自动重试
  dag.py retry <id>...        重试次数清零，重新排队
  dag.py skip <id>...         跳过；下游视为依赖已满足
  dag.py assign <id> <owner>  换人后重新排队（重试次数不清零）
  dag.py accept [--force]     接受候选：合并或覆盖到主工作区，并归档本轮记录
  dag.py reject [--force]     放弃本轮：清理隔离工作区，并归档本轮记录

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
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
from _common import (FRONTMATTER, agent_definitions, append_line, config_value, find_agent_frontmatter,  # noqa: E402
                     git_location, in_scope, is_within, read_text, session_root, split_items, state_dir, team_config,
                     write_globs, yaml_items)

STATUSES = ("pending", "in_progress", "blocked", "done", "failed", "skipped")
SETTLED = ("done", "skipped")
EMOJI = dict(zip(STATUSES, "⏳ 🟡 ⏸️ ✅ ❌ ⤼".split()))
KINDS = {"development": {"isolation": "git-worktree"}, "content": {"isolation": "directory-fork"},
         "research": {"isolation": "directory-fork"}, "office": {"isolation": "none", "apply_policy": "dry-run"}}
OPTIONS = {  # team-config 里取值固定的设置；kind 没有规定时，缺省取第一个
    "isolation": ("git-worktree", "directory-fork", "none"),
    "apply_policy": ("require-review", "auto-apply", "dry-run"),
    "files_scope_enforcement": ("advisory", "strict"),
    "none_concurrency": ("serial", "file-parallel"),
    "scheduling": ("dag", "parallel-force"),
}
MERGE, MERGER = "zz-merge", "agent-team:merger"  # 收尾也是一个任务，由内核在其余任务结束后创建
CANDIDATE = ".agent-team/candidate.md"  # 收尾任务唯一的产出
INIT = "/agent-team:agent-team init"
EXTERNAL = "external-action:"  # outputs 里登记、留到 accept 之后才执行的外部动作
NOT_FORKED = (".git", ".agent-team", "node_modules")
SETTLE = 3  # 秒，见 step


class Refused(Exception):
    """拒绝执行；消息直接给主会话看。"""


class TaskFailed(Exception):
    """本次尝试不合格；消息会带给下一次尝试。"""


# ── 时间 ───────────────────────────────────────────────────


def now(folder):
    """文件系统此刻的时间。要和文件的修改时间比先后，不能用系统时钟：在 WSL 和网络盘上两者可能差几分钟。"""
    with tempfile.TemporaryFile(dir=folder) as f:
        return datetime.fromtimestamp(os.fstat(f.fileno()).st_mtime, timezone.utc).isoformat(timespec="microseconds")


def fresh_moment(folder):
    """一个严格晚于此前所有写入的时刻；文件时间的精度可能只有几毫秒，甚至 1 秒。"""
    before = moment = now(folder)
    for _ in range(3000):
        if moment > before:
            break
        time.sleep(0.001)
        moment = now(folder)
    return moment


def changed_since(path, moment):
    """path 在 moment（来自 fresh_moment）之后是否写过；不存在算没有。"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return max(st.st_mtime, st.st_ctime) >= datetime.fromisoformat(moment).timestamp()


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
        self.roles = [role for roles in re.findall(r"(?m)^[ \t-]*roles:(.*(?:\n[ \t]+-[ \t]+[^:\n]+$)*)", team_config(readme))
                      for role in yaml_items(roles)]  # derivation_rules 会派的角色
        kind = config_value(readme, "kind")
        config = {key: config_value(readme, key) or KINDS.get(kind, {}).get(key, allowed[0])
                  for key, allowed in OPTIONS.items()}
        wrong = [f"{key} 是 {value}，应为 {' / '.join(allowed)}"  # 写错的设置不能静默变成缺省值
                 for key, value, allowed in [("kind", kind, KINDS), *((k, config[k], OPTIONS[k]) for k in OPTIONS)]
                 if value not in allowed]
        if wrong:
            raise Refused("README 的 team-config 有无效设置：" + "；".join(wrong))
        self.isolation, self.apply_policy = config["isolation"], config["apply_policy"]
        self.strict = config["files_scope_enforcement"] == "strict"
        self.file_parallel = self.strict and config["none_concurrency"] == "file-parallel"
        self.ignore_deps = config["scheduling"] == "parallel-force"
        limit = config_value(readme, "max_attempts") or ""
        self.max_attempts = int(limit) if limit.isdigit() else 3
        folder = os.path.join(self.dir, "tasks")
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        self.tasks = {n[:-3]: Task(os.path.join(folder, n)) for n in names
                      if n.endswith(".md") and n != "index.md" and n[0] != "."}
        self.run = json.loads(read_text(os.path.join(self.dir, "run.json")) or "{}")

    def with_status(self, *statuses):
        return [t for t in self.tasks.values() if t.status in statuses]

    def assigned(self, owner, agent_id):
        """这个 agent 可能在做的任务：归它、没被别的 agent 认领、在它启动之前就开始了。

        最后一条排除 retry 之前就在运行的旧 agent，以及帮手（登记的时间为空）；没登记的不按时间排除。
        """
        born = self.run.get("agents", {}).get(agent_id, {}).get("at", "9")
        return [t for t in self.with_status("in_progress")
                if t.owner == owner and t.text("agent") in ("", agent_id) and t.text("started_at") <= born]

    def ready(self):
        """现在可以启动的任务。共享工作区（none）里，写入范围可能重叠的任务不同时进行。"""
        found, running = [], self.with_status("in_progress")
        for t in self.with_status("pending"):
            waiting = not self.ignore_deps and any(self.tasks[d].status not in SETTLED for d in t.deps)
            if not waiting and not (self.isolation == "none" and any(self.may_clash(t, o) for o in running + found)):
                found.append(t)
        return found

    def may_clash(self, a, b):
        """两个任务的写入范围是否可能重叠：只比较通配符之前的固定前缀，宁可误判为重叠。"""
        scopes = [write_globs(find_agent_frontmatter(self.root, t.owner) or "") for t in (a, b)]
        if not self.file_parallel or None in scopes:
            return True
        heads = [[re.split(r"[*?]", glob)[0] for glob in globs] for globs in scopes]
        return any(x.startswith(y) or y.startswith(x) for x in heads[0] for y in heads[1])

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
    """cwd 所属的项目。找不到或配置无效时抛 Refused。"""
    root = session_root(cwd)
    if not root:
        raise Refused(f"找不到项目：当前目录及上级目录里没有含 team-config 的 README.md。还没配置就先运行 {INIT}")
    return Project(root)


@contextlib.contextmanager
def locked(cwd):
    """独占打开项目。多个 agent 可能同时结束，状态与 git 操作必须串行；结束时刷新看板。"""
    tasks = state_dir(find_project(cwd).root, "tasks")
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
    cells = [(f"{EMOJI.get(t.status, '❓')} {t.status}", t.id, t.text("title"), t.owner, ", ".join(t.deps) or "—",
              t.text("attempts") or "0", t.quality) for t in p.tasks.values()]
    rows = ["| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in cells]
    write_text(os.path.join(p.dir, "tasks", "index.md"),
               "# 任务看板\n\n> 由 scripts/dag.py 生成，请勿手改；以各任务文件为准。\n\n"
               "| 状态 | 任务 | 标题 | 负责 | 依赖 | 尝试 | 质量 |\n|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")


# ── git ────────────────────────────────────────────────────


def git(cwd, *args, check=True):
    done = subprocess.run(["git", "-C", cwd, "-c", "core.quotepath=false", *args], stdin=subprocess.DEVNULL, capture_output=True,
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


def uncommitted(tree, untracked="all", *paths):
    """工作树里未提交的文件，相对仓库根。改名算一删一增。"""
    out = git(tree, "status", "--porcelain", "-z", "--no-renames", f"--untracked-files={untracked}", "--", *paths)
    return [entry[3:] for entry in out.split("\0") if entry]


def modified(p):
    """主工作区里受版本控制、有未提交改动的文件。"""
    return uncommitted(p.root, "no", ":/", ":(exclude).agent-team")


def drop_branch(p, name, flag):
    """删分支并把提交号记进 log，之后可以用 git branch <名字> <提交号> 找回。返回是否删掉。"""
    tip = git(p.root, "rev-parse", name)
    if git(p.root, "branch", "-q", flag, name, check=False).returncode:
        return False
    p.log(f"drop branch {name} {tip}")
    return True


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
    if modified(p):
        return f"主工作区有未提交的改动（{shorten(modified(p))}），subagent 的 worktree 看不到它们；请先让用户提交或 stash"
    return None


def sync_worktree(p, tree):
    """让新建的 worktree 从主工作区当前提交出发（Claude Code 在有远端时会从 origin 的默认分支派生）。

    只在 worktree 没有自己的提交时才移动，--keep 保证不丢未提交的改动。
    """
    head = git(p.root, "rev-parse", "HEAD")
    if not git(tree, "rev-list", "-n1", "HEAD", "--not", "--remotes", head):
        git(tree, "reset", "-q", "--keep", head)


# ── 检查 ───────────────────────────────────────────────────


def missing_fields(front):
    """agent 定义缺的必填字段；缺任何一个，Claude Code 都不会加载它。空引号、只有注释也算缺，写在下一行不算。"""
    value = r"""[ \t]*(?:\r?\n[ \t]+)?(?:"[ \t]*[^"\s]|'[ \t]*[^'\s]|[^"'#\s])"""
    return [key for key in ("name", "description") if not re.search(f"(?m)^{key}:{value}", front)]


def usable_agent(p, name):
    """name 是不是能派的 agent：定义在项目或用户目录里且 Claude Code 会加载；含冒号的来自插件，无从核对。"""
    fronts = [find_agent_frontmatter(root, name) for root in (p.root, os.path.expanduser("~"))]
    return ":" in name or any(front is not None and not missing_fields(front) for front in fronts)


def check(p):
    """开工前的体检，把会在中途才暴露的问题一次说清。"""
    agents, found = {}, []
    for path, name, front in agent_definitions(p.root):
        missing = missing_fields(front)
        if missing:
            found.append(f"{os.path.relpath(path, p.root)} 缺 {'、'.join(missing)}，Claude Code 不会加载它")
        else:
            globs = write_globs(front)
            agents.setdefault(name, "不限" if globs is None else globs or "只读")
    if not agents:
        found.append(f".claude/agents/ 里没有可用的业务 agent，至少要有一个；可以运行 {INIT} 创建")
    found += [f"derivation_rules 里的 {role} 没有对应的 agent" for role in dict.fromkeys(p.roles) if not usable_agent(p, role)]
    checkout = checkout_problem(p) if p.isolation == "git-worktree" else None
    return {"isolation": p.isolation, "apply_policy": p.apply_policy, "files_scope_enforcement": "strict" if p.strict else "advisory",
            "agents": agents, "problems": found + ([checkout] if checkout else [])}


def problems(p):
    found = []
    for t in p.tasks.values():
        if not re.fullmatch(r"[\w.-]+", t.id):
            found.append(f"{t.id}: 文件名只能含字母、数字、点、横线、下划线")
        if t.text("id") != t.id:
            found.append(f"{t.id}: id 字段是 {t.text('id')!r}，须与文件名一致")
        if t.status not in STATUSES:
            found.append(f"{t.id}: 未知 status {t.status!r}")
        if t.status == "done" and t.id not in p.run.get("done", []):
            found.append(f"{t.id}: status 被手工改成了 done；改回 pending 由 next 推进，用户自己做完的用 skip")
        if not (t.text("attempts") or "0").isdigit():
            found.append(f"{t.id}: attempts 不是数字")
        if not usable_agent(p, t.owner):
            found.append(f"{t.id}: owner {t.owner!r} 在 .claude/agents/ 里没有可用的定义（name 和 description 必填）")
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


# ── 推进 ───────────────────────────────────────────────────


def step(cwd):
    """next：推进一步。毫无进展时稍等再看，因为运行时不等登记失败的 hook，agent 出错的通知可能比它先到。"""
    with locked(cwd) as p:
        result = advance(p)
        seen = {t.path: read_text(t.path) for t in p.tasks.values()}
    deadline = time.monotonic() + SETTLE
    while result["action"] == "wait" and "finished" not in result and time.monotonic() < deadline:
        time.sleep(0.05)
        if any(read_text(path) != text for path, text in seen.items()):
            with locked(cwd) as p:
                return advance(p)
    return result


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
    result = {"progress": f"{len(p.with_status(*SETTLED))}/{len(p.tasks)}", **({"finished": finished} if finished else {})}
    calls = [dispatch_call(p, t) for t in running if not t.dispatched]
    if calls:
        result.update(action="call_agent", calls=calls,
                      hint="每个 call 原样作为 Agent 工具的参数，多个放在同一条消息里；收到完成通知后再运行 next")
        if missed:
            result["warning"] = (f"{'、'.join(missed)} 之前给过参数但没有派发记录。如果你已经派发过，"
                                 "说明插件的 hook 没有运行，先停下告诉用户")
    elif running:
        silent = [t.id for t in running if p.run.get("agents", {}).get(t.text("agent"), {}).get("waiting")]
        result.update(action="wait", running=[t.id for t in running], hint=(
            f"{'、'.join(silent)} 的 agent 停下了但没给结果：它启动的后台命令还在跑就继续等，跑完会唤醒它；没有就运行 "
            "fail <id> <原因>。" if silent else "") +
            "等完成通知，不要轮询。agent 已结束却还在这里 → fail <id> <原因>；会话重启过 → retry <id>")
    elif len(p.with_status(*SETTLED)) < len(p.tasks):
        result.update(action="escalate", blocked=[t.id for t in p.with_status("pending")],
                      failed=[{"id": t.id, "owner": t.owner, "attempts": t.attempts, "error": t.text("last_error")}
                              for t in p.with_status("failed", "blocked")],
                      hint="用 mediator skill 让用户决定：retry / assign / skip / 手动接手")
    elif not p.with_status("done"):
        result.update(action="present", hint="任务全部跳过，没有候选。让用户决定：新增任务，或用 reject 结束本轮")
    else:
        quality = candidate_quality(p)
        hint = "把候选交给用户；用户明确同意后才运行 accept"
        if p.apply_policy == "auto-apply" and quality == "passed":
            hint = "直接运行 accept"
        elif p.apply_policy == "dry-run":
            hint += "。dry-run 下 accept 只结束本轮并保留成果，不合并、不覆盖、不执行对外动作"
        result.update(action="present", quality=quality, apply_policy=p.apply_policy,
                      candidate=os.path.join(p.root, CANDIDATE), hint=hint)
    return result


def start(p, t):
    if "started" not in p.run:
        p.save_run(started=fresh_moment(p.dir))
    if t.id != MERGE and p.isolation == "git-worktree" and not p.run.get("integration"):
        base = git(p.root, "branch", "--show-current")
        name = unused(f"agent-team/integration-{datetime.now():%Y%m%d-%H%M%S}", lambda n: branch_exists(p.root, n))
        git(p.root, "switch", "-q", "-c", name)
        p.save_run(base=base, integration=name)
        p.log(f"integration {name} from {base}")
    fork = make_fork(p, t) if t.id != MERGE and p.isolation == "directory-fork" else None
    t.report("pending")
    t.set(status="in_progress", attempts=t.attempts + 1, dispatched=False, agent="",
          workspace=fork or ("" if needs_worktree(p, t) else p.root), started_at=fresh_moment(p.dir))
    t.save()
    p.log(f"start {t.id} owner={t.owner} attempt={t.attempts}")


def unused(name, taken=os.path.lexists):
    """name 本身；已被占用则依次试 name-2、name-3……"""
    return next(n for n in itertools.chain([name], (f"{name}-{i}" for i in itertools.count(2))) if not taken(n))


def make_fork(p, t):
    """项目副本 + 已完成任务的产出。每次尝试都用新目录，之前的留到本轮结束。"""
    fork = unused(os.path.join(state_dir(p.root, "forks"), re.sub(r"[^\w.-]", "-", f"{t.owner}-{t.id}")))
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
    if p.isolation == "directory-fork" and t.id != MERGE:
        lines.append("- 删除和改名不会带回主工作区；确有需要就写进 next_steps。")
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
    with contextlib.suppress(FileNotFoundError):  # 任务变化前写的候选已经过时
        os.remove(os.path.join(p.root, CANDIDATE))
    lines = [f"整合结果：{where}", f"候选写到：{os.path.join(p.root, CANDIDATE)}", "", "各任务的回报："]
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
    mine = p.assigned(owner, agent_id)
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
    agents = p.run.get("agents", {})
    agent = {**agents.get(agent_id, {}), "task": t.id}
    p.save_run(agents={**agents, agent_id: agent})
    t.set(agent=agent_id)
    if needs_worktree(p, t):
        t.set(workspace=agent.get("tree", ""))
    if not last_chance:
        try:
            outputs, left = verify(p, t)
        except TaskFailed as e:
            return f"{e}\n请修正后重新给出结果块。"
        if left:
            return (f"这些文件有改动但没有列进 outputs：{shorten(left)}\n"
                    "属于成果就补进 outputs，不是就还原或删除，然后重新给出结果块。")
        if t.id == MERGE and p.isolation == "git-worktree" and modified(p):
            return (f"主工作区里这些受版本控制的文件有未提交的改动：{shorten(modified(p))}\n"
                    "是你校验时产生的就还原；不是就不要动，在 notes 里写明。然后重新给出结果块。")
        t.set(outputs=outputs)
    t.save()
    p.log(f"report {t.id} quality={t.quality} outputs={len(t.items('outputs'))}")
    return None


def finish(p, t):
    """核验并整合一个已回报的任务；不合格则记一次失败。"""
    try:
        outputs, left = verify(p, t)
        t.set(outputs=outputs)
        if needs_worktree(p, t):
            merge_worktree(p, t)
        elif t.id != MERGE and p.isolation == "directory-fork":
            for rel in t.files:
                copy_into(t.text("workspace"), p.integrated, rel)
    except TaskFailed as e:
        return fail(p, t, str(e))
    t.set(status="done", finished_at=now(p.dir), last_error="")
    t.save()
    p.save_run(done=sorted({*p.run.get("done", []), t.id}))
    p.log(f"done {t.id} quality={t.quality}")
    extra = {"undeclared": left, "next_steps": t.items("next_steps")}
    return {"id": t.id, "status": "done", "quality": t.quality, **{k: v for k, v in extra.items() if v}}


def fail(p, t, reason):
    t.report("pending")
    t.set(status="failed" if t.attempts >= p.max_attempts else "pending", last_error=reason)
    t.save()
    p.log(f"fail {t.id} attempt={t.attempts} status={t.status} error={json.dumps(reason, ensure_ascii=False)}")
    return {"id": t.id, "status": t.status, "attempts": t.attempts, "error": reason}


def verify(p, t):
    """核验回报，返回 (规范化的 outputs, 改过却没声明的文件)；不合格抛 TaskFailed。

    合格：产出真实存在、在工作区内、这次真的改过、没越出写入范围、没覆盖并行任务的成果。
    """
    if t.id == MERGE:
        candidate = os.path.join(p.root, CANDIDATE)
        if not os.path.isfile(candidate) or not os.path.getsize(candidate):
            raise TaskFailed(f"没有写出候选 {candidate}")
        return [CANDIDATE], []
    workspace = t.text("workspace")
    if needs_worktree(p, t) and not workspace:
        raise TaskFailed("没有在独立的 worktree 里运行")
    if not os.path.isdir(workspace):
        workspace = p.root  # 没有改动的 worktree 会被 Claude Code 自动移除，内容与主工作区一致
    declared = {item: locate(p, workspace, item) for item in t.files}
    committed, loose = changes(p, t, workspace, [f for found in declared.values() for f in found])
    changed = committed | loose
    idle = [item for item, found in declared.items() if not changed.intersection(found)]
    if idle:
        raise TaskFailed(f"声明的产出没有改动（或被 .gitignore 忽略）：{shorten(idle)}；没做完就继续做，不需要改就从 outputs 去掉")
    files = [f for found in declared.values() for f in found if f in changed]
    empty = [f for f in files if p.isolation != "git-worktree" and not os.path.getsize(os.path.join(workspace, f))]
    if empty:
        raise TaskFailed(f"声明的产出是空文件：{shorten(empty)}")
    result = committed.union(files)
    if "README.md" in result and settings(workspace) != settings(p.root):
        raise TaskFailed("README.md 里的 team-config 被改动或弄丢了；它是整个项目的运行设置，请原样保留")
    globs = write_globs(find_agent_frontmatter(p.root, t.owner) or "") if p.strict else None
    outside = sorted(f for f in result if globs is not None and not in_scope(f, globs))
    if outside:
        raise TaskFailed(f"改动超出 {t.owner} 的 files_scope.write（{', '.join(globs) or '只读'}）：{shorten(outside)}")
    if not needs_worktree(p, t):  # git 合并时自然会发现冲突
        for other in p.with_status("done"):
            clash = set(files) & set(other.files) if other.text("finished_at") >= t.text("started_at") else None
            if clash:
                raise TaskFailed(f"{shorten(sorted(clash))} 已由并行任务 {other.id} 产出；"
                                 "新的工作区里有它的版本，请在其基础上修改")
    alive = sorted(f for f in committed if os.path.lexists(os.path.join(workspace, f)))
    return list(dict.fromkeys(files + alive)) + t.external, sorted(loose.difference(files))


def settings(folder):
    """README 里 team-config 的各行设置，用来判断有没有被改动。"""
    lines = team_config(read_text(os.path.join(folder, "README.md"))).splitlines()
    return [line.split() for line in lines if re.match(r"[ \t-]*\w+:", line)]


def locate(p, workspace, item):
    """声明的一条产出对应的文件，相对工作区；目录展开成其中的文件。"""
    # 正常写相对工作区的路径；也接受绝对路径和相对项目根的写法
    options = [os.path.realpath(os.path.join(base, item)) for base in (workspace, p.root)]
    inside = [path for path in options if is_within(path, workspace) and path != workspace]
    path = next((path for path in inside if os.path.exists(path)), None)
    if not path:
        raise TaskFailed(f"声明的产出不存在：{item}" if inside else f"声明的产出不在工作区内：{item}")
    found = [path] if os.path.isfile(path) else [os.path.join(path, rel) for rel in files_under(path)]
    return [relative(f, workspace) for f in found]


def changes(p, t, workspace, declared):
    """本次尝试改过的文件，分成 (已提交的, 没提交的)，相对工作区。

    共享工作区里分不清是谁改的，只看声明的文件在本轮里有没有动过。
    """
    if needs_worktree(p, t):
        if workspace == p.root:
            return set(), set()
        top, base = git_location(workspace).top, git(p.root, "rev-parse", "HEAD")
        names = git(workspace, "diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD").split("\0")
        return tuple({relative(os.path.join(top, n), workspace) for n in group if n}
                     for group in (names, uncommitted(workspace)))
    isolated = p.isolation == "directory-fork"
    files, since = (files_under(workspace, NOT_FORKED), t.text("started_at")) if isolated else (declared, p.run["started"])
    return set(), {f for f in files if changed_since(os.path.join(workspace, f), since)}


def relative(path, folder):
    return os.path.relpath(path, folder).replace(os.sep, "/")


def merge_worktree(p, t):
    """补交 agent 没提交的产出，再并入整合分支；冲突则撤销合并并判失败。"""
    tree = t.text("workspace")
    if not os.path.isdir(tree):
        return
    literal = "--literal-pathspecs"  # 文件名里的 [ * : 不当通配符
    if t.files and git(tree, literal, "status", "--porcelain", "--", *t.files):
        done = git(tree, literal, "add", "-A", "--", *t.files, check=False)
        if not done.returncode:  # 只提交声明的文件；agent 暂存了却没声明的不带进来
            done = git_commit(tree, literal, "commit", "-q", "-m", f"{t.id}: {t.text('title')}", "--", *t.files,
                              check=False)
        if done.returncode:
            raise TaskFailed(f"产出无法提交：{(done.stderr or done.stdout).strip()}")
    # 用 git 惯用的说法，commitlint 之类的检查默认放行
    merged = git_commit(p.root, "merge", "--no-ff", "-q", "-m",
                        f"Merge {t.id} into {p.run['integration']}\n\n{t.text('title')}", git(tree, "rev-parse", "HEAD"),
                        check=False)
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
        found += [relative(os.path.join(base, n), folder) for n in names]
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
    if not p.with_status("done") or any(t.status not in SETTLED for t in p.tasks.values()):
        raise Refused("没有可接受的候选：先运行 next 完成本轮任务；任务全部跳过时用 reject 结束本轮")
    quality, edited = candidate_quality(p), [] if p.apply_policy == "dry-run" else edited_since_start(p)
    concerns = [f"候选质量是 {quality}"] if quality != "passed" else []
    if edited:
        concerns.append(f"主工作区的这些文件在本轮开始后被改过，会被覆盖（旧版有备份）：{shorten(edited)}")
    if concerns and not force:  # --force 会越过全部理由，所以要一次说全
        raise Refused("；".join(concerns) + "。用户看过并明确接受后，才能加 --force")
    history = unused(os.path.join(p.dir, "history", f"{datetime.now():%Y%m%d-%H%M%S}"))
    result = {"git-worktree": accept_branch, "directory-fork": accept_files}.get(p.isolation, lambda *_: {})(p, history)
    external = [item for t in p.with_status("done") for item in t.external]
    if external:
        result.update(external_actions=external, external_hint="dry-run：只列给用户看，不执行" if p.apply_policy == "dry-run"
                      else "逐条征得用户同意后执行")
    return close(p, history, "accept", result)


def accept_branch(p, history):
    problem = checkout_problem(p)
    if problem:
        raise Refused(problem)
    base, integration = p.run.get("base"), p.run.get("integration")
    if not integration:
        return {}
    if p.apply_policy == "dry-run":
        cleaned = remove_worktrees(p, "-d")  # 趁还在整合分支上：任务分支都已并入它，可以安全删除
        git(p.root, "switch", "-q", base)
        return {"back_on": base, "branch": integration, **cleaned,
                "hint": f"dry-run：没有合并，成果在 {integration}；要采用就 git merge {integration}，不要就删掉它"}
    titles = "\n".join(f"- {t.id} {t.text('title')}" for t in p.with_status("done") if t.id != MERGE)
    git(p.root, "switch", "-q", base)
    merged = git_commit(p.root, "merge", "--no-ff", "-q", "-m", f"Merge {integration} into {base}\n\n{titles}",
                        integration, check=False)
    if merged.returncode:
        clash = git(p.root, "diff", "--name-only", "--diff-filter=U").splitlines()
        git(p.root, "merge", "--abort", check=False)
        git(p.root, "switch", "-q", integration)
        raise Refused(f"{base} 在此期间有了新提交，合并冲突：{shorten(clash)}。请在整合分支上合并 {base} 并解决冲突、"
                      "重新验证后再 accept" if clash else f"合并到 {base} 失败：{(merged.stderr or merged.stdout).strip()}")
    drop_branch(p, integration, "-d")
    return {"merged_into": base, **remove_worktrees(p, "-d")}


def edited_since_start(p):
    """本轮开始后在主工作区被改过、accept 时会被覆盖的文件。"""
    return [rel for rel in files_under(p.integrated) if changed_since(os.path.join(p.root, rel), p.run["started"])]


def accept_files(p, history):
    if p.apply_policy == "dry-run":
        outputs = keep_outputs(p, history, "outputs")
        remove_forks(p)
        return {"outputs": outputs, "hint": "dry-run：没有改动主工作区，成果在 outputs；要采用就把里面的文件复制过去"} if outputs else {}
    files = files_under(p.integrated)
    replaced = [rel for rel in files if os.path.lexists(plain_path(p.root, rel))]  # 先全部检查，再动手
    for rel in replaced:
        copy_into(p.root, os.path.join(history, "replaced"), rel)
    for rel in files:
        copy_into(p.integrated, p.root, rel)
    remove_forks(p)
    return {"applied": files, **({"backup": os.path.join(history, "replaced")} if replaced else {})}


def keep_outputs(p, history, name):
    """把已完成任务的产出移进归档，返回新位置；没有则返回 None。"""
    if not os.path.isdir(p.integrated):
        return None
    target = os.path.join(state_dir(p.root, *relative(history, p.dir).split("/")), name)
    os.rename(p.integrated, target)
    return target


def reject(p, force):
    running = [t.id for t in p.with_status("in_progress") if t.dispatched and t.quality == "pending"]
    if running and not force:
        raise Refused(f"{'、'.join(running)} 的 agent 可能还在运行；确认都已停止后加 --force")
    history = unused(os.path.join(p.dir, "history", f"{datetime.now():%Y%m%d-%H%M%S}"))
    result, base, integration = {}, p.run.get("base"), p.run.get("integration")
    if integration:
        exists = branch_exists(p.root, integration)
        if exists and git(p.root, "branch", "--show-current") == integration:
            problem = checkout_problem(p)
            if problem:
                raise Refused(problem)
            git(p.root, "switch", "-q", base)
        result = {"back_on": base, **remove_worktrees(p, "-D")}
        if exists:
            drop_branch(p, integration, "-D")
    discarded = keep_outputs(p, history, "discarded")  # 用户改主意时还找得回来
    if discarded:
        result["discarded"] = discarded
    remove_forks(p)
    snapshots = os.path.join(p.dir, "snapshots")
    if p.isolation == "none" and os.path.isdir(snapshots):
        result.update(snapshots=snapshots, hint="产物已写在主工作区；要还原请按各目录的 MANIFEST.jsonl 复制回去")
    return close(p, history, "reject", result)


def remove_worktrees(p, flag):
    """移除本轮的 worktree 和分支。有未提交内容的、没并入的、不确定属于本轮又有自己提交的，都保留并报告。"""
    kept = []
    for agent in p.run.get("agents", {}).values():
        tree = agent.get("tree", "")
        if not os.path.isdir(tree):
            continue
        branch = git(tree, "branch", "--show-current", check=False).stdout.strip()
        # 同类型的 agent 也可能在做和本轮无关的事；回报过任务的才确定属于本轮
        unknown = "task" not in agent and git(tree, "rev-list", "-n1", "HEAD", "--not", f"--exclude={branch}", "--branches",
                                              "--remotes")
        if unknown or git(p.root, "worktree", "remove", git_location(tree).top, check=False).returncode:
            kept.append(tree)
        elif branch and not drop_branch(p, branch, flag):
            kept.append(branch)
    return {"kept": kept} if kept else {}


def remove_forks(p):
    forks = os.path.join(p.dir, "forks")
    if os.path.lexists(forks):
        shutil.rmtree(forks)


def close(p, history, decision, result):
    """归档本轮记录，让下一轮从空白开始；evidence / snapshots / log 保留在原处。"""
    state_dir(p.root, *relative(history, p.dir).split("/"))
    p.save_run(decision=decision)
    for name in ("tasks", "candidate.md", "run.json"):
        if os.path.lexists(os.path.join(p.dir, name)):
            os.rename(os.path.join(p.dir, name), os.path.join(history, name))
    p.log(f"{decision} → {relative(history, p.root)}")
    return {"action": "closed", "decision": decision, "history": history, **result}


# ── 命令行 ─────────────────────────────────────────────────


def main(argv):
    command, *args = argv or [""]
    if command == "check" and not args:
        return check(find_project(os.getcwd()))
    if command == "next" and not args:
        return step(os.getcwd())
    with locked(os.getcwd()) as p:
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
        if command == "reject" and args in ([], ["--force"]):
            return reject(p, bool(args))
    raise Refused(__doc__)


if __name__ == "__main__":
    os.environ["CLAUDE_PROJECT_DIR"] = os.getcwd()  # 命令行以当前目录为准；hook 里由 Claude Code 给出会话目录
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=False, indent=1))
    except (Refused, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False, indent=1))
        sys.exit(1)
