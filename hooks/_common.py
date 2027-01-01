"""agent-team hooks 与 scripts/dag.py 的公共函数：定位项目、解析配置、不跟随符号链接的安全写入。"""
import contextlib
import json
import os
import re
import subprocess
from collections import namedtuple

# ── 读取与解析 ──────────────────────────────────────────────


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def team_config(readme_text):
    """README 里 team-config 的正文：第一个含 kind 的代码块；没写成代码块时取提到 team-config 之后的全部文本。"""
    text = (readme_text or "").partition("team-config")[2]
    blocks = re.findall(r"```[^\n]*\n(.*?)```", text, re.S)
    return next((block for block in blocks if re.search(r"(?m)^[ \t]*kind:", block)), text)


def config_value(readme_text, key):
    """team-config 里 `key: value` 的值；行首锚定，去掉引号与行尾注释。没有则返回 None。"""
    found = re.search(rf"(?m)^[ \t]*{re.escape(key)}:[ \t]*([\"']?)(.*?)\1[ \t]*(?:#.*)?$", team_config(readme_text))
    return found.group(2) or None if found else None


FRONTMATTER = re.compile(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)


def parse_frontmatter(text):
    found = FRONTMATTER.match(text or "")
    return found.group(1) if found else ""


def unescape(text):
    try:
        return json.loads(f'"{text}"')
    except ValueError:
        return re.sub(r"\\(.)", r"\1", text)


def split_items(text):
    """拆 YAML 行内列表 / 标量，保留引号内的逗号与 #。"""
    found = re.findall(r"\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|(#.*)|([^,\s#][^,#]*)", text)
    return [(unescape(a) if a else b or d.strip()) for a, b, comment, d in found if not comment]


def yaml_items(rest):
    """解析 `key:` 之后的列表：行内列表、块列表或单个标量。空或无法解析返回 []。"""
    rest = rest.lstrip(" \t")
    if rest.startswith("["):
        inline = re.match(r"\[((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|[^\]\"'])*)\]", rest)
        return split_items(inline.group(1)) if inline else []
    first, _, tail = rest.partition("\n")
    if split_items(first):
        return [item for item in split_items(first) if item not in ("null", "~")]
    items = []
    for line in tail.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        entry = re.match(r"\s*-\s+(.*)", line)
        if not entry:
            break
        items += split_items(entry.group(1))
    return items


# ── 定位 ───────────────────────────────────────────────────


def parents(path):
    """path 自身及其所有上级目录，由近到远。"""
    cur = os.path.abspath(path)
    while True:
        yield cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return
        cur = parent


def is_within(path, root):
    """path 是否为 root 自身或其后代（两者须已规范化）。"""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # Windows 跨盘符
        return False


def find_project_root(start):
    """从 start 向上找项目根（ADR-0052）：README.md 含 `team-config` 的最近目录；找不到返回 None。

    directory-fork 是项目副本，同样含 README；从 fork 内出发时返回主项目根。
    """
    fork = re.match(r"(.+?)[\\/]\.agent-team[\\/]forks(?:[\\/]|$)", os.path.abspath(start))
    for cur in parents(fork.group(1) if fork else start):
        if "team-config" in (read_text(os.path.join(cur, "README.md")) or ""):
            return cur
    return None


# top: 所在工作树的根；repo: 主仓库根；gitdir: linked worktree 的 git 目录（主工作树为 None）
GitLocation = namedtuple("GitLocation", "top repo gitdir")


def git_location(path):
    """path（文件或目录，可以不存在）属于哪个 git 工作树；不在 git 里返回 None。

    `.git` 文件内容不可直接信任：伪造的 gitdir 可把写入引向任意目录。因此要求 git 自己维护的
    反向指针 <gitdir>/gitdir 也指回这个 .git 文件，对不上就当作独立仓库。
    """
    for top in parents(path):
        dotgit = os.path.join(top, ".git")
        if os.path.lexists(dotgit):
            break
    else:
        return None
    alone = GitLocation(top, top, None)
    pointer = re.match(r"gitdir:\s*(.+)$", (read_text(dotgit) or "").strip()) if os.path.isfile(dotgit) else None
    if not pointer:
        return alone
    # git 2.48+ 可写相对路径；绝对路径时 join 会忽略前缀
    gitdir = os.path.normpath(os.path.join(top, pointer.group(1).strip()))
    worktrees = os.path.dirname(gitdir)
    common = os.path.dirname(worktrees)
    if os.path.basename(worktrees) != "worktrees" or os.path.basename(common) != ".git":
        return alone
    back = (read_text(os.path.join(gitdir, "gitdir")) or "").strip()
    if not back or os.path.realpath(os.path.join(gitdir, back)) != os.path.realpath(dotgit):
        return alone
    return GitLocation(top, os.path.dirname(common), gitdir)


