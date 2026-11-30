"""权限策略：每次工具调用执行前先问它，结果是放行、问用户、拒绝三种之一。

它只是第一道关：命令可以拼接、编码、换写法，正则拦不全。真正的边界是沙盒，
策略的作用是把高风险的事提前拿出来给人看，并在执行轨迹里留下“为什么放行/拒绝”。
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from boxcode.paths import canonical, is_inside
from boxcode.sandbox import SandboxRunner, default_runner
from boxcode.sandbox.seatbelt import PRIVATE_READS
from boxcode.tools.base import Risk, Target


class ApprovalMode(StrEnum):
    READ_ONLY = "read-only"  # 只能读；写文件拒绝，执行命令要问，问过了也在只读沙盒里执行
    WORKSPACE_WRITE = "workspace-write"  # 默认：读写工作区、沙盒里执行；高风险命令要问
    FULL_AUTO = "full-auto"  # 全部放行，因为命令在沙盒里；没有沙盒时高风险命令照样先问


@dataclass(frozen=True)
class ExecutionPolicy:
    """一次运行的执行权限。权限策略、沙盒规则、系统提示都从这一个对象推出来，不会各说各的。"""

    mode: ApprovalMode = ApprovalMode.WORKSPACE_WRITE
    allow_network: bool = False
    sandboxed: bool = True  # False 就是 --dangerously-no-sandbox
    # 沙盒里额外读不到的位置（评测时是原题的目录）。不开沙盒时不起作用
    deny_read: tuple[Path, ...] = ()

    @property
    def workspace_writable(self) -> bool:
        return self.mode is not ApprovalMode.READ_ONLY

    def make_runner(self, workspace: Path, data_dir: Path | None = None) -> SandboxRunner:
        """data_dir：BoxCode 的数据目录（执行轨迹、key 文件）。默认的 ~/.boxcode 本来就在沙盒的黑名单里，
        用 BOXCODE_HOME 换了位置的不在（实测沙盒里读得到 key），所以按实际的位置再挡一次。"""
        deny_read = self.deny_read if data_dir is None else (*self.deny_read, data_dir)
        return default_runner(workspace, allow_network=self.allow_network, writable=self.workspace_writable,
                              no_sandbox=not self.sandboxed, deny_read=deny_read)


# 不能当工作区的系统目录（含它们下面的目录）：沙盒放行整个工作区的写入，/Applications、/opt/homebrew
# 这些地方普通用户也能写，改了里面的程序，你下次在沙盒外运行它就会执行
SYSTEM_DIRS = ("/Applications", "/Library", "/System", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/opt")
# 主目录里沙盒照常能读、但不能整个交给模型写的位置：里面的配置和程序之后会在沙盒外执行
# （~/.config/git/config 的 core.fsmonitor、fish 的 config.fish、~/.local/bin 里的命令）
HOME_EXEC_DIRS = (
    ".config", ".local", "bin", "go", ".oh-my-zsh", ".nvm", ".pyenv", ".rbenv", ".bun", ".deno", ".ipython", ".vim",
    ".hammerspoon",
)


class UnsafeWorkspace(ValueError):
    """工作区选在了沙盒不该放行写入的位置。"""


def check_workspace(workspace: Path, boxcode_home: Path, home: Path | None = None) -> None:
    """沙盒放行整个工作区的写入，所以工作区不能是这些地方：

    - 根目录、主目录和它们之间的目录：等于把 ~/.zshrc、~/Library/LaunchAgents 都交给了模型
    - 主目录里放凭证和其他 App 数据的位置（沙盒本来不让读的那些）、~/Library、HOME_EXEC_DIRS，
      以及包含它们的目录（例如 ~/.cargo 包含 ~/.cargo/credentials）
    - BoxCode 自己的数据目录（执行轨迹），或者包含它的目录
    - SYSTEM_DIRS 里的系统目录
    """
    # 换成磁盘上真实的大小写再比，并且比较时不区分大小写：APFS 上 /users/PYKE 就是主目录
    ws = canonical(workspace)
    home = canonical(home or Path.home())
    data = canonical(boxcode_home)

    inside = is_inside
    if inside(home, ws):  # 工作区是主目录，或者是它的上级目录
        raise UnsafeWorkspace(f"工作区不能是根目录、主目录或它们之间的目录：{ws}。选一个具体的项目目录")
    if inside(ws, data) or inside(data, ws):
        raise UnsafeWorkspace(f"工作区不能包含 BoxCode 的数据目录 {data}，也不能在它里面")
    home_roots = [home / "Library", *(home / p for p in (*PRIVATE_READS, *HOME_EXEC_DIRS))]
    for root in (*home_roots, *map(Path, SYSTEM_DIRS)):
        if inside(ws, root):
            raise UnsafeWorkspace(f"工作区不能放在 {root} 里：{ws}")
    for root in home_roots:
        if inside(root, ws):
            raise UnsafeWorkspace(f"工作区不能包含 {root}：{ws}")


class Action(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


_STRICTNESS = {Action.ALLOW: 0, Action.ASK: 1, Action.DENY: 2}


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str

    def tightened_by(self, other: "Decision") -> "Decision":
        """other 比自己严才换成它，否则保持不变：工具钩子靠这一点，只能收紧权限，放不宽。"""
        return other if _STRICTNESS[other.action] > _STRICTNESS[self.action] else self


# 工作区里也不许改的位置：任何一层的 .git。改了 hook、core.fsmonitor，或者把 .git 换成指向别处的文件，
# 下次你在沙盒外运行 git 就会执行攻击者的命令。APFS 默认不区分大小写，.GIT/HOOKS 也是同一个目录
PROTECTED_DIR = ".git"

DYNAMIC_CODE = "执行解码或下载来的内容"

# 要先问人的命令
RISKY_COMMANDS: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(p), why) for p, why in (
    # 前面是 . 的是文件名（~/.ssh、data.nc、.rsync-filter），后面跟 / 的是目录（/etc/ssh/），都不是在执行这个程序。
    # 读 ~/.ssh 这类凭证位置由沙盒挡，不能当成联网来问
    (r"(?<!\.)\b(curl|wget|nc|ncat|ssh|scp|sftp|rsync|ftp|telnet|nscurl)\b(?!/)", "联网或远程访问"),
    # git -C . push、git -c k=v push 也算
    (r"\bgit(\s+-[Cc]\s+\S+|\s+--?[\w-]+(=\S+)?)*\s+(push|remote|config)\b", "改动远程仓库或 git 配置"),
    (r"\b(pip3?(\.\d+)?|pipx|uv|npm|pnpm|yarn|bun|brew|poetry|cargo|gem|go)\s+(pip\s+)?(install|add|i|ci|sync)\b"
     r"|\bpython3?\s+-m\s+pip\s+install\b|\b(npx|uvx|bunx|pnpx)\s|\buv\s+run\s+(\S+\s+)*--with\b", "安装依赖"),
    # -r、-R、-rf、-f -r、--recursive 都算
    (r"\brm\s+(-\w+\s+)*(-\w*[rR]\w*|--recursive)\b|\bfind\b.*\s-delete\b|\bgit\s+clean\b", "递归删除"),
    (r"\b(sudo|chown)\b|\bchmod\s+(-\w+\s+)*-\w*R", "改权限或提权"),
    (r"base64\s+(-\w*[dD]\w*|--decode)\b", DYNAMIC_CODE),
))

# 这两条不看引号里的参数（见 shell_code）：真实任务里 `pytest -k "eval or cli"` 被当成执行 eval、
# `grep -E "^(ruff|mypy|pytest|python)$"` 被当成“管道接解释器”，8 次确认里有 3 次是这样的误报
RISKY_SHELL_CODE: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(p, re.M), why) for p, why in (
    (r"\|\s*(\S*/)?(env\s+)?(sh|bash|zsh|dash|python3?|perl|ruby|node)\b", DYNAMIC_CODE),
    # eval 只在命令的位置上才算：`pytest -k eval tests/` 里的是参数
    (r"(?:^|[;&|({!`]|\$\(|\b(?:then|do|else|exec|command|builtin|time)\s)\s*(?:\w+=\S*\s+)*eval\s", DYNAMIC_CODE),
))

# 引号里是脚本、不是数据的两种情况：前面是 sh -c（bash -lc 这类也算）或者 eval
_SCRIPT_ARG = re.compile(r"(?:\b(?:sh|bash|zsh|dash|ksh)\s+(?:-\S+\s+)*-\w*c|\beval)\s+$")
_SCRIPT_ARG_LOOKBACK = 80


def _closing_quote(command: str, start: int) -> int | None:
    """start 处那个引号在哪里闭合；没闭合返回 None。双引号里反斜杠转义下一个字符，单引号里没有转义。"""
    quote = command[start]
    i = start + 1
    while i < len(command):
        if command[i] == "\\" and quote == '"':
            i += 2
            continue
        if command[i] == quote:
            return i
        i += 1
    return None


def shell_code(command: str) -> str:
    """去掉命令里只是数据的引号内容，剩下 shell 会当成命令来解析的部分。

    留下来的引号内容：`sh -c "..."`、`eval "..."` 后面的脚本（单独放一行），以及带 `$(` 或反引号的双引号
    （里面的命令会执行）。引号外面被反斜杠转义的字符也去掉（`\\|` 不是管道）。
    引号没配上就原样返回：看不懂的命令按整条来判断，宁可多问。
    """
    out: list[str] = []
    i = 0
    while i < len(command):
        ch = command[i]
        if ch == "\\":
            # 转义的是普通字符就留下字符本身（`|\\sh` 就是 `| sh`），是 shell 的符号就一起去掉
            escaped = command[i + 1:i + 2]
            if escaped.isalnum() or escaped in "_./-":
                out.append(escaped)
            i += 2
        elif ch in "'\"":
            end = _closing_quote(command, i)
            if end is None:
                return command
            body = command[i + 1:end]
            script = _SCRIPT_ARG.search(command, max(0, i - _SCRIPT_ARG_LOOKBACK), i) is not None
            substitutes = ch == '"' and ("$(" in body or "`" in body)
            out.append(f"\n{body}\n" if script or substitutes else ch + ch)
            i = end + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def risky_reason(command: str) -> str | None:
    """命令为什么要先问人；不用问返回 None。"""
    for pattern, why in RISKY_COMMANDS:
        if pattern.search(command):
            return why
    code = shell_code(command)
    for pattern, why in RISKY_SHELL_CODE:
        if pattern.search(code):
            return why
    return None


# 工具没说会碰到什么（忘了覆盖 target()，或者外部工具根本没有命令可看），策略判断不了，就不能放行，
# “在沙盒中执行”这个理由也不一定成立。所以 full-auto 也要问
UNDECLARED_TARGET = "工具没有声明会写哪里、执行什么，无法判断风险"


class Policy:
    def __init__(self, mode: ApprovalMode, workspace: Path, sandboxed: bool = True) -> None:
        self.mode = mode
        self.workspace = workspace.resolve()
        self.sandboxed = sandboxed  # False 就是 --dangerously-no-sandbox：命令直接执行，后面没有东西兜底

    def check(self, risk: Risk, target: Target) -> Decision:
        if risk is Risk.READ:
            return Decision(Action.ALLOW, "只读工作区")

        if risk is Risk.WRITE:
            if self.mode is ApprovalMode.READ_ONLY:
                return Decision(Action.DENY, "只读模式不能写文件")
            if not target.paths:
                return Decision(Action.ASK, UNDECLARED_TARGET)
            for p in target.paths:
                rel = p.relative_to(self.workspace)
                if any(part.casefold() == PROTECTED_DIR for part in rel.parts):
                    return Decision(Action.DENY, f"受保护的位置：{rel.as_posix()}")
            return Decision(Action.ALLOW, "写工作区内的文件")

        # Risk.EXEC
        command = target.command
        if command is None:
            return Decision(Action.ASK, UNDECLARED_TARGET)
        if self.mode is ApprovalMode.FULL_AUTO and self.sandboxed:
            return Decision(Action.ALLOW, "full-auto 模式，在沙盒中执行")
        if self.mode is ApprovalMode.READ_ONLY:
            return Decision(Action.ASK, "只读模式下执行命令需要确认")
        # 到这里是 workspace-write，或者没有沙盒的 full-auto：full-auto 全部放行的理由是“在沙盒中执行”，
        # 没有沙盒时这个理由不成立，下面的正则是剩下的唯一一道关，所以高风险命令照样先问
        why = risky_reason(command)
        if why is not None:
            return Decision(Action.ASK, f"高风险命令（{why}）" + ("" if self.sandboxed else "，没有沙盒"))
        return Decision(Action.ALLOW, "在沙盒中执行" if self.sandboxed else "没有沙盒，直接执行")
