"""Softory keeps a local count of which commands get called (0.6.17), so unused ones can be found."""

from __future__ import annotations

import json
import os
import subprocess
import unittest

from tests.helpers import git_project, install, needs_sources, run, softory


@needs_sources
class CallLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.holder, self.root = git_project()
        self.addCleanup(self.holder.cleanup)
        install(self.root)
        self.log = self.root / ".coordination/softory/commands.jsonl"

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def test_a_call_is_one_row_without_its_arguments(self) -> None:
        softory(self.root, "new", "story", "--title", "A private title", "--actor", "greg")
        softory(self.root, "standin", "list")
        story, standin = self.rows()
        self.assertEqual((story["command"], story["role"], story["exit"]), ("new", "greg", 0))
        self.assertEqual(standin["command"], "standin list")
        self.assertNotIn("private", self.log.read_text(encoding="utf-8"))

    def test_a_refusal_keeps_its_error_code(self) -> None:
        softory(self.root, "gate", "TASK-99", "--actor", "quinn", check=False)
        (row,) = self.rows()
        self.assertEqual((row["command"], row["exit"]), ("gate", 1))
        self.assertTrue(row["error"])

    def test_the_report_counts_calls_and_names_what_was_never_called(self) -> None:
        softory(self.root, "roles")
        softory(self.root, "roles")
        softory(self.root, "gate", "TASK-99", "--actor", "quinn", check=False)
        report = json.loads(softory(self.root, "usage", "--commands").stdout)
        self.assertEqual(report["calls"], {"roles": 2, "gate": 1})
        self.assertIn("queue", report["never_called"])
        self.assertIn("standin add", report["never_called"])
        self.assertNotIn("roles", report["never_called"])
        self.assertNotIn("install", report["never_called"])
        self.assertEqual(list(report["refusals"].values()), [1])

    def test_a_command_that_raises_still_records_its_exit(self) -> None:
        result = softory(self.root, "new", "story", "--title", "t", "--description-file", "missing.md",
                         "--actor", "greg", check=False)
        self.assertIn("FileNotFoundError", result.stderr)
        (row,) = self.rows()
        self.assertEqual((row["command"], row["exit"]), ("new", result.returncode))

    def test_the_role_is_the_one_the_command_names(self) -> None:
        softory(self.root, "start", "greg")
        softory(self.root, "queue", "--agent", "greg", env={"SOFTORY_ROLE": "quinn"})
        softory(self.root, "pending", "greg", env={"SOFTORY_ROLE": "quinn"}, check=False)
        softory(self.root, "inbox", "--agent", "greg", env={"SOFTORY_ROLE": "quinn"})
        softory(self.root, "queue", env={"SOFTORY_ROLE": "quinn"})
        softory(self.root, "pause", "--reason", "test", "--actor", "greg")  # so run-role starts nothing
        softory(self.root, "run-role", "sage", env={"SOFTORY_ROLE": "quinn"}, check=False)
        self.assertEqual([row["role"] for row in self.rows()], ["greg", "greg", "greg", "greg", "quinn", "greg", "sage"])

    def test_a_unit_that_fails_its_gate_counts_as_a_refusal(self) -> None:
        softory(self.root, "new", "story", "--title", "Ship it", "--actor", "greg")
        softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "infra", "--title", "Package",
                "--actor", "quinn")
        for command in ("gate", "close"):
            self.assertEqual(softory(self.root, command, "TASK-1", "--actor", "quinn", check=False).returncode, 3)
        softory(self.root, "pending", "sage", check=False)
        self.assertEqual(softory(self.root, "close", "--ready", "--actor", "quinn", check=False).returncode, 3)
        report = json.loads(softory(self.root, "usage", "--commands").stdout)
        self.assertEqual(report["refusals"], {"gate: gate_failed": 1, "close: gate_failed": 1})

    def test_the_tracker_console_is_counted_once_started_or_refused(self) -> None:
        softory(self.root, "tracker", "--help")  # softory's own help: nothing starts
        softory(self.root, "tracker", "--version", check=False)  # the console starts, prints, and exits
        softory(self.root, "tracker", "--db", "/tmp/another.sqlite3", check=False)
        rows = [(row["command"], row["exit"], row.get("error")) for row in self.rows()]
        self.assertEqual(rows, [("tracker", 0, None), ("tracker", 1, "wrong_database")])

    def test_uninstall_is_not_counted(self) -> None:
        softory(self.root, "roles")
        softory(self.root, "uninstall")
        self.assertEqual([row["command"] for row in self.rows()], ["roles"])
        self.assertFalse((self.root / ".agents/softory").exists())

    def test_a_log_that_cannot_be_written_changes_nothing(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.mkdir()
        self.assertEqual(softory(self.root, "roles").returncode, 0)

    def test_a_link_where_the_log_belongs_is_not_written_through(self) -> None:
        target = self.root / "README.md"
        before = target.read_text(encoding="utf-8")
        self.log.parent.mkdir(parents=True, exist_ok=True)
        for make in (self.log.symlink_to, self.log.hardlink_to):
            with self.subTest(link=make.__name__):
                make(target)
                self.assertEqual(softory(self.root, "roles").returncode, 0)
                self.assertEqual(target.read_text(encoding="utf-8"), before)
                self.log.unlink()

    def test_coord_records_the_role_it_names(self) -> None:
        softory(self.root, "new", "story", "--title", "Ship it", "--actor", "greg")
        softory(self.root, "coord", "task", "show", "STORY-1", "--actor", "greg")
        softory(self.root, "coord", "--actor", "greg", "task", "list", "--limit", "1", env={"SOFTORY_ROLE": "quinn"})
        softory(self.root, "coord", "task", "list", "--limit", "1", env={"SOFTORY_ROLE": "quinn"})
        for spelled in ("--actor=greg", "--agent=greg"):
            softory(self.root, "coord", "task", "show", "STORY-1", spelled, env={"SOFTORY_ROLE": "quinn"}, check=False)
        self.assertEqual([(row["command"], row["role"]) for row in self.rows()],
                         [("new", "greg"), ("coord", "greg"), ("coord", "greg"), ("coord", "quinn"),
                          ("coord", "greg"), ("coord", "greg")])

    def test_a_log_that_git_tracks_on_this_branch_is_left_alone(self) -> None:
        softory(self.root, "roles")
        run(["git", "checkout", "-q", "-b", "carries-the-log"], self.root)
        run(["git", "add", "-f", str(self.log)], self.root)
        run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "log"], self.root)
        before = self.log.read_text(encoding="utf-8")
        softory(self.root, "roles")
        self.assertEqual(self.log.read_text(encoding="utf-8"), before)
        self.assertEqual(run(["git", "status", "--porcelain"], self.root).stdout, "")

    def test_a_git_that_cannot_answer_leaves_the_log_alone(self) -> None:
        softory(self.root, "roles")
        before = self.log.read_text(encoding="utf-8")
        broken = self.root / "broken-git"
        broken.mkdir()
        (broken / "git").write_text("#!/bin/sh\nexit 128\n", encoding="utf-8")
        (broken / "git").chmod(0o755)
        softory(self.root, "roles", env={"PATH": f"{broken}{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual(self.log.read_text(encoding="utf-8"), before)

    def test_the_report_keeps_valid_calls_around_bad_rows_and_a_cut_row(self) -> None:
        softory(self.root, "roles")
        with self.log.open("a", encoding="utf-8") as log:
            log.write('{}\n{"command": [], "error": "failed"}\n{"command": "x", "at": ' + "9" * 5000 + '}\n')
            log.write(json.dumps({"command": "roles", "at": "2020-01-01T00:00:00+00:00", "error": 7}) + "\n")
            log.write('{"command": "queue", "at": ""}\n{"command": "queue", "at": 5}\n{"command": "queue"}\n')
            log.write('{"at":')  # a write cut short, with no line end
        softory(self.root, "queue", "--actor", "greg")
        report = json.loads(softory(self.root, "usage", "--commands").stdout)
        self.assertEqual(report["calls"], {"roles": 2, "queue": 1})
        self.assertEqual(report["refusals"], {})
        self.assertEqual(report["since"], "2020-01-01T00:00:00+00:00")  # the earliest call, not the first row

    def test_a_pipe_where_the_log_belongs_does_not_hold_the_command(self) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.log)
        result = subprocess.run([str(self.root / ".agents/softory/bin/softory"), "roles"], cwd=self.root,
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(softory(self.root, "usage", "--commands").stdout)["calls"], {})

    def test_the_report_reads_only_the_log_itself_and_skips_what_is_not_a_row(self) -> None:
        softory(self.root, "roles")
        with self.log.open("a", encoding="utf-8") as log:
            log.write("null\n[1]\nnot json\n")
        self.assertEqual(json.loads(softory(self.root, "usage", "--commands").stdout)["calls"], {"roles": 1})
        self.log.unlink()
        (self.root / "other.jsonl").write_text(json.dumps({"command": "elsewhere"}) + "\n", encoding="utf-8")
        self.log.symlink_to(self.root / "other.jsonl")
        self.assertEqual(json.loads(softory(self.root, "usage", "--commands").stdout)["calls"], {})

    def test_a_linked_state_folder_is_not_written_through(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        state = self.log.parent
        if state.exists():
            state.rename(self.root / "moved")
        state.symlink_to(elsewhere, target_is_directory=True)
        self.assertEqual(softory(self.root, "roles").returncode, 0)
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
