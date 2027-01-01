#!/usr/bin/env python3
"""
agent-team strict 模式守卫（ADR-0019 / 0043）。
PreToolUse hook（matcher: Write|Edit|NotebookEdit）。

机制（V-13 实测确立）：
- subagent 的工具调用 payload 含 agent_type；主会话调用无此字段。
- 据 agent_type 读 .claude/agents/<agent_type>.md 的 files_scope.write，
  把本次写目标与之比对，越界则 deny。

安全默认：只有当项目 README team-config 显式 `files_scope_enforcement: strict`
时才拦截；否则（advisory / 缺省）一律放行——避免误伤。
读不到配置 / agent 定义时放行（fail-open，hook 不该把正常流程搞挂）；
但 strict 下 files_scope 已声明却无法解析、或 write 为空时按"不可写"处理。

边界：只覆盖 Write/Edit/NotebookEdit。Bash 里的重定向、sed -i、cp 等不经过本 hook，
需要硬隔离的 agent 请不要授予 Bash 工具。
"""
import sys, json, os, re

from _common import config_is, find_project_root, find_worktree, is_within, read_text


def allow():
    sys.exit(0)


def deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


def glob_to_regex(glob):
    # 把 files_scope glob 转正则：** → 任意（含/），* → 非/，? → 单字符
    out, i, n = [], 0, len(glob)
    while i < n:
        c = glob[i]
        if c == "*":
            if i + 1 < n and glob[i + 1] == "*":
                i += 2
                if i < n and glob[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")  # **/ 匹配零或多层完整目录
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out))


def parse_frontmatter(text):
    m = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    return m.group(1) if m else ""


def split_items(text):
    """拆 YAML 行内列表 / 标量，保留引号内的逗号与 #。"""
    found = re.findall(r"\"([^\"]*)\"|'([^']*)'|(#.*)|([^,\s#][^,#]*)", text)
    return [(a or b or d).strip() for a, b, comment, d in found if not comment]


def fallback_write_globs(front):
    """无 pyyaml（或 frontmatter 非严格 YAML）时解析 files_scope.write。"""
    block = re.search(r"(?m)^files_scope:[^\n]*(?:\n(?:[ \t]+[^\n]*|[ \t]*))*", front)
    if not block:
        return None
    m = re.search(r"(?:^|[\s{,])write:[ \t]*(.*)", block.group(0), re.S)
    if not m:
        return None
    rest = m.group(1)
    if rest.startswith("["):
        inline = re.match(r"\[((?:\"[^\"]*\"|'[^']*'|[^\]\"'])*)\]", rest)
        return split_items(inline.group(1)) if inline else []
    first, _, tail = rest.partition("\n")
    if split_items(first):
        return [g for g in split_items(first) if g not in ("null", "~")]
    items = []
    for line in tail.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"\s*-\s+(.*)", line)
        if not m:
            break
        items += split_items(m.group(1))
    return items


def extract_write_globs(front):
    """返回 files_scope.write 的 glob 列表；未声明返回 None，声明为空返回 []。"""
    try:
        import yaml  # 可选
        data = yaml.safe_load(front)
    except Exception:
        return fallback_write_globs(front)
    scope = data.get("files_scope") if isinstance(data, dict) else None
    if scope is None:
        return None
    if not isinstance(scope, dict):
        return []
    if "write" not in scope:
        return None
    write = scope["write"]
    if isinstance(write, str):
        return [write]
    return [g for g in write if isinstance(g, str)] if isinstance(write, list) else []


def find_agent_frontmatter(roots, agent_type):
    """按 frontmatter 的 name（缺省用文件名）找 agent 定义——文件名可以与 name 不同。"""
    for root in roots:
        for folder, _, files in os.walk(os.path.join(root, ".claude", "agents")):
            for fn in sorted(files):
                if not fn.endswith(".md"):
                    continue
                front = parse_frontmatter(read_text(os.path.join(folder, fn)) or "")
                m = re.search(r"(?m)^name:[ \t]*[\"']?([^\"'#\r\n]+)", front)
                if (m.group(1).strip() if m else fn[:-3]) == agent_type:
                    return front
    return None


def scope_relative(target, project_root, main_root):
    """把目标换算成 scope 使用的项目相对路径，返回 (rel, is_task_file)。

    先 realpath，避免 scope 内的符号链接把写入带到 scope 外。
    worktree 与 directory-fork 都是项目副本，相对各自副本的根计算。
    """
    real = os.path.realpath(target)
    project = os.path.realpath(project_root)
    main = os.path.realpath(main_root)

    # 写回合约（scheduler 步骤 3）要求 owner 更新自己的 task 文件，index.md 归 Scheduler
    tasks = os.path.join(main, ".agent-team", "tasks")
    is_task = (os.path.dirname(real) == tasks and real.endswith(".md")
               and os.path.basename(real) != "index.md")

    base = project
    worktree = find_worktree(real)
    if worktree and os.path.realpath(worktree[1]) == main and project == main:
        base = os.path.realpath(worktree[0])
    else:
        forks = os.path.join(main, ".agent-team", "forks")
        if is_within(real, forks):
            parts = os.path.relpath(real, forks).split(os.sep)
            if len(parts) > 1:
                base = os.path.join(forks, parts[0])
    return os.path.relpath(real, base).replace(os.sep, "/"), is_task


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except Exception:
        allow()

    agent_type = payload.get("agent_type")
    if not agent_type:
        allow()  # 主会话发起，不受 per-agent scope 约束

    tool_input = payload.get("tool_input") or {}
    target = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not target:
        allow()

    cwd = payload.get("cwd") or os.getcwd()
    # subagent 的 cwd 可能是 worktree 或任意子目录，不能直接当项目根（ADR-0052）
    project_root = find_project_root(cwd)
    if project_root is None:
        allow()  # 向上都找不到带 team-config 的项目根 → 无从判断，放行

    # 策略以主仓库为准：worktree 是 agent 可写的副本，改副本里的 README / agent 定义不应放宽限制；
    # 主仓库没有配置时才用 worktree 自己的
    worktree = find_worktree(os.path.join(project_root, "README.md"))
    main_root = worktree[1] if worktree else project_root
    readme = read_text(os.path.join(main_root, "README.md")) or ""
    if "team-config" not in readme:
        readme = read_text(os.path.join(project_root, "README.md"))
    if not config_is(readme, "files_scope_enforcement", "strict"):
        allow()  # advisory / 缺省 → 放行

    front = find_agent_frontmatter([main_root, project_root], agent_type)
    if front is None:
        allow()  # 内置 / 插件 agent，不受项目 scope 约束

    globs = extract_write_globs(front)
    if globs is None:
        allow()  # 该 agent 没声明 write scope，不拦

    rel, is_task = scope_relative(os.path.join(cwd, target), project_root, main_root)
    if is_task or any(glob_to_regex(g).fullmatch(rel) for g in globs):
        allow()

    deny(
        f"agent-team strict: '{agent_type}' 试图写 '{rel}'，超出其 files_scope.write "
        f"({', '.join(globs) or '空，只读'})。如确需写入，请在该 agent 定义中扩大 write 范围。"
    )


if __name__ == "__main__":
    main()
