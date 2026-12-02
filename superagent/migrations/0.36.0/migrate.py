#!/usr/bin/env -S UV_PROJECT_ENVIRONMENT=.venv uv run python
# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Migration 0.36.0: lowercase folders inside a project.

Inside `Projects/<slug>/` every folder is lowercase (contracts/projects.md).
This helper renames the folders the framework used to spell with a capital,
`Resources/`, `Sources/` and `Workstreams/` directly under each project, and
rewrites the full paths that name them in living files.

Two steps, through a temporary name. A workspace may be carried by a sync
tool to a disk that ignores letter case, where a folder that differs from
another only in case breaks the sync. So a capital folder first becomes
`<name>.renaming-0.36.0` (step 1), and only a later run gives it its
lowercase name (step 2), after the sync has settled on every machine. On a
workspace that no sync tool carries, `--single-machine` does both steps in
one run.

What a run does, per project and per name:

  capital folder, nothing else   -> step 1: rename it to the temporary name
  temporary name, nothing else   -> step 2: rename it to the lowercase name
  lowercase folder only          -> nothing: done
  two of them at once            -> nothing: named as a conflict to fold by hand

After step 2 the full paths `Projects/<slug>/<Capital>` in living files are
rewritten to the lowercase name: the entity and state files of `_memory/`
that hold paths, and the markdown of `Projects/`, `Domains/`, `_custom/` and
the watcher registry, except every `history.md`. Logs, dated records and
`Archive/` keep what was written. Each changed file is copied first to
`_memory/_retired/0.36.0-originals/`, and `_memory/_retired/0.36.0-ledger.yaml`
records every rename and every rewritten file, which is what the revert
reads. The sources index is derived: `sources_index refresh` follows the move.

The run is idempotent: a workspace with no capital folder and no temporary
name is left as it is, and the report says so. `--dry-run` writes nothing.

Inputs: `--workspace`. Outputs: the renames, the rewritten files, the ledger.
Exit codes: 0 done or nothing to do (also after step 1, when step 2 waits
for the sync), 1 a conflict or an error.
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

TO_VERSION = "0.36.0"
FROM_VERSION = "0.35.0"
#: The folders directly under `Projects/<slug>/` this migration renames, by their lowercase names.
NAMES = ("resources", "sources", "workstreams")
TEMP_SUFFIX = f".renaming-{TO_VERSION}"
LEDGER_REL = f"_memory/_retired/{TO_VERSION}-ledger.yaml"
ORIGINALS_REL = f"_memory/_retired/{TO_VERSION}-originals"
#: `_memory/` files that hold paths and are edited in place (entity and state shape).
LIVING_MEMORY = (
    "todo.yaml", "bills.yaml", "subscriptions.yaml", "appointments.yaml", "important-dates.yaml",
    "contacts.yaml", "assets-index.yaml", "accounts-index.yaml", "documents-index.yaml",
    "projects-index.yaml", "domains-index.yaml", "agents.yaml", "context.yaml",
    "model-context.yaml", "world.yaml",
)
#: Trees whose markdown is living text; every `history.md` in them is left as written.
LIVING_TREES = ("Projects", "Domains", "_custom", "Sources/Watchlist")
MAX_TEXT_BYTES = 2_000_000
SYNC_MARKS = (".sync-conflict-", ".syncthing.", "~syncthing~")


def now_iso() -> str:
    """The local time as ISO 8601 with its offset."""
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _is_sync_artifact(path: Path) -> bool:
    return any(mark in path.name for mark in SYNC_MARKS)


def projects(workspace: Path) -> list[Path]:
    """The live project folders: the directories directly under `Projects/`."""
    root = workspace / "Projects"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and not _is_sync_artifact(p))


def plan(workspace: Path) -> list[dict[str, Any]]:
    """What a run would do: one row per project folder that is not at its lowercase name.

    A row has `project` (the slug), `name` (the lowercase name), `state`
    (`capital`: step 1 is due; `temporary`: step 2 is due; `conflict`: more
    than one of the capital folder, the temporary name and the lowercase
    folder exist) and `found` (the names on disk).
    """
    rows: list[dict[str, Any]] = []
    for project in projects(workspace):
        entries = [p for p in project.iterdir() if p.is_dir()]
        for name in NAMES:
            same = sorted(p.name for p in entries if p.name.lower() == name)
            temp = [p.name for p in entries if p.name == name + TEMP_SUFFIX]
            found = same + temp
            if found == [name] or not found:
                continue
            state = "conflict" if len(found) > 1 else ("temporary" if temp else "capital")
            rows.append({"project": project.name, "name": name, "state": state, "found": found})
    return rows


def _load_ledger(workspace: Path) -> dict[str, Any]:
    path = workspace / LEDGER_REL
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
    data = data if isinstance(data, dict) else {}
    data.setdefault("renames", [])
    data.setdefault("rewritten", [])
    return data


