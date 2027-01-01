#!/usr/bin/env python3
"""
agent-team 任务生命周期 hook（ADR-0056），把 subagent 的派发、启动、结束接到 scripts/dag.py。

- PreToolUse（Agent）：只放行 `dag.py next` 给出的派发——任务已启动、owner 与隔离方式一致、没有重复派发；
  agent 自己派帮手时，不让帮手绕过隔离与写入范围
- PreToolUse（Bash）：dag.py 的 next / fail 免授权，项目设为 auto-apply 时 accept 也免；其余需要用户决定的命令
  仍走正常授权；子 agent 不能运行 dag.py
- PostToolUse / PostToolUseFailure（Agent）：后台启动成功就记下 agent 与任务的对应；没能启动、或前台结束却没有
  回报，记一次失败
- SubagentStart：登记 agent，并让它的 worktree 从整合分支出发，保证看得到上游成果
- SubagentStop：把 agent 的结果块写进任务文件；缺失、失实或有遗漏时退回让它补正一次，仍没有就记一次失败
- StopFailure：后台 agent 因 API 出错中断，记一次失败

与 agent-team 任务无关的 agent 不干预（strict 下派帮手除外）。出错时不拦截（非零退出码只显示报错，不阻断）。
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import dag  # noqa: E402
from _common import copy_base, find_project_root  # noqa: E402  dag 已把 hooks/ 加进 sys.path

SCRIPT = os.path.abspath(dag.__file__)
TASK_FILE = re.compile(r"\.agent-team[/\\]tasks[/\\]([\w.-]+)\.md")  # 内核给出的提示词里都有
READ_ONLY = ("Explore", "Plan")  # Claude Code 内置，没有写文件的工具
NO_RESULT = "agent 结束了，但没有给出有效的结果块"
# 免授权的命令，参数只接受不会被 shell 展开的写法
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
    if payload.get("agent_id"):
        working = own_task(payload, project)
        denied = guard_helper(project, payload.get("agent_type"), agent_type, working)
        if denied or working:  # 执行任务的 agent 派的是帮手，不是任务
            return denied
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


def own_task(payload, project):
    """发起调用的 agent 正在执行的任务。"""
    return payload.get("agent_id") and project.assigned(payload.get("agent_type"), payload["agent_id"])


def guard_helper(project, me, helper, working):
    """agent 再派 agent。写入守卫只看得到后者自己的身份，所以它能写的不能比派它的 agent 多。"""
    if helper in READ_ONLY or working and project.isolation == "git-worktree":
        return None  # 运行时把帮手关在同一个 worktree 里，越出写入范围的改动在合并时会查出来
    if working:
        return deny("执行任务时不要再派会写文件的 agent，它不受你的工作区约束。自己完成；查资料可以派 Explore")
    if not project.strict:
        return None
    declared = {name: dag.write_globs(dag.find_agent_frontmatter(project.root, name) or "") is not None for name in (me, helper)}
    if declared[me] and not declared[helper]:
        return deny(f"strict：{me} 有写入范围，不能派没有声明 files_scope.write 的 {helper or 'agent'} 代写。查资料可以派 Explore")
    return None


def unreported(project, test):
    """已派发、还没有回报，且满足 test 的任务。"""
    return [t for t in project.with_status("in_progress") if t.dispatched and t.quality == "pending" and test(t)]


def after_dispatch(payload):
    """Agent 工具返回。返回时 agent 已经结束却没有回报，就不会再有回报了：记一次失败，由 next 重派或升级。"""
    call, response = payload.get("tool_input") or {}, payload.get("tool_response")
    response = response if isinstance(response, dict) else {}
    found, project = TASK_FILE.search(call.get("prompt") or ""), dag.find_project(payload["cwd"])
    error = payload.get("error") or (NO_RESULT if response.get("status") == "completed" else None)

    def this_call(t):  # 没记下 agent 的才是刚才派的这个；别的 agent 只是提到了任务文件时，类型对不上
        return found and t.id == found.group(1) and t.owner == call.get("subagent_type") and not t.text("agent")
    if own_task(payload, project) or not (error or response.get("agentId")) or not unreported(project, this_call):
        return None
    with dag.locked(payload["cwd"]) as p:
        error = error or p.run.get("agents", {}).get(response.get("agentId"), {}).get("gone")
        for task in unreported(p, this_call):
            if error:
                dag.fail(p, task, error[:300])
            else:
                task.set(agent=response["agentId"])
                task.save()
    return None


def mark(p, agent_id, **values):
    agents = p.run.get("agents", {})
    p.save_run(agents={**agents, agent_id: {**agents.get(agent_id, {}), **values}})


def gone(p, agent_id, reason):
    """这个 agent 不会再回报了：记一次失败。还不知道它负责哪个任务时先登记，由 after_dispatch 处理。"""
    mine = unreported(p, lambda t: t.text("agent") == agent_id)
    for task in mine:
        dag.fail(p, task, reason[:300])
    if not mine:
        mark(p, agent_id, gone=reason[:300])


def agent_crashed(payload):
    """agent 因 API 出错中断，不会再有 SubagentStop。"""
    if payload.get("agent_id") in dag.find_project(payload["cwd"]).run.get("agents", {}):  # 否则是主会话或无关的 agent
        with dag.locked(payload["cwd"]) as p:
            gone(p, payload["agent_id"], f"agent 中途停止：{payload.get('last_assistant_message') or payload.get('error')}")
    return None


def register_agent(payload):
    if not any(t.owner == payload["agent_type"]
               for t in dag.find_project(payload["cwd"]).with_status("in_progress")):
        return None
    with dag.locked(payload["cwd"]) as p:
        agents, agent_id = p.run.get("agents", {}), payload["agent_id"]
        if agent_id in agents:  # 被唤醒或恢复的旧 agent，工作区保持原样
            mark(p, agent_id, waiting=False)
            return None
        tree = copy_base(os.path.realpath(payload["cwd"]), p.root) if p.isolation == "git-worktree" else None
        helper = tree and any(a.get("tree") == tree for a in agents.values())
        mark(p, agent_id, at="" if helper else dag.now(p.dir), tree=tree or "")  # 帮手不负责任务，见 Project.assigned
        if helper or not tree:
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
    last_chance, agent_id = bool(payload.get("stop_hook_active")), payload["agent_id"]
    with dag.locked(payload["cwd"]) as p:
        problem = dag.collect(p, payload["agent_type"], agent_id, payload.get("last_assistant_message"), last_chance)
        if not problem:
            return None
        # 会话里还有别的后台任务（旧版本不提供列表）：可能是它启动的，跑完会唤醒它
        running = payload.get("background_tasks")
        may_wake = running is None or any(t.get("id") not in {agent_id, *p.run.get("agents", {})} for t in running)
        if last_chance and may_wake:
            mark(p, agent_id, waiting=True)
        elif last_chance:
            gone(p, agent_id, NO_RESULT)
    if last_chance:
        return None
    wait = "\n如果你在等自己启动的后台命令，直接说明即可；跑完你会被唤醒，到时再给出结果块。" if may_wake else ""
    return {"decision": "block", "reason": problem + wait}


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
