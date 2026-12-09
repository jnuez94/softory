"""For schedulers and the owner: should a role run now, and which roles have gone quiet?

Neither starts a session or a model, so the runner can call them every tick
for free.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from . import charter as charters
from . import clutter, flow, design, feasibility, feedback, grants, holds, verify
from .coordination import Coordination
from .project import Project
from .runstate import all_runs, allowed_tasks, is_paused
from .gate import spec_for as gate_spec
from .work import Board, actor_of, queue


def _claimable(board: Board, task_id: str) -> bool:
    """Whether the tracker would take a claim: no active ``blocks`` dependency is unfinished."""
    return not any(dep.get("dependency_type") == "blocks" and dep.get("status", "active") == "active"
                   and board.by_id.get(dep["depends_on_task_id"], {}).get("status") != "done"
                   for dep in board.show(task_id).get("dependencies") or [])


def _dependencies_done(board: Board, task_id: str) -> list[str]:
    """When each ``blocks`` dependency of the unit stopped blocking it: when a finished one last changed
    (its finish, or later), and when a link was resolved by hand. Resolving a link stamps neither task, so
    that time is read from the tracker's audit log."""
    found = []
    for dep in board.show(task_id).get("dependencies") or []:
        if dep.get("dependency_type") != "blocks":
            continue
        other = dep["depends_on_task_id"]
        if dep.get("status", "active") != "active":
            rows = board.coord.call("audit", "list", "--object-type", "dependency", "--action", "resolve",
                                    "--object-id", f"{task_id}:{other}:blocks")
            found += [str(r.get("created_at") or "") for r in (rows.get("data") or []) if rows.get("ok")]
        elif board.by_id.get(other, {}).get("status") == "done":
            found.append(str(board.by_id[other].get("updated_at") or ""))
    return found


