"""0.5.3: UI build work waits for its design, and softory verify runs the design detector on ui units."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import REPO, coord, git_project, install, needs_sources, run, softory

sys.path.insert(0, str(REPO / "lib"))
from softory import design, external  # noqa: E402
from softory.units import children_by_parent  # noqa: E402
from tests.test_unattended import at_terminal  # noqa: E402
from tests.test_workflow import failing, gate, start  # noqa: E402

GATES = json.loads((REPO / "factory/governance/gates.json").read_text())
CHARTER = json.loads((REPO / "factory/governance/charter.json").read_text())
# A stand-in for Impeccable's launcher: a gradient is a warning, a nested card is advisory.
FAKE = """#!/bin/sh
shift 2
out="["; sep=""
for f in "$@"; do
  if grep -q gradient "$f"; then out="$out$sep{\\"antipattern\\":\\"gradient-text\\",\\"file\\":\\"$f\\",\\"line\\":1,\\"severity\\":\\"warning\\"}"; sep=","; fi
  if grep -q card "$f"; then out="$out$sep{\\"antipattern\\":\\"nested-cards\\",\\"file\\":\\"$f\\",\\"line\\":1,\\"severity\\":\\"advisory\\",\\"advisory\\":true}"; sep=","; fi
done
echo "$out]"
case "$out" in *warning*) exit 2;; esac
"""


def fake_launcher(root: Path) -> Path:
    launcher = root / ".claude/skills" / design.LAUNCHER
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(FAKE)
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return launcher


class Board:
    def __init__(self, tasks: list[dict]) -> None:
        self.tasks, self.gates = tasks, GATES
        self.children = children_by_parent(tasks)

    def show(self, task_id: str) -> dict:
        return next(t for t in self.tasks if t["id"] == task_id)

    def claimers(self, task_id: str) -> set[tuple[str, str]]:
        claims = getattr(self, "claims", {}).get(task_id, set())
        return claims | ({("jade", "2026-11-23")} if task_id in getattr(self, "started", set()) else set())

    def in_session(self, kind: str, object_id: str) -> bool:  # the tracker's audit: written in its author's session
        return (kind, object_id) not in getattr(self, "outside", set())


def unit(task_id: str, status: str, tags: str) -> dict:
    return {"id": task_id, "status": status, "tags": tags}


class DesignUnitTest(unittest.TestCase):
    def test_ui_build_work_waits_for_its_storys_design(self) -> None:
        board = Board([
            unit("STORY-1", "todo", "unit:story"),
            unit("TASK-1", "in_progress", "unit:task,parent:STORY-1,lane:design"),
            unit("TASK-2", "todo", "unit:task,parent:STORY-1,lane:frontend"),
            unit("TASK-3", "todo", "unit:task,parent:STORY-1,lane:backend"),
            unit("TASK-4", "todo", "unit:task,parent:STORY-1,lane:backend,ui"),
        ])
        self.assertEqual(design.readiness(board, CHARTER).waits, {"TASK-2": "TASK-1", "TASK-4": "TASK-1"})
        board.tasks[1]["status"] = "done"
        self.assertEqual(design.readiness(Board(board.tasks), CHARTER).waits, {})
        self.assertEqual(design.readiness(board, {"design": {"wait_for_design": False}}).waits, {})

    def test_a_finished_design_releases_its_build_tasks_as_news(self) -> None:
        tasks = [
            unit("STORY-1", "todo", "unit:story"),
            {**unit("TASK-1", "done", "unit:task,parent:STORY-1,lane:design"), "updated_at": "2026-11-06T10:00:00Z"},
            unit("TASK-2", "todo", "unit:task,parent:STORY-1,lane:frontend"),
            unit("TASK-3", "todo", "unit:task,parent:STORY-1,lane:backend"),
        ]
        self.assertEqual(design.readiness(Board(tasks), CHARTER).released, {"TASK-2": "2026-11-06T10:00:00Z"})
        tasks[1]["status"] = "review"
        self.assertEqual(design.readiness(Board(tasks), CHARTER).released, {})

    def test_a_ui_bug_or_task_outside_a_designed_story_waits_for_the_designers_target(self) -> None:
        target = {"evidence_type": "design", "uri": "docs/design/BUG-1.md", "added_by": "darwin",
                  "created_at": "2026-11-23T20:00:00Z"}
        tasks = [
            unit("BUG-1", "todo", "unit:bug,ui"),
            unit("BUG-2", "todo", "unit:bug"),  # no ui tag: nothing to design
            {**unit("BUG-3", "todo", "unit:bug,ui"), "evidence": [{**target, "added_by": "jade"}]},  # the builder's own
            {**unit("BUG-4", "todo", "unit:bug,ui"), "evidence": [target]},
            {**unit("BUG-5", "todo", "unit:bug,ui"), "created_by": "darwin", "created_at": "2026-11-23T19:00:00Z"},
            {**unit("TASK-6", "todo", "unit:task,ui"), "assignees": ["darwin"]},  # the designer builds it
            unit("STORY-7", "todo", "unit:story"),
            unit("TASK-8", "todo", "unit:task,parent:STORY-7,ui"),  # a story filed without --design
            {**unit("BUG-9", "todo", "unit:bug,ui"), "evidence": [{**target, "added_by": "owner"}]},
        ]
        board = Board(tasks)
        shared = Board([{**unit("BUG-1", "todo", "unit:bug,ui"), "assignees": ["darwin", "jade"]}])
        both = design.readiness(shared, CHARTER)  # the designer and a builder share it: the builder still waits
        self.assertEqual((both.waits, both.waits_of("jade"), both.waits_of("darwin")),
                         ({"BUG-1": design.TARGET}, {"BUG-1": design.TARGET}, {}))
        self.assertIn("BUG-1 waits", both.claim_refusal("BUG-1", "jade"))
        self.assertIsNone(both.claim_refusal("BUG-1", "darwin"))
        ready = design.readiness(board, CHARTER)
        self.assertEqual(ready.waits, {"BUG-1": design.TARGET, "BUG-3": design.TARGET, "TASK-6": design.TARGET,
                                       "TASK-8": design.TARGET})
        # TASK-6 is the designer's own: nobody owes it a target and he may claim it, but a builder may not.
        self.assertEqual(ready.targets_due("darwin"), ["BUG-1", "BUG-3", "TASK-8"])
        self.assertIsNone(ready.claim_refusal("TASK-6", "darwin"))
        self.assertIn("TASK-6 waits", ready.claim_refusal("TASK-6", "jade"))
        self.assertEqual(design.readiness(board, CHARTER).targets_due("jade"), [])
        self.assertEqual(design.readiness(board, CHARTER).released, {
            "BUG-4": "2026-11-23T20:00:00Z", "BUG-5": "2026-11-23T19:00:00Z", "BUG-9": "2026-11-23T20:00:00Z"})
        self.assertEqual(design.readiness(board, {"design": {"wait_for_design": False}}).waits, {})

    def test_blocked_work_nobody_started_waits_too(self) -> None:
        board = Board([
            unit("STORY-1", "todo", "unit:story"),
            unit("TASK-1", "in_progress", "unit:task,parent:STORY-1,lane:design"),
            unit("TASK-2", "blocked", "unit:task,parent:STORY-1,lane:frontend"),
            unit("BUG-3", "blocked", "unit:bug,ui"),
            unit("BUG-4", "blocked", "unit:bug,ui"),  # claimed once, then blocked: it had its start
        ])
        board.started = {"BUG-4"}
        self.assertEqual(design.readiness(board, CHARTER).waits, {"TASK-2": "TASK-1", "BUG-3": design.TARGET})
        self.assertEqual(design.readiness(board, CHARTER).targets_due("darwin"), ["BUG-3"])
        self.assertIn("BUG-3 waits", design.readiness(board, CHARTER).claim_refusal("BUG-3", "jade"))
        self.assertIsNone(design.readiness(board, CHARTER).claim_refusal("BUG-4", "jade"))

    def test_claim_arguments_are_read_as_the_cli_reads_them(self) -> None:
        from softory import ops  # noqa: PLC0415

        for rest in (["BUG-1", "--agent", "jade", "--if-revision", "3"],
                     ["--agent", "jade", "--if-revision", "3", "BUG-1"],
                     ["--no-assign", "--agent", "jade", "BUG-1", "--if-revision", "3"],
                     ["--agent=jade", "--if-revision=3", "--no-assign", "BUG-1"],
                     ["--session", "s-1", "--agent", "jade", "--", "BUG-1"]):
            self.assertEqual(ops._claimed_task(rest), "BUG-1", rest)
        self.assertIsNone(ops._claimed_task(["--agent", "jade"]))

    def test_a_name_alone_gives_no_target(self) -> None:
        row = {"id": 7, "evidence_type": "design", "uri": "x.md", "added_by": "darwin", "created_at": "2026-11-23T20:00:00Z"}
        board = Board([
            {**unit("BUG-1", "todo", "unit:bug,ui"), "evidence": [row]},
            {**unit("BUG-2", "todo", "unit:bug,ui"), "created_by": "darwin", "created_at": "2026-11-23T19:00:00Z"},
        ])
        self.assertEqual(design.readiness(board, CHARTER).waits, {})
        board.outside = {("evidence", "7"), ("task", "BUG-2")}  # written under Darwin's name, outside his session
        self.assertEqual(design.readiness(board, CHARTER).waits, {"BUG-1": design.TARGET, "BUG-2": design.TARGET})
        self.assertEqual(design.readiness(board, CHARTER).released, {})
        self.assertIn("waits for the designer's target", design.readiness(board, CHARTER).claim_refusal("BUG-1", "jade"))
        self.assertIsNone(design.readiness(board, CHARTER).claim_refusal("BUG-1", "darwin"))  # his build is the design

    def test_a_drop_that_ends_the_wait_is_the_release(self) -> None:
        target = {"id": 7, "evidence_type": "design", "uri": "x.md", "added_by": "darwin",
                  "created_at": "2026-11-05T09:00:00Z"}
        tasks = [
            unit("STORY-1", "todo", "unit:story"),
            {**unit("TASK-1", "done", "unit:task,parent:STORY-1,lane:design"), "updated_at": "2026-11-06T10:00:00Z"},
            {**unit("TASK-2", "in_progress", "unit:task,parent:STORY-1,lane:design"), "updated_at": "2026-11-07T10:00:00Z"},
            unit("TASK-3", "todo", "unit:task,parent:STORY-1,lane:frontend,ui"),
            unit("STORY-4", "todo", "unit:story"),
            {**unit("TASK-5", "in_progress", "unit:task,parent:STORY-4,lane:design"), "updated_at": "2026-11-07T10:00:00Z"},
            {**unit("TASK-6", "todo", "unit:task,parent:STORY-4,lane:frontend,ui"), "evidence": [target]},
            unit("TASK-7", "todo", "unit:task,parent:STORY-4,lane:frontend,ui"),  # no target: the drop frees nothing
        ]
        self.assertEqual(design.readiness(Board(tasks), CHARTER).released, {})
        for dropped in (tasks[2], tasks[5]):
            dropped.update(status="done", tags=dropped["tags"] + ",resolution:wont-do", updated_at="2026-11-09T12:00:00Z")
        board = Board(tasks)
        self.assertEqual(design.readiness(board, CHARTER).waits, {"TASK-7": design.TARGET})
        self.assertEqual(design.readiness(board, CHARTER).released,
                         {"TASK-3": "2026-11-09T12:00:00Z", "TASK-6": "2026-11-09T12:00:00Z"})  # the drop, not before

    def test_a_dropped_design_task_designed_nothing(self) -> None:
        tasks = [
            unit("STORY-1", "todo", "unit:story"),
            {**unit("TASK-1", "done", "unit:task,parent:STORY-1,lane:design,resolution:wont-do"),
             "updated_at": "2026-11-06T10:00:00Z"},
            unit("TASK-2", "todo", "unit:task,parent:STORY-1,lane:frontend,ui"),
            unit("TASK-3", "todo", "unit:task,parent:STORY-1,lane:backend"),
        ]
        board = Board(tasks)
        self.assertEqual(design.readiness(board, CHARTER).waits, {"TASK-2": design.TARGET})
        self.assertEqual(design.readiness(board, CHARTER).targets_due("darwin"), ["TASK-2"])
        self.assertEqual(design.readiness(board, CHARTER).released, {})  # the drop is not a finished design
        tasks.append(unit("TASK-4", "done", "unit:task,parent:STORY-1,lane:design"))  # its replacement is
        self.assertEqual(design.readiness(Board(tasks), CHARTER).waits, {})

    def test_a_stand_in_for_the_designer_may_give_the_target(self) -> None:
        row = {"evidence_type": "design", "uri": "x.md", "added_by": "avery", "created_at": "2026-11-23T20:00:00Z"}
        board = Board([{**unit("BUG-1", "todo", "unit:bug,ui"), "evidence": [row]}])
        self.assertEqual(design.readiness(board, CHARTER).waits, {"BUG-1": design.TARGET})
        board.gates = {**GATES, "stand_ins": [{"agent": "avery", "roles": ["darwin"]}]}
        self.assertEqual(design.readiness(board, CHARTER).waits, {})
        # The grant ran out after the target was filed: the target stands, and avery can't give another.
        grant = {"agent": "avery", "roles": ["darwin"], "tasks": [], "until": "2026-11-23"}
        board.gates = {**GATES, "stand_ins": [grant], "today": "2026-12-09"}
        self.assertEqual(design.readiness(board, CHARTER).waits, {})
        self.assertEqual(design.readiness(board, CHARTER).released, {"BUG-1": "2026-11-23T20:00:00Z"})
        self.assertNotIn("avery", design.designers(board.gates, "BUG-1"))
        board.gates = {**GATES, "stand_ins": [{**grant, "until": "2026-11-22"}], "today": "2026-12-09"}
        self.assertEqual(design.readiness(board, CHARTER).waits, {"BUG-1": design.TARGET})  # filed a day too late

    def test_a_stand_ins_grant_has_a_first_and_a_last_day(self) -> None:
        row = {"evidence_type": "design", "uri": "x.md", "added_by": "avery", "created_at": "2026-11-23T20:00:00Z"}
        grant = {"agent": "avery", "roles": ["darwin"], "tasks": [], "until": "2026-11-23", "since": "2026-11-20"}
        gates = lambda **more: {**GATES, "stand_ins": [{**grant, **more}], "today": "2026-12-09"}  # noqa: E731
        # Evidence from before the grant was given doesn't count once the grant exists.
        board = Board([{**unit("BUG-1", "todo", "unit:bug,ui"), "evidence": [row]}])
        board.gates = gates(since="2026-11-24", until=None)
        self.assertEqual(design.readiness(board, CHARTER).waits, {"BUG-1": design.TARGET})
        board.gates = gates()
        self.assertEqual(design.readiness(board, CHARTER).waits, {})
        # avery claimed while standing in and let it go blocked. The grant ran out: it was still a designer's
        # claim, so the builder waits. A claim after the grant ran out is a builder's.
        board = Board([unit("BUG-2", "blocked", "unit:bug,ui")])
        board.gates = gates()
        board.claims = {"BUG-2": {("avery", "2026-11-23")}}
        self.assertEqual(design.readiness(board, CHARTER).waits, {"BUG-2": design.TARGET})
        board.claims = {"BUG-2": {("avery", "2026-11-23"), ("avery", "2026-11-24")}}
        self.assertEqual(design.readiness(board, CHARTER).waits, {})

    def test_a_retracted_target_is_news_for_the_designer(self) -> None:
        rows = [{"id": 7, "evidence_type": "design", "uri": "x.md", "added_by": "darwin",
                 "created_at": "2026-11-23T20:00:00Z"},
                {"id": 8, "evidence_type": "note", "uri": "softory-supersedes:7:wrong screen", "added_by": "darwin",
                 "created_at": "2026-11-24T09:00:00Z"}]
        ready = design.readiness(Board([{**unit("BUG-1", "todo", "unit:bug,ui"), "evidence": rows}]), CHARTER)
        self.assertEqual((ready.waits, ready.target_due_since),
                         ({"BUG-1": design.TARGET}, {"BUG-1": "2026-11-24T09:00:00Z"}))

    def test_the_detector_fails_on_warnings_and_counts_advisories(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            launcher = fake_launcher(tree)
            (tree / "a.css").write_text("h1 { background: linear-gradient(red, blue) }\n")
            (tree / "b.html").write_text("<div class=card></div>\n")
            dirty = design.scan(launcher, tree, ["a.css", "b.html", "gone.css"])
            self.assertFalse(dirty["passed"])
            self.assertEqual(dirty["blocking"], ["a.css:1 gradient-text (warning)"])
            self.assertEqual(dirty["advisory"], 1)
            self.assertEqual(dirty["scanned"], 2)
            clean = design.scan(launcher, tree, ["b.html"])
            self.assertTrue(clean["passed"])
            self.assertIn("1 advisory", clean["detail"])
            self.assertTrue(design.scan(launcher, tree, [])["passed"])

    def test_a_detector_that_cannot_scan_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            tree = Path(folder)
            launcher = tree / "broken"
            launcher.write_text("#!/bin/sh\necho nope >&2\nexit 1\n")
            launcher.chmod(0o755)
            (tree / "a.css").write_text("x\n")
            result = design.scan(launcher, tree, ["a.css"])
            self.assertFalse(result["passed"])
            self.assertIn("exited 1", result["detail"])

    def test_only_ui_files_are_scanned(self) -> None:
        self.assertEqual(design.ui_files(["web/a.tsx", "api/b.py", "docs/c.md", "web/d.css"]), ["web/a.tsx", "web/d.css"])

    def test_a_skill_can_ship_a_build_per_harness(self) -> None:
        catalog = json.loads((REPO / "external-skills.json").read_text())
        impeccable = next(s for s in catalog["skills"] if s["name"] == "impeccable")
        self.assertEqual(external.source_path(impeccable, ".agents/skills"), ".agents/skills/impeccable")
        self.assertEqual(external.source_path(impeccable, ".claude/skills"), ".claude/skills/impeccable")
        plain = next(s for s in catalog["skills"] if s["name"] == "break-ui")
        self.assertEqual(external.source_path(plain, ".agents/skills"), "skills/break-ui")
        self.assertRegex(catalog["sources"]["pbakaus/impeccable"]["commit"], r"^[0-9a-f]{40}$")


@needs_sources
class DesignWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.holder, self.root = git_project({"README.md": "# app\n", "web/app.css": "body {}\n"})
        self.addCleanup(self.holder.cleanup)
        install(self.root)
        base = run(["git", "rev-parse", "HEAD"], self.root).stdout.strip()
        path = self.root / ".git" / "charter.json"
        path.write_text(json.dumps({"verify": {"command": "true"}, "lanes": {"frontend": ["web/**"]},
                                    "git": {"base": base}}))
        at_terminal(self.root, "charter", "approve", str(path))
        made = json.loads(softory(self.root, "new", "story", "--title", "Today", "--design", "--actor", "greg").stdout)
        self.design_task = made["design_task"]
        made = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "frontend", "--tags", "ui",
                                  "--title", "Today list", "--actor", "quinn").stdout)
        self.task = made["id"]
        softory(self.root, "feasible", "STORY-1", "--pass", "--actor", "quinn")

    def commit(self, name: str, text: str) -> str:
        (self.root / name).write_text(text)
        run(["git", "add", name], self.root)
        run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name], self.root)
        return run(["git", "rev-parse", "HEAD"], self.root).stdout.strip()

    def test_queue_says_the_build_task_waits_for_the_design(self) -> None:
        queue = json.loads(softory(self.root, "queue", "--agent", "jade").stdout)
        row = next(r for r in queue["assigned"] if r["id"] == self.task)
        self.assertEqual(row["waits_for"], f"its story's design, {self.design_task}")

    def test_a_ui_bug_waits_for_darwins_target_and_wakes_him_then_its_builder(self) -> None:
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        row = next(r for r in json.loads(softory(self.root, "queue", "--agent", "jade").stdout)["assigned"]
                   if r["id"] == bug)
        self.assertIn("designer's target", row["waits_for"])
        self.assertNotIn(bug, json.dumps(json.loads(softory(self.root, "pending", "jade", check=False).stdout)))
        due = json.loads(softory(self.root, "queue", "--agent", "darwin").stdout)["design_targets_due"]
        self.assertEqual([r["id"] for r in due], [bug])
        asked = json.loads(softory(self.root, "pending", "darwin", check=False).stdout)
        self.assertIn(bug, next(r["ids"] for r in asked["reasons"] if "design target" in r["why"]))
        note = lambda n, sender, to, *more: softory(  # noqa: E731
            self.root, "coord", "message", "send", "--id", f"M-{n}", "--sender", sender, "--recipient", to,
            "--task", bug, "--body", "The label is cut off at 320 pixels wide.", *more,
            env={**os.environ, "SOFTORY_ROLE": sender})
        note(1, "gold", "jade")  # a plain note on the waiting bug is news: it starts nobody, even on the retry
        quiet = json.loads(softory(self.root, "pending", "jade", "--retry-hours", "0.0001", check=False).stdout)
        self.assertFalse(quiet["pending"], quiet)
        note(2, "gold", "jade", "--tags", "question")  # a question still reaches her
        self.assertEqual([r["why"] for r in json.loads(softory(self.root, "pending", "jade", check=False).stdout)
                          ["reasons"]], ["messages that need you"])
        through = json.loads(softory(self.root, "inbox", "--agent", "jade").stdout)["read_through"]
        softory(self.root, "inbox", "--agent", "jade", "--mark-read", str(through))
        spec = self.root / "docs/design" / f"{bug}.md"
        spec.parent.mkdir(parents=True)
        spec.write_text("The button keeps its full label at 320px.\n")
        claim = lambda: softory(self.root, "coord", "task", "claim", bug, "--agent", "jade",  # noqa: E731
                                env={**os.environ, **start(self.root, "jade")}, check=False)
        refused = claim()  # a builder who is already running can't take it either
        self.assertEqual(json.loads(refused.stderr)["error"]["code"], "waits_for_design")
        revision = str(coord(self.root, "task", "show", bug)["data"]["revision"])
        for order in ((bug, "--agent", "jade", "--if-revision", revision),  # both orders the CLI takes
                      ("--agent", "jade", "--if-revision", revision, "--no-assign", bug),
                      # softory's own --actor, which it drops before the tracker sees the claim
                      ("--actor", "jade", bug, "--agent", "jade", "--if-revision", revision)):
            refused = softory(self.root, "coord", "task", "claim", *order,
                              env={**os.environ, **start(self.root, "jade")}, check=False)
            self.assertEqual(json.loads(refused.stderr)["error"]["code"], "waits_for_design", order)
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "todo")
        # Darwin's name on a row is not Darwin: softory refuses it from another role, and a row the tracker
        # didn't see written in his session releases nothing.
        forged = softory(self.root, "coord", "evidence", "add", "--task", bug, "--uri", str(spec), "--type", "design",
                         "--actor", "darwin", env={**os.environ, "SOFTORY_ROLE": "jade"}, check=False)
        self.assertEqual(json.loads(forged.stderr)["error"]["code"], "not_allowed")
        coord(self.root, "evidence", "add", "--task", bug, "--uri", str(spec), "--type", "design", "--actor", "darwin")
        self.assertEqual([r["id"] for r in json.loads(softory(self.root, "queue", "--agent", "darwin").stdout)
                          ["design_targets_due"]], [bug])
        unsigned = softory(self.root, "report", bug, str(spec), "--type", "design", "--actor", "darwin", check=False)
        self.assertEqual(json.loads(unsigned.stderr)["error"]["code"], "session_required")
        softory(self.root, "report", bug, str(spec), "--type", "design", "--actor", "darwin",
                env={**os.environ, **start(self.root, "darwin")})
        self.assertNotIn("waits_for_design", claim().stderr)  # softory no longer stands in the way
        row = next(r for r in json.loads(softory(self.root, "queue", "--agent", "jade").stdout)["assigned"]
                   if r["id"] == bug)
        self.assertNotIn("waits_for", row)
        self.assertNotIn("design_targets_due", json.loads(softory(self.root, "queue", "--agent", "darwin").stdout))
        woken = json.loads(softory(self.root, "pending", "jade", check=False).stdout)
        self.assertIn(bug, json.dumps(woken["reasons"]))

    def test_the_owner_gives_a_target_at_a_terminal_and_a_designers_own_bug_needs_none(self) -> None:
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        piped = softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "owner", "--keep", check=False)
        self.assertEqual(json.loads(piped.stderr)["error"]["code"], "owner_terminal_required")
        at_terminal(self.root, "report", bug, str(note), "--type", "design", "--actor", "owner", "--keep")
        own = json.loads(softory(self.root, "new", "bug", "--title", "Heading wraps", "--lane", "frontend", "--tags", "ui",
                                 "--type", "visual", "--actor", "darwin",
                                 env={**os.environ, **start(self.root, "darwin")}).stdout)["id"]
        named = json.loads(softory(self.root, "new", "bug", "--title", "Footer overlaps", "--lane", "frontend",
                                   "--tags", "ui", "--type", "visual", "--actor", "darwin",
                                   env={**os.environ, **start(self.root, "jade")}).stdout)["id"]
        rows = {r["id"]: r for r in json.loads(softory(self.root, "queue", "--agent", "jade").stdout)["assigned"]}
        self.assertNotIn("waits_for", rows[bug])
        self.assertNotIn("waits_for", rows[own])
        self.assertIn("designer's target", rows[named]["waits_for"])  # filed under his name from Jade's session

    def test_a_blocked_ui_bug_still_waits_once_its_dependency_finishes(self) -> None:
        new = lambda title, *more: json.loads(softory(  # noqa: E731
            self.root, "new", "bug", "--title", title, "--lane", "frontend", "--type", "visual", "--actor", "quinn",
            *more).stdout)["id"]
        first, bug = new("Tokens are missing"), new("Save button is cut off", "--tags", "ui")
        coord(self.root, "dependency", "add", "--task", bug, "--depends-on", first, "--actor", "quinn",
              "--type", "blocks", "--rationale", "needs the tokens")
        rev = lambda i: str(coord(self.root, "task", "show", i)["data"]["revision"])  # noqa: E731
        coord(self.root, "task", "status", bug, "blocked", "--actor", "quinn", "--if-revision", rev(bug))
        jade = {**os.environ, **start(self.root, "jade")}
        softory(self.root, "drop", first, "--reason", "Not needed after all", "--actor", "quinn",
                env={**os.environ, **start(self.root, "quinn")})
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "blocked")
        refused = softory(self.root, "coord", "task", "claim", bug, "--agent", "jade", "--if-revision", rev(bug),
                          env=jade, check=False)
        self.assertEqual(json.loads(refused.stderr)["error"]["code"], "waits_for_design", refused.stderr)
        due = json.loads(softory(self.root, "queue", "--agent", "darwin").stdout)["design_targets_due"]
        self.assertEqual([r["id"] for r in due], [bug])  # and it is still on the designer's list
        self.assertNotIn(bug, softory(self.root, "pending", "jade", check=False).stdout)
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "darwin", "--keep",
                env={**os.environ, **start(self.root, "darwin")})
        # The tracker still says blocked, so only softory can tell Jade the bug is hers to claim now.
        softory(self.root, "end", "--actor", "jade", env=jade)
        woken = json.loads(softory(self.root, "pending", "jade", check=False).stdout)
        self.assertEqual([r["ids"] for r in woken["reasons"] if "you can claim now" in r["why"]], [[bug]], woken)
        taken = softory(self.root, "coord", "task", "claim", bug, "--agent", "jade", "--if-revision", rev(bug),
                        env={**os.environ, **start(self.root, "jade")}, check=False)
        self.assertEqual(taken.returncode, 0, taken.stderr)

    def test_the_last_dependency_finishing_after_the_design_wakes_the_builder(self) -> None:
        new = lambda title, *more: json.loads(softory(  # noqa: E731
            self.root, "new", "bug", "--title", title, "--lane", "frontend", "--type", "visual", "--actor", "quinn",
            *more).stdout)["id"]
        rev = lambda i: str(coord(self.root, "task", "show", i)["data"]["revision"])  # noqa: E731
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        quinn = {**os.environ, **start(self.root, "quinn")}
        ways = {
            "the dependency finishes": lambda first, bug: softory(
                self.root, "drop", first, "--reason", "Not needed after all", "--actor", "quinn", env=quinn),
            # Resolving the link by hand stamps neither task: only the tracker's audit log has the time.
            "the blocking link is resolved": lambda first, bug: coord(
                self.root, "dependency", "resolve", "--task", bug, "--depends-on", first, "--type", "blocks",
                "--actor", "quinn"),
        }
        for way, unblock in ways.items():
            with self.subTest(way):
                first, bug = new("Tokens are missing"), new("Save button is cut off", "--tags", "ui")
                coord(self.root, "dependency", "add", "--task", bug, "--depends-on", first, "--actor", "quinn",
                      "--type", "blocks", "--rationale", "needs the tokens")
                coord(self.root, "task", "status", bug, "blocked", "--actor", "quinn", "--if-revision", rev(bug))
                softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "darwin", "--keep",
                        env={**os.environ, **start(self.root, "darwin")})
                claimable = lambda since: [i for r in json.loads(softory(  # noqa: E731
                    self.root, "pending", "jade", "--retry-hours", "0", "--since", since, check=False).stdout)["reasons"]
                    if "you can claim now" in r["why"] for i in r["ids"]]
                self.assertNotIn(bug, claimable("2000-01-01T00:00:00+00:00"))  # designed, and still blocked
                time.sleep(1.1)  # records are stamped to the second
                ran = datetime.now(timezone.utc).isoformat(timespec="seconds")  # Jade runs for other work about now
                time.sleep(1.1)
                unblock(first, bug)
                self.assertEqual(claimable(ran), [bug])  # nothing on the bug changed, and she is still woken

    def test_a_claim_from_the_tracker_console_gets_the_same_check(self) -> None:
        from unittest import mock  # noqa: PLC0415
        from softory import ops  # noqa: PLC0415
        from softory.errors import SoftoryError  # noqa: PLC0415
        from softory.project import Project  # noqa: PLC0415

        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        project = Project(self.root)
        with mock.patch.object(ops.os, "execvpe") as started, mock.patch.object(ops.os, "chdir"):
            ops.tracker(project, [])  # what softory tracker hands the console as its coordination CLI
        env = started.call_args.args[2]
        cli = Path(env["COORDINATION_BIN"])
        self.assertEqual((cli.name, env["SOFTORY_COORDINATION_BIN"]), ("softory-coordination", str(project.coordination_bin)))
        self.assertEqual(cli.parent.resolve(), (self.root / ".agents/softory/bin").resolve())  # the installed one
        session = start(self.root, "jade")["COORDINATION_SESSION"]
        console = lambda *args: subprocess.run(  # noqa: E731 - the console's own call: a list, in the project root
            [str(cli), "--session", session, *args], cwd=self.root, capture_output=True, text=True, check=False,
            env={**{k: v for k, v in env.items() if k != "PYTHONPATH"}, "COORDINATION_LOG": "off"})
        shown = json.loads(console("task", "show", bug).stdout)  # everything but a claim passes straight through
        self.assertEqual((shown["ok"], shown["data"]["id"]), (True, bug))
        claim = ("task", "claim", bug, "--agent", "jade", "--if-revision", str(shown["data"]["revision"]))
        for refused in (console(*claim), console("--db", str(project.database), *claim)):
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(json.loads(refused.stderr)["error"]["code"], "waits_for_design")
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "todo")
        due = json.loads(softory(self.root, "queue", "--agent", "darwin").stdout)["design_targets_due"]
        self.assertEqual([r["id"] for r in due], [bug])  # still on the designer's list
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "darwin", "--keep",
                env={**os.environ, **start(self.root, "darwin")})
        # The console may be started with this project's database named outright, and it passes --db on.
        database = str(project.database)
        with mock.patch.object(ops.os, "execvpe") as named, mock.patch.object(ops.os, "chdir"):
            ops.tracker(project, ["--db", database])
        self.assertEqual(named.call_args.args[2]["SOFTORY_PROJECT_ROOT"], str(project.root))
        # A path relative to the project root names the same database from any folder inside the project,
        # since the console is started from the root.
        nested = self.root / "web" / "deep"
        nested.mkdir(parents=True)
        relative = os.path.relpath(database, self.root)
        back = Path.cwd()
        os.chdir(nested)
        try:
            with mock.patch.object(ops.os, "execvpe") as from_nested, mock.patch.object(ops.os, "chdir") as moved:
                ops.tracker(project, ["--db", relative])
        finally:
            os.chdir(back)
        self.assertEqual((from_nested.call_args.args[1][-2:], moved.call_args.args[0]), (["--db", relative], project.root))
        # Another project's database: softory tracker is this project's console, so it doesn't start.
        other, elsewhere = git_project()
        self.addCleanup(other.cleanup)
        install(elsewhere)
        softory(elsewhere, "new", "bug", "--title", "Unrelated", "--lane", "backend", "--type", "functional",
                "--actor", "quinn")
        foreign = str(elsewhere / ".coordination/coordination.sqlite3")
        for args, extra in ((["--db", foreign], {}), ([], {"COORDINATION_DB": foreign})):
            with mock.patch.object(ops.os, "execvpe") as never, mock.patch.object(ops.os, "chdir"), \
                    mock.patch.dict(os.environ, extra), self.assertRaises(SoftoryError) as refused:
                ops.tracker(project, args)
            self.assertEqual((refused.exception.code, never.called), ("wrong_database", False))
        # And the claim check answers for the project that started the console, not for the directory the
        # console runs the CLI in: a console serving the other database runs it from that project's root.
        there = subprocess.run([str(cli), "--db", foreign, "--session", session, *claim], cwd=elsewhere,
                               capture_output=True, text=True, check=False,
                               env={**{k: v for k, v in env.items() if k != "PYTHONPATH"}, "COORDINATION_LOG": "off"})
        self.assertEqual(json.loads(there.stderr)["error"]["code"], "wrong_database")
        self.assertEqual(coord(elsewhere, "task", "show", bug)["data"]["status"], "todo")
        taken = console("--db", database, *claim)
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "in_progress")

    def test_dropping_a_storys_design_wakes_the_designer_for_its_ui_tasks(self) -> None:
        due = lambda since: [i for r in json.loads(softory(  # noqa: E731
            self.root, "pending", "darwin", "--retry-hours", "0", "--since", since, check=False).stdout)["reasons"]
            if "design target" in r["why"] for i in r["ids"]]
        time.sleep(1.1)  # records are stamped to the second
        ran = datetime.now(timezone.utc).isoformat(timespec="seconds")  # Darwin ran after the build task was filed
        time.sleep(1.1)
        self.assertEqual(due(ran), [])  # the task waits for the story's design, not for a target
        softory(self.root, "drop", self.design_task, "--reason", "The story reuses the existing screen",
                "--actor", "quinn", env={**os.environ, **start(self.root, "quinn")})
        self.assertEqual(due(ran), [self.task])  # the drop stamped the design task only, and he is still woken

    def test_dropping_a_design_that_was_the_last_wait_wakes_the_builder(self) -> None:
        # The story has a finished design and a second one still open; the build task waits for the second.
        rev = lambda i: str(coord(self.root, "task", "show", i)["data"]["revision"])  # noqa: E731
        second = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "design",
                                    "--title", "Empty state", "--actor", "quinn").stdout)["id"]
        # Stand-in for a finished design: close it, then take off the mark that says it was dropped.
        softory(self.root, "drop", self.design_task, "--reason", "stand-in for a finished design", "--actor", "quinn",
                env={**os.environ, **start(self.root, "quinn")})
        tags = coord(self.root, "task", "show", self.design_task)["data"]["tags"]
        coord(self.root, "task", "update", self.design_task, "--actor", "quinn", "--if-revision", rev(self.design_task),
              "--tags", ",".join(t for t in tags.split(",") if not t.startswith("resolution:")))
        self.assertNotIn("resolution:", coord(self.root, "task", "show", self.design_task)["data"]["tags"])
        self.assertEqual(coord(self.root, "task", "show", self.design_task)["data"]["status"], "done")
        softory(self.root, "feasible", "STORY-1", "--pass", "--actor", "quinn")  # the plan gained a task
        woken = lambda since: [i for r in json.loads(softory(  # noqa: E731
            self.root, "pending", "jade", "--retry-hours", "0", "--since", since, check=False).stdout)["reasons"]
            if r["why"] == "assigned work changed" for i in r["ids"]]
        queue = json.loads(softory(self.root, "queue", "--agent", "jade").stdout)
        self.assertEqual(next(r for r in queue["assigned"] if r["id"] == self.task)["waits_for"],
                         f"its story's design, {second}")
        time.sleep(1.1)  # records are stamped to the second
        ran = datetime.now(timezone.utc).isoformat(timespec="seconds")  # Jade ran while the wait was on
        time.sleep(1.1)
        self.assertEqual(woken(ran), [])
        softory(self.root, "drop", second, "--reason", "The empty state reuses the list", "--actor", "quinn",
                env={**os.environ, **start(self.root, "quinn")})
        self.assertEqual(woken(ran), [self.task])  # the finished design is older than her run; the drop is not

    def test_dropping_the_only_design_wakes_the_builder_of_untagged_frontend_work(self) -> None:
        # Frontend work without the ui tag waits for the story's design and needs no target of its own.
        plain = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "frontend",
                                   "--title", "Wire the list", "--actor", "quinn").stdout)["id"]
        blocked = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "frontend",
                                     "--title", "Sort the list", "--actor", "quinn").stdout)["id"]
        first = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "backend",
                                   "--title", "List endpoint", "--actor", "quinn").stdout)["id"]
        rev = lambda i: str(coord(self.root, "task", "show", i)["data"]["revision"])  # noqa: E731
        coord(self.root, "dependency", "add", "--task", blocked, "--depends-on", first, "--actor", "quinn",
              "--type", "blocks", "--rationale", "needs the endpoint")
        coord(self.root, "task", "status", blocked, "blocked", "--actor", "quinn", "--if-revision", rev(blocked))
        softory(self.root, "feasible", "STORY-1", "--pass", "--actor", "quinn")  # the plan gained tasks
        self.assertNotIn("ui", coord(self.root, "task", "show", plain)["data"]["tags"].split(","))
        pending = lambda since: {r["why"].split(":")[0]: r["ids"] for r in json.loads(softory(  # noqa: E731
            self.root, "pending", "jade", "--retry-hours", "0", "--since", since, check=False).stdout)["reasons"]
            if "ids" in r}
        queue = json.loads(softory(self.root, "queue", "--agent", "jade").stdout)
        self.assertEqual(next(r for r in queue["assigned"] if r["id"] == plain)["waits_for"],
                         f"its story's design, {self.design_task}")
        time.sleep(1.1)  # records are stamped to the second
        ran = datetime.now(timezone.utc).isoformat(timespec="seconds")  # Jade ran while the wait was on
        time.sleep(1.1)
        self.assertNotIn(plain, pending(ran).get("assigned work changed", []))
        softory(self.root, "drop", self.design_task, "--reason", "The story reuses the existing screen",
                "--actor", "quinn", env={**os.environ, **start(self.root, "quinn")})
        self.assertIn(plain, pending(ran)["assigned work changed"])  # nothing on the task changed; the drop did
        # The blocked one becomes claimable when its dependency finishes, and is found by the same scan.
        self.assertNotIn(blocked, pending(ran).get("blocked ui work you can claim now", []))
        coord(self.root, "dependency", "resolve", "--task", blocked, "--depends-on", first, "--type", "blocks",
              "--actor", "quinn")
        self.assertIn(blocked, pending(ran)["blocked ui work you can claim now"])

    def test_a_ui_unit_shared_by_the_designer_and_a_builder_waits_for_the_builder_only(self) -> None:
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        coord(self.root, "task", "assign", bug, "--add", "darwin", "--actor", "quinn",
              "--if-revision", str(coord(self.root, "task", "show", bug)["data"]["revision"]))
        self.assertEqual(sorted(coord(self.root, "task", "show", bug)["data"]["assignees"]), ["darwin", "jade"])
        row = lambda who: next(r for r in json.loads(softory(  # noqa: E731
            self.root, "queue", "--agent", who).stdout)["assigned"] if r["id"] == bug)
        woken = lambda who: [i for r in json.loads(softory(  # noqa: E731
            self.root, "pending", who, "--retry-hours", "0", "--since", "2000-01-01T00:00:00+00:00",
            check=False).stdout)["reasons"] if r["why"] == "assigned work changed" for i in r["ids"]]
        self.assertIn("designer's target", row("jade")["waits_for"])
        self.assertNotIn("waits_for", row("darwin"))  # his to start: his build is the design
        self.assertEqual((bug in woken("jade"), bug in woken("darwin")), (False, True))
        revision = str(coord(self.root, "task", "show", bug)["data"]["revision"])
        claim = lambda who: softory(self.root, "coord", "task", "claim", bug, "--agent", who,  # noqa: E731
                                    "--if-revision", revision, env={**os.environ, **start(self.root, who)}, check=False)
        self.assertEqual(json.loads(claim("jade").stderr)["error"]["code"], "waits_for_design")
        darwin = start(self.root, "darwin")
        taken = softory(self.root, "coord", "task", "claim", bug, "--agent", "darwin", "--if-revision", revision,
                        env={**os.environ, **darwin})
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "in_progress")
        # The designer holds it and no target is in: the builder still waits, and isn't woken.
        self.assertIn("designer's target", row("jade")["waits_for"])
        self.assertNotIn(bug, woken("jade"))
        # He lets it go as blocked without a target. A claim from blocked is the tracker's to give, and the
        # builder's is still refused.
        rev = lambda: str(coord(self.root, "task", "show", bug)["data"]["revision"])  # noqa: E731
        coord(self.root, "--session", darwin["COORDINATION_SESSION"], "task", "release", bug, "--to", "blocked",
              "--actor", "darwin", "--if-revision", rev())
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "blocked")
        again = lambda: softory(self.root, "coord", "task", "claim", bug, "--agent", "jade",  # noqa: E731
                                "--if-revision", rev(), env={**os.environ, **start(self.root, "jade")}, check=False)
        self.assertEqual(json.loads(again().stderr)["error"]["code"], "waits_for_design")
        self.assertIn("designer's target", row("jade")["waits_for"])
        due = json.loads(softory(self.root, "queue", "--agent", "darwin").stdout)["design_targets_due"]
        self.assertEqual([r["id"] for r in due], [bug])  # and it is back on the designer's list
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "darwin", "--keep",
                env={**os.environ, **darwin})
        self.assertEqual(again().returncode, 0)  # the target is in: now it is hers
        del taken

    def test_a_stand_ins_target_still_lets_the_builder_claim_after_the_grant_expires(self) -> None:
        from datetime import timedelta  # noqa: PLC0415
        from unittest import mock  # noqa: PLC0415
        from softory import grants  # noqa: PLC0415
        from softory.coordination import Coordination  # noqa: PLC0415
        from softory.project import Project  # noqa: PLC0415
        from softory.work import Board as RealBoard  # noqa: PLC0415

        coord(self.root, "agent", "add", "--id", "avery", "--name", "Avery", "--role", "Designer", "--actor", "owner")
        today = datetime.now(timezone.utc).date()
        at_terminal(self.root, "standin", "add", "avery", "--for", "darwin", "--until", today.isoformat())
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "avery", "--keep",
                env={**os.environ, **start(self.root, "avery")})  # filed while the grant stands
        project = Project(self.root)
        with mock.patch.object(grants, "today", return_value=(today + timedelta(days=1)).isoformat()):
            board = RealBoard(project, Coordination(project.coordination_bin, self.root), reviews={})
            self.assertNotIn("avery", design.designers(board.gates, bug))  # the grant has run out
            self.assertIsNone(board.design.claim_refusal(bug, "jade"))  # and the builder may still claim
            self.assertIn(bug, board.design.released)

    def test_retracting_the_only_target_wakes_the_designer(self) -> None:
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        darwin = {**os.environ, **start(self.root, "darwin")}
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        softory(self.root, "report", bug, str(note), "--type", "design", "--actor", "darwin", "--keep", env=darwin)
        row = next(r for r in coord(self.root, "task", "show", bug)["data"]["evidence"]
                   if r["evidence_type"] == "design")
        due = lambda since: [i for r in json.loads(softory(  # noqa: E731
            self.root, "pending", "darwin", "--retry-hours", "0", "--since", since, check=False).stdout)["reasons"]
            if "design target" in r["why"] for i in r["ids"]]
        time.sleep(1.1)  # records are stamped to the second
        ran = datetime.now(timezone.utc).isoformat(timespec="seconds")  # Darwin ran after giving the target
        time.sleep(1.1)
        self.assertEqual(due(ran), [])
        softory(self.root, "supersede", bug, str(row["id"]), "--reason", "wrong screen", "--actor", "quinn")
        self.assertEqual(due(ran), [bug])  # the unit itself didn't change; the retraction did
        claims = coord(self.root, "audit", "list", "--object-type", "task", "--object-id", bug, "--action", "create")
        self.assertRegex(claims["data"][0]["created_at"], r"^\d{4}-\d\d-\d\d")  # the day softory reads for a claim

    def test_a_claim_names_this_projects_database_or_none(self) -> None:
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        database = str(self.root / ".coordination/coordination.sqlite3")
        self.assertTrue(Path(database).is_file())
        jade = {**os.environ, **start(self.root, "jade")}
        revision = str(coord(self.root, "task", "show", bug)["data"]["revision"])
        claim = ("task", "claim", bug, "--agent", "jade", "--if-revision", revision)
        for args, env in ((("--db", database, *claim), jade), (claim, {**jade, "COORDINATION_DB": database})):
            refused = softory(self.root, "coord", *args, env=env, check=False)
            self.assertEqual(json.loads(refused.stderr)["error"]["code"], "waits_for_design", args)
        # Another project's database: softory here has no say over that work, so the claim is refused and
        # the operator is sent to the project it belongs to. Nothing is claimed in either.
        other, _root = git_project()
        self.addCleanup(other.cleanup)
        install(_root)
        softory(_root, "new", "bug", "--title", "Unrelated", "--lane", "backend", "--type", "functional",
                "--actor", "quinn")
        elsewhere = str(_root / ".coordination/coordination.sqlite3")
        for args, env in ((("--db", elsewhere, *claim), jade), (claim, {**jade, "COORDINATION_DB": elsewhere})):
            refused = softory(self.root, "coord", *args, env=env, check=False)
            error = json.loads(refused.stderr)["error"]
            self.assertEqual(error["code"], "wrong_database", args)
            self.assertIn(elsewhere, error["message"])
            self.assertIn(str(self.root.resolve()), error["message"])
        self.assertEqual(coord(self.root, "task", "show", bug)["data"]["status"], "todo")
        self.assertEqual(coord(_root, "task", "show", bug)["data"]["status"], "todo")

    def test_an_owner_target_that_cannot_be_filed_leaves_no_session_open(self) -> None:
        from unittest import mock  # noqa: PLC0415
        from softory import owner, records  # noqa: PLC0415
        from softory.coordination import Coordination  # noqa: PLC0415
        from softory.project import Project  # noqa: PLC0415

        project = Project(self.root)
        board = Coordination(project.coordination_bin, self.root)
        bug = json.loads(softory(self.root, "new", "bug", "--title", "Save button is cut off", "--lane", "frontend",
                                 "--tags", "ui", "--type", "visual", "--actor", "quinn").stdout)["id"]
        note = self.root / "target.md"
        note.write_text("Keep the full label.\n")
        with mock.patch.object(owner, "confirm_at_terminal"), \
                mock.patch.object(records.shutil, "copy2", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                records.report(project, board, bug, note, "design", True, "owner")
        sessions = coord(self.root, "session", "list", "--agent", "owner")["data"]
        self.assertEqual(len(sessions), 1)  # it was opened after the yes
        self.assertEqual([s["status"] for s in sessions if s["status"] == "active"], [])  # and closed
        self.assertEqual(coord(self.root, "evidence", "list", "--task", bug)["data"], [])

    def test_verify_runs_the_detector_on_a_ui_units_own_files(self) -> None:
        fake_launcher(self.root)
        sha = self.commit("web/app.css", "h1 { background: linear-gradient(red, blue) }\n")
        session = start(self.root, "jade")["COORDINATION_SESSION"]
        env = {**os.environ, "COORDINATION_SESSION": session}
        coord(self.root, "evidence", "add", "--task", self.task, "--uri", f"commit:{sha}", "--type", "commit",
              "--actor", "jade")
        failed = softory(self.root, "verify", self.task, "--actor", "jade", check=False, env=env)
        self.assertNotEqual(failed.returncode, 0)
        result = json.loads(failed.stdout)
        self.assertEqual(result["stage"], "design")
        self.assertIn("gradient-text", result["design"]["detail"])
        self.assertIn("verified", failing(gate(self.root, self.task, "jade")))
        detail = next(c for c in gate(self.root, self.task, "jade")["checks"] if c["check"] == "verified")["detail"]
        self.assertIn("design detector", detail)
        sha = self.commit("web/app.css", "h1 { color: var(--text-normal) }\n")
        coord(self.root, "evidence", "add", "--task", self.task, "--uri", f"commit:{sha}", "--type", "commit",
              "--actor", "jade")
        passed = json.loads(softory(self.root, "verify", self.task, "--actor", "jade", env=env).stdout)
        self.assertTrue(passed["passed"])
        self.assertIn("clean", passed["design"]["detail"])

    def test_another_units_pass_at_the_same_commit_does_not_clear_a_ui_unit(self) -> None:
        fake_launcher(self.root)
        other = json.loads(softory(self.root, "new", "task", "--parent", "STORY-1", "--lane", "frontend",
                                   "--title", "Today data", "--actor", "quinn").stdout)["id"]
        sha = self.commit("web/app.css", "h1 { background: linear-gradient(red, blue) }\n")
        for task in (self.task, other):
            coord(self.root, "evidence", "add", "--task", task, "--uri", f"commit:{sha}", "--type", "commit",
                  "--actor", "jade")
        softory(self.root, "verify", self.task, "--actor", "jade", check=False)
        self.assertTrue(json.loads(softory(self.root, "verify", other, "--actor", "jade").stdout)["passed"])
        self.assertIn("verified", failing(gate(self.root, self.task, "jade")))  # the ui unit's own result stands

    def test_a_pass_from_before_the_detector_does_not_count(self) -> None:
        sha = self.commit("web/app.css", "h1 { background: linear-gradient(red, blue) }\n")
        coord(self.root, "evidence", "add", "--task", self.task, "--uri", f"commit:{sha}", "--type", "commit",
              "--actor", "jade")
        self.assertTrue(json.loads(softory(self.root, "verify", self.task, "--actor", "jade").stdout)["passed"])
        fake_launcher(self.root)  # installed after that pass
        check = next(c for c in gate(self.root, self.task, "jade")["checks"] if c["check"] == "verified")
        self.assertFalse(check["pass"])
        self.assertIn("hasn't run", check["detail"])

    def test_an_unknown_diff_fails_instead_of_scanning_nothing(self) -> None:
        fake_launcher(self.root)
        path = self.root / ".git" / "charter.json"
        path.write_text(json.dumps({"verify": {"command": "true"}, "git": {"base": "no-such-branch"}}))
        at_terminal(self.root, "charter", "approve", str(path))
        sha = self.commit("web/app.css", "h1 { background: linear-gradient(red, blue) }\n")
        coord(self.root, "evidence", "add", "--task", self.task, "--uri", f"commit:{sha}", "--type", "commit",
              "--actor", "jade")
        failed = json.loads(softory(self.root, "verify", self.task, "--actor", "jade", check=False).stdout)
        self.assertFalse(failed["passed"])
        self.assertIn("can't diff", failed["design"]["detail"])
