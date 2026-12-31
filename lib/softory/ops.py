"""Operator commands: roles, doctor, tracker, sync, uninstall."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import SCAFFOLD_DIR, gitlocal, instructions, prose, sessions
from .coordination import Coordination, transient
from .install import SKILL_ROOTS, content_hashes
from .project import Project


def roles_table(project: Project) -> str:
    roster = project.roster()
    rows = ["ID      NAME    ROLE                                        LANE          HARNESS"]
    for role in roster["roles"]:
        rows.append(f"{role['id']:<7} {role['name']:<7} {role['title']:<43} {role['lane']:<13} {role['recommended_harness']}")
    owner = roster["owner"]
    rows.append(f"{owner['id']:<7} {'(you)':<7} {owner['title']:<43} {'-':<13} -")
    for grant in project.stand_ins():
        scope = f" on {len(grant['tasks'])} task(s)" if grant["tasks"] else ""
        rows.append(f"{grant['agent']:<7} {'-':<7} {'stand-in for ' + ', '.join(grant['roles']) + scope:<43} {'-':<13} -")
    return "\n".join(rows) + "\n"


def installed_paths(project: Project) -> list[str]:
    manifest = project.manifest()
    return [pattern.strip("/") for pattern in manifest["exclude_patterns"] if "*" not in pattern]


def doctor(project: Project, coord: Coordination) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "pass": bool(passed), "detail": detail})

    version = coord.call("version")
    cli = (version.get("data") or {}).get("cli_version", "missing")
    check("coordination_cli", str(cli).startswith("1."), f"CLI {cli} (tracker needs >=1.4.0,<2.0.0)")
    health = coord.call("doctor")
    check("coordination_doctor", bool(health.get("ok")), "database healthy" if health.get("ok") else str(health.get("error")))
    # Scaffold 1.4.1 reports the database's filesystem. A warning never fails doctor:
    # it can't tell a VM that's still attached from one that left files behind.
    report = health.get("data") or {}
    warnings = [report["filesystem_warning"]] if report.get("filesystem_warning") else []
    if report.get("filesystem_fuse_leftovers"):
        warnings.append("Leftover files beside the database: " + ", ".join(report["filesystem_fuse_leftovers"])
                        + ". Delete them only when nothing in a VM or container has the folder open.")
    warnings += _scheduler_warnings(project)
    edited = _edited_content(project)
    if edited:
        warnings.append(f"{len(edited)} installed skill or template file(s) differ from softory {project.manifest().get('softory_version')}: "
                        + ", ".join(edited[:8]) + (", ..." if len(edited) > 8 else "")
                        + ". The gate doesn't read them, so work goes on. Re-run the installer to restore them; "
                        "a change that should last goes into softory itself (softory feedback).")
    older = _older_scaffold_block(project)
    if older:
        warnings.append(older)
    check("tracker", (project.bundle / "tracker" / "coordination_ui" / "__main__.py").is_file(), "tracker console present")
    missing = [r for r in project.role_ids() if not coord.agent_exists(r)]
    check("roles_registered", not missing, "missing: " + ", ".join(missing) if missing else "all roles registered")
    expected = project.manifest()["exclude_patterns"]
    present = gitlocal.read_exclude_block(project.root)
    check("exclude_block", present == expected, "info/exclude block matches" if present == expected else "info/exclude block drifted; re-run the installer")
    stale = _stale_instruction_files(project)
    check("instructions_in_sync", not stale, "instruction files match" if not stale else "out of date: " + ", ".join(stale) + "; run softory sync")
    paths = installed_paths(project)
    visible = sorted(e for e in gitlocal.status_entries(project.root) if any(e[3:].startswith(p) for p in paths))
    check("hidden_from_git", not visible, "nothing softory installed shows in git status" if not visible else "visible: " + ", ".join(visible))
    tracked = [p for p in paths if gitlocal.tracked_under(project.root, p)]
    check("not_tracked", not tracked, "no installed path is tracked" if not tracked else "tracked: " + ", ".join(tracked))
    changed = project.integrity_changes()
    check("config_intact", not changed,
          "softory's rules, code, and local.json are as installed" if changed == []
          else "installed before integrity checks; re-run the installer" if changed is None
          else "changed since install: " + ", ".join(changed) + ". The gate fails until it's restored or reinstalled.")
    return {"pass": all(c["pass"] for c in checks), "checks": checks, "warnings": warnings, "installed_paths": paths}


def _edited_content(project: Project) -> list[str]:
    """Installed skills, templates, and workflows that no longer match the install (none known before 0.6.1)."""
    manifest = project.manifest()
    recorded = manifest.get("content")
    if recorded is None:
        return []
    current = content_hashes(project.root, manifest.get("skills", []))
    return sorted(name for name in set(recorded) | set(current) if recorded.get(name) != current.get(name))


def _scheduler_warnings(project: Project) -> list[str]:
    """A charter approved for unattended runs, with no runner firing, means roles only start by hand."""
    from . import charter as charters  # noqa: PLC0415 - keep doctor's import light
    from . import runner, runstate, watch  # noqa: PLC0415

    if not charters.load(project).get("approved"):
        return []
    state = runner.scheduler_state(project)
    warnings = []
    last = state["last_tick"]
    if not state["loaded"]:
        warnings.append(f"No scheduler runs softory for this project: load the launchd job ({state['label']}) with "
                        "softory setup --load-schedule. Until then roles start only when someone starts them.")
    elif last is None or (watch.parse_time(last) < datetime.now(timezone.utc) - timedelta(minutes=30)):
        warnings.append(f"The scheduler is loaded but the runner last ticked at {last or 'never'}; check run/runner.log.")
    # In attended mode the owner opens sessions on purpose, so they aren't a second scheduler to warn about.
    manual = [] if charters.load(project)["run"].get("mode") == "attended" else runstate.manual_starts(project)
    if manual:
        roles = sorted({row["role"] for row in manual})
        warnings.append(f"{len(manual)} session(s) in the last day started outside the runner ({', '.join(roles)}). "
                        "Turn off other schedulers for this project, such as an app's scheduled check-ins, so the "
                        "runner's budgets, caps, and run log see every run.")
    return warnings


def _installed_scaffold_block(project: Project) -> str | None:
    """The installed scaffold's AGENTS block, saved at install (None before 0.3.1)."""
    path = project.bundle / "generated" / instructions.SCAFFOLD_BLOCK_FILE
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _older_scaffold_block(project: Project) -> str | None:
    """A warning when the project's own tracked AGENTS.md carries a scaffold block that differs
    from the installed scaffold's. Codex gets the current one through AGENTS.override.md;
    Claude Code reads AGENTS.md itself, and softory never edits a tracked file."""
    current = _installed_scaffold_block(project)
    agents = project.root / "AGENTS.md"
    if not current or not agents.is_file() or not gitlocal.is_tracked(project.root, "AGENTS.md"):
        return None
    theirs = instructions.scaffold_block_of(agents.read_text(encoding="utf-8"))
    if theirs is None or theirs.strip() == current.strip():
        return None
    stale = " It still says `inbox mark-read --cursor HEAD`, which the CLI rejects." if "--cursor HEAD" in theirs else ""
    return ("AGENTS.md (tracked) has a scaffold block that differs from the installed scaffold's." + stale
            + " To update it, replace everything between the agentic-project-scaffold-lite markers with "
            f"{project.bundle.relative_to(project.root)}/generated/{instructions.SCAFFOLD_BLOCK_FILE}, "
            "commit, and run softory sync.")