def pending(project: Project, coord: Coordination, agent: str | None, since: str | None = None,
            retry_hours: float = 4.0, from_own_run: bool = False) -> dict[str, Any]:
    """Whether a role has anything to do.

    ``from_own_run`` is for ``softory pending`` run by the role itself: its own session doesn't count as
    another run. The runner leaves it off, so a live session always stops a second harness.

    Work counts when it changed after the role's last finished session
    started; messages that need the role and units ready to close always count, and other unread
    messages once ``retry_hours`` pass without a run. So that
    a crashed or cut-short run can't strand work, any waiting work counts
    again once ``retry_hours`` pass without a run (0 turns that off). A role
    that is already running (a session seen in the last 30 minutes) is not
    started again.
    """
    agent = actor_of(agent)
    sessions = coord.run("session", "list", "--agent", agent, "--order-by", "started_at:desc", "--limit", "20")
    now = datetime.now(timezone.utc)
    # A run that checks its own queue isn't another run: leave out the session it is working in.
    # That is the session the command runs in: exported, or remembered for the role when a fresh shell lost it.
    own = (getattr(coord, "session", None) or os.environ.get("COORDINATION_SESSION")) if from_own_run else None
    running = [s for s in _live(sessions, now) if s != own]
    last_start = max((s["started_at"] for s in sessions if s.get("status") != "active"), default=None)
    since = last_start if since is None else since
    board = Board(project, coord)
    touched = {t["id"]: max([t["updated_at"], *(r["created_at"] for r in board.reviews.get(t["id"], []))])
               for t in board.tasks}
    charter = charters.load(project)
    for task_id, passed in feasibility.released(board, charter).items():  # a pass releases held work: that's news
        touched[task_id] = max(touched.get(task_id, ""), passed)
    designed = board.design.released
    for task_id, done in designed.items():  # so does a finished design
        touched[task_id] = max(touched.get(task_id, ""), done)
    for task_id in designed:
        # A blocked unit becomes claimable when its last dependency finishes, which changes nothing on the
        # unit itself: the dependency's own finish is the news, whichever of the two came last.
        if board.by_id[task_id]["status"] == "blocked":
            touched[task_id] = max([touched.get(task_id, ""), *_dependencies_done(board, task_id)])
    for task_id, dropped in board.design.target_due_since.items():  # news for the designer
        touched[task_id] = max(touched.get(task_id, ""), dropped)
    freed_at = holds.released(project, coord)
    for task_id, freed in freed_at.items():  # and the owner's answer
        if task_id in touched:
            touched[task_id] = max(touched[task_id], freed)

    # Records are stamped to the second, so a change in the very second the role last started can't be told
    # from one just before it. It counts as new: an extra look costs less than work nobody is woken for.
    def changed(ids: list[str]) -> list[str]:
        return [i for i in ids if (since is None or touched.get(i, "") >= since) and i not in capped]

    work = queue(project, coord, agent, board)
    caps = charter["task_caps"]
    rounds = review_rounds(board, int(caps.get("free_evidence_rounds", 1)))
    capped = {i for i, n in rounds.items() if n >= int(caps["review_rounds"])}
    waits = feasibility.held(board, charter)  # todo tasks whose story hasn't passed its feasibility check
    designs = board.design.waits_of(agent)  # a designer isn't held by a target that is theirs to give
    waits |= set(designs)  # and UI build work whose design isn't done
    reasons = []
    hold = is_paused(project, agent)
    # The owner let this role work on a few tasks while the pause holds. Scope every list before anything
    # decides whether to run, so messages and other work wait for the full resume without hiding the retry.
    scope = allowed_tasks(project, agent) if hold else set()
    in_scope = (lambda ids: [i for i in ids if i in scope]) if scope else (lambda ids: ids)
    if not scope:
        wanted, rest = unread_messages(coord, agent, board, work, design_waits=set(designs))
        direct = [m for m in rest if m.get("recipient") == agent] if own else []  # only for a session that is open
        if wanted:
            reasons.append({"why": "messages that need you", "count": len(wanted)})
        elif direct:
            # An open session reads its own mail for free; a scheduler asking for the role still starts nobody. Untagged handoffs to Quinn sat 90 minutes in Tablet
            # because only tagged messages counted, a rule made for runs that cost a cold start.
            reasons.append({"why": "unread messages to you", "count": len(direct)})
        elif rest and retry_hours > 0 and min(m.get("created_at") or "" for m in rest) <= (
                now - timedelta(hours=retry_hours)).isoformat(timespec="seconds") and (
                last_start is None or now - parse_time(last_start) >= timedelta(hours=retry_hours)):
            reasons.append({"why": "unread messages waiting", "hours": retry_hours, "count": len(rest)})
    if in_scope([t["id"] for t in work["ready_to_close"]]):
        reasons.append({"why": "ready to close", "ids": in_scope([t["id"] for t in work["ready_to_close"]])})
    sent_back = [t["id"] for t in board.tasks if t["status"] == "review" and agent in (t.get("assignees") or [])
                 and board.open_requests(t["id"])]
    tests = {t["id"]: verify.tests_state(project, charter, board.show(t["id"]), board.gates)
             for t in board.tasks if t["status"] == "review"} if charter["verify"]["command"] else {}
    # A reviewer waits until softory saw the tests pass; the builder is woken to run or fix them instead.
    untested = [t["id"] for t in board.tasks if t["status"] == "review" and agent in (t.get("assignees") or [])
                and tests.get(t["id"]) in ("not run", "failed", "setup failed") and t["id"] not in sent_back]
    # A ui unit that reached review without its reference check goes back to its builder, not to reviewers.
    unreferenced = board.awaiting_reference
    no_reference = [i for i in sorted(unreferenced) if agent in (board.by_id[i].get("assignees") or [])
                    and i not in sent_back]
    reviews = [t["id"] for t in work["reviews_waiting"] if tests.get(t["id"], "n/a") in ("passed", "n/a")
               and t["id"] not in unreferenced]
    batching = _batch_hold(charter, reviews, touched, now)
    on_hold = board.held  # waiting on the owner: nothing for the role to do yet
    sent_back = [i for i in sent_back if i not in on_hold]
    untested = [i for i in untested if i not in on_hold]
    no_reference = [i for i in no_reference if i not in on_hold]
    waiting = {why: in_scope(ids) for why, ids in {
        "changes requested": sent_back,
        "tests not passed at the commit (run softory verify, fix if it fails)": untested,
        "ui unit in review without its reference check (add one; reviewers wait for it)": no_reference,
        "reviews waiting": [] if batching else reviews,
        "ui work waiting for your design target (softory report <ID> <file> --type design)":
            [i for i in board.design.targets_due(agent) if i not in on_hold],
        "claimed work changed": work["claimed"],
        "assigned work changed": [t["id"] for t in work["assigned"] if t["status"] != "blocked"
                                  and t["id"] not in waits],
        # The tracker leaves a unit blocked after its dependencies finish, and takes a claim from there. Once
        # the design it waited for is in, nothing else would tell its builder.
        "blocked ui work you can claim now: its design is in and its dependencies are done":
            [i for i in sorted(designed) if board.by_id[i]["status"] == "blocked" and i not in waits
             and i not in on_hold and agent in (board.by_id[i].get("assignees") or []) and _claimable(board, i)],
    }.items()}
    for why, ids in waiting.items():
        if changed(ids):
            reasons.append({"why": why, "ids": changed(ids)})
    # A hold keeps the tracker's status, so a blocked unit freed by the owner fits no list above: wake its builder.
    # Until the unit changes after its release, a run that missed it retries it like other waiting work.
    # A unit at its review cap still waits for the owner, released or not.
    unhandled = in_scope([i for i, at in sorted(freed_at.items()) if i in board.by_id and i not in on_hold
                          and i not in capped
                          and board.by_id[i]["status"] != "done" and agent in (board.by_id[i].get("assignees") or [])
                          and str(board.by_id[i].get("updated_at") or "") <= at])
    freed = [i for i in unhandled if since is None or freed_at[i] >= since]
    if freed:
        reasons.append({"why": "held work released: the owner answered", "ids": freed})
    everything = [i for ids in waiting.values() for i in ids if i not in capped] + unhandled
    stale = last_start is None or now - parse_time(last_start) >= timedelta(hours=retry_hours)
    if not reasons and everything and retry_hours > 0 and stale:
        reasons.append({"why": f"work waiting and no run in {retry_hours:g} hours", "ids": everything[:20]})
    if from_own_run and agent == feasibility.CHECKER:
        checks = in_scope(feasibility.due(board, charter))
        if checks:  # the runner won't start a check beside a live Quinn session, so that session runs them
            reasons.append({"why": "feasibility checks due: softory run-check <story> for each", "ids": checks})
    simplify = charter.get("simplify") or {}
    if agent == simplify.get("role") and not scope:
        sweep = _sweep_due(project, simplify, now, coord)
        if sweep:
            reasons.append(sweep)
    if scope:
        hold = None
    # A pause stops the runner from starting the role. In attended mode the owner opens the sessions, and one
    # checking on itself is told about its work: in Tablet every check-in stopped on exit 3 for an hour.
    runner_only = bool(hold) and from_own_run and charter["run"].get("mode") == "attended"
    ready = bool(reasons) and not running and (not hold or runner_only)
    state = "work" if ready else "running" if running and reasons else "paused" if hold and reasons else "idle"
    result = {"agent": agent, "pending": ready, "state": state, "since": since,
              "running": running, "reasons": reasons}
    if hold:
        result["paused"] = hold
        if runner_only:
            result["paused_for"] = "runner starts only; this session may work"
    if scope:
        result["scoped_to"] = sorted(scope)
    if batching:
        result["batching"] = batching
    held = sorted(capped & {i for ids in waiting.values() for i in ids})
    if held:
        result["capped"] = held
    return result


