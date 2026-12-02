# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Tests for the 0.36.0 migration helper: lowercase folders inside a project.

The helper renames a project's capital `Resources/`, `Sources/` and
`Workstreams/` in two steps through a temporary name, rewrites the full
paths in living files, and changes nothing in a workspace that is already
lowercase.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
import yaml

HELPERS = Path(__file__).resolve().parents[1] / "migrations" / "0.36.0"
TEMP = ".renaming-0.36.0"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"migration_0_36_0_{name}", HELPERS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mig = _load("migrate")

INFO = """# Kitchen
See `Projects/kitchen-reno/Resources/bids.md` and workspace/Projects/kitchen-reno/Sources/permit.pdf.
Left alone: Projects/kitchen-reno-2/Resources/x, Domains/Home/Resources/y, Sources/Home/z.pdf,
Projects/kitchen-reno/Resourcesful, Projects/kitchen-reno/workstreams/a.
"""


def _old_style(ws: Path) -> Path:
    """A project with the capital folders of a workspace older than 0.36.0."""
    project = ws / "Projects" / "kitchen-reno"
    for name in ("Resources/drafts", "Sources", "workstreams"):
        (project / name).mkdir(parents=True)
    (project / "Resources" / "bids.md").write_text("bids, kept in Projects/kitchen-reno/Resources/\n")
    (project / "info.md").write_text(INFO)
    (project / "history.md").write_text("#### 2026-01-05\nFiled Projects/kitchen-reno/Resources/bids.md\n")
    (ws / "Projects" / "garden" / "resources").mkdir(parents=True)
    (ws / "Domains" / "Home" / "Resources").mkdir(parents=True)
    (ws / "Domains" / "Home" / "sources.md").write_text("- Projects/kitchen-reno/Sources/permit.pdf\n")
    todo = ws / "_memory" / "todo.yaml"
    todo.write_text(todo.read_text() + "# note: Projects/kitchen-reno/Resources/bids.md\n")
    log = ws / "_memory" / "ingestion-log.yaml"
    log.write_text(log.read_text() + "# Projects/kitchen-reno/Resources/ as logged\n")
    return project


def _names(project: Path) -> list[str]:
    return sorted(p.name for p in project.iterdir() if p.is_dir())


def _run(ws: Path, **kwargs) -> tuple[int, list[str]]:
    lines: list[str] = []
    return mig.run_migration(ws, out=lines.append, **kwargs), lines