def _stale_instruction_files(project: Project) -> list[str]:
    """Instruction files that no longer match what sync would write, such as an
    AGENTS.override.md copied from an AGENTS.md that has since changed."""
    body = (project.bundle / "generated" / "instructions.md").read_text(encoding="utf-8")
    stale = []
    for name, action in project.manifest()["instruction_actions"].items():
        path = project.root / name
        if action != "override" or not path.is_file():
            continue
        source = (project.root / "AGENTS.md").read_text(encoding="utf-8")
        expected = instructions.override_text(source, body, _installed_scaffold_block(project))
        if path.read_text(encoding="utf-8") != expected:
            stale.append(name)
    return stale


def named_role(args: list[str]) -> str | None:
    """The role a passed-through coordination command names with ``--agent`` or ``--actor``, in either
    spelling (``--agent greg``, ``--agent=greg``). The first one named."""
    for i, arg in enumerate(args):
        flag, inline, value = arg.partition("=")
        if flag in ("--agent", "--actor"):
            if inline:
                return value
            if i + 1 < len(args):
                return args[i + 1]
    return None


def coord(project: Project, args: list[str]) -> int:
    """Run the coordination CLI from the main checkout, so it finds the database
    from any worktree. Arguments pass through unchanged, except that a command naming
    a role (``--agent`` or ``--actor``) with no session gets the session softory opened
    for that role, for harnesses whose shells drop ``COORDINATION_SESSION``. A failure in the CLI's
    own path check (see ``coordination.transient``) is run once more."""
    os.chdir(project.root)
    binary = str(project.coordination_bin)
    _refuse_bare_handoff(project, Coordination(binary, project.root), args)
    _refuse_wrong_record(project, args)
    prose.check(prose.values(args), project.role_ids())
    if "--session" not in args and not os.environ.get("COORDINATION_SESSION"):
        role = named_role(args)
        found = sessions.recall(project, role, sessions.open_check(Coordination(binary, project.root)))
        if found:
            args = ["--session", found, *args]
    args = _without_refused_actor(binary, args)
    # Checked on the arguments the tracker will get: softory's own --actor is gone by now, so its value can't
    # be read as the task.
    _refuse_claim_before_design(project, Coordination(binary, project.root), args)
    also = _stack_siblings(project, Coordination(binary, project.root), args)
    done = _run(binary, args)
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    if done.returncode == 0 and also:
        review_id = _option(args, "--id") or "REV"
        covered = [unit for unit in also if _run(binary, _with_option(_with_option(
            args, "--id", f"{review_id}-{unit}"), "--task", unit)).returncode == 0]
        sys.stderr.write(f"softory: the same verdict is recorded on {', '.join(covered) or 'no other unit'} "
                         f"(same stack, parent, and commit).\n")
    return done.returncode