def _save_ledger(workspace: Path, ledger: dict[str, Any]) -> None:
    path = workspace / LEDGER_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (f"# Ledger of the {TO_VERSION} migration (lowercase folders inside a project).\n"
              "# Written by superagent/migrations/0.36.0/migrate.py; the revert reads it.\n")
    path.write_text(header + yaml.safe_dump(ledger, sort_keys=False, allow_unicode=True), encoding="utf-8")


def living_files(workspace: Path) -> list[Path]:
    """The living text files a path may be rewritten in (see the module docstring)."""
    files = [workspace / "_memory" / name for name in LIVING_MEMORY]
    files.append(workspace / "todo.md")
    for tree in LIVING_TREES:
        root = workspace / tree
        if root.is_dir():
            files.extend(p for p in root.rglob("*.md") if p.name != "history.md")
    return sorted(p for p in files if p.is_file() and not _is_sync_artifact(p)
                  and p.stat().st_size <= MAX_TEXT_BYTES)


def reference_pattern(project: str, capital: str) -> re.Pattern[str]:
    """Matches the full path `Projects/<project>/<capital>` as a whole path part."""
    return re.compile(rf"(?<![A-Za-z0-9_.-])(Projects/{re.escape(project)}/){re.escape(capital)}(?![A-Za-z0-9_-])")


def references(workspace: Path, renames: list[dict[str, Any]]) -> list[tuple[Path, str, int]]:
    """(file, its text with the paths rewritten, how many were rewritten) for each living file that names one."""
    patterns = [(reference_pattern(r["project"], r["from"]), r["name"]) for r in renames]
    found: list[tuple[Path, str, int]] = []
    for path in living_files(workspace) if patterns else []:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        count = 0
        for pattern, name in patterns:
            text, n = pattern.subn(lambda m, name=name: m.group(1) + name, text)
            count += n
        if count:
            found.append((path, text, count))
    return found


def run_migration(workspace: Path, *, dry_run: bool = False, single_machine: bool = False,
                  out: Callable[[str], None] = print, **_ignored: Any) -> int:
    """Apply the migration (idempotent); return the exit code. `out` gets each report line."""
    if not (workspace / "_memory").is_dir():
        out(f"error: {workspace} is no workspace (no _memory/ folder)")
        return 1
    rows = plan(workspace)
    ledger = _load_ledger(workspace)
    pending = [r for r in ledger["renames"] if not r.get("rewritten_at")]
    if not rows and not pending:
        out("nothing to do: no project holds a capital Resources/, Sources/ or Workstreams/ folder, "
            "and no temporary name is left")
        return 0
    conflicts = [r for r in rows if r["state"] == "conflict"]
    for row in conflicts:
        out(f"conflict: Projects/{row['project']}/ holds {', '.join(row['found'])}: fold them into "
            f"one `{row['name']}/` by hand, then run again")
    prefix = "would " if dry_run else ""
    stamp = now_iso()
    step_one = [r for r in rows if r["state"] == "capital"]
    for row in step_one:
        project = workspace / "Projects" / row["project"]
        capital = row["found"][0]
        out(f"{prefix}rename Projects/{row['project']}/{capital}/ -> {row['name']}{TEMP_SUFFIX}/ (step 1)")
        if not dry_run:
            (project / capital).rename(project / (row["name"] + TEMP_SUFFIX))
            ledger["renames"].append({"project": row["project"], "name": row["name"], "from": capital,
                                      "step1_at": stamp, "step2_at": None, "rewritten_at": None})
            _save_ledger(workspace, ledger)
    step_two = [r for r in rows if r["state"] == "temporary"] + (step_one if single_machine else [])
    for row in step_two:
        project = workspace / "Projects" / row["project"]
        out(f"{prefix}rename Projects/{row['project']}/{row['name']}{TEMP_SUFFIX}/ -> {row['name']}/ (step 2)")
        if not dry_run:
            (project / (row["name"] + TEMP_SUFFIX)).rename(project / row["name"])
            if not any((e["project"], e["name"]) == (row["project"], row["name"]) for e in ledger["renames"]):
                # A temporary name with no ledger row (the ledger was lost): the capital spelling is known.
                ledger["renames"].append({"project": row["project"], "name": row["name"],
                                          "from": row["name"].capitalize(), "step1_at": None,
                                          "step2_at": None, "rewritten_at": None})
            for entry in ledger["renames"]:
                if (entry["project"], entry["name"]) == (row["project"], row["name"]) and not entry.get("step2_at"):
                    entry["step2_at"] = stamp
            _save_ledger(workspace, ledger)
    # Paths are rewritten once a folder has its lowercase name.
    done = [e for e in ledger["renames"] if e.get("step2_at") and not e.get("rewritten_at")]
    if dry_run:
        done = [{"project": r["project"], "name": r["name"], "from": r["found"][0]} for r in step_one
                ] + [e for e in pending if not e.get("step2_at")] + done
    total = 0
    for path, text, count in references(workspace, done):
        rel = path.relative_to(workspace).as_posix()
        total += count
        out(f"{prefix}rewrite {count} path(s) in {rel}")
        if not dry_run:
            backup = workspace / ORIGINALS_REL / rel
            if not backup.exists():
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup)
            path.write_text(text, encoding="utf-8")
            ledger["rewritten"].append({"file": rel, "paths": count, "at": stamp})
    if not dry_run and done:
        for entry in done:
            entry["rewritten_at"] = stamp
        _save_ledger(workspace, ledger)
    waiting = [r for r in step_one if not single_machine]
    if waiting:
        out(f"{len(waiting)} folder(s) {'would be' if dry_run else 'are'} at a temporary name. Let the sync "
            "settle on every machine, then run this again for step 2 (`--single-machine` does both steps "
            "in one run on a workspace that no sync tool carries).")
    elif not conflicts and dry_run:
        out(f"dry run: {len(step_two)} folder(s) would get their lowercase names and {total} path(s) "
            "would be rewritten; nothing was written")
    elif not conflicts:
        out(f"done: {len(step_two)} folder(s) at their lowercase names, {total} path(s) rewritten. "
            "Refresh the sources index next: `uv run python -m superagent.tools.sources_index refresh`.")
    return 1 if conflicts else 0


