#!/usr/bin/env python3
"""
agent-team 任务生命周期 hook（ADR-0056），把 subagent 的派发、启动、结束接到 scripts/dag.py。

- PreToolUse（Agent）：只放行 `dag.py next` 给出的派发——任务已启动、owner 与隔离方式一致、没有重复派发
- PreToolUse（Bash）：免授权运行 dag.py 的推进类命令；accept / reject 不在其列，仍走正常授权
- SubagentStart：登记 worktree，并让它从整合分支出发，保证看得到上游成果
- SubagentStop：把 agent 的结果块写进任务文件；缺失、失实或有遗漏时退回让它补正一次

与 agent-team 任务无关的 agent 一律不干预。出错时不拦截（非零退出码只显示报错，不阻断）。
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import dag  # noqa: E402

# 参数只接受不会被 shell 展开的写法
STEP = re.compile(r'''python3 ("?)%s\1 (next|(retry|skip|assign)( [\w.:-]+)+|fail [\w.-]+ ("[^"$`\\!]*"|'[^']*'))'''
                  % re.escape(os.path.abspath(dag.__file__)))


def decide(decision, reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": f"agent-team: {reason}"}}


def deny(reason):
    return decide("deny", reason)


def before_tool(payload):
    return approve_step(payload) if payload.get("tool_name") == "Bash" else guard_dispatch(payload)


def approve_step(payload):
    """后台 agent 的完成通知会开启新回合，skill 声明的权限随之失效；不在这里放行，每完成一个任务都要问用户一次。"""
    command = (payload.get("tool_input") or {}).get("command") or ""
    if payload.get("permission_mode") != "plan" and STEP.fullmatch(command.strip()):
        return decide("allow", "推进任务，只改动本轮的隔离工作区与状态")
    return None


def guard_dispatch(payload):
    call = payload.get("tool_input") or {}
    agent_type = call.get("subagent_type")
    found = re.search(r"\.agent-team[/\\]tasks[/\\]([\w.-]+)\.md", call.get("prompt") or "")
    project = dag.find_project(payload["cwd"])
    if agent_type != dag.MERGER and not (found and any(t.owner == agent_type for t in project.tasks.values())):
        return None
    if not found:
        return deny("Merger 由 dag.py next 在全部任务结束后给出调用参数，不要自行派发")
    with dag.locked(payload["cwd"]) as p:
        task = p.tasks.get(found.group(1))
        if not task or task.status != "in_progress":
            return deny(f"{found.group(1)} 没有启动（{task.status if task else '任务不存在'}）。先运行 dag.py next，按它给出的参数派发")
        if task.dispatched:
            return deny(f"{task.id} 已经派发过，等它的完成通知；若它已停止，运行 dag.py fail {task.id} <原因>")
        expected = dag.dispatch_call(p, task)
        for key in ("subagent_type", "isolation"):
            if call.get(key) != expected.get(key):
                return deny(f"{task.id} 的 {key} 应为 {expected.get(key) or '不传'}，实际是 {call.get(key) or '未传'}")
        task.set(dispatched=True)
        task.save()
    return None


def prepare_worktree(payload):
    if not any(t.owner == payload["agent_type"] and dag.needs_worktree(p, t)
               for p in [dag.find_project(payload["cwd"])] for t in p.with_status("in_progress")):
        return None
    with dag.locked(payload["cwd"]) as p:
        tree = dag.copy_base(os.path.realpath(payload["cwd"]), p.root)
        worktrees = p.run.get("worktrees", {})
        if not tree or payload["agent_id"] in worktrees:  # 不在 worktree 里，或是被恢复的旧 agent
            return None
        p.save_run(worktrees={**worktrees, payload["agent_id"]: tree})
        try:
            dag.sync_worktree(p, tree)
        except dag.Refused as e:
            return {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext":
                    f"注意：这个 worktree 没能同步到整合分支，可能缺少上游成果（{e}）。"
                    f"开始前先运行 git merge {p.run.get('integration')}。"}}
    return None


def collect_report(payload):
    if not any(t.owner == payload["agent_type"]
               for t in dag.find_project(payload["cwd"]).with_status("in_progress")):
        return None
    last_chance = bool(payload.get("stop_hook_active"))
    with dag.locked(payload["cwd"]) as p:
        problem = dag.collect(p, payload["agent_type"], payload["agent_id"],
                              payload.get("last_assistant_message"), last_chance)
    return {"decision": "block", "reason": problem} if problem and not last_chance else None


HANDLERS = {"PreToolUse": before_tool, "SubagentStart": prepare_worktree, "SubagentStop": collect_report}

if __name__ == "__main__":
    event = json.load(sys.stdin)
    handler = HANDLERS.get(event.get("hook_event_name"))
    try:
        output = handler(event) if handler else None
    except dag.Refused:  # 不是 agent-team 项目
        output = None
    if output:
        print(json.dumps(output, ensure_ascii=False))