def _run(binary: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    for attempt in (0, 1):
        done = subprocess.run([binary, *args], capture_output=True, text=True, check=False)  # noqa: S603
        if attempt or done.returncode == 0 or not transient(done.stdout + done.stderr):
            break
        time.sleep(0.2)
    return done


def _stack_siblings(project: Project, coordination: Coordination, args: list[str]) -> list[str]:
    """The other bugs one verdict covers: ``review add`` on a bug whose ``--scope`` names its stack
    (``stack:<name>``) also counts for the stack's other bugs in review under the same parent, at the commit
    the review's ``--artifact`` names, that the reviewer didn't build. One review for several small fixes, by the owner's Tablet ruling;
    the reviewer opts in by naming the stack, so a verdict never spreads by accident."""
    from . import coverage, verify  # noqa: PLC0415
    from .gate import builders  # noqa: PLC0415
    from .units import parent_of, stack_of, unit_of  # noqa: PLC0415

    i = _command_at(args)
    if tuple(args[i:i + 2]) != ("review", "add"):
        return []
    named = re.search(r"\bstack:(\S+)", _option(args, "--scope") or "")
    target, reviewer = _option(args, "--task"), _option(args, "--reviewer")
    if not named or not target:
        return []
    shown = coordination.call("task", "show", target)
    gates = project.gates()
    name = named.group(1).rstrip(".,;")
    if not shown.get("ok") or stack_of(shown["data"]) != name or unit_of(shown["data"], gates) != "bug":
        return []
    task = shown["data"]
    # The verdict is for the commit its artifact names. A sibling that moved on since holds changes the
    # reviewer never saw, so it is covered only while its evidence still names that commit.
    sha = coverage.reviewed_commit(project, {"artifact_uri": _option(args, "--artifact")})
    siblings = []
    for summary in coordination.all_tasks("--tag", f"stack:{name}"):
        if summary["id"] == target or summary["status"] != "review" or unit_of(summary, gates) != "bug":
            continue
        other = coordination.task(summary["id"])
        if (sha and parent_of(other) == parent_of(task) and verify.commit_of(project.root, other) == sha
                and reviewer not in builders(other)):
            siblings.append(other["id"])
    return siblings


def _with_option(args: list[str], name: str, value: str) -> list[str]:
    out = list(args)
    for i, arg in enumerate(out):
        if arg == name and i + 1 < len(out):
            out[i + 1] = value
            return out
        if arg.startswith(name + "="):
            out[i] = f"{name}={value}"
            return out
    return out


#: The option that says who a record is from, for the commands a role could file under another name.
_WRITTEN_BY = {("message", "send"): "--sender", ("review", "add"): "--reviewer", ("evidence", "add"): "--actor"}
_NAMED_COMMIT = re.compile(r"(?:\bcommit:|\bhead=|\bbase=)([0-9a-f]{7,40})\b")


def _refuse_wrong_record(project: Project, args: list[str]) -> None:
    """Refuse a message or review filed under another role's name, and a review of a commit git doesn't have
    or of several commits at once.
    In Tablet Jade sent a message as Avery, and a review named a hash that didn't exist. ``SOFTORY_ROLE`` says
    who is calling; a shell that dropped it can't be checked here, and the session check still applies."""
    from .errors import SoftoryError  # noqa: PLC0415

    i = _command_at(args)
    command = tuple(args[i:i + 2])
    flag = _WRITTEN_BY.get(command)
    if not flag:
        return
    named, caller = _option(args, flag), os.environ.get("SOFTORY_ROLE")
    owner = project.owner_id
    if caller and named and named != caller:
        if command == ("review", "add") and named == owner:
            raise SoftoryError(f"A review under {owner}'s name is the owner's to write. If the owner approved it in "
                               "chat, record that with: softory ruling --review <ID> --title ... --decision ... "
                               "--where <where they said it>", "not_allowed")
        raise SoftoryError(f"You are {caller}, and this would be recorded as from {named}. Use {flag} {caller}.",
                           "not_allowed")
    artifact = _option(args, "--artifact") or ""
    if command == ("review", "add"):
        hashes = _NAMED_COMMIT.findall(artifact.lower()) or (
            [artifact.lower()] if re.fullmatch(r"[0-9a-fA-F]{7,40}", artifact) else [])
        missing = [h for h in hashes
                   if gitlocal.commit(project.root, h) is None]
        if missing:
            raise SoftoryError(f"{', '.join(missing)} is not a commit in this repository. Name the commit you "
                               "reviewed by its full hash (git rev-parse HEAD in your workspace).", "not_found")
        from . import verify  # noqa: PLC0415

        several = verify.commits_in(project.root, artifact)
        heads = verify.heads_in(project.root, artifact)
        if len(heads) > 1:
            raise SoftoryError(f"--artifact gives {len(heads)} different head= commits, so softory can't tell which "
                               "one you reviewed. Give one head (the reviewed commit); a base= beside it is fine.",
                               "invalid_arguments")
        if len(several) > 1 and verify.named_commit(project.root, artifact) is None:
            # Tablet's RELEASE-1 sign-off read "<sha>;base=<sha>;evidence=...": accepted here, refused at close.
            raise SoftoryError(f"--artifact names {len(several)} commits, so softory can't tell which one you reviewed "
                               "and the gate would not count this review for any of them. Give the reviewed commit "
                               "alone (--artifact commit:<full hash>) and put its base and evidence in --scope.",
                               "invalid_arguments")


def _refuse_claim_before_design(project: Project, coordination: Coordination, args: list[str]) -> None:
    """Refuse ``task claim`` on ui work that still waits for design (``design.readiness``). The queue and the
    scheduler already skip it; a builder that is already running could claim it anyway."""
    i = _command_at(args)
    if args[i:i + 2] != ["task", "claim"]:
        return
    from .errors import SoftoryError  # noqa: PLC0415
    from .units import tags_of, lane_of  # noqa: PLC0415
    from .work import Board  # noqa: PLC0415

    # The check reads this project's database, so the claim has to be for it. A claim that names another
    # database (--db, or COORDINATION_DB) is for another project's work, with that project's rules.
    _refuse_other_database(project, _option(args, "--db") or (os.environ.get("COORDINATION_DB") or "").strip(), "claim")
    target = _claimed_task(args[i + 2:])
    agent = _option(args, "--agent")
    shown = coordination.call("task", "show", target) if target and agent else {}
    task = shown.get("data") if shown.get("ok") else None
    if not task or not ("ui" in tags_of(task) or lane_of(task) == "frontend"):
        return  # a claim the CLI will refuse (no task, no agent) or one with no design to wait for
    why = Board(project, coordination, reviews={}).design.claim_refusal(target, agent)
    if why:
        raise SoftoryError(why, "waits_for_design")


def _refuse_other_database(project: Project, chosen: str, what: str, base: Path | None = None) -> None:
    """Refuse a claim, or a console, that names a database other than this project's. A relative path is
    read from ``base``, the directory the command that gets it will run in (default: this one)."""
    from .errors import SoftoryError  # noqa: PLC0415

    if chosen and ((base or Path.cwd()) / Path(chosen).expanduser()).resolve() != project.database:
        raise SoftoryError(f"This {what} names the database {chosen}, and softory here answers for "
                           f"{project.root} ({project.database}). Run it from the project that database "
                           "belongs to, or leave --db and COORDINATION_DB out to use this project's.",
                           "wrong_database")


#: The options of ``task claim`` that take a value, with the global ones. ``--no-assign`` takes none.
_CLAIM_VALUES = {"--agent", "--if-revision", "--session", "--db"}


def _claimed_task(rest: list[str]) -> str | None:
    """The task a ``task claim`` names, read as the coordination CLI reads it: options may come before the
    ID, and the value of one that takes a value is never the ID."""
    j = 0
    while j < len(rest):
        token = rest[j]
        if token == "--":
            return rest[j + 1] if j + 1 < len(rest) else None
        if not token.startswith("-"):
            return token
        j += 2 if token in _CLAIM_VALUES else 1
    return None


def _option(args: list[str], name: str) -> str | None:
    """The option's value, in either spelling. Given twice it is refused: the coordination CLI keeps the last
    one, so a check of any single one could pass a value the record doesn't get."""
    from .errors import SoftoryError  # noqa: PLC0415

    values, i = [], 0
    while i < len(args):
        if args[i] == name and i + 1 < len(args):
            values.append(args[i + 1])
            i += 1  # its value is not read as an option
        elif args[i].startswith(name + "="):
            values.append(args[i].split("=", 1)[1])
        i += 1
    if len(values) > 1:
        raise SoftoryError(f"{name} is given {len(values)} times; give it once", "invalid_arguments")
    return values[0] if values else None


def _without_refused_actor(binary: str, args: list[str]) -> list[str]:
    """Drop ``--actor <role>`` from a command whose CLI doesn't take it. The operating loop tells harnesses to
    pass ``--actor <role>`` to softory, which uses it to find the role's session; forwarded to a read command
    it was refused, five times in a row for Greg in Tablet. The command's own help says whether it takes one."""
    if "--actor" not in args[:-1]:
        return args
    words = [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] not in {*_GLOBAL_VALUES, "--actor"})]
    usage = subprocess.run([binary, *words[:2], "--help"], capture_output=True, text=True, check=False).stdout  # noqa: S603
    if not usage or "--actor" in usage:
        return args
    at = args.index("--actor")
    return args[:at] + args[at + 2:]


