"""agent-team hooks 公共函数：项目根定位、worktree 解析、不跟随符号链接的安全写入。"""
import json
import os
import re


def find_project_root(start):
    """从 start 向上找项目根（ADR-0052）：README.md 含 `team-config` 的最近目录；找不到返回 None。

    directory-fork 是项目副本，同样含 README；从 fork 内出发时返回主项目根，
    否则 agent 改自己 fork 里的配置就能影响守卫。
    """
    cur = os.path.abspath(start)
    fork = re.match(r"(.+?)[\\/]\.agent-team[\\/]forks(?:[\\/]|$)", cur)
    if fork:
        cur = fork.group(1)
    while True:
        text = read_text(os.path.join(cur, "README.md"))
        if text and "team-config" in text:
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def config_is(readme_text, key, value):
    """team-config 是否含 `key: value`。行首锚定；容忍引号与行尾注释。"""
    return bool(re.search(
        rf"(?m)^[ \t]*{re.escape(key)}:[ \t]*([\"']?){re.escape(value)}\1[ \t]*(?:#.*)?$",
        readme_text or ""))


def is_within(path, root):
    """path 是否为 root 自身或其后代（两者须已规范化）。"""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # Windows 跨盘符
        return False


def find_worktree(path):
    """若 path 位于 git linked worktree 内，返回 (worktree_root, main_root, gitdir)，否则 None。

    `.git` 文件内容不可直接信任：伪造的 gitdir 可把写入引向任意目录。
    因此要求 git 自己维护的反向指针 <gitdir>/gitdir 也指回这个 .git 文件。
    """
    cur = os.path.dirname(os.path.abspath(path))
    while True:
        dotgit = os.path.join(cur, ".git")
        if os.path.lexists(dotgit):
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    if not os.path.isfile(dotgit):
        return None  # 主工作树

    m = re.match(r"gitdir:\s*(.+)$", (read_text(dotgit) or "").strip())
    if not m:
        return None
    # git 2.48+ 可写相对路径；绝对路径时 join 会忽略 cur
    gitdir = os.path.normpath(os.path.join(cur, m.group(1).strip()))
    worktrees = os.path.dirname(gitdir)
    common = os.path.dirname(worktrees)
    if os.path.basename(worktrees) != "worktrees" or os.path.basename(common) != ".git":
        return None
    back = (read_text(os.path.join(gitdir, "gitdir")) or "").strip()
    if not back or os.path.realpath(os.path.join(gitdir, back)) != os.path.realpath(dotgit):
        return None
    return cur, os.path.dirname(common), gitdir


def safe_makedirs(root, *parts):
    """在 root 下逐级建目录；任一级是符号链接就抛 OSError，防止写到项目外。"""
    cur = root
    for part in parts:
        if part in ("", ".", ".."):
            raise OSError(f"非法路径片段: {part!r}")
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise OSError(f"拒绝跟随符号链接: {cur}")
        os.makedirs(cur, exist_ok=True)
    return cur


def append_jsonl(directory, name, record):
    """追加一条 JSON 记录；目标文件是符号链接时抛 OSError。"""
    path = os.path.join(directory, name)
    if os.path.islink(path):
        raise OSError(f"拒绝跟随符号链接: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o644), "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
