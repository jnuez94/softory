"""Softory's own state files, under ``.coordination/softory`` beside the coordination database.

Two kinds: a JSON document that is read and replaced whole (``read``, ``write``), and a log with one
JSON row per line that only grows (``append``, ``rows``). ``locked`` is the one way to hold a lock
across a read and the write that follows, since roles run softory in separate processes.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
from typing import Any, Iterator

from .project import Project


def path(project: Project, name: str) -> Path:
    """Where the state file ``name`` lives, with its folder made."""
    found = project.state / name
    found.parent.mkdir(parents=True, exist_ok=True)
    return found


def read(project: Project, name: str, default: Any = None) -> Any:
    """The document in ``name``. A missing or unreadable file reads as ``default`` (an empty dict)."""
    try:
        return json.loads((project.state / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {} if default is None else default


def write(project: Project, name: str, data: Any, *, indent: int | None = 2, sort_keys: bool = False) -> None:
    """Replace the document whole: a reader, who takes no lock, sees the old one or the new one, and a
    write that dies leaves the old."""
    target = path(project, name)
    fresh = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    fresh.write_text(json.dumps(data, indent=indent, sort_keys=sort_keys) + "\n", encoding="utf-8")
    os.replace(fresh, target)


def append(project: Project, name: str, row: dict[str, Any], *, ensure_ascii: bool = True) -> None:
    """Add one row to a log. One write per line in append mode, so rows from parallel roles don't interleave."""
    with path(project, name).open("a", encoding="utf-8") as log:
        log.write(json.dumps(row, ensure_ascii=ensure_ascii) + "\n")


def rows(project: Project, name: str) -> list[dict[str, Any]]:
    """Every row of a log, oldest first. A line that isn't JSON (a write cut short) is skipped."""
    try:
        lines = (project.state / name).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            found.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return found


@contextlib.contextmanager
def locked(project: Project, name: str, wait: bool = True) -> Iterator[bool]:
    """Hold the lock file ``name`` for the block. With ``wait`` off, a lock someone else holds isn't
    waited for: the block runs with False and must do nothing. With ``wait`` on, a lock that can't be
    taken raises, so nothing runs unserialized."""
    with path(project, name).open("w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            if wait:
                raise
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
