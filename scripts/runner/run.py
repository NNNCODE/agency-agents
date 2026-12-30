#!/usr/bin/env python3
"""Hand tasks to the agents in this repo, through OpenCode, within a budget.

    run.py                 do the next task that is due
    run.py --all           keep going until nothing is due or affordable
    run.py --task NAME     do this task now, due or not
    run.py status          what was spent and done in this period

Tasks, reports and spending live in ~/.agency-runner/. See README.md.
"""
from __future__ import annotations

import argparse
import calendar
import contextlib
import ctypes
import datetime as dt
import difflib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:
    sys.exit("在 Windows 上请在 WSL 里运行：这里的安全限制只在 Linux 和 macOS 上有效")

REPO = Path(__file__).resolve().parents[2]
KEY = "ANTHROPIC_API_KEY"
NOTES = ".agency-runner"  # folder inside the temporary copy for files the runner adds
CHECKER_ROLE = "Reality Checker"
MAX_PATCH = 300_000  # characters
DEFAULTS = {"monthly_usd": 200, "period_start_day": 1, "model": None, "max_minutes": 60, "base_url": None}
DAYS = {"once": 30, "week": 7, "month": 31}  # how far back "recent changes" goes on a first run
STATUS = {"passed": "通过", "needs_you": "需要你看"}


class Problem(Exception):
    """Something the user has to fix. The message is shown as it is."""


class ProviderDown(Problem):
    """The model service refused us, so the other tasks would fail as well."""


# --- tasks -----------------------------------------------------------------

@dataclass
class Task:
    name: str
    role: str
    project: Path
    body: str
    mode: str = "report"
    every: str = "once"
    max_usd: float = 5.0
    model: str | None = None
    allow: list[str] = field(default_factory=list)


def split_header(text: str, strict: bool = True) -> tuple[dict[str, str], str]:
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    match = re.match(r"---\n(.*?)\n---\n?(.*)", text, re.S)
    if not match:
        raise Problem("文件开头要有用 --- 包起来的设置")
    head = {}
    for line in match[1].split("\n"):
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if line:
            key, colon, value = line.partition(":")
            if not colon and strict:
                raise Problem(f"看不懂这一行：{line}")
            head[key.strip()] = value.strip()
    return head, match[2].strip()


def parse_task(path: Path) -> Task:
    head, body = split_header(path.read_text(encoding="utf-8"))
    unknown = set(head) - {"role", "project", "mode", "every", "max_usd", "model", "allow"}
    if unknown:
        raise Problem(f"不认识的设置：{', '.join(sorted(unknown))}")
    for key in ("role", "project"):
        if not head.get(key):
            raise Problem(f"缺少 {key}")
    if not body:
        raise Problem("没有写要做什么")
    if not re.fullmatch(r"[\w-]+", path.stem):
        raise Problem("文件名只能用文字、数字、- 和 _")
    task = Task(path.stem, head["role"], Path(head["project"]).expanduser(), body)
    task.model = head.get("model") or None
    task.mode = head.get("mode", task.mode)
    if task.mode not in ("report", "edit"):
        raise Problem("mode 只能是 report 或 edit")
    task.every = head.get("every", task.every)
    if task.every not in DAYS:
        raise Problem("every 只能是 once、week 或 month")
    try:
        task.max_usd = float(head.get("max_usd", task.max_usd))
    except ValueError:
        task.max_usd = 0
    if not (math.isfinite(task.max_usd) and task.max_usd > 0):
        raise Problem("max_usd 要是大于 0 的数字")
    try:
        task.allow = json.loads(head.get("allow", "[]"))
        assert isinstance(task.allow, list) and all(isinstance(c, str) and c.strip() for c in task.allow)
    except (ValueError, AssertionError):
        raise Problem('allow 要写成 ["npm ci", "npm test"] 这样') from None
    if any(c in command for command in task.allow for c in "*?"):
        raise Problem("allow 里要写完整的命令，不能用 * 或 ?")
    return task


def load_tasks(home: Home) -> tuple[list[Task], list[str]]:
    tasks, problems = [], []
    for path in sorted(home.tasks.glob("*.md")):
        try:
            tasks.append(parse_task(path))
        except (Problem, UnicodeDecodeError) as error:
            problems.append(f"{path.name}：{error}")
    return tasks, problems