def _sweep_due(project: Project, simplify: dict[str, Any], now: datetime,
               coord: Coordination | None = None) -> dict[str, Any] | None:
    """Sage's check-in: once per ``checkin_hours`` after the last one (the last ``softory flow --record``, not
    Sage's last session, so process reviews never put it off), when the team ran, filed feedback, or left new
    clutter since. An idle team costs nothing."""
    last = flow.last_snapshot(project)
    checked = last.get("at") if last else None
    if checked and now - parse_time(checked) < timedelta(hours=float(simplify.get("checkin_hours", 24))):
        return None
    role = simplify.get("role")
    ran = [r for r in all_runs(project) if r.get("role") != role and r.get("started")
           and (checked is None or parse_time(str(r["started"])) > parse_time(checked))]
    notes = [e for e in feedback.entries(project)
             if checked is None or (e.get("at") and parse_time(e["at"]) > parse_time(checked))]
    found = clutter.report(project)
    fresh = not found["clean"] and not (last and last.get("clutter_key") == found["key"])  # seen already
    # Sessions the owner opened log no runs, so a team working only in them still counts as having worked.
    live = [] if ran or coord is None else [
        s for s in coord.run("session", "list", "--status", "active", "--limit", "50")
        if s.get("agent_id") not in (role, project.owner_id) and s.get("agent_id") in project.role_ids()
        and (checked is None or parse_time(str(s.get("last_seen_at") or s["started_at"])) > parse_time(checked))]
    if not fresh and not notes and not ran and not live:
        return None
    seen = [f"{len(ran)} team run(s)" if ran else f"{len(live)} open session(s)" if live else "", f"{len(notes)} feedback note(s)" if notes else "",
            ", ".join(f"{n} {kind}" for kind, n in found["counts"].items() if n) if fresh else ""]
    return {"why": f"process check-in ({'; '.join(p for p in seen if p)} since the last): run softory flow "
                   f"--record, softory clutter and softory feedback --list, then simplify",
            "runs": len(ran), "clutter": found["counts"], "feedback": len(notes)}