def run_validate(workspace: Path, *, out: Callable[[str], None] = print, **_ignored: Any) -> int:
    """0 when every project folder is at its lowercase name and no path waits to be rewritten."""
    rows = plan(workspace)
    waiting = [e for e in _load_ledger(workspace)["renames"] if not e.get("rewritten_at")]
    for row in rows:
        out(f"not done: Projects/{row['project']}/ holds {', '.join(row['found'])} ({row['state']})")
    for entry in waiting:
        if not any((r["project"], r["name"]) == (entry["project"], entry["name"]) for r in rows):
            out(f"not done: the paths of Projects/{entry['project']}/{entry['name']}/ wait to be rewritten")
    if not rows and not waiting:
        out("ok: every folder the framework names inside a project is lowercase")
    return 1 if rows or waiting else 0


def run_revert(workspace: Path, *, dry_run: bool = False, out: Callable[[str], None] = print,
               **_ignored: Any) -> int:
    """Undo what the ledger records: restore the rewritten files, then name each folder as it was.

    A folder goes back through the temporary name in ONE run, so on a synced
    checkout run it with the sync paused on the machines whose disks ignore
    letter case, or rename by hand in two steps. Returns 1 when a folder to
    restore is not where the ledger says.
    """
    ledger = _load_ledger(workspace)
    if not ledger["renames"] and not ledger["rewritten"]:
        out("nothing to revert: the ledger records no rename")
        return 0
    prefix = "would " if dry_run else ""
    failed = False
    for rel in sorted({r["file"] for r in ledger["rewritten"]}):
        backup = workspace / ORIGINALS_REL / rel
        if not backup.is_file():
            out(f"left: {rel} has no copy in {ORIGINALS_REL}/")
            continue
        out(f"{prefix}restore {rel}")
        if not dry_run:
            shutil.copy2(backup, workspace / rel)
    for entry in ledger["renames"]:
        project = workspace / "Projects" / entry["project"]
        temp = project / (entry["name"] + TEMP_SUFFIX)
        names = {p.name for p in project.iterdir() if p.is_dir()} if project.is_dir() else set()
        if entry["name"] in names:
            source = project / entry["name"]
        elif temp.name in names:
            source = temp
        else:
            out(f"left: Projects/{entry['project']}/{entry['name']}/ is not there")
            failed = True
            continue
        out(f"{prefix}rename Projects/{entry['project']}/{source.name}/ -> {entry['from']}/")
        if not dry_run:
            if source != temp:
                source.rename(temp)
            temp.rename(project / entry["from"])
    if not dry_run and not failed:
        (workspace / LEDGER_REL).unlink(missing_ok=True)
        shutil.rmtree(workspace / ORIGINALS_REL, ignore_errors=True)
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"migrate-{TO_VERSION}",
        description=f"Apply the {TO_VERSION} workspace migration (idempotent).")
    parser.add_argument("--workspace", type=Path, required=True,
                        help="Path to the workspace root (folder holding _memory/).")
    parser.add_argument("--framework", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Report only; write nothing.")
    parser.add_argument("--single-machine", action="store_true",
                        help="No sync tool carries this workspace: do both rename steps in one run.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_migration(args.workspace, dry_run=args.dry_run, single_machine=args.single_machine)


if __name__ == "__main__":
    sys.exit(main())