#: The coordination CLI's global options that take a value. Every ``task release`` option takes one.
_GLOBAL_VALUES = {"--session", "--db"}


def _command_at(args: list[str]) -> int:
    """Where the command starts: after the options that come before it. ``--actor <role>`` may lead too,
    since softory takes it there to find the role's session."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 1 if "=" in args[i] or args[i] not in {*_GLOBAL_VALUES, "--actor"} else 2
    return i


def _release_to_review(args: list[str]) -> str | None:
    """The task a ``task release ... --to review`` command moves to review, however its arguments are
    ordered or spelled (``--to review`` or ``--to=review``), or None for any other command. The CLI
    doesn't accept abbreviations, and every option of ``task release`` (``--to``, ``--actor``, ``--note``,
    ``--because``, ``--if-revision``, and any it adds) takes a value, so the first bare word is the task."""
    i = _command_at(args)
    if args[i:i + 2] != ["task", "release"]:
        return None
    task, to, rest = None, None, args[i + 2:]
    j = 0
    while j < len(rest):
        token = rest[j]
        if token.startswith("-") and token not in ("-h", "--help"):
            name, has_value, value = token.partition("=")
            if not has_value:
                value = rest[j + 1] if j + 1 < len(rest) else ""
                j += 1
            if name == "--to":
                to = value
        elif task is None and not token.startswith("-"):
            task = token
        j += 1
    return (task or "") if to == "review" else None


def _refuse_bare_handoff(project: Project, coord: Coordination, args: list[str]) -> None:
    """``task release <ID> --to review`` through softory gets the same checks as ``softory handoff``.
    It fails closed: a task it can't find is refused here rather than passed through unchecked."""
    from .errors import SoftoryError  # noqa: PLC0415
    from .lifecycle import ready_for_review  # noqa: PLC0415

    task_id = _release_to_review(args)
    if task_id is None:
        return
    shown = coord.call("task", "show", task_id) if task_id else {}
    if not shown.get("ok"):
        raise SoftoryError(f"softory can't find the task in: task release {' '.join(args)}", "not_found")
    ready_for_review(project, shown["data"])


