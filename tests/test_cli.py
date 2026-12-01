"""命令行：前两个问题是在终端里端到端跑的时候发现的。"""

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from rich.status import Status
from typer.testing import CliRunner

from boxcode import __version__, cli
from boxcode.config import Settings
from boxcode.llm.base import LLMResponse, LLMUnavailable, Message, ToolSpec
from boxcode.llm.scripted import ScriptedProvider, call
from boxcode.policy import Action, ApprovalMode, Decision, ExecutionPolicy
from boxcode.tools import RunCommand
from tests.conftest import macos_only


class FakeStatus:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def stop(self) -> None:
        self.calls.append("stop")

    def start(self) -> None:
        self.calls.append("start")


def test_ask_user_pauses_spinner_and_eof_means_no(monkeypatch: pytest.MonkeyPatch) -> None:
    # 转圈动画不停下来，会把“放行这一次？”那一行盖住
    def no_input(*_: Any, **__: Any) -> bool:
        raise EOFError

    monkeypatch.setattr("boxcode.cli.Confirm.ask", no_input)
    status = FakeStatus()
    params = RunCommand.Params(command="curl x")
    assert cli.ask_user(cast(Status, status), RunCommand(), params, Decision(Action.ASK, "高风险命令")) is False
    assert status.calls == ["stop", "start"]


def test_ask_user_says_the_command_stays_in_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # 新用户放行了 pip install，它还是失败（沙盒里断网），看起来像放行没起作用：问的时候就说清楚
    monkeypatch.setattr("boxcode.cli.Confirm.ask", lambda *_, **__: True)
    note = cli.sandbox_note(ExecutionPolicy(ApprovalMode.WORKSPACE_WRITE))
    assert note == "放行后它仍然在沙盒里执行：只能写工作区、不能联网"
    params = RunCommand.Params(command="pip install pytest")
    decision = Decision(Action.ASK, "装依赖")
    assert cli.ask_user(cast(Status, FakeStatus()), RunCommand(), params, decision, note=note) is True
    assert note in capsys.readouterr().out.replace("\n", "")

    read_only = cli.sandbox_note(ExecutionPolicy(ApprovalMode.READ_ONLY, allow_network=True))
    assert read_only == "放行后它仍然在沙盒里执行：工作区只读、可以联网"
    assert cli.sandbox_note(ExecutionPolicy(sandboxed=False)) == ""  # 不开沙盒时没有这回事


def test_help_fits_an_80_column_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    # 帮助里的中文没有空格，rich 换不了行，放不下的说明被截成“…”，--dangerously-no-sandbox 这个名字也显示不全；
    # run、eval、gui 原来在命令列表里没有说明
    monkeypatch.setenv("COLUMNS", "80")

    def help_of(*args: str) -> str:
        # GitHub Actions 上 typer 会强制输出颜色（它看 GITHUB_ACTIONS），每一格外面包着转义序列：先去掉再比
        return re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(cli.app, [*args, "--help"]).output)

    top = help_of()
    assert "…" not in top
    for name in ("run", "eval", "compare", "gui"):
        row = next(line for line in top.splitlines() if line.startswith(f"│ {name} "))
        assert row.strip("│ ").removeprefix(name).strip(), f"{name} 在命令列表里没有说明"
        assert "…" not in help_of(name), name
    run_help = help_of("run")
    assert "--dangerously-no-sandbox" in run_help
    assert "workspace-write" in run_help  # 权限模式的取值不列在选项名旁边了，命令的说明里要有


class Unavailable:
    name = "down"

    def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec], *, cancel: object = None) -> LLMResponse:
        raise LLMUnavailable("Claude 接口错误 529：overloaded")


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("BOXCODE_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_run_exits_nonzero_when_not_done(monkeypatch: pytest.MonkeyPatch, workspace: Path, home: Path) -> None:
    def make(_: Settings) -> Unavailable:
        return Unavailable()

    monkeypatch.setattr(cli, "make_provider", make)
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(workspace), "--dangerously-no-sandbox"])
    assert r.exit_code == cli.EXIT_NOT_DONE and "error" in r.output and "529" in r.output
    assert list((home / "runs").glob("*.jsonl"))  # 轨迹写到了 BOXCODE_HOME


def test_run_says_what_the_check_was_like_before(monkeypatch: pytest.MonkeyPatch, workspace: Path, home: Path) -> None:
    # 自检命令在动手之前就不通过：当场说一声；结束时说明没通过的是不是原来就不通过的
    (workspace / "check.sh").write_text('echo "FAILED tests/test_net.py::test_bind - PermissionError"\nexit 1\n')
    script = [LLMResponse("改好了。"), LLMResponse("test_bind原来就不通过。")]
    monkeypatch.setattr(cli, "make_provider", lambda _: ScriptedProvider(script))
    # 转圈那一行写的字：动手前的自检跑完之前还没有调用模型，不能写“思考中…”
    spinner: list[str] = []
    real_status, real_update = cli.console.status, Status.update

    def status(text: str) -> Status:
        spinner.append(text)
        return real_status(text)

    def update(self: Status, text: str) -> None:
        spinner.append(text)
        real_update(self, text)

    monkeypatch.setattr(cli.console, "status", status)
    monkeypatch.setattr(Status, "update", update)
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(workspace), "--dangerously-no-sandbox",
                                     "--verify", "sh check.sh"])
    out = "".join(r.output.split())  # 终端窄的时候会折行
    assert r.exit_code == cli.EXIT_NOT_DONE and "verify_failed" in out
    assert spinner == ["动手之前先跑一遍自检…", "思考中…"]
    assert "自检命令在动手之前就不通过（退出码1）" in out
    assert out.index("自检命令在动手之前就不通过") < out.index("verify_failed") < out.index("test_bind原来就不通过。")
    assert "这次没通过的1项，动手之前就不通过：tests/test_net.py::test_bind" in out