# --- dates -----------------------------------------------------------------

def on_day(year: int, month: int, day: int) -> dt.date:
    return dt.date(year, month, min(day, calendar.monthrange(year, month)[1]))


def period_start(today: dt.date, day: int) -> dt.date:
    start = on_day(today.year, today.month, day)
    if start > today:
        last_month = today.replace(day=1) - dt.timedelta(days=1)
        start = on_day(last_month.year, last_month.month, day)
    return start


def is_due(every: str, last: dt.date | None, today: dt.date) -> bool:
    if last is None:
        return True
    if every == "week":
        return today >= last + dt.timedelta(days=7)
    if every == "month":
        return today >= on_day(last.year + last.month // 12, last.month % 12 + 1, last.day)
    return False


# --- files kept between runs -----------------------------------------------

class Home:
    def __init__(self, root: Path):
        self.root = root
        self.tasks, self.reports, self.work = root / "tasks", root / "reports", root / "work"
        self.ledger_file, self.config_file = root / "ledger.jsonl", root / "config.json"

    def create(self, example: bool = True) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in (self.tasks, self.reports, self.work):
            folder.mkdir(exist_ok=True)
        if not self.config_file.exists():
            shown = {k: v for k, v in DEFAULTS.items() if k != "base_url"}
            self.config_file.write_text(json.dumps(shown, indent=2) + "\n", encoding="utf-8")
        if example:
            text = (Path(__file__).parent / "example-task.md").read_text(encoding="utf-8")
            (self.tasks / "example.md").write_text(text.replace("{repo}", str(REPO)), encoding="utf-8")

    def config(self) -> dict:
        try:
            config = {**DEFAULTS, **json.loads(self.config_file.read_text(encoding="utf-8"))}
        except ValueError as error:
            raise Problem(f"{self.config_file} 不是有效的 JSON：{error}") from None
        number = lambda key: isinstance(config[key], (int, float)) and config[key] > 0
        if not (number("monthly_usd") and number("max_minutes") and config["period_start_day"] in range(1, 32)):
            raise Problem(f"{self.config_file} 里的金额、分钟数要大于 0，period_start_day 要在 1 到 31 之间")
        return config

    def write(self, **entry) -> None:
        now = dt.datetime.now()
        entry = {"date": now.date().isoformat(), "time": now.strftime("%H:%M:%S"), **entry}
        with self.ledger_file.open("a+b") as file:
            # A crash can leave half a line behind; never glue a new entry to it.
            if file.tell():
                file.seek(-1, os.SEEK_END)
                if file.read(1) != b"\n":
                    file.write(b"\n")
            file.write(json.dumps(entry, ensure_ascii=False).encode() + b"\n")

    def ledger(self) -> list[dict]:
        entries = []
        if self.ledger_file.exists():
            for line in self.ledger_file.read_text(encoding="utf-8").splitlines():
                with contextlib.suppress(ValueError):
                    entries.append(json.loads(line))
        return entries

    def spent(self, since: dt.date) -> float:
        return sum(e["usd"] for e in self.ledger() if e["kind"] == "cost" and e["date"] >= since.isoformat())

    def last_done(self) -> dict[str, dict]:
        return {e["task"]: e for e in self.ledger() if e["kind"] == "result"}

    @contextlib.contextmanager
    def lock(self):
        """Held by the running process and released by the system if it dies."""
        with (self.root / "lock").open("w") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Problem("已经有一个运行器在工作，这次不再启动") from None
            for left in self.work.glob("task-*"):  # from a run that was killed
                shutil.rmtree(left, ignore_errors=True)
            yield


def history_env(root: Path) -> dict:
    """Settings for OpenCode on the conversations kept from earlier tasks. Without a key it can show them, not go on with them."""
    home = {name: root / "history" / name.lower() for name in ("DATA", "STATE", "CONFIG", "CACHE")}
    settings = home["CONFIG"] / "opencode/opencode.json"
    if not settings.exists():
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
                                        "policies": [{"action": "tool.use", "resource": "*", "effect": "deny"}]}), encoding="utf-8")
    return {**{k: v for k, v in os.environ.items() if k != KEY}, **{f"XDG_{name}_HOME": str(path) for name, path in home.items()},
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_FREE_MODELS": "1"}


# --- roles -----------------------------------------------------------------

def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def divisions() -> list[str]:
    return list(json.loads((REPO / "divisions.json").read_text(encoding="utf-8"))["divisions"])


def find_role(name: str) -> str:
    """Return the instructions of the role with this name."""
    names = []
    for division in divisions():
        for path in sorted((REPO / division).rglob("*.md")):
            with contextlib.suppress(Problem):
                head, body = split_header(path.read_text(encoding="utf-8"), strict=False)
                found = head.get("name", "").strip("\"'")
                if found and slug(found) == slug(name):
                    return body
                names.append(found)
    close = difflib.get_close_matches(name, names, 3)
    raise Problem(f"没有叫“{name}”的角色" + (f"，是不是想写：{'、'.join(close)}" if close else ""))


# --- the temporary copy a task works in --------------------------------------

def git(cwd: Path, *args: str) -> str:
    """Run git without the API key, and without hooks or helpers that settings could start."""
    env = {k: v for k, v in os.environ.items() if k != KEY and k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    safe = ("core.fsmonitor=false", f"core.hooksPath={os.devnull}", "commit.gpgSign=false")
    command = ["git", *(part for setting in safe for part in ("-c", setting)), *args]
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise Problem(f"git {next(a for a in args if not a.startswith('-'))} 失败：{done.stderr.strip()[-300:]}")
    return done.stdout


def is_secret(name: str) -> bool:
    return any(re.fullmatch(r"\.env(rc|\..*)?|.*\.env", part, re.I) for part in Path(name).parts)


NO_SECRETS = [f":(exclude,glob,icase)**/{name}{tail}" for name in (".env", ".envrc", ".env.*", "*.env") for tail in ("", "/**")]


@dataclass
class Workspace:
    root: Path  # everything below is inside this temporary folder
    dir: Path  # the project folder inside the clone
    source: Path  # the user's own repository
    dirty: bool

    def git(self, *args: str) -> str:
        """Use the real git folder, which the agent cannot reach, whatever it puts at .git."""
        clone = self.root / "project"
        return git(clone, f"--git-dir={self.root / 'git'}", f"--work-tree={clone}", *args)

    def patch(self) -> str:
        self.git("add", "-A")
        return self.git("diff", "--cached", "--no-ext-diff", "--no-textconv")

    def note(self, name: str, text: str) -> None:
        (self.dir / NOTES).mkdir(exist_ok=True)
        if len(text) > MAX_PATCH:
            text = text[:MAX_PATCH] + "\n[... cut here: too long ...]\n"
        (self.dir / NOTES / name).write_text(text, encoding="utf-8", errors="replace")

    def deliver(self, branch: str) -> str | None:
        """Commit the edits and put them on a new branch in the user's repository."""
        if not self.patch():
            return None
        self.git("-c", "user.name=Agency Runner", "-c", "user.email=runner@localhost", "commit", "-qm", f"Agency runner: {branch}")
        git(self.source, "fetch", "-q", str(self.root / "git"), f"HEAD:refs/heads/{branch}")
        return branch

    def hide_private_files(self) -> None:
        """Take secrets and links that lead outside away, without git seeing a deletion."""
        clone = self.root / "project"
        for name in filter(None, self.git("ls-files", "-z").split("\0")):
            path = clone / name
            if is_secret(name) or path.is_symlink() and not path.resolve().is_relative_to(clone):
                self.git("update-index", "--skip-worktree", "--", name)
                path.unlink(missing_ok=True)


@contextlib.contextmanager
def workspace(home: Home, task: Task, since: dt.date):
    if not task.project.is_dir():
        raise Problem(f"找不到项目文件夹 {task.project}")
    try:
        source = Path(git(task.project, "rev-parse", "--show-toplevel").strip())
        git(source, "rev-parse", "HEAD")
    except Problem:
        raise Problem(f"{task.project} 不是 git 项目，或者还没有任何提交") from None
    root = Path(tempfile.mkdtemp(prefix="task-", dir=home.work)).resolve()
    try:
        clone = root / "project"
        git(root, "clone", "-q", "--no-hardlinks", f"--separate-git-dir={root / 'git'}", str(source), str(clone))
        ws = Workspace(root, clone / task.project.resolve().relative_to(source.resolve()), source,
                       bool(git(source, "status", "--porcelain").strip()))
        ws.hide_private_files()
        if not ws.dir.is_dir():
            raise Problem(f"{task.project} 还没有提交到 git")
        with (root / "git/info/exclude").open("a") as file:
            file.write(f"\n{NOTES}/\n")
        ws.note("recent-changes.patch", ws.git(
            "log", f"--since={since}T00:00:00", "--stat", "-p", "--no-ext-diff", "--no-textconv", "--", ".", *NO_SECRETS))
        yield ws
    finally:
        shutil.rmtree(root, ignore_errors=True)


# --- OpenCode --------------------------------------------------------------

@dataclass
class Reply:
    text: str
    session: str
    stop: str | None = None  # "cap", "timeout" or "unpriced"


STOPPED = {"cap": "到了花费上限，提前停下", "timeout": "超过了时间上限，提前停下",
           "unpriced": "读不到这个模型的价格，没法控制花费，所以停下"}


def rules(commands: list[str] | None) -> list[dict]:
    """What an agent may do. The last matching rule wins; anything not listed is refused.

    `commands` is None for an agent that may only read.
    """
    allowed, refused = ["read:*", "glob:*", "grep:*"], ["external_directory:*"]
    if commands is not None:
        allowed += ["edit:*", *(f"shell:{command}" for command in commands)]
        refused += ["edit:*.git", "edit:*.git/*"]
    for action in ("read", "edit"):
        refused += [f"{action}:{name}" for name in ("*.env", "*.env.*", "*.envrc")]
    listed = [(r, "allow") for r in allowed] + [(r, "deny") for r in refused]
    return [{"action": "*", "resource": "*", "effect": "deny"}] + [
        dict(zip(("action", "resource"), rule.split(":", 1)), effect=effect) for rule, effect in listed]


# OpenCode runs every command as `$SHELL -c COMMAND`. Its own rules do not see
# builtins such as `export`, so this stands in for the shell and has the last word.
GATE = """#!{python}
import os, sys
os.environ.pop({key!r}, None)
if len(sys.argv) != 3 or sys.argv[1] != "-c" or sys.argv[2].strip() not in {allowed!r}:
    sys.exit("Not allowed. Run one of the listed commands exactly as written.")
os.execv({shell!r}, ["sh", "-c", sys.argv[2]])
"""


def newest_opus(models: list[str]) -> str:
    found = {}
    for model in models:
        match = re.fullmatch(r"anthropic/claude-opus-(\d{1,2}(?:-\d{1,2})?)", model.strip())
        if match:
            found[tuple(int(n) for n in match[1].split("-"))] = model.strip()
    if not found:
        raise Problem("没有找到可用的 Opus 模型，请在 config.json 的 model 里写明要用的模型")
    return found[max(found)]


class OpenCode:
    def __init__(self, home: Home, config: dict, task: Task, ws: Workspace, spend: Callable[[float], None]):
        self.home, self.task, self.ws, self.spend, self.used = home, task, ws, spend, 0.0
        self.max_minutes = config["max_minutes"]
        self.binary = shutil.which(os.environ.get("OPENCODE_BIN", "opencode"))
        if not self.binary:
            raise ProviderDown("没有找到 opencode，请先安装（见 README.md）")
        commands = task.allow if task.mode == "edit" else None
        shell = ws.root / "shell/bash"
        shell.parent.mkdir()
        shell.write_text(GATE.format(python=sys.executable, key=KEY, allowed=[c.strip() for c in commands or []], shell=shutil.which("bash") or "/bin/sh"))
        shell.chmod(0o700)
        self.env = {
            **os.environ, "SHELL": str(shell), "XDG_CACHE_HOME": str(home.work / "cache"),
            **{f"XDG_{name}_HOME": str(ws.root / "opencode" / name.lower()) for name in ("DATA", "STATE")},
            # A project's own OpenCode settings could send the API key to another server.
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
            # OpenCode's own free models would get the project's code if someone picked one in the web screen.
            "OPENCODE_DISABLE_FREE_MODELS": "1"}
        self._set_up("worker", task.role, rules(commands), config)
        self._set_up("checker", CHECKER_ROLE, rules(None), config)
        self._check_version()
        for agent in ("worker", "checker"):
            self._check_rules(agent)
        self.model = task.model or config["model"] or newest_opus(self._models())

    def _env(self, agent: str) -> dict:
        return {**self.env, "XDG_CONFIG_HOME": str(self.ws.root / "opencode" / agent)}

    def _config_file(self, agent: str) -> Path:
        return self.ws.root / "opencode" / agent / "opencode/opencode.json"

    def _set_up(self, agent: str, role: str, permissions: list[dict], config: dict) -> None:
        file = self._config_file(agent)
        (file.parent / "agents").mkdir(parents=True)
        (file.parent / f"agents/{agent}.md").write_text(
            f"---\ndescription: {agent}\nmode: primary\n---\n{find_role(role)}\n", encoding="utf-8")
        # Permissions hide the tools from the model. Policies say the same again, because nothing can loosen those.
        policies = [{"action": "tool.use", "resource": "*" if r["action"] == "*" else f"{r['action']}:{r['resource']}", "effect": r["effect"]}
                    for r in permissions] + [{"action": a, "resource": "*", "effect": "deny"} for a in ("mcp.use", "plugin.use")]
        settings = {"apiKey": f"{{env:{KEY}}}"}
        if config["base_url"]:
            settings["baseURL"] = config["base_url"]
        file.write_text(json.dumps({"permissions": permissions, "policies": policies, "providers": {"anthropic": {"settings": settings}}}, indent=2),
                        encoding="utf-8")

    def _check_version(self) -> None:
        version = re.search(r"\d+", self._output("--version"))
        if not version or version[0] != "2":
            raise ProviderDown("需要 OpenCode 2.x：其他版本不一定会执行这里的安全限制")

    def _check_rules(self, agent: str) -> None:
        """Refuse to start unless this OpenCode really loaded our limits."""
        file = self._config_file(agent)
        written = json.loads(file.read_text(encoding="utf-8"))
        try:
            loaded = json.loads(self._output("debug", "config", "--standalone", agent=agent))
            mine = next(d["info"] for d in loaded if d.get("path") and Path(d["path"]).resolve() == file)
            safe = all(mine.get(key) == written[key] for key in ("permissions", "policies"))
        except (ValueError, StopIteration, KeyError):
            safe = False
        if not safe:
            raise ProviderDown("OpenCode 没有载入安全限制，所以没有开始")

    def _models(self) -> list[str]:
        for attempt in (1, 2, 3):  # on a busy machine OpenCode may give up before it is ready
            try:
                return self._output("models", "--standalone").splitlines()
            except ProviderDown:
                if attempt == 3:
                    raise

    def _output(self, *args: str, agent: str = "worker") -> str:
        try:
            done = subprocess.run([self.binary, *args], cwd=self.ws.dir, env=self._env(agent), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=90)
        except subprocess.TimeoutExpired:
            raise ProviderDown(f"opencode {args[0]} 没有反应") from None
        if done.returncode:
            raise ProviderDown(f"opencode {args[0]} 失败：{done.stderr.strip()[-300:]}")
        return done.stdout

    def ask(self, agent: str, prompt: str, session: str | None = None) -> Reply:
        if self.used >= self.task.max_usd:
            return Reply("", session or "", "cap")
        command = [self.binary, "run", "--standalone", "--format", "json", "--title", self.task.name + ("（验收）" if agent == "checker" else ""),
                   "--model", self.model, "--agent", agent] + (["--session", session] if session else [])
        reply, answers, step, error, last_cost = Reply("", session or ""), [], [], None, 0.0
        # OpenCode stays open for a command left in the background, and goes on when that ends. One that hangs never does.
        left_behind = None
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as errors:
            process = subprocess.Popen(command, cwd=self.ws.dir, env=self._env(agent), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=errors, text=True, encoding="utf-8", errors="replace", start_new_session=True, preexec_fn=die_with_parent)

            def out_of_time():
                reply.stop = reply.stop or "timeout"
                stop_process(process)
            timer = threading.Timer(self.max_minutes * 60, out_of_time)
            timer.start()
            try:
                with contextlib.suppress(BrokenPipeError):
                    process.stdin.write(prompt)
                    process.stdin.close()
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind, part = event.get("type"), event.get("part", {})
                    reply.session = event.get("sessionID", reply.session)
                    if kind == "step_start":
                        step = []
                        if left_behind:
                            left_behind.cancel()
                            left_behind = None
                    elif kind == "text":
                        step.append(part.get("text", ""))
                        reply.text = "\n\n".join([*answers, "\n".join(step).strip()]).strip() or reply.text
                    elif kind == "error":
                        error = event.get("error", {}).get("message") or "未知错误"
                    elif kind == "step_finish":
                        last_cost = part.get("cost") or 0.0
                        self._charge(last_cost)
                        tokens = part.get("tokens", {})
                        if not last_cost and tokens.get("input", 0) + tokens.get("output", 0) > 0:
                            reply.stop = "unpriced"
                        # Stop if another step like this one would pass the limit. A finished answer has no next step.
                        elif self.used + last_cost >= self.task.max_usd and part.get("reason") != "stop":
                            reply.stop = "cap"
                        if reply.stop:
                            break
                        if part.get("reason") == "stop":
                            answers = [reply.text]
                            left_behind = threading.Timer(min(10, self.max_minutes / 4) * 60, stop_process, [process])
                            left_behind.start()
                if reply.stop:
                    stop_process(process)
                code = process.wait(timeout=60)
            except BaseException:
                self._charge(last_cost)  # interrupted: count the request that was on its way
                raise
            finally:
                timer.cancel()
                if left_behind:
                    left_behind.cancel()
                stop_process(process)
                process.stdout.close()
            errors.seek(0)
            if reply.stop == "timeout" and not last_cost:
                raise ProviderDown("模型服务一直没有给出结果" + (f"：{error}" if error else ""))
            if reply.stop:
                self._charge(last_cost)  # the next request was probably on its way; count it as well
            elif error or (code and not left_behind):
                raise ProviderDown(f"模型服务出错：{error or errors.read().strip()[-300:] or code}")
        return reply

    def _charge(self, usd: float) -> None:
        self.used += usd
        self.spend(usd)

    def close(self) -> None:
        """Add anything OpenCode counted that its live output did not show, and keep the conversations for watch.py."""
        with contextlib.suppress(Problem, ValueError, KeyError):
            total = json.loads(self._output("stats", "--standalone", "--all", "--cost", "--json"))["cost"]
            if total - self.used > 0.0001:
                self._charge(total - self.used)
        with contextlib.suppress(Problem, ValueError, KeyError, OSError, subprocess.SubprocessError):
            for session in json.loads(self._output("session", "list", "--standalone", "--format", "json")):
                file = self.ws.root / f"{session['id']}.json"
                file.write_text(self._output("session", "export", session["id"], "--standalone"), encoding="utf-8")
                subprocess.run([self.binary, "session", "import", str(file), "--directory", str(self.task.project), "--standalone"],
                               cwd=self.home.root, env=history_env(self.home.root), capture_output=True, timeout=90)


def die_with_parent() -> None:
    """On Linux, have the system end OpenCode if this runner is killed, so it cannot go on spending."""
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # 1 is PR_SET_PDEATHSIG


def stop_process(process: subprocess.Popen) -> None:
    for sign in (signal.SIGTERM, signal.SIGKILL):
        if process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, sign)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)