def session_root(cwd):
    """本次会话的项目根，没有 team-config 时返回 None。

    worktree / fork 是 agent 可写的副本，不能当配置来源。运行时给出的 CLAUDE_PROJECT_DIR 始终是
    会话自己的目录（会话本身跑在 worktree 里时也对）；没有它时，worktree 里的 cwd 换算到主仓库的对应位置。
    """
    declared = os.environ.get("CLAUDE_PROJECT_DIR")
    root = find_project_root(declared) if declared else None
    if root:
        return root
    root, here = find_project_root(cwd), git_location(cwd)
    if here and here.gitdir:
        return find_project_root(os.path.join(here.repo, os.path.relpath(root or cwd, here.top))) or root
    return root


def copy_base(path, root):
    """path 位于 root 的 fork 或同仓库的其他 worktree 里时，返回该副本中与 root 对应的目录，否则 None。

    path 与 root 都须是 realpath。
    """
    forks = os.path.join(root, ".agent-team", "forks")
    if is_within(path, forks) and path != forks:
        return os.path.join(forks, os.path.relpath(path, forks).split(os.sep)[0])
    here, home = git_location(path), git_location(root)
    if here and home and here.top != home.top and os.path.realpath(here.repo) == os.path.realpath(home.repo):
        return os.path.normpath(os.path.join(here.top, os.path.relpath(root, home.top)))
    return None


def agent_definitions(root):
    """.claude/agents/ 里的定义：(路径, 名字, frontmatter)。从项目根向上到仓库根为止，近的在前；没写 name 时用文件名。"""
    here = git_location(root)
    for folder in parents(root):
        for sub, _, files in os.walk(os.path.join(folder, ".claude", "agents")):
            for path in (os.path.join(sub, n) for n in sorted(files) if n.endswith(".md") and n[0] != "."):
                front = parse_frontmatter(read_text(path))
                name = re.search(r"(?m)^name:[ \t]*[\"']?([^\"'#\r\n]+)", front)
                yield path, name.group(1).strip() if name else os.path.basename(path)[:-3], front
        if not here or folder == here.top:
            return


def find_agent_frontmatter(root, agent_type):
    """项目里名为 agent_type 的 agent 的 frontmatter，没有则返回 None。"""
    return next((front for _, name, front in agent_definitions(root) if name == agent_type), None)


# ── files_scope ─────────────────────────────────────────────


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


def _write_globs_without_yaml(front):
    """无 pyyaml（或 frontmatter 非严格 YAML）时解析 files_scope.write。"""
    block = re.search(r"(?m)^files_scope:[^\n]*(?:\n(?:[ \t]+[^\n]*|[ \t]*))*", front)
    write = block and re.search(r"(?:^|[\s{,])write:(.*)", block.group(0), re.S)
    return yaml_items(write.group(1)) if write else None


def write_globs(front):
    """返回 files_scope.write 的 glob 列表；未声明返回 None，声明为空返回 []。"""
    try:
        import yaml  # 可选
        data = yaml.safe_load(front)
    except Exception:
        return _write_globs_without_yaml(front)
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


def in_scope(rel, globs):
    return any(glob_to_regex(g).fullmatch(rel) for g in globs)


# ── 安全写入 ────────────────────────────────────────────────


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


def state_dir(root, *parts):
    """root/.agent-team 下的目录，没有就建。

    里面有快照和项目副本，默认不该进版本库：项目没提交过 .agent-team 时，放一个忽略一切的 .gitignore。
    """
    base = safe_makedirs(root, ".agent-team")
    if not os.path.lexists(os.path.join(base, ".gitignore")):
        tracked = ""
        with contextlib.suppress(OSError):  # 没装 git
            if git_location(root):
                tracked = subprocess.run(["git", "-C", root, "ls-files", "--", ".agent-team"], stdin=subprocess.DEVNULL,
                                         capture_output=True, text=True).stdout
        if not tracked:
            append_line(base, ".gitignore", "*")
    return safe_makedirs(base, *parts)


def append_line(directory, name, line):
    """追加一行；目标文件是符号链接时抛 OSError。"""
    path = os.path.join(directory, name)
    if os.path.islink(path):
        raise OSError(f"拒绝跟随符号链接: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o644), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def append_jsonl(directory, name, record):
    append_line(directory, name, json.dumps(record, ensure_ascii=False))
