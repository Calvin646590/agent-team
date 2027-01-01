#!/usr/bin/env python3
"""
agent-team 任务生命周期 hook（ADR-0056），把 subagent 的派发、启动、结束接到 scripts/dag.py。

- PreToolUse（Agent）：只放行 `dag.py next` 给出的派发——任务已启动、owner 与隔离方式一致、没有重复派发
- PreToolUse（Bash）：dag.py 的 next / fail 免授权，项目设为 auto-apply 时 accept 也免；其余需要用户决定的命令
  仍走正常授权；子 agent 不能运行 dag.py
- PostToolUse / PostToolUseFailure（Agent）：后台启动成功就记下 agent 与任务的对应；没能启动、或前台结束却没有
  回报，记一次失败
- SubagentStart：登记 agent，并让它的 worktree 从整合分支出发，保证看得到上游成果
- SubagentStop：把 agent 的结果块写进任务文件；缺失、失实或有遗漏时退回让它补正一次
- StopFailure：后台 agent 因 API 出错中断，记一次失败

与 agent-team 任务无关的 agent 一律不干预。出错时不拦截（非零退出码只显示报错，不阻断）。
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import dag  # noqa: E402
from _common import copy_base, find_project_root  # noqa: E402  dag 已把 hooks/ 加进 sys.path

SCRIPT = os.path.abspath(dag.__file__)
# 免授权的命令，参数只接受不会被 shell 展开的写法
TASK_FILE = re.compile(r"\.agent-team[/\\]tasks[/\\]([\w.-]+)\.md")  # 内核给出的提示词里都有
STEP = re.compile(r'''python3 ("?)%s\1 (next|check|accept|fail [\w.-]+ ("[^"$`\\!]*"|'[^']*'))''' % re.escape(SCRIPT))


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
    if payload.get("agent_id"):  # agent 不能推进调度，更不能验收自己的成果
        return deny("调度由主会话推进；你只需完成自己的任务，并在最后一条消息里给出结果块") if SCRIPT in command else None
    step = STEP.fullmatch(command.strip())
    if payload.get("permission_mode") == "plan" or not step:
        return None
    if step.group(2) != "accept":
        return decide("allow", "推进任务，只改动本轮的隔离工作区与状态")
    root = find_project_root(payload["cwd"])  # 命令行以当前目录为准
    if root and dag.Project(root).apply_policy == "auto-apply":
        return decide("allow", "项目设置了 apply_policy: auto-apply")
    return None


def guard_dispatch(payload):
    call = payload.get("tool_input") or {}
    agent_type = call.get("subagent_type")
    found = TASK_FILE.search(call.get("prompt") or "")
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


def unreported(project, test):
    """已派发、还没有回报，且满足 test 的任务。"""
    return [t for t in project.with_status("in_progress") if t.dispatched and t.quality == "pending" and test(t)]


def after_dispatch(payload):
    """Agent 工具返回。返回时 agent 已经结束却没有回报，就不会再有回报了：记一次失败，由 next 重派或升级。"""
    call, response = payload.get("tool_input") or {}, payload.get("tool_response")
    response = response if isinstance(response, dict) else {}
    found = TASK_FILE.search(call.get("prompt") or "")
    error = payload.get("error") or ("agent 结束了，但没有给出有效的结果块" if response.get("status") == "completed" else None)

    def this_call(t):  # 没记下 agent 的才是刚才派的这个；别的 agent 只是提到了任务文件时，类型对不上
        return found and t.id == found.group(1) and t.owner == call.get("subagent_type") and not t.text("agent")
    if not (error or response.get("agentId")) or not unreported(dag.find_project(payload["cwd"]), this_call):
        return None
    with dag.locked(payload["cwd"]) as p:
        error = error or p.run.get("agents", {}).get(response.get("agentId"), {}).get("crashed")
        for task in unreported(p, this_call):
            if error:
                dag.fail(p, task, error[:300])
            else:
                task.set(agent=response["agentId"])
                task.save()
    return None


def agent_crashed(payload):
    """agent 因 API 出错中断，不会再有 SubagentStop。还不知道它负责哪个任务时先登记，由 after_dispatch 处理。"""
    agent_id = payload.get("agent_id")
    if agent_id not in dag.find_project(payload["cwd"]).run.get("agents", {}):
        return None  # 主会话出错，或 agent 与任务无关
    reason = f"agent 中途停止：{payload.get('last_assistant_message') or payload.get('error')}"[:300]
    with dag.locked(payload["cwd"]) as p:
        mine, agents = unreported(p, lambda t: t.text("agent") == agent_id), p.run.get("agents", {})
        for task in mine:
            dag.fail(p, task, reason)
        if not mine and agent_id in agents:
            p.save_run(agents={**agents, agent_id: {**agents[agent_id], "crashed": reason}})
    return None


def register_agent(payload):
    if not any(t.owner == payload["agent_type"]
               for t in dag.find_project(payload["cwd"]).with_status("in_progress")):
        return None
    with dag.locked(payload["cwd"]) as p:
        agents = p.run.get("agents", {})
        if payload["agent_id"] in agents:  # 被恢复的旧 agent，工作区保持原样
            return None
        tree = copy_base(os.path.realpath(payload["cwd"]), p.root) if p.isolation == "git-worktree" else None
        p.save_run(agents={**agents, payload["agent_id"]: {"at": dag.now(p.dir), "tree": tree or ""}})
        if not tree:
            return None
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


HANDLERS = {"PreToolUse": before_tool, "PostToolUse": after_dispatch, "PostToolUseFailure": after_dispatch,
            "SubagentStart": register_agent, "SubagentStop": collect_report, "StopFailure": agent_crashed}

if __name__ == "__main__":
    event = json.load(sys.stdin)
    handler = HANDLERS.get(event.get("hook_event_name"))
    try:
        output = handler(event) if handler else None
    except dag.Refused:  # 不是 agent-team 项目
        output = None
    if output:
        print(json.dumps(output, ensure_ascii=False))