# --- doing one task ----------------------------------------------------------

def work_prompt(task: Task, since: dt.date) -> str:
    lines = [task.body, "", "---", "How this run works:",
             "- Nobody is watching, so do not ask questions. Decide, and say what you assumed.",
             "- You are in a temporary copy of the project. Read AGENTS.md or CLAUDE.md first if there is one.",
             f"- {NOTES}/recent-changes.patch holds the commits since {since}. It may be empty."]
    if task.mode == "report":
        lines += ["- You can read and search files. You cannot run commands or change files.",
                  "- Your last message is the report the user reads. Put everything in it, with file names and line numbers."]
    else:
        commands = "\n".join(f"  {command}" for command in task.allow) or "  (none)"
        lines += ["- You can edit files. Do not commit: that happens for you afterwards.",
                  f"- You can run only these commands, exactly as written, with nothing added:\n{commands}",
                  "- In your last message say what you changed, why, and what you could not verify."]
    return "\n".join([*lines, "- Answer in the language of the task above."])


def check_prompt(task: Task, answer: str) -> str:
    changes = f"The edits are in {NOTES}/your-changes.patch and already applied to the files here.\n" if task.mode == "edit" else ""
    return f"""Check another agent's work against the task it was given.

In this run you can only read and search files. Your usual commands, screenshots and production-readiness
standards do not apply, and their absence is no reason to return the work. Open the files it mentions and
test its claims. Return the work only if it is wrong, does not do what was asked, or leaves out something
important. {changes}
<task>
{task.body}
</task>

<work>
{answer}
</work>

Say briefly what you checked and what you found, in the language of the task. If you return it, list exactly
what must change. End with one line, either `VERDICT: PASS` or `VERDICT: RETURN`."""