def console_claim_check(args: list[str]) -> int:
    """For ``bin/softory-coordination``: refuse a ``task claim`` that ``softory coord`` would refuse for
    design, in the CLI's own error shape, and return the exit code (0 lets the claim through)."""
    from .errors import SoftoryError  # noqa: PLC0415

    try:
        # softory tracker names the project it was started for. The console runs this from the directory of
        # the database it serves, which says nothing about whose console it is.
        launched = os.environ.get("SOFTORY_PROJECT_ROOT")
        project = Project(Path(launched)) if launched else Project.find()
        _refuse_claim_before_design(project, Coordination(str(project.coordination_bin), project.root), args)
    except SoftoryError as error:
        if error.code not in ("waits_for_design", "wrong_database"):
            return 0  # not softory's to judge: the CLI answers for anything else
        print(json.dumps({"ok": False, "error": {"code": error.code, "message": error.message, "details": None}}),
              file=sys.stderr)
        return 3
    return 0


def tracker(project: Project, args: list[str], started: Any = None) -> int:
    """Run the tracker console from the bundle, against this project's database. The console runs the
    coordination CLI itself, so it is given softory's stand-in for it (``bin/softory-coordination``), which
    applies the design wait to a claim made in the browser. An owner who set ``COORDINATION_BIN`` keeps it."""
    env = dict(os.environ)
    # The console serves the database it is given and runs the CLI from that database's project. softory
    # tracker is this project's console, so another project's database is refused here, before it starts.
    _refuse_other_database(project, _option(args, "--db") or (env.get("COORDINATION_DB") or "").strip(), "console",
                           base=project.root)  # the console is started from the project root, below
    gate = project.bundle / "bin" / "softory-coordination"
    if not env.get("COORDINATION_BIN") and gate.is_file():
        env["COORDINATION_BIN"] = str(gate)
        env["SOFTORY_COORDINATION_BIN"] = str(project.coordination_bin)
        env["SOFTORY_PROJECT_ROOT"] = str(project.root)  # the claim check answers for this project, wherever it runs
    env["PYTHONPATH"] = str(project.bundle / "tracker") + os.pathsep + env.get("PYTHONPATH", "")
    os.chdir(project.root)
    if started:  # the last thing softory can do: the console takes this process over
        started()
    os.execvpe(sys.executable, [sys.executable, "-m", "coordination_ui", *args], env)
    return 0  # unreachable


