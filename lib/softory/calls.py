"""Which softory commands get called, kept in ``commands.jsonl`` in the project's own state folder.

One row per call: the time, the command, the role, softory's version, the exit code and, when softory
refused, the error code. No argument is kept, and nothing leaves the machine. ``softory usage --commands``
counts the rows, so a command nobody calls shows up before anyone argues for removing it.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections import Counter
from datetime import datetime
from typing import Any

from . import gitlocal
from .errors import SoftoryError
from .project import Project

LOG = "commands.jsonl"


def _open(project: Project, flags: int) -> int:
    """Open the log itself and nothing else. Each folder from the project root down is opened in turn
    and never through a link, and the file is opened inside the last one, so no link on the way, old or
    swapped in meanwhile, leads anywhere else. Only a plain file with one name is accepted; a pipe put
    in its place fails at once and doesn't hold the command."""
    folder = os.open(project.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in project.state.relative_to(project.root).parts:
            if flags & os.O_CREAT:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=folder)
            below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = below
        handle = os.open(LOG, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=folder)
    finally:
        os.close(folder)
    found = os.fstat(handle)
    if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
        os.close(handle)
        raise OSError(f"{LOG} is not a plain file of its own")
    return handle


def _tracked(project: Project) -> bool:
    """Whether git tracks the log on the branch checked out now. The installer excludes the state
    folder, but a branch can still carry the file, and local history must not land in a commit.
    Only git's own "not tracked" answer (exit 1) counts as no: a git that can't say is read as yes."""
    name = str(project.state.relative_to(project.root) / LOG)
    return gitlocal.git(project.root, "ls-files", "--error-unmatch", "--", name).returncode != 1


def note(row: dict[str, Any]) -> None:
    """Add one call to the log. A call outside a project, or a log that can't be written, is skipped:
    counting calls never changes what a command does. Every command writes here, so the log must not
    be a way to write anywhere else: see ``_open``."""
    try:
        project = Project.find()
        if _tracked(project):
            return
        handle = _open(project, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            # One write, starting on a line of its own: a row cut short before it can't swallow this one.
            os.write(handle, ("\n" + json.dumps(row) + "\n").encode())
        finally:
            os.close(handle)
    except (SoftoryError, OSError):
        pass


def _rows(project: Project) -> list[dict[str, Any]]:
    """The log's rows, read as carefully as they are written. A line that isn't a row is skipped."""
    try:
        with os.fdopen(_open(project, os.O_RDONLY), encoding="utf-8", errors="replace") as log:
            lines = log.read().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, or a number or nesting Python won't read
            continue
        if isinstance(row, dict) and isinstance(row.get("command"), str) and row["command"] and _is_time(row.get("at")):
            found.append(row)
    return found


def _is_time(value: Any) -> bool:
    """Whether ``value`` is a time as the log writes it."""
    try:
        return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def report(project: Project, names: list[str]) -> dict[str, Any]:
    """Calls per command since the log began, the commands in ``names`` never called, and each refusal."""
    rows = _rows(project)
    calls = Counter(row["command"] for row in rows)
    errors = Counter(f"{row['command']}: {row['error']}" for row in rows
                     if isinstance(row.get("error"), str) and row["error"])
    return {
        # Rows are added as calls end, so the first row isn't always the earliest call.
        "since": min((row["at"] for row in rows), key=datetime.fromisoformat, default=None),
        "calls": dict(calls.most_common()),
        "never_called": [name for name in names if name not in calls],
        "refusals": dict(errors.most_common()),
    }
