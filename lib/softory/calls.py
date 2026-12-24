"""Which softory commands get called, kept in ``commands.jsonl`` in the project's own state folder.

One row per call: the time, the command, the role, softory's version, the exit code and, when softory
refused, the error code. No argument is kept, and nothing leaves the machine. ``softory usage --commands``
counts the rows, so a command nobody calls shows up before anyone argues for removing it.
"""

from __future__ import annotations

import json
import os
import stat
from collections import Counter
from typing import Any

from . import state
from .errors import SoftoryError
from .project import Project

LOG = "commands.jsonl"


def note(row: dict[str, Any]) -> None:
    """Add one call to the log. A call outside a project, or a log that can't be written, is skipped:
    counting calls never changes what a command does.

    The row goes only to a plain file of softory's own, in the project's real state folder. A link in
    its place, or a folder on the way that is a link, is not followed, and a file with a second name
    elsewhere is left alone: every command writes here, so the log must not be a way to write anywhere else."""
    try:
        project = Project.find()
        folder = project.state
        folder.mkdir(parents=True, exist_ok=True)
        if folder.resolve() != project.root.resolve() / folder.relative_to(project.root):
            return
        handle = os.open(folder / LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        try:
            found = os.fstat(handle)
            if stat.S_ISREG(found.st_mode) and found.st_nlink == 1:
                os.write(handle, (json.dumps(row) + "\n").encode())
        finally:
            os.close(handle)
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