#: Message tags that ask the recipient for something. Anything else is news, read on the role's next run.
ACTION_TAGS = {"request", "question", "ruling", "answer", "blocker", "urgent"}


def unread_messages(coord: Any, agent: str, board: Any, work: dict[str, Any], page: int = 100,
                    design_waits: set[str] | frozenset[str] = frozenset()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The role's unread messages, split as ``split_messages`` does. Pages run oldest first, so a page of
    FYIs can't hide a later owner message: read on until one needs the role or the inbox runs out."""
    wanted: list[dict[str, Any]] = []
    rest: list[dict[str, Any]] = []
    offset = 0
    while not wanted:
        inbox = coord.run("inbox", "list", "--agent", agent, "--limit", str(page), "--offset", str(offset))
        messages = inbox.get("messages", []) if isinstance(inbox, dict) else inbox
        need, other = split_messages(messages, agent, board, work, design_waits)
        wanted += need
        rest += other
        if len(messages) < page:
            break
        offset += page
    return wanted, rest


#: How softory names the review requests a handoff sends (``lifecycle.request_reviews``).
REVIEW_REQUEST = "SOFTORY-REVIEW-"


def split_messages(unread: list[dict[str, Any]], agent: str, board: Board, work: dict[str, Any],
                   design_waits: set[str] | frozenset[str] = frozenset()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(messages that need the role, the rest). A message needs the role when the owner sent it, it carries an
    action tag, or it names a unit the role builds, holds, reviewed, or owes a review or a close on.
    Acknowledgements and news wake nobody: each woke a paid run in Tablet, and replies woke the sender back.
    A message about a held unit wakes the role only when the owner sent it; otherwise it counts for neither
    list, so it can't start a run, even on the retry, while the unit waits for the owner. The same goes for a
    ui unit in review without its reference check, except for its builder, who owes the check.
    A handoff's own review request counts for neither list either: reviews wake a reviewer through the review
    queue, which waits for the tests and the charter's batch. A task the queue doesn't list (one from before
    softory's units) has only the request, so there it counts like any tagged message.
    ``design_waits`` are the ui units still waiting for design: a plain note on one counts for neither list, as
    for a held unit, so it can't start its builder. A message from the owner, one with an action tag, and any
    message to the designer whose target the unit waits for count as usual.
    """
    on_hold = getattr(board, "held", {})
    mine = {t["id"] for t in board.tasks if agent in (t.get("assignees") or []) or t.get("claimed_by") == agent}
    mine |= {task_id for task_id, rows in board.reviews.items()
             if any((r.get("reviewer_id") or r.get("reviewer")) == agent for r in rows)}
    mine |= {row["id"] for key in ("reviews_waiting", "ready_to_close") for row in work.get(key) or []}
    owner = board.project.owner_id
    wanted, rest = [], []
    for message in unread:
        from_owner = message.get("sender_id") == owner
        if message.get("task_id") in on_hold and not from_owner:
            continue
        if (message.get("task_id") in getattr(board, "awaiting_reference", set()) and not from_owner
                and agent not in (board.by_id[message["task_id"]].get("assignees") or [])):
            continue  # reviewers wait for the reference check, so "ready for review" can't wake them yet
        if str(message.get("id") or "").startswith(REVIEW_REQUEST) and _queued_for_review(board, message):
            continue  # a handoff's request: the unit's place in the review queue wakes the reviewer, once the
            # tests pass and the batch is ready, and the message tells them where to look when they start
        tags = {t.strip().lower() for t in str(message.get("tags") or "").split(",") if t.strip()}
        if (message.get("task_id") in design_waits and not from_owner and not tags & ACTION_TAGS
                and agent not in design.designers(board.gates, message["task_id"])):
            continue  # a plain note on work that waits for design: no run can use it yet, now or on the retry
        needed = from_owner or tags & ACTION_TAGS or message.get("task_id") in mine
        (wanted if needed else rest).append(message)
    return wanted, rest


def _queued_for_review(board: Board, message: dict[str, Any]) -> bool:
    """Whether the review queue lists the message's task, so the queue and not the message wakes its reviewer."""
    summary = getattr(board, "by_id", {}).get(message.get("task_id"))
    return bool(summary) and gate_spec(summary, board.gates)[0] is not None


def _live(sessions: list[dict[str, Any]], now: datetime) -> list[str]:
    """Sessions active and seen in the last 30 minutes."""
    return [s["id"] for s in sessions if s.get("status") == "active"
            and now - parse_time(s["last_seen_at"]) < timedelta(minutes=30)]


def active_sessions(coord: Coordination, agent: str) -> list[str]:
    """The role's live sessions, however they were started (the runner, an app, a terminal)."""
    sessions = coord.run("session", "list", "--agent", agent, "--status", "active", "--limit", "20")
    return _live(sessions, datetime.now(timezone.utc))


def _batch_hold(charter: dict[str, Any], reviews: list[str], touched: dict[str, str],
                now: datetime) -> dict[str, Any] | None:
    """Why waiting reviews are held for a fuller batch, or None when a reviewer should wake now."""
    rule = charter.get("review_batch") or {}
    least, wait = int(rule.get("min") or 1), float(rule.get("max_wait_minutes") or 0)
    if not reviews or len(reviews) >= least:
        return None
    oldest = min(parse_time(touched[i]) for i in reviews if touched.get(i)) if any(touched.get(i) for i in reviews) else now
    waited = (now - oldest).total_seconds() / 60
    if waited >= wait:
        return None
    return {"ids": reviews, "until": f"{least} reviews or {wait:g} min ({waited:.0f} so far)"}


def review_rounds(board: Board, free_evidence_rounds: int = 1) -> dict[str, int]:
    """How many reviews asked for changes on each unit: one past the charter's cap waits for the owner.

    A review record's verdicts are its output, so records never count. A request whose every item is
    labelled ``evidence:`` (the work is right, the proof is missing) is free, up to
    ``free_evidence_rounds`` per unit, so a missing screenshot doesn't send a task to the owner.
    """
    accepting = set(board.gates["accepting_decisions"])
    counts = {}
    for task_id, rows in board.reviews.items():
        task = board.by_id.get(task_id)
        if task is not None and gate_spec(task, board.gates)[1].get("record"):
            continue
        asked = [r for r in rows if r.get("decision") not in accepting]
        free = min(free_evidence_rounds, sum(1 for r in asked if evidence_only(r)))
        if len(asked) - free:
            counts[task_id] = len(asked) - free
    return counts


def evidence_only(review: dict[str, Any]) -> bool:
    """True when every requested change is labelled ``evidence:``."""
    items = [i.strip(" -*\t") for i in re.split(r"[\n;]+", str(review.get("required_changes") or "")) if i.strip(" -*\t")]
    return bool(items) and all(i.lower().startswith("evidence:") for i in items)


def silent(project: Project, coord: Coordination, hours: float = 12.0) -> dict[str, Any]:
    """Roles with work waiting and no session seen for ``hours`` (or ever). The digest reports them."""
    board = Board(project, coord)
    now = datetime.now(timezone.utc)
    roster = project.roster()
    agents = [role["id"] for role in roster["roles"]]
    agents += [g["agent"] for g in project.stand_ins() if grants.is_active(g) and g["agent"] not in agents]
    quiet = []
    for agent in dict.fromkeys(agents):
        work = queue(project, coord, agent, board)
        waiting = {
            "ready_to_close": len(work["ready_to_close"]),
            "reviews_waiting": len(work["reviews_waiting"]),
            "claimed": len(work["claimed"]),
            "assigned": len([t for t in work["assigned"] if t["status"] != "blocked"]),
        }
        if not any(waiting.values()):
            continue
        seen = last_seen(coord, agent)
        if seen is not None and now - parse_time(seen) < timedelta(hours=hours):
            continue
        quiet.append({"agent": agent, "last_seen": seen,
                      "hours_silent": None if seen is None else round((now - parse_time(seen)).total_seconds() / 3600, 1),
                      "waiting": {k: v for k, v in waiting.items() if v}})
    return {"hours": hours, "silent": quiet}


def last_seen(coord: Coordination, agent: str) -> str | None:
    """When the agent's most recent session was last seen or ended."""
    sessions = coord.run("session", "list", "--agent", agent, "--order-by", "last_seen_at:desc", "--limit", "5")
    stamps = [s.get(key) for s in sessions for key in ("last_seen_at", "ended_at") if s.get(key)]
    return max(stamps, default=None)


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
