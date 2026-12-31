"""Command-line entry point: ``softory <command>``."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, calls, charter, clutter, decide, external, flow, feedback, lifecycle, messages, ops, owner, prose, records, sessions, team, unattended, watch, work, workspace, worktree
from .coordination import Coordination
from .errors import SoftoryError
from .project import Project
from .units import FINDING_TYPES, FOUND_STAGES, LANES, split_list


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="softory", description="Softory software factory")
    parser.add_argument("--version", action="version", version=f"softory {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("install", help="Install softory into a git project (run from a softory checkout)")
    p.add_argument("--target", default=".", help="Project root (default: current directory)")
    p.add_argument("--owner-name", help="Display name for the human owner (agent ID 'owner')")
    p.add_argument("--scaffold-src", help="Local scaffold checkout at the pinned commit (default: clone it)")
    p.add_argument("--tracker-src", help="Local tracker checkout at the pinned commit (default: clone it)")
    p.add_argument("--allow-unpinned", action="store_true", help="Accept local checkouts not at the pinned commits")

    p = sub.add_parser("start", help="Start a session for a role; use with eval")
    p.add_argument("role")
    p.add_argument("--harness", help="claude, codex, ... (default: the role's recommendation)")
    p.add_argument("--model", default="", help="Model name to record on the session")

    p = sub.add_parser("new", help="Create an epic, story, task, bug, review, or release")
    p.add_argument("unit", choices=["epic", "story", "task", "bug", "review", "release"])
    p.add_argument("--title", required=True)
    p.add_argument("--parent", help="EPIC-n for a story, STORY-n for a task, either for a bug")
    p.add_argument("--from", dest="from", metavar="ID",
                   help="File a follow-up from this task: inherits its story and lane, and links back to it")
    p.add_argument("--blocks-source", action="store_true",
                   help="With --from: the source can't close until this follow-up does (default: it can)")
    p.add_argument("--for", dest="for", metavar="IDS", help="A review's reviewed tasks, comma-separated")
    p.add_argument("--lane", choices=LANES, help="Required for a task or bug")
    p.add_argument("--tags", help="Extra review tags: arch, ui, security, auth, data, deps")
    p.add_argument("--assignee", help="Default: from gates.json by unit and lane")
    p.add_argument("--priority", type=int, choices=[1, 2, 3, 4, 5])
    p.add_argument("--description", help="Default: the unit's template")
    p.add_argument("--description-file", help="Read the description from a file")
    p.add_argument("--acceptance", help="Acceptance criteria")
    p.add_argument("--type", choices=FINDING_TYPES, help="A bug's kind: functional, or visual (renders wrong)")
    p.add_argument("--found-at", choices=FOUND_STAGES, help="Where a bug was found (default with --from: review)")
    p.add_argument("--design", action="store_true", help="With a story: also file its design task for Darwin, so "
                   "UX work can start before the breakdown")
    p.add_argument("--commit", help="With a release: the base commit it ships (default: the base branch's head)")
    p.add_argument("--actor", help="Acting role (default: $SOFTORY_ROLE)")

    p = sub.add_parser("tree", help="Show the epic > story > task hierarchy")
    p.add_argument("id", nargs="?")
    p.add_argument("--all", action="store_true", help="Also list tasks without a unit")

    sub.add_parser("triage", help="Finished work left open, work closed outside softory, and stale sessions")

    p = sub.add_parser("feedback", help="Tell softory's maintainers what got in your way; --list shows the notes")
    p.add_argument("note", nargs="?", help="What happened, and what you expected")
    p.add_argument("--kind", choices=feedback.KINDS, default="friction")
    p.add_argument("--task", help="The unit you were working on")
    p.add_argument("--actor", help="Your role (default: $SOFTORY_ROLE)")
    p.add_argument("--list", action="store_true", help="Show every note recorded in this project")
    sub.add_parser("coord", help="Run the coordination CLI from the main checkout; arguments pass through")

    p = sub.add_parser("link", help="Give a git worktree softory's files, as hidden symlinks")
    p.add_argument("path", nargs="?", default=".", help="A path inside the worktree (default: current directory)")
    p.add_argument("--share", action="append", help="Also link this untracked path, e.g. .web/node_modules (repeatable)")

    p = sub.add_parser("end", help="End your coordination session")
    p.add_argument("--session", help="Default: $COORDINATION_SESSION, then the session softory start opened for --actor")
    p.add_argument("--actor", help="Default: $SOFTORY_ROLE")

    p = sub.add_parser("worktree", help="Create a git worktree with softory linked in")
    wt = p.add_subparsers(dest="worktree_command", required=True)
    p = wt.add_parser("add")
    p.add_argument("path")
    p.add_argument("-b", "--branch", help="Create this branch for it")
    p.add_argument("start", nargs="?", help="Commit or branch to start from (default: HEAD)")
    p.add_argument("--share", action="append", help="Also link this untracked path, e.g. .web/node_modules (repeatable)")

    p = sub.add_parser("workspace", help="Your reusable checkout of a commit for reviews, dependencies linked")
    p.add_argument("role")
    p.add_argument("commit", nargs="?", help="Default: HEAD")

    p = sub.add_parser("gc", help="Remove unused workspaces, old logs, and verify trees a crashed run left")
    p.add_argument("--days", type=float, default=14.0, help="Older than this many days (default 14)")
    p.add_argument("--dry-run", action="store_true", help="Only list what would go")

    p = sub.add_parser("clutter", help="List untracked files, archives, extra worktrees, and merged or idle branches")
    p.add_argument("--idle-days", type=float, help="A branch with no commit for this long is idle (charter default 14)")

    p = sub.add_parser("flow", help="Time to delivery, runs, minutes, and tokens per unit, idle runs, and disk, against the last snapshot")
    p.add_argument("--days", type=float, default=7.0, help="Window in days (default 7)")
    p.add_argument("--record", action="store_true", help="Keep this as the snapshot the next report compares with")

    p = sub.add_parser("standin", help="Let an existing agent act for a softory role (owner only, at a terminal)")
    standin = p.add_subparsers(dest="standin_command", required=True)
    standin.add_parser("list")
    p = standin.add_parser("add")
    p.add_argument("agent")
    p.add_argument("--for", dest="roles", required=True, help="Comma-separated role IDs, e.g. jade,gold")
    p.add_argument("--task", dest="tasks", help="Only on these tasks, comma-separated (default: everywhere)")
    p.add_argument("--until", help="Last day it applies, YYYY-MM-DD (default: no end)")
    p = standin.add_parser("remove")
    p.add_argument("agent")
    p.add_argument("--for", dest="roles", help="Only these roles, comma-separated (default: all of them)")

    p = sub.add_parser("propose", help="Ask the owner for a stand-in or a waiver; nothing changes until they approve")
    propose = p.add_subparsers(dest="propose_command", required=True)
    p = propose.add_parser("standin")
    p.add_argument("agent")
    p.add_argument("--for", dest="roles", required=True, help="Comma-separated role IDs")
    p.add_argument("--task", dest="tasks", help="Only on these tasks, comma-separated")
    p.add_argument("--until", help="Last day it applies, YYYY-MM-DD")
    p.add_argument("--why", required=True, help="What the owner should know before approving")
    p.add_argument("--actor", help="Who proposes (default: $SOFTORY_ROLE)")
    p = propose.add_parser("waiver")
    p.add_argument("id", help="The task")
    p.add_argument("--check", required=True, help="The gate check to waive, e.g. review:tag:security")
    p.add_argument("--why", required=True, help="Why it should close without that check")
    p.add_argument("--actor", help="Who proposes (default: $SOFTORY_ROLE)")

    p = sub.add_parser("proposals", help="List proposals waiting for the owner")
    p.add_argument("--all", action="store_true", help="Include approved and rejected ones")

    p = sub.add_parser("approve", help="Apply proposals (owner only, at a terminal)")
    p.add_argument("proposal", help="PROP-n, or several comma-separated")
    p.add_argument("--reject", action="store_true", help="Reject them instead")

    p = sub.add_parser("ruling", help="Record a decision the owner made, under the owner's name, marked recorded by you")
    p.add_argument("--title", required=True)
    p.add_argument("--decision", required=True, help="What the owner decided")
    p.add_argument("--where", required=True, help="Where the owner said it: a thread, message, or date")
    p.add_argument("--context", help="Background")
    p.add_argument("--review", metavar="ID", help="Also record it as the owner's accepted review of this unit")
    p.add_argument("--escalation", metavar="ESC", help="Also close this open escalation with it")
    p.add_argument("--actor", help="Who records it (default: $SOFTORY_ROLE)")

    p = sub.add_parser("drop", help="Close a unit nobody will build, as won't do or superseded")
    p.add_argument("id")
    p.add_argument("--reason", required=True)
    p.add_argument("--superseded-by", metavar="ID", help="The unit that replaces it")
    p.add_argument("--withdrawn", action="store_true", help="A bug that turned out not to be a defect")
    p.add_argument("--actor", help="Who drops it (default: $SOFTORY_ROLE)")
    p.add_argument("--session", help="Default: $COORDINATION_SESSION, then the session softory start opened for --actor")

    p = sub.add_parser("stack", help="Group work built on top of other work, bottom first, to close together")
    p.add_argument("ids", nargs="+", metavar="ID")
    p.add_argument("--actor", help="Default: $SOFTORY_ROLE")
    p.add_argument("--session", help="Default: $COORDINATION_SESSION, then the session softory start opened for --actor")

    p = sub.add_parser("handoff", help="Move your claimed unit to review once it has evidence and, for ui, its "
                                       "reference check")
    p.add_argument("id")
    p.add_argument("--note", default="")
    p.add_argument("--actor", help="Default: $SOFTORY_ROLE")
    p.add_argument("--session", help="Default: $COORDINATION_SESSION, then the session softory start opened for --actor")

    p = sub.add_parser("gate", help="Check whether a unit may move to done")
    p.add_argument("id")
    p.add_argument("--actor", help="Who intends to close it (default: $SOFTORY_ROLE)")

    p = sub.add_parser("close", help="Run the gate and move the unit to done only if it passes")
    p.add_argument("id", nargs="?", help="Leave out with --ready")
    p.add_argument("--ready", action="store_true", help="Close every unit you may close that passes its gate now")
    p.add_argument("--stack", action="store_true", help="Close the unit's whole stack together, or none of it")
    p.add_argument("--actor", help="Who is closing it (default: $SOFTORY_ROLE)")
    p.add_argument("--session", help="Default: $COORDINATION_SESSION, then the session softory start opened for --actor")

    p = sub.add_parser("ship", help="Check the base, merge finished units on green, and deploy to auto targets "
                                    "(the runner starts it)")
    p.add_argument("--dry-run", action="store_true", help="Only list the units waiting to merge")

    p = sub.add_parser("push", help="Push your branch to the remote; never the base branch")
    p.add_argument("branch", nargs="?", help="Default: the branch you are on")
    p.add_argument("--remote", help="Default: the charter's merge.push, else origin")

    p = sub.add_parser("deploy", help="Deploy a tested commit to one of the charter's targets, then smoke-test it")
    p.add_argument("target")
    p.add_argument("--release", help="The release unit it deploys; required for production")
    p.add_argument("--commit", help="Default: the release's commit, else the base branch's head")

    p = sub.add_parser("reviewers", help="Who must review a unit, and where each review stands")
    p.add_argument("id")

    p = sub.add_parser("queue", help="Your claimed work, what you may close now, waiting reviews, and assigned work")
    p.add_argument("--agent", help="Default: $SOFTORY_ROLE")

    p = sub.add_parser("pending", help="Exit 0 if a role has work waiting, 3 if not; for schedulers, starts nothing")
    p.add_argument("agent", nargs="?", help="Default: $SOFTORY_ROLE")
    p.add_argument("--since", help="Count work changed after this time (default: the role's last finished session)")
    p.add_argument("--retry-hours", type=float, default=4.0,
                   help="Count any waiting work once this long passes without a run (default 4; 0 turns it off)")

    p = sub.add_parser("silent", help="Exit 0 if a role has work waiting and no session for --hours; 3 if none")
    p.add_argument("--hours", type=float, default=12.0)

    p = sub.add_parser("inbox", help="Your unread messages, and the number to mark them read with")
    p.add_argument("--agent", help="Default: $SOFTORY_ROLE")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--mark-read", type=int, metavar="N", help="Mark read through N, the read_through of a listing")

    p = sub.add_parser("message", help="Show one message by its ID")
    p.add_argument("id")
    sub.add_parser("all", help="Run a coordination list command and follow every page, e.g. softory all task list")

    sub.add_parser("roles", help="List the roles and their recommended harnesses")
    sub.add_parser("doctor", help="Check the installation, registration, and that nothing leaks into git")
    sub.add_parser("attach", help="Watch attended runs: attach to their tmux session, or say where they open")
    sub.add_parser("tracker", help="Run the tracker web console; options after it go to the console (--port, --open)")
    sub.add_parser("sync", help="Rewrite the instruction files (after AGENTS.md changes)")

    p = sub.add_parser("skills", help="List or add recommended open-source skills")
    skills = p.add_subparsers(dest="skills_command", required=True)
    skills.add_parser("list")
    p = skills.add_parser("add")
    p.add_argument("names", nargs="*")
    p.add_argument("--recommended", action="store_true", help="Add every recommended skill")

    unattended.add_parsers(sub)
    records.add_parsers(sub)

    p = sub.add_parser("uninstall", help="Remove softory (keeps .coordination unless --purge)")
    p.add_argument("--purge", action="store_true", help="Also delete the coordination database")
    _actor_everywhere(parser)
    return parser


def _actor_everywhere(parser: argparse.ArgumentParser) -> None:
    """Let every command take ``--actor``. The operating loop tells harnesses that run each command in a fresh
    shell to pass ``--actor <role>`` to softory, and Tablet's Codex runs stopped when queue, inbox, pending
    and charter show refused it. Where a command has no option of its own, it names the role as
    $SOFTORY_ROLE does."""
    for action in parser._actions:  # noqa: SLF001 - argparse keeps subcommands only here
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            for name, command in action.choices.items():
                if name != "install" and "--actor" not in command._option_string_actions:  # noqa: SLF001
                    command.add_argument("--actor", dest="role_flag", help="Acting role (default: $SOFTORY_ROLE)")
                _actor_everywhere(command)


def _names(parser: argparse.ArgumentParser, prefix: str = "") -> list[str]:
    """Every command as the call log names it, e.g. ``queue`` and ``standin add``."""
    found: list[str] = []
    for action in parser._actions:  # noqa: SLF001 - argparse keeps subcommands only here
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            for name, command in action.choices.items():
                found += _names(command, f"{prefix}{name} ") or [prefix + name]
    return found


def main(argv: list[str] | None = None) -> int:
    """Run the command, then note the call in the project's call log (see ``calls``)."""
    argv = sys.argv[1:] if argv is None else argv
    called: dict[str, object] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": __version__}
    try:
        called["exit"] = _run(argv, called)
        return int(called["exit"])  # type: ignore[call-overload]
    except BaseException:
        called["exit"] = 1  # what Python exits with; the error itself goes on to the caller
        raise
    finally:
        _note(called)