def sync(project: Project) -> list[str]:
    """Rewrite the instruction files: after AGENTS.md changes, or stand-ins change.

    Which file gets what is decided again each time, from what git tracks now. The install's answer goes
    stale: a file softory created is the project's own once the project commits it."""
    with project.settings_lock():  # the manifest is read here and written below
        manifest = project.manifest()
        before = set(manifest.get("owned_files", []))
        actions = instructions.plan(project.root, before)
        was = manifest["instruction_actions"]
        if "AGENTS.override.md" in was and "AGENTS.override.md" not in actions:
            # Once softory writes the override it keeps writing it: linked worktrees link to that file, and Codex
            # reads it before AGENTS.md. It follows the project's AGENTS.md, tracked or not.
            actions = {"AGENTS.override.md": was["AGENTS.override.md"],
                       **{name: action for name, action in actions.items() if name != "AGENTS.md"}}
        generated = project.bundle / "generated"
        base_file = generated / "base.md" if (generated / "base.md").is_file() else generated / "instructions.md"
        body = instructions.compose(base_file.read_text(encoding="utf-8"), project.stand_ins())
        owned = sorted(instructions.write(project.root, actions, body, _installed_scaffold_block(project)))
        (generated / "instructions.md").write_text(body, encoding="utf-8")
        if actions != was or owned != manifest.get("owned_files"):
            # Only the instruction files' own entries change: paths softory worktree --share added stay hidden.
            patterns = [p for p in manifest["exclude_patterns"] if p.lstrip("/") not in before]
            patterns += [f"/{name}" for name in owned]
            gitlocal.write_exclude_block(project.root, patterns)
            project.save_manifest({**manifest, "instruction_actions": actions, "owned_files": owned,
                                   "exclude_patterns": patterns})
        return sorted(actions)