def test_a_workspace_that_is_lowercase_already_is_left_as_it_is(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    (ws / "Projects" / "garden" / "resources").mkdir(parents=True)
    (ws / "Domains" / "Home" / "Resources").mkdir(parents=True)
    before = sorted(p.as_posix() for p in ws.rglob("*"))
    for kwargs in ({"dry_run": True}, {}):
        code, lines = _run(ws, **kwargs)
        assert code == 0 and len(lines) == 1 and lines[0].startswith("nothing to do: no project holds")
    assert sorted(p.as_posix() for p in ws.rglob("*")) == before, "no rename, no ledger, no file"
    assert mig.run_validate(ws, out=lambda _line: None) == 0


def test_two_steps_through_a_temporary_name_then_the_paths(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    project = _old_style(ws)
    code, lines = _run(ws)
    assert code == 0
    assert _names(project) == ["resources" + TEMP, "sources" + TEMP, "workstreams"], "step 1 only"
    assert "2 folder(s) are at a temporary name. Let the sync settle on every machine" in lines[-1]
    assert (project / "info.md").read_text() == INFO, "paths wait for the lowercase name"
    assert mig.run_validate(ws, out=lambda _line: None) == 1

    code, lines = _run(ws)
    assert code == 0 and _names(project) == ["resources", "sources", "workstreams"]
    assert (project / "resources" / "bids.md").is_file() and (project / "resources" / "drafts").is_dir()
    assert (project / "info.md").read_text() == INFO.replace(
        "Projects/kitchen-reno/Resources/bids.md", "Projects/kitchen-reno/resources/bids.md").replace(
        "Projects/kitchen-reno/Sources/permit.pdf", "Projects/kitchen-reno/sources/permit.pdf"), (
        "the full paths of the renamed folders, and nothing that only looks like one")
    assert (ws / "Domains" / "Home" / "sources.md").read_text() == "- Projects/kitchen-reno/sources/permit.pdf\n"
    assert "Projects/kitchen-reno/resources/bids.md" in (ws / "_memory" / "todo.yaml").read_text()
    assert "Projects/kitchen-reno/Resources/bids.md" in (project / "history.md").read_text(), "history is left"
    assert "Projects/kitchen-reno/Resources/ as logged" in (ws / "_memory" / "ingestion-log.yaml").read_text()
    assert (ws / mig.ORIGINALS_REL / "Projects" / "kitchen-reno" / "info.md").read_text() == INFO
    ledger = yaml.safe_load((ws / mig.LEDGER_REL).read_text())
    assert [(r["name"], r["from"], bool(r["step2_at"]), bool(r["rewritten_at"])) for r in ledger["renames"]] == [
        ("resources", "Resources", True, True), ("sources", "Sources", True, True)]
    assert lines[-1].startswith("done: 2 folder(s) at their lowercase names, ")
    assert mig.run_validate(ws, out=lambda _line: None) == 0

    again, lines = _run(ws)
    assert again == 0 and lines[0].startswith("nothing to do"), "idempotent"


def test_single_machine_does_both_steps_and_a_dry_run_writes_nothing(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    project = _old_style(ws)
    code, lines = _run(ws, dry_run=True, single_machine=True)
    assert code == 0 and _names(project) == ["Resources", "Sources", "workstreams"]
    assert not (ws / mig.LEDGER_REL).exists() and (project / "info.md").read_text() == INFO
    assert "would rename Projects/kitchen-reno/Resources/ -> resources" + TEMP + "/ (step 1)" in lines
    assert "would rewrite 2 path(s) in Projects/kitchen-reno/info.md" in lines
    assert lines[-1].startswith("dry run: 2 folder(s) would get their lowercase names and 5 path(s)")
    code, _lines = _run(ws, single_machine=True)
    assert code == 0 and _names(project) == ["resources", "sources", "workstreams"]
    assert "Projects/kitchen-reno/resources/bids.md" in (project / "info.md").read_text()


def test_two_spellings_at_once_are_a_conflict_and_nothing_is_merged(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    project = _old_style(ws)
    (project / ("sources" + TEMP)).mkdir()
    code, lines = _run(ws, single_machine=True)
    assert code == 1
    assert any(line.startswith("conflict: Projects/kitchen-reno/ holds Sources, sources" + TEMP) for line in lines)
    assert "Sources" in _names(project) and "sources" + TEMP in _names(project), "left for a person"
    assert "resources" in _names(project), "the folder with no conflict is renamed"
    assert mig.run_validate(ws, out=lambda _line: None) == 1


def test_revert_restores_the_names_and_the_files(initialized_workspace: Path) -> None:
    ws = initialized_workspace
    project = _old_style(ws)
    assert _load("revert").main(["--workspace", str(ws)]) == 0, "nothing to revert yet"
    assert mig.main(["--workspace", str(ws), "--single-machine"]) == 0
    assert _load("validate").main(["--workspace", str(ws)]) == 0
    lines: list[str] = []
    assert mig.run_revert(ws, dry_run=True, out=lines.append) == 0
    assert "would rename Projects/kitchen-reno/resources/ -> Resources/" in lines
    assert _names(project) == ["resources", "sources", "workstreams"]
    assert mig.run_revert(ws, out=lines.append) == 0
    assert _names(project) == ["Resources", "Sources", "workstreams"]
    assert (project / "info.md").read_text() == INFO
    assert not (ws / mig.LEDGER_REL).exists() and not (ws / mig.ORIGINALS_REL).exists()


def test_no_workspace_is_an_error(tmp_path: Path) -> None:
    code, lines = _run(tmp_path)
    assert code == 1 and "is no workspace" in lines[0]


@pytest.mark.parametrize("text, hit", [
    ("Projects/kitchen-reno/Resources", True), ("`Projects/kitchen-reno/Resources/`", True),
    ("workspace/Projects/kitchen-reno/Resources/a.md", True), ("(Projects/kitchen-reno/Resources)", True),
    ("Projects/kitchen-reno/Resources-old", False), ("Projects/kitchen-reno/Resourcesx", False),
    ("Projects/kitchen-reno-2/Resources", False), ("my-Projects/kitchen-reno/Resources", False),
    ("Projects/kitchen-reno/resources", False),
])
def test_only_the_full_path_of_the_renamed_folder_matches(text: str, hit: bool) -> None:
    assert bool(mig.reference_pattern("kitchen-reno", "Resources").search(text)) is hit
