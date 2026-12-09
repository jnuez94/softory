"""The commit each unit closed at: what its gate, reviews, and secret scan approved.

Commit evidence can still be added to a done task, so ``softory ship`` and a production deploy never
read the newest evidence of closed work. They use the commit recorded here by ``softory close``.
A unit closed without a commit, or closed any other way, has no entry and doesn't ship.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from typing import Any

from . import state
from .project import Project
from .units import resolution_of

#: The note every softory close leaves on a task; triage looks for done work without one.
CLOSE_NOTE = "closed through softory gate"


def through_gate(task: dict[str, Any]) -> bool:
    """Whether the task is done because ``softory close`` passed its gate: not dropped, not closed raw."""
    return (task.get("status") == "done" and not resolution_of(task)
            and str(task.get("notes") or "").startswith(CLOSE_NOTE))


def path(project: Project) -> Path:
    return project.state / "closed.json"


def entries(project: Project) -> dict[str, dict[str, str]]:
    """Unit id to ``{"commit", "by", "at"}``: the commit it closed at, who closed it, and when."""
    return state.read(project, "closed.json")


def commits(project: Project) -> dict[str, str]:
    """Unit id to the commit it closed at."""
    return {unit: row["commit"] for unit, row in entries(project).items()}


def record(project: Project, unit: str, commit: str | None, actor: str) -> None:
    """Called by softory close after the unit reached done; ``None`` (a drop) removes the entry.

    Roles close units in separate processes, so the read, change, and write happen under one lock, and
    the file is replaced whole: a reader sees the old ledger or the new one, never half of either.
    """
    with state.locked(project, "closed.lock"):
        data = entries(project)
        data.pop(unit, None)
        if commit:
            data[unit] = {"commit": commit, "by": actor, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        state.write(project, path(project).name, data)