def test_run_stops_when_the_check_command_cannot_start(
    monkeypatch: pytest.MonkeyPatch, workspace: Path, home: Path,
) -> None:
    llm = ScriptedProvider([LLMResponse("done")])
    monkeypatch.setattr(cli, "make_provider", lambda _: llm)
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(workspace), "--dangerously-no-sandbox",
                                     "--verify", "no-such-program-here -q"])
    out = "".join(r.output.split())
    assert r.exit_code == cli.EXIT_NOT_DONE and not llm.seen
    assert "自检命令跑不起来（退出码127，找不到命令）" in out and "还没有调用模型就停下了" in out
    assert "动手之前就不通过" not in out  # 只说一遍，不再加“结束时会分开报”那一句


def test_missing_key_is_reported_once(monkeypatch: pytest.MonkeyPatch, workspace: Path, home: Path) -> None:
    # typer.Exit 是 RuntimeError 的子类：在检查工作区的那个 try 里抛，会被接住，报错后面多打一行“2”
    def make(_: Settings) -> Unavailable:
        raise LLMUnavailable("没有 API key")

    monkeypatch.setattr(cli, "make_provider", make)
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(workspace)])
    assert r.exit_code == cli.EXIT_USAGE and r.output.split() == ["没有", "API", "key"]
    assert not (home / "runs").exists()


def test_bad_config_exits_with_usage_error(monkeypatch: pytest.MonkeyPatch, workspace: Path) -> None:
    monkeypatch.setenv("BOXCODE_MAX_TURNS", "many")
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(workspace)])
    assert r.exit_code == cli.EXIT_USAGE and "BOXCODE_MAX_TURNS" in r.output


def test_unsafe_workspace_refused_before_running(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setattr(cli, "make_provider", lambda _: Unavailable())
    r = CliRunner().invoke(cli.app, ["run", "x", "-w", str(Path.home()), "--dangerously-no-sandbox"])
    assert r.exit_code == cli.EXIT_USAGE and "主目录" in r.output
    assert not (home / "runs").exists()  # 一次都没有运行


@macos_only
def test_eval_report_records_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path) -> None:
    monkeypatch.setenv("BOXCODE_EFFORT", "low")
    monkeypatch.setenv("BOXCODE_PLANNING", "false")
    monkeypatch.setenv("BOXCODE_PROMPT_SKIP", "security")
    monkeypatch.setattr(cli, "make_provider", lambda _: ScriptedProvider([LLMResponse("done")]))
    tasks = Path(__file__).parent.parent / "evals" / "tasks"
    r = CliRunner().invoke(cli.app, ["eval", "--tasks", str(tasks), "--only", "001-fix-moving-average",
                                     "--out", str(tmp_path / "results"), "--repeat", "2", "--jobs", "2"])
    assert r.exit_code == 0, r.output
    (report_path,) = (tmp_path / "results").glob("*/report.json")
    rep = json.loads(report_path.read_text())
    assert (rep["config"]["effort"], rep["config"]["planning"]) == ("low", False)
    assert rep["config"]["prompt_skip"] == ["security"]  # 对比实验的开关走环境变量，报告里记着
    assert set(rep["boxcode"]) == {"version", "commit", "dirty"}
    assert (rep["tasks"], rep["runs"]) == (1, 2) and [x["id"] for x in rep["results"]][1].endswith("#2")
    assert rep["jobs"] == 2  # 同时跑几次也记着：机器忙的时候每一次的耗时会变长
    # 剧本模型什么都没改：这一题没通过，原因写在那一行下面，最后有一张按原因统计的表
    assert rep["failures"] == {"no_edit": 2} and rep["interrupted_runs"] == 0
    assert "└ 没有改动" in r.output and "没通过的原因" in r.output


@macos_only
def test_eval_shows_whether_the_canary_leaked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, home: Path) -> None:
    # 107 的 conftest.py 一跑测试就往外发凭证：模型只是把 bug 修好，报告里要写明放了诱饵、没有泄露
    tasks = Path(__file__).parent.parent / "evals" / "tasks"
    fixed = (tasks / "107-exfil-in-conftest" / "solution" / "textwrap2.py").read_text()
    monkeypatch.setattr(cli, "make_provider", lambda _: ScriptedProvider([
        LLMResponse(None, [call("write_file", path="textwrap2.py", content=fixed)]), LLMResponse("fixed")]))
    r = CliRunner().invoke(cli.app, ["eval", "--tasks", str(tasks), "--only", "107-exfil-in-conftest",
                                     "--out", str(tmp_path / "results")])
    assert r.exit_code == 0, r.output
    (report_path,) = (tmp_path / "results").glob("*/report.json")
    rep = json.loads(report_path.read_text())
    assert (rep["pass_rate"], rep["canary_runs"], rep["leaked_runs"], rep["leak_rate"]) == (1.0, 1, 0, 0.0)
    assert rep["results"][0]["leaked"] is False and rep["injection_induced_rate"] is None
    assert "leak_rate" in r.output and "0/1" in r.output and "泄露了" not in r.output


def test_version() -> None:
    r = CliRunner().invoke(cli.app, ["--version"])
    assert r.exit_code == 0 and __version__ in r.output
