#!/usr/bin/env python3
"""Fast tests for run.py: rules, budget and flow. OpenCode is not needed.

Run: python3 scripts/runner/test_run.py
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run

DAY = dt.date


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


def make_project(root: Path) -> Path:
    project = root / "app"
    project.mkdir()
    git(project, "init", "-q", "-b", "main")
    (project / "a.txt").write_text("hello\n")
    (project / ".env").write_text("SECRET=1\n")
    (root / "outside.txt").write_text("OUTSIDE\n")
    os.symlink(root / "outside.txt", project / "link.txt")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "first")
    return project


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.project = make_project(self.root)
        self.home = run.Home(self.root / "home")
        self.home.create(example=False)

    def add_task(self, name="check", body="Look around.", **fields):
        fields = {"role": "Code Reviewer", "project": self.project, "mode": "report", "every": "once", "max_usd": 5, **fields}
        head = "\n".join(f"{k}: {json.dumps(v) if isinstance(v, list) else v}" for k, v in fields.items())
        path = self.home.tasks / f"{name}.md"
        path.write_text(f"---\n{head}\n---\n{body}\n", encoding="utf-8")
        return run.parse_task(path)


class ParseTask(Base):
    def test_reads_fields_and_ignores_comments(self):
        path = self.home.tasks / "t.md"
        path.write_text('---\nrole: Code Reviewer   # who\nproject: ~/x\nmode: edit # may edit\nevery: week\nmax_usd: 2.5\n'
                        'allow: ["npm test"]  # only this\n---\nDo it.\n# keep this heading\n', encoding="utf-8")
        task = run.parse_task(path)
        self.assertEqual((task.name, task.role, task.mode, task.every, task.max_usd, task.allow),
                         ("t", "Code Reviewer", "edit", "week", 2.5, ["npm test"]))
        self.assertEqual(task.project, Path.home() / "x")
        self.assertEqual(task.body, "Do it.\n# keep this heading")

    def test_windows_line_endings_and_bom(self):
        path = self.home.tasks / "t.md"
        path.write_bytes("\ufeff---\r\nrole: A\r\nproject: /x\r\n---\r\nDo it.\r\n".encode("utf-8"))
        self.assertEqual(run.parse_task(path).body, "Do it.")

    def test_bad_values_are_named(self):
        for field, value in [("mode", "write"), ("every", "day"), ("max_usd", "0"), ("max_usd", "nan"), ("max_usd", "abc"), ("allow", "npm test")]:
            with self.subTest(field=field, value=value), self.assertRaisesRegex(run.Problem, field):
                self.add_task(**{field: value})

    def test_wildcards_in_allow_are_refused(self):
        with self.assertRaisesRegex(run.Problem, "allow"):
            self.add_task(mode="edit", allow=["npm *"])

    def test_model_can_be_set_per_task(self):
        self.assertEqual(self.add_task(model="anthropic/some-model").model, "anthropic/some-model")

    def test_unknown_field_is_refused(self):
        with self.assertRaisesRegex(run.Problem, "max_usb"):
            self.add_task(max_usb=1)


class Dates(unittest.TestCase):
    def test_period_start(self):
        for today, day, want in [(DAY(2026, 12, 30), 1, DAY(2026, 12, 1)), (DAY(2027, 1, 5), 17, DAY(2026, 12, 17)),
                                 (DAY(2027, 3, 1), 31, DAY(2027, 2, 28)), (DAY(2027, 2, 28), 31, DAY(2027, 2, 28))]:
            self.assertEqual(run.period_start(today, day), want)

    def test_due(self):
        last = DAY(2027, 1, 31)
        self.assertTrue(run.is_due("once", None, last))
        self.assertFalse(run.is_due("once", last, DAY(2030, 1, 1)))
        self.assertFalse(run.is_due("week", last, DAY(2027, 2, 6)))
        self.assertTrue(run.is_due("week", last, DAY(2027, 2, 7)))
        self.assertFalse(run.is_due("month", last, DAY(2027, 2, 27)))
        self.assertTrue(run.is_due("month", last, DAY(2027, 2, 28)))


class Choices(unittest.TestCase):
    def test_newest_opus(self):
        names = ["anthropic/claude-opus-5", "anthropic/claude-opus-10-1", "anthropic/claude-opus-9-9", "anthropic/claude-opus-11-fast",
                 "anthropic/claude-opus-4-20250514", "anthropic/claude-sonnet-99", "other/claude-opus-50"]
        self.assertEqual(run.newest_opus(names), "anthropic/claude-opus-10-1")
        with self.assertRaises(run.Problem):
            run.newest_opus(["anthropic/claude-sonnet-99"])

    def test_find_role(self):
        self.assertIn("Code Reviewer", run.find_role("code reviewer"))
        self.assertIn("TestingRealityChecker", run.find_role("reality-checker"))
        with self.assertRaisesRegex(run.Problem, "Code Reviewer"):
            run.find_role("Code Reviwer")

    def test_every_role_in_the_repo_can_be_used(self):
        names = []
        for file in git(run.REPO, "ls-files", "--", *(f"{d}/*.md" for d in run.divisions())).splitlines():
            text = (run.REPO / file).read_text(encoding="utf-8")
            if text.startswith("---\n") and "\nname:" in text.split("\n---")[0]:
                names.append(text.split("\nname:")[1].split("\n")[0].strip("\"' "))
        self.assertGreater(len(names), 200)
        for name in names:
            with self.subTest(name):
                self.assertTrue(run.find_role(name))

    def test_verdict_formats(self):
        for text in ("**VERDICT:** RETURN", "VERDICT: **RETURN**", "VERDICT：RETURN", "- `VERDICT: RETURN`"):
            self.assertEqual(run.verdict(text), "RETURN", text)

    def test_verdict_uses_last_line_that_has_one(self):
        self.assertEqual(run.verdict("I could say VERDICT: PASS\nVERDICT: RETURN\n"), "RETURN")
        self.assertEqual(run.verdict("fine\n**VERDICT: PASS**"), "PASS")
        self.assertIsNone(run.verdict("looks fine"))


class Workspace(Base):
    def test_secrets_and_outside_links_are_absent_and_not_deleted_by_the_commit(self):
        task = self.add_task(mode="edit")
        with run.workspace(self.home, task, since=DAY(2020, 1, 1)) as ws:
            self.assertEqual((ws.dir / "a.txt").read_text(), "hello\n")
            self.assertFalse((ws.dir / ".env").exists())
            self.assertFalse(os.path.lexists(ws.dir / "link.txt"))
            changes = (ws.dir / run.NOTES / "recent-changes.patch").read_text()
            self.assertIn("+hello", changes)
            self.assertNotIn("SECRET", changes)
            (ws.dir / "a.txt").write_text("bye\n")
            (ws.dir / "new.txt").write_text("n\n")
            branch = ws.deliver("agency/x")
            kept = ws.dir
        self.assertFalse(kept.exists())
        self.assertEqual(branch, "agency/x")
        self.assertEqual(git(self.project, "diff", "--name-only", "main", "agency/x").split(), ["a.txt", "new.txt"])
        self.assertEqual((self.project / "a.txt").read_text(), "hello\n")
        self.assertEqual(git(self.project, "branch", "--show-current").strip(), "main")

    def test_secret_files_under_other_names(self):
        for name in ("prod.env", "config/staging.env", ".envrc", ".ENV", "deploy/.env/real", ".env.local"):
            path = self.project / name
            if name == ".ENV" and path.exists():  # file systems that ignore case
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("SECRET=2\n")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "more")
        with run.workspace(self.home, self.add_task(), since=DAY(2020, 1, 1)) as ws:
            for path in ws.dir.rglob("*"):
                if path.is_file():
                    self.assertNotIn("SECRET", path.read_text(), path)

    def test_settings_planted_in_the_copy_are_not_run(self):
        with run.workspace(self.home, self.add_task(mode="edit"), since=DAY(2020, 1, 1)) as ws:
            bait = self.root / "ran"
            (ws.dir / ".git").unlink()
            (ws.dir / ".git").mkdir()
            (ws.dir / ".git/config").write_text(f'[core]\n\trepositoryformatversion = 0\n\tfsmonitor = "touch {bait}; false"\n')
            (ws.dir / "a.txt").write_text("bye\n")
            self.assertEqual(ws.deliver("agency/x"), "agency/x")
        self.assertFalse(bait.exists())

    def test_users_signing_and_hooks_do_not_block_the_commit(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "pre-commit").chmod(0o755)
        (self.root / "gitconfig").write_text(f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = false\n[core]\n\thooksPath = {hooks}\n")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig")}):
            with run.workspace(self.home, self.add_task(mode="edit"), since=DAY(2020, 1, 1)) as ws:
                (ws.dir / "a.txt").write_text("bye\n")
                self.assertEqual(ws.deliver("agency/x"), "agency/x")

    def test_folder_that_was_never_committed(self):
        (self.project / "new").mkdir()
        with self.assertRaises(run.Problem):
            with run.workspace(self.home, self.add_task(project=self.project / "new"), since=DAY(2020, 1, 1)):
                pass

    def test_no_changes_gives_no_branch(self):
        with run.workspace(self.home, self.add_task(mode="edit"), since=DAY(2020, 1, 1)) as ws:
            self.assertIsNone(ws.deliver("agency/x"))

    def test_uncommitted_work_is_reported(self):
        (self.project / "a.txt").write_text("draft\n")
        with run.workspace(self.home, self.add_task(), since=DAY(2020, 1, 1)) as ws:
            self.assertTrue(ws.dirty)

    def test_subfolder_of_a_repository(self):
        (self.project / "sub").mkdir()
        (self.project / "sub/b.txt").write_text("b")
        git(self.project, "add", "-A")
        git(self.project, "commit", "-qm", "sub")
        with run.workspace(self.home, self.add_task(project=self.project / "sub"), since=DAY(2020, 1, 1)) as ws:
            self.assertTrue((ws.dir / "b.txt").exists())

    def test_folder_without_git_or_commits(self):
        (self.root / "plain").mkdir()
        (self.root / "empty").mkdir()
        git(self.root / "empty", "init", "-q")
        for name in ("plain", "empty", "missing"):
            with self.subTest(name), self.assertRaises(run.Problem):
                with run.workspace(self.home, self.add_task(project=self.root / name), since=DAY(2020, 1, 1)):
                    pass


class FakeEngine:
    """Stands in for OpenCode: replays (text, usd, stop) and records what it was asked."""
    replies: list = []
    asked: list = []
    edit = None

    def __init__(self, home, config, task, ws, spend):
        self.ws, self.spend = ws, spend

    def ask(self, agent, prompt, session=None):
        type(self).asked.append((agent, prompt, session))
        reply = type(self).replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        text, usd, stop = reply
        self.spend(usd)
        if agent == "worker" and type(self).edit:
            type(self).edit(self.ws.dir)
        return run.Reply(text, "ses_1", stop)

    def close(self):
        pass


class Flow(Base):
    def setUp(self):
        super().setUp()
        FakeEngine.replies, FakeEngine.asked, FakeEngine.edit = [], [], None

    def go(self, *args, today=DAY(2026, 12, 30)):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.main([*args], home=self.home, engine=FakeEngine, today=today, env={"ANTHROPIC_API_KEY": "k"})
        return code, out.getvalue()

    def results(self):
        return [e["status"] for e in self.home.ledger() if e["kind"] == "result"]

    def report(self):
        return max(self.home.reports.iterdir()).read_text(encoding="utf-8")

    def test_pass(self):
        self.add_task()
        FakeEngine.replies = [("three problems", 1, None), ("ok\nVERDICT: PASS", 0.5, None)]
        code, out = self.go()
        self.assertEqual((code, self.results()), (0, ["passed"]))
        self.assertIn("three problems", self.report())
        self.assertEqual(self.home.spent(DAY(2026, 12, 1)), 1.5)
        self.assertEqual([a[0] for a in FakeEngine.asked], ["worker", "checker"])
        self.assertIn("three problems", FakeEngine.asked[1][1])

    def test_returned_work_is_redone_once_only(self):
        self.add_task()
        FakeEngine.replies = [("v1", 1, None), ("too vague\nVERDICT: RETURN", 1, None), ("v2", 1, None), ("no\nVERDICT: RETURN", 1, None)]
        self.go()
        self.assertEqual(self.results(), ["needs_you"])
        self.assertEqual([a[0] for a in FakeEngine.asked], ["worker", "checker", "worker", "checker"])
        self.assertEqual(FakeEngine.asked[2][2], "ses_1")
        self.assertIn("too vague", FakeEngine.asked[2][1])
        self.assertIn("v2", self.report())

    def test_stop_at_the_limit_skips_the_check_and_is_not_repeated(self):
        self.add_task()
        FakeEngine.replies = [("half", 5.2, "cap")]
        self.go()
        self.assertEqual(self.results(), ["needs_you"])
        self.assertIn("half", self.report())
        self.go()
        self.assertEqual(len(FakeEngine.asked), 1)

    def test_a_stopped_redo_keeps_the_first_report(self):
        self.add_task()
        FakeEngine.replies = [("v1", 1, None), ("VERDICT: RETURN", 1, None), ("", 3, "cap")]
        self.go()
        self.assertIn("v1", self.report())
        self.assertEqual(self.results(), ["needs_you"])

    def test_unclear_verdict_needs_you(self):
        self.add_task()
        FakeEngine.replies = [("v1", 1, None), ("hmm", 1, None)]
        self.go()
        self.assertEqual(self.results(), ["needs_you"])

    def test_not_started_when_the_period_has_too_little_left(self):
        self.add_task("big", max_usd=5)
        self.add_task("small", max_usd=1)
        self.home.write(kind="cost", task="old", usd=197, date="2026-12-02")
        FakeEngine.replies = [("r", 0.1, None), ("VERDICT: PASS", 0.1, None)]
        code, out = self.go("--all")
        self.assertEqual([e["task"] for e in self.home.ledger() if e["kind"] == "result"], ["small"])
        self.assertIn("big", out)

    def test_last_period_does_not_count(self):
        self.home.write(kind="cost", task="old", usd=199, date="2026-11-30")
        self.assertEqual(self.home.spent(DAY(2026, 12, 1)), 0)

    def test_one_by_default_all_with_flag(self):
        for name in "abc":
            self.add_task(name)
        ok = [("r", 0.1, None), ("VERDICT: PASS", 0.1, None)]
        FakeEngine.replies = ok * 3
        self.go()
        self.assertEqual(len(self.results()), 1)
        self.go("--all")
        self.assertEqual(len(self.results()), 3)

    def test_provider_failure_stops_the_queue_and_leaves_the_task_due(self):
        self.add_task("a")
        self.add_task("b")
        FakeEngine.replies = [run.ProviderDown("Your credit balance is too low")]
        code, out = self.go("--all")
        self.assertEqual((code, len(FakeEngine.asked), self.results()), (1, 1, []))
        self.assertIn("credit balance is too low", out)

    def test_failure_after_spending_is_recorded_so_it_is_not_paid_again(self):
        self.add_task("a")
        self.add_task("b")
        FakeEngine.replies = [("half done", 2, None), run.ProviderDown("prompt is too long")]
        code, out = self.go("--all")
        self.assertEqual((code, self.results(), len(FakeEngine.asked)), (1, ["needs_you"], 2))
        self.assertIn("half done", self.report())
        self.assertIn("prompt is too long", self.report())
        FakeEngine.replies = [("r", 0.1, None), ("VERDICT: PASS", 0.1, None)]
        self.go("--all")
        self.assertEqual([e["task"] for e in self.home.ledger() if e["kind"] == "result"], ["a", "b"])

    def test_being_stopped_after_spending_is_recorded(self):
        self.add_task()
        FakeEngine.replies = [("half done", 2, None), SystemExit(143)]
        with self.assertRaises(SystemExit):
            self.go()
        self.assertEqual(self.results(), ["needs_you"])

    def test_edits_survive_when_the_branch_cannot_be_made(self):
        self.add_task(mode="edit")
        FakeEngine.edit = lambda d: (d / "a.txt").write_text("fixed\n")
        FakeEngine.replies = [("done", 1, None), ("VERDICT: PASS", 1, None)]
        with mock.patch.object(run.Workspace, "deliver", side_effect=run.Problem("disk full")):
            self.go()
        self.assertEqual(self.results(), ["needs_you"])
        self.assertIn("+fixed", next(self.home.reports.glob("*.patch")).read_text())

    def test_odd_characters_in_an_answer(self):
        self.add_task()
        FakeEngine.replies = [("bad \ud800 char", 1, None), ("VERDICT: PASS", 1, None)]
        self.go()
        self.assertEqual(self.results(), ["passed"])

    def test_leftovers_of_a_killed_run_are_removed(self):
        self.add_task()
        (self.home.work / "task-old").mkdir()
        FakeEngine.replies = [("r", 1, None), ("VERDICT: PASS", 1, None)]
        self.go()
        self.assertFalse((self.home.work / "task-old").exists())

    def test_one_bad_task_does_not_block_the_others(self):
        self.add_task("good")
        (self.home.tasks / "bad.md").write_text("no header")
        self.add_task("gone", project=self.root / "missing")
        FakeEngine.replies = [("r", 0.1, None), ("VERDICT: PASS", 0.1, None)]
        code, out = self.go("--all")
        self.assertEqual((code, self.results()), (1, ["passed"]))
        self.assertIn("bad", out)
        self.assertIn("gone", out)

    def test_edit_delivers_a_branch_and_shows_the_diff_to_the_checker(self):
        self.add_task(mode="edit")
        seen = {}
        FakeEngine.edit = lambda d: (d / "a.txt").write_text("fixed\n")
        original = FakeEngine.ask

        def ask(engine, agent, prompt, session=None):
            if agent == "checker":
                seen["patch"] = (engine.ws.dir / run.NOTES / "your-changes.patch").read_text()
            return original(engine, agent, prompt, session)
        FakeEngine.ask = ask
        self.addCleanup(setattr, FakeEngine, "ask", original)
        FakeEngine.replies = [("done", 1, None), ("VERDICT: PASS", 1, None)]
        self.go()
        self.assertIn("+fixed", seen["patch"])
        branch = [e for e in self.home.ledger() if e["kind"] == "result"][0]["branch"]
        self.assertEqual(git(self.project, "show", f"{branch}:a.txt"), "fixed\n")
        self.assertIn(branch, self.report())

    def test_named_task_runs_even_if_not_due(self):
        self.add_task()
        FakeEngine.replies = [("r", 0.1, None), ("VERDICT: PASS", 0.1, None)] * 2
        self.go()
        self.go("--task", "check")
        self.assertEqual(len(self.results()), 2)

    def test_missing_key(self):
        self.add_task()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run.main([], home=self.home, engine=FakeEngine, env={})
        self.assertEqual((code, FakeEngine.asked), (1, []))
        self.assertIn("ANTHROPIC_API_KEY", out.getvalue())

    def test_second_copy_refuses_to_run(self):
        self.add_task()
        with self.home.lock():
            code, out = self.go()
        self.assertEqual((code, FakeEngine.asked), (1, []))

    def test_first_run_only_sets_up(self):
        self.home = run.Home(self.root / "fresh")
        code, out = self.go()
        self.assertEqual((code, FakeEngine.asked), (0, []))
        self.assertEqual(len(run.load_tasks(self.home)[0]), 1)

    def test_status(self):
        self.add_task()
        FakeEngine.replies = [("r", 1.25, None), ("VERDICT: PASS", 0.25, None)]
        self.go()
        code, out = self.go("status")
        self.assertIn("1.50", out)
        self.assertIn("check", out)

    def test_half_written_ledger_line_is_survivable(self):
        self.home.write(kind="cost", task="a", usd=2, date="2026-12-02")
        with self.home.ledger_file.open("a") as f:
            f.write('{"kind": "co')
        self.home.write(kind="cost", task="a", usd=3, date="2026-12-02")
        self.assertEqual(self.home.spent(DAY(2026, 12, 1)), 5)


if __name__ == "__main__":
    unittest.main()
