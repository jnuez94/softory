"""Which softory commands get called, kept in ``commands.jsonl`` in the project's own state folder.

One row per call: the time, the command, the role, softory's version, the exit code and, when softory
refused, the error code. No argument is kept, and nothing leaves the machine. ``softory usage --commands``
counts the rows, so a command nobody calls shows up before anyone argues for removing it.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from . import state
from .errors import SoftoryError
from .project import Project

LOG = "commands.jsonl"


def note(row: dict[str, Any]) -> None:
    """Add one call to the log. A call outside a project, or a log that can't be written, is skipped:
    counting calls never changes what a command does."""
    try:
        state.append(Project.find(), LOG, row)
    except (SoftoryError, OSError):
        pass


def report(project: Project, names: list[str]) -> dict[str, Any]:
    """Calls per command since the log began, the commands in ``names`` never called, and each refusal."""
    rows = state.rows(project, LOG)
    calls = Counter(str(row.get("command")) for row in rows)
    errors = Counter(f"{row.get('command')}: {row['error']}" for row in rows if row.get("error"))
    return {
        "since": rows[0].get("at") if rows else None,
        "calls": dict(calls.most_common()),
        "never_called": [name for name in names if name not in calls],
        "refusals": dict(errors.most_common()),
    }