def _retire(root: Path, name: str, owned: set[str]) -> bool:
    """Take softory out of one instruction file: delete a file it owns, or cut its block from the project's.
    A file the project tracks is left as it is: the project committed it, softory's text included."""
    path = root / name
    if not path.exists() or gitlocal.is_tracked(root, name):
        return False
    if name in owned:
        path.unlink()
    else:
        path.write_text(instructions.remove_block(path.read_text(encoding="utf-8")), encoding="utf-8")
    return True


def uninstall(project: Project, purge: bool) -> dict[str, Any]:
    """Remove everything softory installed. Keeps .coordination unless purge."""
    root = project.root
    manifest = project.manifest()
    removed: list[str] = []
    for name in manifest.get("skills", []) + manifest.get("external_skills", []):
        for skill_root in SKILL_ROOTS:
            path = root / skill_root / name
            if path.exists():
                shutil.rmtree(path)
                removed.append(f"{skill_root}/{name}")
    owned = set(manifest.get("owned_files", []))
    removed += [name for name in manifest.get("instruction_actions", {}) if _retire(root, name, owned)]
    # Agents' feedback, the run log and the verify ledger live in .coordination/softory, kept with the history.
    keep_scaffold = manifest.get("scaffold_preexisting", True)
    for directory in ([] if keep_scaffold else [SCAFFOLD_DIR]) + [".agents/softory"]:
        shutil.rmtree(root / directory, ignore_errors=True)
        removed.append(directory)
    for leftover in [] if keep_scaffold else (root / ".agents").glob(".agentic-project-scaffold-lite*"):
        if leftover.is_dir():
            shutil.rmtree(leftover, ignore_errors=True)
        else:
            leftover.unlink()
    for empty in (".agents/skills", ".claude/skills", ".agents", ".claude"):
        path = root / empty
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    if purge:
        shutil.rmtree(root / ".coordination", ignore_errors=True)
        removed.append(".coordination")
    else:
        from .policy import remove as remove_policies  # noqa: PLC0415

        remove_policies(root)  # the strict policies are softory's choice, not the project's
    hidden = ([] if purge else ["/.coordination/"]) + ([f"/{SCAFFOLD_DIR}/"] if keep_scaffold else [])
    gitlocal.write_exclude_block(root, hidden)
    kept = ([] if purge else [".coordination (your coordination history)"])
    kept += [f"{SCAFFOLD_DIR} (it was here before softory)"] if keep_scaffold else []
    return {"removed": removed, "kept": kept}


def dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=False) + "\n"

