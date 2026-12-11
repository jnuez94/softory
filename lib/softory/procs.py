"""Stopping what softory started: a harness, an attended window's shell, the owner's verify command.

Each runs in its own process group, and each can leave children that ignore SIGTERM. ``stop_group``
is the one way to end a group: softory hands a role's claims on, or lets go of a checkout and a lock,
only once nothing in the group can still write.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time


def group_alive(group: int) -> bool:
    """Whether any process is left in the group. One softory may not signal still counts as there."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stop_group(group: int, grace: float, leader: subprocess.Popen | None = None) -> bool:
    """SIGTERM the group, wait up to ``grace`` seconds for it to empty, then SIGKILL and wait again.

    ``leader`` is the group's first process when softory started it: it is reaped here, since a child
    nobody has waited for still counts as alive. False means something outlived SIGKILL, or softory
    may not signal the group.
    """
    def alive() -> bool:
        if leader is not None:
            leader.poll()
        return group_alive(group)

    for sign in (signal.SIGTERM, signal.SIGKILL):
        if not alive():
            return True
        try:
            os.killpg(group, sign)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        ends = time.monotonic() + grace
        while alive() and time.monotonic() < ends:
            time.sleep(0.05)
    return not alive()
