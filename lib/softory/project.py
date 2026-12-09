"""Locate the project root and the files softory reads from it."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import BUNDLE_DIR, COORDINATION_BIN, STATE_DIR, grants
from .errors import SoftoryError
from .gitlocal import main_checkout

#: Bundle folders whose files are softory's rules and code. The installer
#: records their hashes and makes them read-only; the gate fails closed if
#: they change. local.json (the owner's stand-ins and waivers) is checked too.
PROTECTED_DIRS = ("factory/governance", "factory/roles", "lib/softory", "bin")


#: (lock file, thread) pairs that hold ``Project.settings_lock`` now, so the holder can take it again.
_HELD: set[tuple[str, int]] = set()


class Project:
    """A project that has softory installed."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    @classmethod
    def find(cls, start: Path | None = None) -> Project:
        """The softory install for ``start`` (default: cwd).

        Walks up to the first install. In a linked git worktree, where the
        bundle is a symlink or missing, it answers with the main checkout, so
        every command uses the one coordination database.
        """
        here = (start or Path.cwd()).resolve()
        for candidate in (here, *here.parents):
            bundle = candidate / BUNDLE_DIR
            if (bundle / "manifest.json").is_file():
                return cls(bundle.resolve().parents[1])
        main = main_checkout(here)
        if main is not None and (main / BUNDLE_DIR / "manifest.json").is_file():
            return cls(main)
        raise SoftoryError(
            "No softory installation found here or in any parent directory.",
            "not_installed",
        )

    @property
    def bundle(self) -> Path:
        return self.root / BUNDLE_DIR

    @property
    def state(self) -> Path:
        """Where softory writes while it runs. Not rules: nothing here is hashed or read-only."""
        return self.root / STATE_DIR

    @property
    def coordination_bin(self) -> Path:
        return self.root / COORDINATION_BIN

    @property
    def database(self) -> Path:
        """This project's coordination database, as the coordination CLI finds it from the project root:
        the ``database`` line of ``.coordination/config.yml``, a path under ``.coordination``."""
        folder = self.root / ".coordination"
        try:
            lines = (folder / "config.yml").read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            lines = []
        named = next((line.split(":", 1)[1].strip().strip("'\"") for line in lines
                      if line.strip().startswith("database:")), "")
        return (folder / (named or "coordination.sqlite3")).resolve()

    def factory_file(self, relative: str) -> Path:
        return self.bundle / "factory" / relative

    def load_json(self, relative: str) -> Any:
        path = self.factory_file(relative)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise SoftoryError(f"Cannot read {path}: {error}", "configuration_error") from error

    def roster(self) -> dict[str, Any]:
        return self.load_json("roles/roster.json")

    @property
    def owner_id(self) -> str:
        return self.roster()["owner"]["id"]

    def gates(self) -> dict[str, Any]:
        """gates.json plus this project's stand-ins and waivers, today's date, and the integrity check."""
        gates = self.load_json("governance/gates.json")
        settings = self.local()
        gates["stand_ins"] = grants.normalize_stand_ins(settings.get("stand_ins"))
        gates["waivers"] = grants.normalize_waivers(settings.get("waivers"))
        gates["today"] = grants.today()
        if gates["waivers"]:  # what a waiver is checked against: the unit's commit, and its last close
            gates["root"] = str(self.root)
            try:
                closed = json.loads((self.state / "closed.json").read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                closed = {}
            gates["closed_at"] = {unit: row.get("at") for unit, row in closed.items()}
        changed = self.integrity_changes()
        if changed is not None:
            gates["integrity"] = {"changed": changed}
        return gates

    def stand_ins(self) -> list[dict[str, Any]]:
        return grants.normalize_stand_ins(self.local().get("stand_ins"))

    @property
    def local_path(self) -> Path:
        """Settings for this project only. Upgrades never overwrite them."""
        return self.bundle / "local.json"

    def local(self) -> dict[str, Any]:
        if not self.local_path.is_file():
            return {}
        try:
            return json.loads(self.local_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise SoftoryError(f"Cannot read {self.local_path}: {error}", "configuration_error") from error

    @contextmanager
    def settings_lock(self) -> Iterator[None]:
        """Hold the one lock for local.json and manifest.json. Every read-change-write of either takes it:
        the owner's stand-in and charter commands, an approval's grant, the cleanup that finishes a grant,
        and the commands that rewrite the manifest. Each writes a whole document it read earlier, so without
        the lock one could put back a manifest from before the other's write, and the gate would then read
        valid settings as edited. A thread that holds it may take it again."""
        path = self.state / "settings.lock"
        key = (str(path), threading.get_ident())
        if key in _HELD:
            yield
            return
        self.state.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _HELD.add(key)
            try:
                yield
            finally:
                _HELD.discard(key)

    def save_local(self, settings: dict[str, Any]) -> None:
        """Write local.json and record its hash. Refuses if it was edited by hand since softory last wrote it.
        A caller that read the settings it now saves holds ``settings_lock`` from the read to here."""
        with self.settings_lock():
            if "local.json" in (self.integrity_changes() or []):
                raise SoftoryError(
                    f"{self.local_path} was edited outside softory. Restore it, or reinstall softory to accept it as is.",
                    "configuration_tampered",
                )
            text = json.dumps(settings, indent=2, sort_keys=True) + "\n"
            self.finish_local()
            manifest = self.manifest()
            if "integrity" not in manifest:
                write_protected(self.local_path, text)
                return
            # The file and its hash are two writes. The hash to come is recorded first, so a run that stops
            # between them leaves a local.json the integrity check still knows as softory's own.
            fresh = hashlib.sha256(text.encode("utf-8")).hexdigest()
            self.save_manifest({**manifest, "integrity_next": {"local.json": fresh}})
            write_protected(self.local_path, text)
            manifest["integrity"]["local.json"] = fresh
            manifest.pop("integrity_next", None)
            self.save_manifest(manifest)

    def finish_local(self) -> None:
        """Finish a ``save_local`` that stopped between its writes. If local.json is the file that was
        coming, its hash becomes the recorded one, and the hash before it stops counting: left pending,
        an older copy of local.json put back would still pass and silently take a grant away. If the file
        was never written, the pending hash is dropped."""
        with self.settings_lock():
            manifest = self.manifest()
            coming = (manifest.get("integrity_next") or {}).get("local.json")
            if "integrity_next" not in manifest:
                return
            if coming and self.local_path.is_file() and file_hash(self.local_path) == coming:
                manifest["integrity"]["local.json"] = coming
            del manifest["integrity_next"]
            self.save_manifest(manifest)

    def manifest(self) -> dict[str, Any]:
        path = self.bundle / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def save_manifest(self, manifest: dict[str, Any]) -> None:
        write_protected(self.bundle / "manifest.json", json.dumps(manifest, indent=2) + "\n")

    def proposals_path(self) -> Path:
        """Changes agents propose for the owner to approve. Proposing grants nothing."""
        return self.state / "proposals.json"

    def integrity_changes(self) -> list[str] | None:
        """Protected files that differ from the install, or None for an install from before 0.3.0."""
        manifest = self.manifest()
        recorded = manifest.get("integrity")
        if recorded is None:
            return None
        current = integrity_hashes(self.bundle)
        coming = manifest.get("integrity_next") or {}  # a save_local that stopped before its second write
        names = sorted(set(recorded) | set(current))
        changed = [name for name in names
                   if current.get(name) not in (recorded.get(name), coming.get(name, recorded.get(name)))]
        from .policy import problems  # noqa: PLC0415 - policy imports the coordination wrapper

        return changed + [f".coordination/config.yml ({p})" for p in problems(self.root)]

    def role_ids(self) -> list[str]:
        roster = self.roster()
        return [roster["owner"]["id"], *(role["id"] for role in roster["roles"])]

    def role(self, role_id: str) -> dict[str, Any]:
        roster = self.roster()
        if role_id == roster["owner"]["id"]:
            return roster["owner"]
        for role in roster["roles"]:
            if role["id"] == role_id:
                return role
        raise SoftoryError(
            f"Unknown role {role_id!r}. Known roles: {', '.join(self.role_ids())}",
            "invalid_arguments",
        )


    def member(self, agent_id: str) -> dict[str, Any]:
        """A role, or an agent the owner's active stand-in grant lets act for one. Tablet's Avery reviews for
        Jade and Gold, and ``softory start`` and ``softory workspace`` refused it as an unknown role."""
        if any(grant["agent"] == agent_id and grants.is_active(grant) for grant in self.stand_ins()):
            return {"id": agent_id, "name": agent_id, "stand_in": True}
        return self.role(agent_id)


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def integrity_hashes(bundle: Path) -> dict[str, str]:
    """The hash of every protected file in an installed bundle, by relative path."""
    hashes = {}
    for folder in PROTECTED_DIRS:
        for path in sorted((bundle / folder).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                hashes[path.relative_to(bundle).as_posix()] = file_hash(path)
    if (bundle / "local.json").is_file():
        hashes["local.json"] = file_hash(bundle / "local.json")
    return hashes


def make_read_only(path: Path) -> None:
    """Drop every write bit. Editing it then takes a deliberate chmod first."""
    mode = path.stat().st_mode
    path.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def write_protected(path: Path, text: str) -> None:
    """Rewrite a file softory keeps read-only, and leave it read-only. The file is replaced whole: a
    reader sees the old text or the new, and a write that stops leaves the old. The gate and every retry
    read manifest.json, so half of one would block both.

    The replacement is readable by whoever could read the file it replaces, and by nobody else: local.json
    holds the owner's approvals, and an owner-only file must not come back readable by other users. It is
    created owner-only, so it is never wider than that while it is written. A new file gets the read
    permissions the process's umask gives any new file."""
    fresh = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    writable = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    try:
        kept = stat.S_IMODE(path.stat().st_mode) & ~writable
    except FileNotFoundError:
        kept = None
    try:
        # A file created read-only can still be written through the descriptor that created it, and the
        # kernel applies the umask to the mode asked for.
        handle = os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if kept is not None else 0o444)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            if kept is not None:
                os.fchmod(out.fileno(), kept)
        os.replace(fresh, path)
    finally:
        fresh.unlink(missing_ok=True)