#: Not counted: both run where the project softory would log to isn't there (yet, or any more).
UNCOUNTED = ("install", "uninstall")


def _note(called: dict[str, object]) -> None:
    if called.get("command") and called["command"] not in UNCOUNTED:
        calls.note({"role": os.environ.get("SOFTORY_ROLE"), **called})


def _run(argv: list[str], called: dict[str, object]) -> int:
    if argv[:1] in (["tracker"], ["coord"], ["all"]) and not {"-h", "--help"} & set(argv[1:2]):
        # Everything after the command belongs to the program it runs, flags included.
        called["command"] = argv[0]
        try:
            if argv[0] == "all":
                project = Project.find()
                rows = messages.all_rows(Coordination(project.coordination_bin, project.root), argv[1:])
                print(ops.dumps(rows), end="")
                return 0
            if argv[0] == "coord":
                called["role"] = ops.named_role(argv[1:]) or os.environ.get("SOFTORY_ROLE")
                return ops.coord(Project.find(), argv[1:])
            # The console replaces this process, so the call is noted as it starts; a refusal is noted by main.
            def started() -> None:
                _note({**called, "exit": 0})
                called.clear()

            return ops.tracker(Project.find(), argv[1:], started=started)
        except SoftoryError as error:
            called["error"] = error.code
            print(json.dumps({"ok": False, "error": {"code": error.code, "message": error.message}}), file=sys.stderr)
            return 1
    args = build_parser().parse_args(argv)
    part = getattr(args, f"{args.command}_command", None)  # the second word of e.g. ``standin add``
    called["command"] = f"{args.command} {part}" if part else args.command
    # The role the command acts as, where it names one: the shell's role is only the default.
    named = (getattr(args, "actor", None) or (args.role if args.command in ("start", "run-role", "workspace") else None)
             or (args.agent if args.command in ("queue", "pending", "inbox") else None))
    if named:
        called["role"] = named
    if getattr(args, "role_flag", None):
        os.environ["SOFTORY_ROLE"] = args.role_flag
    try:
        if getattr(args, "description_file", None):  # the file is the description that is saved, so it is what is checked
            args.description = Path(args.description_file).read_text(encoding="utf-8")
        if args.command not in ("install", "escalate"):  # escalate names every problem with its text at once
            said = [v for k in prose.OPTIONS for v in [getattr(args, k[2:].replace("-", "_"), None)] if v]
            if said:
                prose.check([t for v in said for t in (v if isinstance(v, list) else [v])], Project.find().role_ids())
        code = _dispatch(args)
        # A named unit that may not close yet is a refusal too. ``close --ready`` with nothing to close is not.
        if code == 3 and args.command in ("gate", "close") and not getattr(args, "ready", False):
            called["error"] = "gate_failed"
        return code
    except SoftoryError as error:
        called["error"] = error.code
        print(json.dumps({"ok": False, "error": {"code": error.code, "message": error.message, "details": error.details}}, indent=2), file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "install":
        from .install import install

        source = Path(__file__).resolve().parents[2]
        result = install(source, Path(args.target), vars(args))
        print(ops.dumps(result), end="")
        return 0 if not result["git_status_changes"] else 2

    project = Project.find()
    coord = Coordination(project.coordination_bin, project.root, getattr(args, "session", None))
    if not coord.session and args.command not in ("start", "install"):
        # The harness's shell may have dropped the exports: use the session softory opened for the role.
        role = getattr(args, "actor", None) or os.environ.get("SOFTORY_ROLE")
        coord.session = sessions.recall(project, role, sessions.open_check(coord))
    if args.command == "usage" and args.commands:
        print(ops.dumps(calls.report(project, [name for name in _names(build_parser()) if name not in UNCOUNTED])), end="")
        return 0
    if args.command in unattended.COMMANDS:
        return unattended.dispatch(args, project, coord)
    if args.command in records.COMMANDS:
        return records.dispatch(args, project, coord)
    if args.command == "start":
        print(work.start(project, coord, args.role, args.harness, args.model), end="")
    elif args.command == "new":
        made = work.new_unit(project, coord, args.unit, vars(args).copy())
        # The ID goes last, so a caller that reads only the tail of the output still gets the right one.
        print(ops.dumps({**{k: v for k, v in made.items() if k != "id"}, "id": made["id"]}), end="")
    elif args.command == "tree":
        print(work.tree(project, coord, args.id, args.all), end="")
    elif args.command == "end":
        print(ops.dumps(work.end(project, coord, args.session)), end="")
    elif args.command == "feedback":
        result = {"notes": feedback.entries(project)} if args.list else feedback.add(
            project, args.note or "", args.kind, args.task, args.actor)
        print(ops.dumps(result), end="")
    elif args.command == "triage":
        print(ops.dumps(team.triage(project, coord)), end="")
    elif args.command == "link":
        result = worktree.link(project, Path(args.path).resolve(), args.share)
        print(ops.dumps(result), end="")
        return 0 if not result["git_status_changes"] else 2
    elif args.command == "worktree":
        result = worktree.add(project, Path(args.path).resolve(), args.branch, args.start, args.share)
        print(ops.dumps(result), end="")
        return 0 if not result["git_status_changes"] else 2
    elif args.command == "workspace":
        print(ops.dumps(workspace.workspace(project, args.role, args.commit)), end="")
    elif args.command == "gc":
        print(ops.dumps(workspace.gc(project, args.days, args.dry_run)), end="")
    elif args.command == "flow":
        print(ops.dumps(flow.report(project, coord, args.days, args.record)), end="")
    elif args.command == "clutter":
        found = clutter.report(project, args.idle_days)
        print(ops.dumps(found), end="")
        return 0 if found["clean"] else 2
    elif args.command == "standin":
        if args.standin_command == "list":
            print(ops.dumps(owner.stand_in_rows(project)), end="")
        elif args.standin_command == "add":
            result = owner.add_stand_in(project, coord, args.agent, split_list(args.roles), split_list(args.tasks), args.until)
            print(ops.dumps(result), end="")
        else:
            print(ops.dumps(owner.remove_stand_in(project, coord, args.agent, split_list(args.roles) or None)), end="")
    elif args.command == "propose":
        actor = work.actor_of(args.actor)
        if args.propose_command == "standin":
            change = {"agent": args.agent, "roles": split_list(args.roles), "tasks": split_list(args.tasks), "until": args.until}
        else:
            change = {"task": args.id, "check": args.check}
        print(ops.dumps(owner.propose(project, coord, args.propose_command, change, args.why, actor)), end="")
    elif args.command == "proposals":
        owner.lapse_finished(project, coord)
        print(ops.dumps(owner.proposals(project, args.all)), end="")
    elif args.command == "approve":
        print(ops.dumps(owner.approve(project, coord, split_list(args.proposal), args.reject)), end="")
    elif args.command == "ruling":
        actor = work.actor_of(args.actor)
        result = owner.ruling(project, coord, args.title, args.decision, args.where, args.context, actor,
                              args.review, args.escalation)
        print(ops.dumps(result), end="")
    elif args.command == "drop":
        result = lifecycle.drop(project, coord, args.id, args.reason, args.superseded_by, work.actor_of(args.actor),
                                args.withdrawn)
        print(ops.dumps(result), end="")
    elif args.command == "stack":
        print(ops.dumps(lifecycle.stack(project, coord, args.ids, work.actor_of(args.actor))), end="")
    elif args.command == "handoff":
        print(ops.dumps(lifecycle.handoff(project, coord, args.id, work.actor_of(args.actor), args.note)), end="")
    elif args.command == "gate":
        result = work.gate(project, coord, args.id, args.actor)
        print(ops.dumps(result), end="")
        return 0 if result["pass"] else 3
    elif args.command == "close":
        if args.ready == bool(args.id):
            raise SoftoryError("Name one unit, or pass --ready to close everything ready", "invalid_arguments")
        result = work.close_ready(project, coord, args.actor) if args.ready else work.close(
            project, coord, args.id, args.actor, args.stack)
        print(ops.dumps(result), end="")
        return 0 if result["closed"] else 3
    elif args.command == "ship":
        from .ship import ship  # noqa: PLC0415

        print(ops.dumps(ship(project, coord, charter.load(project), args.dry_run)), end="")
    elif args.command == "push":
        from . import perms  # noqa: PLC0415

        print(ops.dumps(perms.push(project, charter.load(project), args.branch, args.remote, Path.cwd())), end="")
    elif args.command == "deploy":
        from . import deploy  # noqa: PLC0415

        confirm = owner.confirm_at_terminal if args.target == deploy.PRODUCTION else None
        actor = project.owner_id if confirm else work.actor_of(None)
        result = deploy.run(project, coord, charter.load(project), args.target, actor, args.commit, args.release,
                            confirm)
        print(ops.dumps(result), end="")
        return 0 if result["passed"] else 3
    elif args.command == "reviewers":
        print(ops.dumps(work.reviewers(project, coord, args.id)), end="")
    elif args.command == "queue":
        print(ops.dumps(work.queue(project, coord, args.agent)), end="")
    elif args.command == "pending":
        decide.apply_due(project, coord, charter.load(project))  # attended work has no runner tick to do it
        result = watch.pending(project, coord, args.agent, args.since, args.retry_hours, from_own_run=True)
        print(ops.dumps(result), end="")
        return 0 if result["pending"] else 3
    elif args.command == "silent":
        result = watch.silent(project, coord, args.hours)
        print(ops.dumps(result), end="")
        return 0 if result["silent"] else 3
    elif args.command == "inbox":
        print(ops.dumps(messages.inbox(coord, args.agent, args.limit, args.mark_read)), end="")
    elif args.command == "message":
        print(ops.dumps(messages.message(coord, args.id)), end="")
    elif args.command == "roles":
        print(ops.roles_table(project), end="")
    elif args.command == "attach":
        from .attended import attach  # noqa: PLC0415

        print(ops.dumps(attach(project)), end="")
    elif args.command == "doctor":
        result = ops.doctor(project, coord)
        print(ops.dumps(result), end="")
        return 0 if result["pass"] else 3
    elif args.command == "sync":
        print(ops.dumps({"regenerated": ops.sync(project)}), end="")
    elif args.command == "skills":
        if args.skills_command == "list":
            print(external.listing(project), end="")
        else:
            print(ops.dumps({"added": external.add(project, args.names, args.recommended)}), end="")
    elif args.command == "uninstall":
        print(ops.dumps(ops.uninstall(project, args.purge)), end="")
    return 0