def redo_prompt(comments: str) -> str:
    return f"""A reviewer returned your work. Fix what is right in the comments below, then give your complete final
answer again, not only the differences.

<comments>
{comments}
</comments>"""


def verdict(text: str) -> str | None:
    found = re.findall(r"^\W*VERDICT\W*(PASS|RETURN)\b", text, re.M)
    return found[-1] if found else None


def do_task(home: Home, config: dict, task: Task, engine_type, today: dt.date) -> None:
    last = home.last_done().get(task.name)
    since = dt.date.fromisoformat(last["date"]) if last else today - dt.timedelta(days=DAYS[task.every])
    stamp, spent = dt.datetime.now().strftime("%H%M%S"), []

    def spend(usd: float) -> None:
        spent.append(usd)
        home.write(kind="cost", task=task.name, usd=usd, date=today.isoformat())

    with workspace(home, task, since) as ws:
        engine = engine_type(home, config, task, ws, spend)
        result, failure, branch = Outcome(), None, None
        try:
            work_and_check(engine, task, ws, since, result)
        except BaseException as error:  # also when we are told to stop: what was paid for must be on record
            failure, result.reason = error, f"中途出错：{error}" if isinstance(error, Exception) else "中途被停止"
        engine.close()
        if failure and not spent:
            raise failure
        if task.mode == "edit":
            name = f"{today}-{stamp}-{task.name}.patch"
            try:
                branch = ws.deliver(f"agency/{task.name}-{today:%Y%m%d}-{stamp}")
            except Problem as error:
                result.reason = f"改动没能放进新分支，已另存为 {name}：{error}"
                (home.reports / name).write_text(ws.patch(), encoding="utf-8", errors="replace")

    status, usd = "needs_you" if result.reason else "passed", sum(spent)
    note = f"（{result.reason}）" if result.reason else ""
    report = home.reports / f"{today}-{stamp}-{task.name}.md"
    facts = [f"- 结果：{STATUS[status]}{note}", f"- 花费：${usd:.2f}（上限 ${task.max_usd:g}）", f"- 项目：{task.project}"]
    if task.mode == "edit":
        facts.append(f"- 改动在分支 `{branch}`，还没有合并" if branch else "- 没有新分支")
    if ws.dirty:
        facts.append("- 注意：项目里有没提交的改动，这次没有看到它们")
    report.write_text("\n".join([f"# {task.name}", "", *facts, "", "## 结果", "", result.answer or "（空）", "", "## 验收意见", "", result.comments or "（没有做验收）", ""]),
                      encoding="utf-8", errors="replace")
    home.write(kind="result", task=task.name, status=status, usd=round(usd, 4), branch=branch, report=str(report), date=today.isoformat())
    print(f"{task.name}：{STATUS[status]}{note}，花了 ${usd:.2f}\n  报告：{report}" + (f"\n  分支：{branch}" if branch else ""))
    if failure:
        raise failure


