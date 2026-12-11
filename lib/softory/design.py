"""Design checks: UI build work waits for its design, and softory verify runs Impeccable's detector.

Both follow the design standard's gates. A todo ``ui`` or ``frontend`` task under a story whose
``lane:design`` task isn't done waits, as for the feasibility check: its builder isn't woken and
``queue`` says why. A todo ``ui`` task or bug with no finished story design behind it waits the same
way for Darwin's target on the unit itself: in Tablet, UI bugs and one-off UI tasks went straight to a
builder, Darwin saw them only at review, and the owner ruled twice that every UI change starts with
him. ``softory verify`` on a ``ui`` unit also scans the unit's own UI files with the
Impeccable detector when the project has the ``impeccable`` skill installed. Its error and warning
findings on lines the unit's own commits wrote fail the verify, so they block the close. Advisory
findings, and findings on lines the unit didn't change, are only counted.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gate import with_stand_ins
from .install import SKILL_ROOTS
from .project import Project
from .units import SUPERSEDES, lane_of, live_evidence, parent_of, resolution_of, tags_of, unit_of

LAUNCHER = "impeccable/scripts/impeccable"
#: What the detector reads (Impeccable's hook list), so a backend diff on a ui task scans nothing.
UI_SUFFIXES = (".tsx", ".jsx", ".html", ".vue", ".svelte", ".astro", ".css", ".scss", ".sass", ".less", ".ts", ".js")
SCAN_SECONDS = 300
MAX_LISTED = 10


def settings(charter: dict[str, Any]) -> dict[str, Any]:
    return {"wait_for_design": True, "detect": True, **(charter.get("design") or {})}


#: What ``Readiness.waits`` maps a unit to when it waits for a target on itself, not for a story's design task.
TARGET = "target"


@dataclass(frozen=True)
class Readiness:
    """Where every unstarted UI build unit stands with design, read once from one board. The queue, the
    claim check, the designer's list and the wakeups all read this, so they can't disagree.

    ``waits``: the unit -> its story's open design task, or ``TARGET`` when it needs Darwin's target on itself.
    ``released``: the unit -> when design stopped holding it (its story's design finished, it got its
    target, or a dropped design task left nothing else to wait for, which for frontend work
    without the ``ui`` tag is the drop of the story's last design). A release is news for its builder.
    ``target_due_since``: a unit in ``waits`` for a target because its story's design was dropped -> when.
    The drop stamps the design task, not the build tasks, and it is news for the designer.
    """

    gates: dict[str, Any] = field(default_factory=dict)
    waits: dict[str, str] = field(default_factory=dict)
    released: dict[str, str] = field(default_factory=dict)
    target_due_since: dict[str, str] = field(default_factory=dict)
    own: set[str] = field(default_factory=set)  # in ``waits`` for a target, and assigned to designers only

    def targets_due(self, agent: str) -> list[str]:
        """The ui units waiting for a target that ``agent`` may give."""
        return sorted(i for i, what in self.waits.items()
                      if what == TARGET and i not in self.own and agent in designers(self.gates, i))

    def waits_of(self, agent: str) -> dict[str, str]:
        """What holds work back for ``agent``: every wait, less the targets ``agent`` may give. A unit
        assigned to a designer and a builder waits for its target as far as the builder goes, and is the
        designer's to start, since their build is the design."""
        return {i: what for i, what in self.waits.items()
                if not (what == TARGET and agent in designers(self.gates, i))}

    def claim_refusal(self, task_id: str, agent: str) -> str | None:
        """Why ``agent`` may not claim the unit yet, or None. The design is a prerequisite, not a hint for the
        scheduler: a builder already running could claim a waiting unit, which also took it off the
        designer's list. A designer may claim a unit that waits for a target, since their build is the design."""
        what = self.waits_of(agent).get(task_id)
        if not what:
            return None
        return f"{task_id} waits for {waits_for(what)}. Its builder claims it after that."


def readiness(board: Any, charter: dict[str, Any]) -> Readiness:
    """Read the board once. Dropping a design task has two outcomes and both are kept: a unit left with no
    design behind it now needs a target, and a unit with nothing else to wait for (the story's other
    design is done, or it has its target) is released at the time of the drop."""
    found = Readiness(gates=board.gates)
    if not settings(charter)["wait_for_design"]:
        return found
    for task in board.tasks:
        if not _builds_ui(task) or not _unstarted(board, task):
            continue
        story = parent_of(task)
        designs = [d for d in board.children.get(story, []) if lane_of(d) == "design"
                   and unit_of(d, board.gates) == "task"] if story else []
        # A dropped design task is done in the tracker and designed nothing, so it doesn't stand.
        dropped = [str(d.get("updated_at") or "") for d in designs if resolution_of(d)]
        standing = [d for d in designs if not resolution_of(d)]
        still_open = [d["id"] for d in standing if d["status"] != "done"]
        if still_open:
            found.waits[task["id"]] = still_open[0]
        elif standing:
            found.released[task["id"]] = max([*(str(d.get("updated_at") or "") for d in standing), *dropped])
        elif _needs_target(board, task):
            at = target_of(board, task)
            if at:
                found.released[task["id"]] = max([at, *dropped])
            else:
                found.waits[task["id"]] = TARGET
                if _designers_own(board, task):
                    found.own.add(task["id"])
                since = [*dropped, *_retracted_at(board, task)]  # either puts it on the designer's list
                if since:
                    found.target_due_since[task["id"]] = max(since)
        elif dropped:
            # Frontend work without the ui tag needs no target of its own, so the drop of the story's last
            # design is all that ended its wait.
            found.released[task["id"]] = max(dropped)
    return found


def waits_for(what: str) -> str:
    """The queue's words for one of ``Readiness.waits``'s values."""
    return ("the designer's target: evidence of type design on the unit, saying how it should look and read"
            if what == TARGET else f"its story's design, {what}")


def designers(gates: dict[str, Any], task_id: str | None = None) -> list[str]:
    """Who may say how UI should look: the ``ui`` tag's reviewers, their stand-ins, and whoever reviews
    in their place (the owner)."""
    ui = (gates.get("tag_reviews") or {}).get("ui") or {}
    roles = with_stand_ins(list(ui.get("reviewers") or []), gates, task_id)
    return [*roles, *(r for r in ui.get("if_builder") or [] if r not in roles)]


def _designer_on(gates: dict[str, Any], task_id: str, who: Any, at: Any) -> bool:
    """Whether ``who`` could say how UI should look on the day ``at``. A stand-in's grant has a first and
    a last day: what they filed or claimed inside it keeps its meaning, and nothing outside it gains one."""
    day = str(at or "")[:10]
    return who in designers({**gates, "today": day} if day else gates, task_id)


def target_of(board: Any, task: dict[str, Any]) -> str | None:
    """When the unit got its target, or None. A designer's evidence row of a target type is one; so is a
    unit a designer filed, because the report already says what it should look like.

    The name on a row is whatever ``--actor`` said, so a name alone releases nothing: the row, or the
    unit, counts only if the tracker's audit log shows it was written in a session of the role named
    (``board.in_session``). ``softory report`` and ``softory new`` write a designer's that way.
    Whether the author was a designer is judged as of the day they wrote it.
    """
    shown = board.show(task["id"])

    def by_a_designer(who: Any, at: Any) -> bool:
        return _designer_on(board.gates, task["id"], who, at)

    kinds = set((board.gates.get("ui_target") or {}).get("evidence_types") or [])
    rows = [str(r.get("created_at") or "") for r in live_evidence(shown.get("evidence") or [])
            if str(r.get("evidence_type", "")).lower() in kinds and by_a_designer(r.get("added_by"), r.get("created_at"))
            and board.in_session("evidence", str(r.get("id")))]
    if rows:
        return max(rows)
    filed = by_a_designer(shown.get("created_by"), shown.get("created_at")) and board.in_session("task", task["id"])
    return str(shown.get("created_at") or "") if filed else None


def target_types(gates: dict[str, Any]) -> set[str]:
    return set((gates.get("ui_target") or {}).get("evidence_types") or [])


def _unstarted(board: Any, task: dict[str, Any]) -> bool:
    """Work no builder has begun: todo, or blocked without a builder ever having claimed it. The tracker
    takes a claim straight from blocked once the dependency finishes, so a unit filed with an open
    dependency would otherwise skip the wait and leave the designer's list.

    A designer's claim starts the design, not the build. While a designer holds the unit, and after they
    release it, a builder who shares it still waits for what the unit waited for, until that is in."""
    if task["status"] == "todo":
        return True
    if task["status"] not in ("blocked", "in_progress"):
        return False
    claimed = board.claimers(task["id"])
    by_builder = {who for who, day in claimed if not _designer_on(board.gates, task["id"], who, day)}
    return not by_builder and (task["status"] == "blocked" or bool(claimed))


def _builds_ui(task: dict[str, Any]) -> bool:
    return lane_of(task) != "design" and ("ui" in tags_of(task) or lane_of(task) == "frontend")


def _needs_target(board: Any, task: dict[str, Any]) -> bool:
    """A ui task or bug. Whoever it is assigned to, a builder may not start it without a target: the
    tracker lets someone who isn't assigned claim. The exception is for the designer who is scheduled or
    claims (``Readiness.waits_of``), not for the unit."""
    tags = set((board.gates.get("ui_target") or {}).get("tags") or [])
    return unit_of(task, board.gates) in ("task", "bug") and bool(tags & set(tags_of(task)))


def _designers_own(board: Any, task: dict[str, Any]) -> bool:
    """Assigned to designers only: their build is the design, so nobody owes it a target."""
    assigned = set(task.get("assignees") or [])
    return bool(assigned) and assigned <= set(designers(board.gates, task["id"]))


def _retracted_at(board: Any, task: dict[str, Any]) -> list[str]:
    """When a target on the unit was retracted. Retracting adds a marker row and stamps nothing else."""
    rows = board.show(task["id"]).get("evidence") or []
    kinds = target_types(board.gates)
    targets = {str(r.get("id")) for r in rows if str(r.get("evidence_type", "")).lower() in kinds}
    return [str(r.get("created_at") or "") for r in rows
            if (m := SUPERSEDES.match(str(r.get("uri", "")))) and m.group(1) in targets]


def detector(project: Project) -> Path | None:
    """The installed Impeccable launcher, or None when the skill isn't installed."""
    for root in SKILL_ROOTS:
        launcher = project.root / root / LAUNCHER
        if launcher.is_file():
            return launcher
    return None


def applies(project: Project, charter: dict[str, Any], task: dict[str, Any]) -> bool:
    return settings(charter)["detect"] and "ui" in tags_of(task) and detector(project) is not None


def ui_files(files: list[str] | None) -> list[str]:
    return [f for f in files or [] if f.endswith(UI_SUFFIXES)]


def scan(launcher: Path, tree: Path, files: list[str],
         lines: dict[str, set[int] | None] | None = None) -> dict[str, Any]:
    """Run the detector on ``files`` in ``tree``. Passes when nothing but advisory findings remain.

    ``lines`` names, per file, the lines the unit changed: a finding on any other line was there before
    the unit, so it is counted and doesn't block. Without it, or for a finding with no line, every line counts.
    """
    present = [f for f in files if (tree / f).is_file()]  # a deleted file has nothing to scan
    if not present:
        return {"passed": True, "scanned": 0, "blocking": [], "advisory": 0, "unchanged": 0,
                "detail": "no UI files changed"}
    try:
        done = subprocess.run([str(launcher), "detect", "--json", *present], cwd=tree, capture_output=True,
                              text=True, timeout=SCAN_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return _broken(len(present), f"the detector didn't run: {error}")
    if done.returncode not in (0, 2):  # 2 means findings; anything else means a file couldn't be scanned
        return _broken(len(present), f"the detector exited {done.returncode}: {done.stderr.strip()[:300]}")
    try:
        findings = json.loads(done.stdout or "[]")
    except json.JSONDecodeError:
        return _broken(len(present), "the detector's output wasn't JSON")
    if isinstance(findings, dict):
        findings = findings.get("findings") or []
    advisory = [f for f in findings if f.get("advisory") is True or f.get("severity") == "advisory"]
    blocking = [f for f in findings if f not in advisory]
    older = [f for f in blocking if _unchanged(f, tree, lines)]
    blocking = [f for f in blocking if f not in older]
    listed = [f"{f.get('file')}:{f.get('line')} {f.get('antipattern') or f.get('id')} ({f.get('severity', 'warning')})"
              for f in blocking[:MAX_LISTED]]
    detail = (f"{len(blocking)} finding(s) to fix: " + "; ".join(listed) if blocking
              else f"{len(present)} UI file(s) clean") + (f", {len(advisory)} advisory" if advisory else "")
    if older:
        detail += f", {len(older)} on lines this unit didn't change"
    return {"passed": not blocking, "scanned": len(present), "blocking": listed, "advisory": len(advisory),
            "unchanged": len(older), "detail": detail}


def _unchanged(finding: dict[str, Any], tree: Path, lines: dict[str, set[int] | None] | None) -> bool:
    """True when the finding sits on a line the unit's commits didn't write."""
    if lines is None or not isinstance(finding.get("line"), int):
        return False
    name = str(finding.get("file") or "")
    if name.startswith(str(tree)):
        name = str(Path(name).relative_to(tree))
    mine = lines.get(name.removeprefix("./"))
    return mine is not None and finding["line"] not in mine


def _broken(count: int, why: str) -> dict[str, Any]:
    return {"passed": False, "scanned": count, "blocking": [], "advisory": 0, "unchanged": 0, "detail": why}


def unscanned(why: str) -> dict[str, Any]:
    """A failed result for a unit softory couldn't scan at all."""
    return _broken(0, why)
