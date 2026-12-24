"""Softory keeps a local count of which commands get called (0.6.17), so unused ones can be found."""

from __future__ import annotations

import json
import unittest

from tests.helpers import git_project, install, needs_sources, softory


@needs_sources
class CallLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.holder, self.root = git_project()
        self.addCleanup(self.holder.cleanup)
        install(self.root)
        self.log = self.root / ".coordination/softory/commands.jsonl"

    def rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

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