@dataclass
class Outcome:
    answer: str = ""
    comments: str = ""
    reason: str | None = None  # why the user has to look; None when the work passed


def work_and_check(engine, task: Task, ws: Workspace, since: dt.date, result: Outcome) -> None:
    """Let the role work, have it checked, and allow one more try."""
    reply = engine.ask("worker", work_prompt(task, since))
    for attempt in (1, 2):
        result.answer = reply.text or result.answer
        if reply.stop:
            result.reason = STOPPED[reply.stop]
            return
        if not result.answer:
            result.reason = "没有写出任何结果"
            return
        if task.mode == "edit":
            ws.note("your-changes.patch", ws.patch())
        check = engine.ask("checker", check_prompt(task, result.answer))
        result.comments = check.text
        if check.stop:
            result.reason = f"验收没有做完：{STOPPED[check.stop]}"
            return
        decision = verdict(check.text)
        if decision == "PASS":
            return
        if decision is None:
            result.reason = "验收没有给出明确结论"
            return
        if attempt == 1:
            reply = engine.ask("worker", redo_prompt(check.text), reply.session)
    result.reason = "重做一次后仍然没有通过验收"


# --- commands ----------------------------------------------------------------

def show_status(home: Home, config: dict, today: dt.date) -> int:
    tasks, problems = load_tasks(home)
    start, last = period_start(today, config["period_start_day"]), home.last_done()
    spent = home.spent(start)
    print(f"本周期从 {start} 开始：花了 ${spent:.2f}，上限 ${config['monthly_usd']:g}，还剩 ${max(0, config['monthly_usd'] - spent):.2f}")
    for task in tasks:
        done = last.get(task.name)
        due = "到期" if is_due(task.every, dt.date.fromisoformat(done["date"]) if done else None, today) else "未到期"
        print(f"  {task.name}（{due}）" + (f" 上次 {done['date']}：{STATUS[done['status']]}，${done['usd']:.2f}，{done['report']}" if done else " 还没做过"))
    for problem in problems:
        print(f"  有问题 {problem}")
    return 0


