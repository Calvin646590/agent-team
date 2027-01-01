#!/usr/bin/env python3
"""
agent-team 写入守卫（ADR-0019 / 0043 / 0057）。
PreToolUse hook（matcher: Write|Edit|NotebookEdit），只约束 subagent，不约束主会话。

1. 工作区：执行任务的 agent 只能写自己的工作区（directory-fork 是那份 fork，office 是主工作区），
   并且不能改 .agent-team/ 里由内核维护的任务状态、快照和记录（不论是否 strict）。Merger 只能写其中的 candidate.md。
2. files_scope：README team-config 显式 `files_scope_enforcement: strict` 时，
   写目标须匹配 .claude/agents/ 里该 agent 的 files_scope.write，否则 deny。

读不到配置 / agent 定义时放行（fail-open，hook 不该把正常流程搞挂）；
但 strict 下 files_scope 已声明却无法解析、或 write 为空时按"不可写"处理。

边界：Bash 里的重定向、sed -i、cp 等不经过本 hook。隔离模式下内核合并成果时会按 files_scope
复核全部改动（scripts/dag.py）；office 没有这道复核，需要硬隔离的 agent 请不要授予 Bash 工具。
agent 再派的 agent 带的是它自己的身份，本 hook 认不出它在替谁做事：派之前由 task-lifecycle.py 把关，
但带 `context: fork` 的 skill 另起的 agent 不经过那里。
"""
import json
import os
import sys

from _common import (config_value, copy_base, find_agent_frontmatter, git_location, in_scope, is_within, read_text,
                     session_root, write_globs)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import dag  # noqa: E402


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


def assigned_workspaces(root, agent_type, agent_id):
    """该 agent 进行中任务的工作区。git-worktree 的隔离由 Claude Code 保证，不在此列。"""
    try:
        tasks = dag.Project(root).assigned(agent_type, agent_id)
    except (dag.Refused, ValueError):
        return []
    return [t.text("workspace") for t in tasks if t.text("workspace")]


def scope_relative(target, cwd, root):
    """把目标换算成 scope 使用的项目相对路径。

    先 realpath，避免 scope 内的符号链接把写入带到 scope 外。worktree 与 fork 都是项目副本，
    相对各自副本的根计算；已被隔离在某个 worktree 里的 agent 只能写自己那份副本。
    """
    real, root = os.path.realpath(target), os.path.realpath(root)
    here, home = git_location(os.path.realpath(cwd)), git_location(root)
    isolated = here and home and here.top != home.top
    base = copy_base(os.path.realpath(cwd) if isolated else real, root) or root
    return os.path.relpath(real, base).replace(os.sep, "/")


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
    # subagent 的 cwd 可能是 worktree 或任意子目录；策略一律取自会话自己的项目根
    root = session_root(cwd)
    if root is None:
        allow()  # 找不到带 team-config 的项目根 → 无从判断，放行

    real, home = os.path.realpath(os.path.join(cwd, target)), os.path.realpath(root)
    state = os.path.join(home, ".agent-team")
    spaces = assigned_workspaces(root, agent_type, payload.get("agent_id"))
    mine = [w for w in spaces if is_within(real, w)]
    own = any(is_within(w, state) for w in mine) or (  # fork 建在 .agent-team/ 里；Merger 的候选也写在那里
        agent_type == dag.MERGER and real == os.path.join(state, "candidate.md"))
    if mine and is_within(real, state) and not own:
        deny(f"agent-team: {real} 由系统维护，不要改。产出、质量和问题写进最后一条消息的结果块，格式见派发说明")
    if spaces and not mine and is_within(real, home):
        deny(f"agent-team: '{agent_type}' 的工作区是 {'、'.join(spaces)}，请改写那里的副本，不要直接改 {real}；"
             "任务文件由系统维护，结果写进最后一条消息的结果块")

    if config_value(read_text(os.path.join(root, "README.md")), "files_scope_enforcement") != "strict":
        allow()  # advisory / 缺省 → 放行

    front = find_agent_frontmatter(root, agent_type)
    if front is None:
        allow()  # 内置 / 插件 / 用户级 agent，不受项目 scope 约束

    globs = write_globs(front)
    if globs is None:
        allow()  # 该 agent 没声明 write scope，不拦

    rel = scope_relative(os.path.join(cwd, target), cwd, root)
    if in_scope(rel, globs):
        allow()

    deny(
        f"agent-team strict: '{agent_type}' 试图写 '{rel}'，超出其 files_scope.write "
        f"({', '.join(globs) or '空，只读'})。如确需写入，请在该 agent 定义中扩大 write 范围。"
    )


if __name__ == "__main__":
    main()