def run_tasks(home: Home, config: dict, args, engine_type, today: dt.date) -> int:
    tasks, problems = load_tasks(home)
    for problem in problems:
        print(f"跳过 {problem}")
    last = {name: dt.date.fromisoformat(e["date"]) for name, e in home.last_done().items()}
    if args.task:
        tasks = [t for t in tasks if t.name == args.task]
        if not tasks:
            raise Problem(f"没有叫“{args.task}”的可用任务")
    else:
        tasks = sorted((t for t in tasks if is_due(t.every, last.get(t.name), today)), key=lambda t: last.get(t.name, dt.date.min))
    done, failed = 0, bool(problems)
    for task in tasks:
        left = config["monthly_usd"] - home.spent(period_start(today, config["period_start_day"]))
        if left < task.max_usd:
            print(f"{task.name}：没有开始，本周期还剩 ${max(0, left):.2f}，不够它的上限 ${task.max_usd:g}")
            continue
        print(f"{task.name}：开始（{task.role}，最多 ${task.max_usd:g}）", flush=True)
        try:
            do_task(home, config, task, engine_type, today)
        except ProviderDown:
            raise
        except Exception as error:  # one broken task must not block the others
            print(f"{task.name}：出错，{error}")
            failed = True
            continue
        done += 1
        if not args.all:
            break
    if not done and not failed:
        print("没有可以开始的任务")
    return int(failed)


def main(argv=None, home: Home | None = None, engine=OpenCode, today: dt.date | None = None, env=os.environ) -> int:
    parser = argparse.ArgumentParser(description="按清单把任务派给仓库里的角色，并控制花费")
    parser.add_argument("command", nargs="?", choices=["run", "status"], default="run")
    parser.add_argument("--all", action="store_true", help="做完所有到期的任务")
    parser.add_argument("--task", help="现在就做这个任务，不管是否到期")
    args = parser.parse_args(argv)
    home = home or Home(Path(env.get("AGENCY_RUNNER_HOME") or Path.home() / ".agency-runner"))
    today = today or dt.date.today()
    try:
        if not home.config_file.exists():
            home.create()
            print(f"已建好 {home.root}，还没有花钱。\n先看看示例任务 {home.tasks / 'example.md'}，再运行一次就会开始做。")
            return 0
        config = home.config()
        if args.command == "status":
            return show_status(home, config, today)
        if not env.get(KEY):
            raise Problem(f"没有设置环境变量 {KEY}")
        with home.lock():
            return run_tasks(home, config, args, engine, today)
    except Problem as error:
        print(f"停下了：{error}")
        return 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda received, frame: sys.exit(128 + received))
    sys.exit(main())
