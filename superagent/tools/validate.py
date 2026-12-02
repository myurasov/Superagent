#!/usr/bin/env -S UV_PROJECT_ENVIRONMENT=.venv uv run python
# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Validate Superagent workspace memory files against expected schema.

Loads every YAML file under `<workspace>/_memory/`, verifies:
  - it parses
  - top-level `schema_version` is present and matches the framework's expected version
  - top-level keys match the template's top-level keys (no typos)
  - every list-of-rows file has at most one empty placeholder row
  - `watchlist-state.yaml` (when present) carries a `watchers` mapping

Then validates the watcher registry (`Sources/Watchlist/`, or
`config.preferences.watchlist.path`; per contracts/watchlist.md): every
top-level `.ref.md` there is a WATCHER DEFINITION (`ref_version: 2`) and must
carry frontmatter with a `watch:` mapping whose `pack` names a known pack or
whose `type` is a built-in detect type with its locator present
(`watch.url` / `watch.path` / `watch.cmd` / `watch.prompt`). The retired
0.19.0 reference keys (`kind`, `source`, `ttl_minutes`, `sensitive`,
`auth_ref`, `chunk_for_large`, `normalized_at`) are rejected with a pointer
at the 0.20.0 migration. The filename stem lowercased is the watcher id
(`^[a-z0-9][a-z0-9_-]{0,62}$`); two files whose lowercase stems collide are
an error. `index_query` is reserved and rejected. A missing registry folder
is fine (feature off).

Soft checks (WARNINGS — reported, never affect the exit code):
  - `interaction-log.yaml` rows whose `skill` value is not a skill manifest
    stem (`superagent/skills/<stem>.md` or `<workspace>/_custom/skills/<stem>.md`);
    the legacy `superagent-<stem>` alias is counted separately as "prefixed".
  - `interaction-log.yaml` rows already written in the canonical shape (no
    legacy `timestamp` key) that lack `id` / `ts` / `skill`.
  - `action-signals.yaml` rows missing `id` / `captured_at` / `target` / `kind`
    / `status`, with `target`, `kind` or `status` outside the template enums,
    or carrying a `disposition` key; `personal-signals.yaml` rows missing
    `id` / `captured_at` / `category` / `status` or with `category`, `source`
    or `status` off-enum. New rows come from `tools/signals.py`.
  - a stray `.ref.md` outside the registry (document metadata belongs in
    `<doc>.<ext>.meta.md`), or a `.ref.txt` anywhere (no longer supported).
  Legacy rows are append-only history and are never rewritten; the warnings
  exist so drift in NEW appends is visible (per contracts/events-stream.md
  § "Canonical row shape").

Reports findings to stdout. Exit code 0 if all clean, 1 if any errors.

Usage:
  uv run python superagent/tools/validate.py [--workspace PATH] [--framework PATH]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from superagent.tools.syncnames import is_sync_artifact

# Files that have a top-level `<key>` whose value is a list of rows.
LIST_FILES: dict[str, str] = {
    "todo.yaml": "tasks",
    "domains-index.yaml": "domains",
    "contacts.yaml": "contacts",
    "assets-index.yaml": "assets",
    "accounts-index.yaml": "accounts",
    "bills.yaml": "bills",
    "subscriptions.yaml": "subscriptions",
    "appointments.yaml": "appointments",
    "important-dates.yaml": "dates",
    "documents-index.yaml": "documents",
    "interaction-log.yaml": "entries",
    "ingestion-log.yaml": "runs",
    "insights.yaml": "insights",
    "procedures.yaml": "entries",
    "personal-signals.yaml": "signals",
    "action-signals.yaml": "signals",
    "supertailor-suggestions.yaml": "suggestions",
    "agents.yaml": "agents",
    "asks.yaml": "asks",
}

# ------------------------------------------------------- watchlist schema
# Shared by this validator, `tools/watchlist.py`, `tools/sources_index.py`
# and the migrations (0.19.0, 0.20.0). The watchlist tool owns the runtime
# semantics (contracts/watchlist.md); these are the names.

WATCHLIST_STATE = "watchlist-state.yaml"
# Top-level keys the tool writes to the state singleton (`save_state`); always allowed.
WATCHLIST_STATE_TOP_KEYS = frozenset({"schema_version", "last_updated", "watchers"})
DEFAULT_WATCHLIST_PATH = "Sources/Watchlist"
# A registry file is `<name>.ref.md` (id = stem lowercased; `enable` writes Title_Case
# names, a hand-written ref keeps the casing the user chose); a document sidecar is
# `<doc>.<ext>.meta.md`.
REF_SUFFIX = ".ref.md"
META_SUFFIX = ".meta.md"
# The ref schema this release reads. 1 = the 0.19.0 "reference + watch block"
# shape (kind / source / ttl_minutes ...), converted by the 0.20.0 migration.
REF_VERSION = 2
LEGACY_REF_MIGRATION = "0.20.0"
# Frontmatter keys of the retired pull-on-demand reference model. A ref that
# still carries one is rejected on load with a pointer at the migration.
LEGACY_REF_KEYS = frozenset({
    "kind", "source", "ttl_minutes", "sensitive", "auth_ref", "chunk_for_large", "normalized_at",
})
# Every top-level key a `ref_version: 2` file may carry.
REF_TOP_KEYS = frozenset({
    "ref_version", "title", "description",
    "related_domain", "related_project", "related_asset", "related_account",
    "tags", "added_by", "added_at", "watch",
})
# Watcher id = filename stem lowercased = state key = `watch:<id>` handle.
WATCH_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
WATCH_ID_RE = re.compile(WATCH_ID_PATTERN)
# Detect types the schema layer knows in this release (built-in + pack-provided).
WATCH_TYPES = frozenset({"url", "path", "cmd", "subagent", "gmail", "harvest"})
# Detect types implemented inside `tools/watchlist.py`; anything else (e.g.
# `gmail`) is provided by a pack's handler.py and needs `watch.pack`.
WATCH_BUILTIN_TYPES = frozenset({"url", "path", "cmd", "subagent", "harvest"})
# Which `watch.` key carries the locator for each detect type. A bare
# (packless) watcher must set it; a pack instance supplies it via `params`.
WATCH_LOCATOR_KEY = {
    "url": "url", "path": "path", "cmd": "cmd", "subagent": "prompt", "gmail": "query",
}
# Reserved enum slot; the loader rejects it with "not implemented in this release".
WATCH_RESERVED_TYPES = frozenset({"index_query"})
# Packs that ship in core (`superagent/watchers/<id>/pack.yaml`). Discovery
# reads the folders when they exist; this set is the fallback so validation
# does not depend on the pack tree being present.
DEFAULT_WATCH_PACKS = frozenset({"simplefin", "gmail", "url", "cmd", "path", "subagent"})
# LEGACY (0.19.0 ref schema). Ref `kind` -> the detect type it implied when
# `watch.type` / `watch.pack` were absent. Retained ONLY for migrations that
# convert `ref_version: 1` files (kind -> watch.type); neither the tool nor
# this validator defaults from `kind` any more -- `watch.pack` or `watch.type`
# is required.
WATCH_TYPE_BY_REF_KIND = {
    "url": "url", "cli": "cmd", "file": "path", "manual": "subagent",
}
WATCH_CAPTURE_MODES = frozenset({"manual", "automatic"})
WATCH_SCALAR_KEYS = {
    # key: (allowed python types, allow None)
    "enabled": ((bool,), False),
    "evict_after_days": ((int,), True),
    "min_check_interval_minutes": ((int,), True),
    "min_change_interval_minutes": ((int,), True),
    "expires": ((str,), True),
    "schedule": ((str,), True),
    "selector": ((str,), True),
    "url": ((str,), True),
    "path": ((str,), True),
    "cmd": ((str,), True),
    "prompt": ((str,), True),
    "query": ((str,), True),
}


def load_yaml(path: Path) -> tuple[Any, str | None]:
    """Load a YAML file. Return (data, error_message)."""
    try:
        with path.open() as fh:
            return yaml.safe_load(fh), None
    except (OSError, yaml.YAMLError) as exc:
        return None, str(exc)


def get_template_keys(framework: Path, filename: str) -> set[str] | None:
    """Get the top-level keys from the template version of `filename`."""
    template = framework / "templates" / "memory" / filename
    if not template.exists():
        return None
    data, err = load_yaml(template)
    if err or not isinstance(data, dict):
        return None
    return set(data.keys())


def is_placeholder_row(row: Any) -> bool:
    """True for a template placeholder row (every value empty / null / zero)."""
    return isinstance(row, dict) and all(
        v in (None, "", [], {}, 0) for v in row.values()
    )


def validate_data(name: str, data: Any, framework: Path) -> list[str]:
    """Validate already-loaded memory data for file `name`. Returns error strings."""
    errors: list[str] = []
    if data is None:
        errors.append(f"{name}: file is empty (expected at least schema_version)")
        return errors
    if not isinstance(data, dict):
        errors.append(f"{name}: top-level must be a mapping, got {type(data).__name__}")
        return errors
    if "schema_version" not in data:
        errors.append(f"{name}: missing required key 'schema_version'")
    schema = schema_name(name)
    template_keys = get_template_keys(framework, schema)
    if name == WATCHLIST_STATE:
        template_keys = (template_keys or set()) | WATCHLIST_STATE_TOP_KEYS
    if template_keys is not None:
        actual = set(data.keys())
        unexpected = actual - template_keys
        if unexpected:
            errors.append(
                f"{name}: unexpected top-level keys {sorted(unexpected)} "
                f"(template has {sorted(template_keys)})"
            )
    list_key = LIST_FILES.get(schema)
    if list_key and list_key in data:
        rows = data[list_key]
        if not isinstance(rows, list):
            errors.append(
                f"{name}: top-level '{list_key}' must be a list, "
                f"got {type(rows).__name__}"
            )
        else:
            empty_rows = [i for i, row in enumerate(rows) if is_placeholder_row(row)]
            if len(empty_rows) > 1:
                errors.append(
                    f"{name}: {len(empty_rows)} placeholder rows found "
                    f"(at most 1 expected for templates)"
                )
    if name == WATCHLIST_STATE:
        errors.extend(check_watchlist_state(data, name))
    return errors


def check_watchlist_state(data: dict[str, Any], name: str = WATCHLIST_STATE) -> list[str]:
    """`watchlist-state.yaml` is a state-shape singleton: `watchers` is a mapping of mappings."""
    errors: list[str] = []
    watchers = data.get("watchers")
    if watchers is None:
        errors.append(f"{name}: missing required key 'watchers' (use `watchers: {{}}`)")
        return errors
    if not isinstance(watchers, dict):
        errors.append(f"{name}: 'watchers' must be a mapping keyed by watcher id, "
                      f"got {type(watchers).__name__}")
        return errors
    for wid, row in watchers.items():
        if not isinstance(wid, str) or not wid:
            errors.append(f"{name}: watcher key {wid!r} must be a non-empty string id")
        if not isinstance(row, dict):
            errors.append(f"{name}: watchers.{wid} must be a mapping, got {type(row).__name__}")
    return errors


# ------------------------------------------------------- watchlist registry

def watchlist_path(workspace: Path) -> Path:
    """`<workspace>/<config.preferences.watchlist.path>` (default `Sources/Watchlist`)."""
    rel = DEFAULT_WATCHLIST_PATH
    cfg, err = load_yaml(workspace / "_memory" / "config.yaml")
    if not err and isinstance(cfg, dict):
        prefs = cfg.get("preferences")
        wl = prefs.get("watchlist") if isinstance(prefs, dict) else None
        if isinstance(wl, dict) and isinstance(wl.get("path"), str) and wl["path"].strip():
            rel = wl["path"].strip()
    return workspace / rel


def known_watch_packs(framework: Path, workspace: Path | None) -> set[str]:
    """Pack ids: `superagent/watchers/*/pack.yaml` + `<workspace>/_custom/watchers/*/pack.yaml`.

    Falls back to `DEFAULT_WATCH_PACKS` when neither tree exists, so validation
    does not depend on the pack folders having landed.
    """
    packs: set[str] = set()
    roots = [framework / "watchers"]
    if workspace is not None:
        roots.append(workspace / "_custom" / "watchers")
    for root in roots:
        if not root.is_dir():
            continue
        for pack in root.glob("*/pack.yaml"):
            if not pack.parent.name.startswith("_"):
                packs.add(pack.parent.name)
    return packs or set(DEFAULT_WATCH_PACKS)


def is_ref_name(name: str) -> bool:
    """True for `<stem>.ref.md`, matched case-insensitively (`X.Ref.MD` counts)."""
    return (name.lower().endswith(REF_SUFFIX) and len(name) > len(REF_SUFFIX)
            and not is_sync_artifact(name))


def ref_stem(name: str) -> str:
    """`Home_Assistant-Hub.ref.md` -> `Home_Assistant-Hub` (suffix matched case-insensitively)."""
    return name[: -len(REF_SUFFIX)] if is_ref_name(name) else Path(name).stem


def watch_id_from_stem(stem: str) -> str:
    """The watcher id for a filename stem: lowercased (`Simplefin` -> `simplefin`)."""
    return stem.lower()


def title_case_id(watcher_id: str) -> str:
    """The filename stem the TOOL writes for an id: each `_` / `-` token's first letter upper.

    `simplefin` -> `Simplefin`; `home_assistant-hub` -> `Home_Assistant-Hub`.
    Digits are left alone (`2fa_codes` -> `2fa_Codes`). Idempotent. This is
    `enable`'s naming convention, not a rule for user-authored refs: `ha.ref.md`
    and `HA.ref.md` are both valid names for the watcher `ha`, and nothing
    validates or warns on their casing.
    """
    return re.sub(r"(^|[_-])([a-z])", lambda m: m.group(1) + m.group(2).upper(),
                  watcher_id.lower())


def watch_ref_files(registry: Path) -> list[Path]:
    """Every top-level `*.ref.md` in the registry folder — exactly what the tool loads.

    Matches `tools/watchlist.py`'s scan: suffix matched case-insensitively, no
    sub-folders, and `README.md` / `.meta.md` files are not watchers.
    """
    if not registry.is_dir():
        return []
    return sorted((p for p in registry.iterdir() if p.is_file() and is_ref_name(p.name)),
                  key=lambda p: p.name.lower())


def check_ref_frontmatter(fm: Any, packs: set[str], label: str) -> list[str]:
    """Schema-check one `ref_version: 2` frontmatter mapping (a watcher definition).

    Legacy 0.19.0 reference keys are rejected by name, pointing at the 0.20.0
    migration; the `watch:` block is then checked by `check_watch_block`.
    """
    if not isinstance(fm, dict):
        return [f"{label}: frontmatter must be a mapping, got {type(fm).__name__}"]
    errors: list[str] = []
    legacy = [k for k in fm if k in LEGACY_REF_KEYS]
    if legacy:
        errors.append(
            f"{label}: legacy reference key(s) {', '.join(repr(k) for k in legacy)} — since "
            f"{LEGACY_REF_MIGRATION} a .ref.md is a watcher definition only (ref_version "
            f"{REF_VERSION}); run the {LEGACY_REF_MIGRATION} migration (`migrate`) or move the "
            "locator into watch: (url: / path: / cmd: / prompt: / query:)"
        )
    version = fm.get("ref_version")
    if version is None:
        errors.append(f"{label}: ref_version: {REF_VERSION} is required (a .ref.md is a watcher "
                      f"definition; a ref written before {LEGACY_REF_MIGRATION} is converted by "
                      f"the {LEGACY_REF_MIGRATION} migration)")
    elif version != REF_VERSION:
        errors.append(f"{label}: ref_version {version!r} is not {REF_VERSION}; run the "
                      f"{LEGACY_REF_MIGRATION} migration (`migrate`) to convert this ref")
    unknown = sorted(str(k) for k in fm if k not in REF_TOP_KEYS and k not in LEGACY_REF_KEYS)
    if unknown:
        errors.append(f"{label}: unknown frontmatter key(s) {', '.join(repr(k) for k in unknown)} "
                      f"(ref_version {REF_VERSION} allows {', '.join(sorted(REF_TOP_KEYS))})")
    if "watch" not in fm or fm["watch"] is None:
        errors.append(f"{label}: registry ref has no 'watch:' block (set watch.pack or watch.type)")
    else:
        errors.extend(check_watch_block(fm["watch"], packs, label))
    return errors


def check_watch_block(watch: Any, packs: set[str], label: str) -> list[str]:
    """Schema-check one `watch:` mapping. Returns error strings (empty = clean).

    `watch.pack` or `watch.type` is required (nothing defaults from a ref
    `kind` any more). A bare watcher must be a built-in type and carry its
    locator (`WATCH_LOCATOR_KEY`) inside the block.
    """
    errors: list[str] = []
    if not isinstance(watch, dict):
        return [f"{label}: 'watch' must be a mapping, got {type(watch).__name__}"]
    pack = watch.get("pack")
    wtype = watch.get("type")
    if pack is not None:
        if not isinstance(pack, str) or pack not in packs:
            errors.append(f"{label}: watch.pack {pack!r} is not a known pack "
                          f"({', '.join(sorted(packs))})")
    elif wtype is None:
        errors.append(f"{label}: watch.pack or watch.type is required")
    elif wtype in WATCH_RESERVED_TYPES:
        errors.append(f"{label}: watch.type {wtype!r} is reserved and not implemented "
                      "in this release")
    elif wtype not in WATCH_TYPES:
        errors.append(f"{label}: watch.type {wtype!r} is not a shipped detect type "
                      f"({', '.join(sorted(WATCH_TYPES))})")
    elif wtype == "harvest":
        errors.append(f"{label}: watch.type 'harvest' needs a pack (set watch.pack)")
    elif wtype not in WATCH_BUILTIN_TYPES:
        errors.append(f"{label}: watch.type {wtype!r} is provided by a pack, not built in; "
                      f"set watch.pack: {wtype}")
    else:
        locator = WATCH_LOCATOR_KEY[wtype]
        if not (isinstance(watch.get(locator), str) and watch[locator].strip()):
            errors.append(f"{label}: a bare {wtype} watcher needs watch.{locator}")
    for key, (types, nullable) in WATCH_SCALAR_KEYS.items():
        if key not in watch:
            continue
        v = watch[key]
        if v is None and nullable:
            continue
        if isinstance(v, bool) and bool not in types:
            errors.append(f"{label}: watch.{key} must be {'/'.join(t.__name__ for t in types)}")
        elif not isinstance(v, types):
            errors.append(f"{label}: watch.{key} must be {'/'.join(t.__name__ for t in types)}"
                          f"{' or null' if nullable else ''}, got {type(v).__name__}")
    if "cycles" in watch:
        # Mirrors the loader: `null` = no cycles, a bare string = a one-item list.
        cyc = watch["cycles"]
        if isinstance(cyc, str):
            cyc = [cyc]
        if cyc is not None and not (isinstance(cyc, list) and all(isinstance(c, str) for c in cyc)):
            errors.append(f"{label}: watch.cycles must be a list of cadence names (or one name, or null)")
    if "capture_mode" in watch and watch["capture_mode"] not in WATCH_CAPTURE_MODES:
        errors.append(f"{label}: watch.capture_mode must be one of "
                      f"{sorted(WATCH_CAPTURE_MODES)}, got {watch['capture_mode']!r}")
    for key in ("params", "ignore_patterns"):
        if key in watch and watch[key] is not None:
            want = dict if key == "params" else list
            if not isinstance(watch[key], want):
                errors.append(f"{label}: watch.{key} must be a {want.__name__}")
    return errors


#: The folders the framework names inside `Projects/<slug>/`. Every folder
#: inside a project is lowercase (contracts/projects.md). A workspace older
#: than 0.36.0 may still hold a capital spelling until its migration ran, so
#: readers find these folders in any letter case (`project_dirs`).
PROJECT_SOURCES_DIR = "sources"
PROJECT_RESOURCES_DIR = "resources"
#: Folder names of a project whose capital spelling the 0.36.0 migration renames.
PROJECT_FOLDER_NAMES = (PROJECT_RESOURCES_DIR, PROJECT_SOURCES_DIR, "workstreams")
PROJECT_FOLDER_MIGRATION = "0.36.0"


def project_dirs(project: Path, name: str) -> list[Path]:
    """The folders of `project` named `name` in any letter case, by their names on disk.

    One entry on a disk that ignores letter case. On a disk that keeps it, a
    project that holds both spellings yields both, the lowercase one first.
    """
    if not project.is_dir():
        return []
    found = [p for p in project.iterdir() if p.is_dir() and p.name.lower() == name]
    return sorted(found, key=lambda p: (p.name != name, p.name))


def _sources_roots(workspace: Path) -> list[Path]:
    """`Sources/` plus every project's `sources/` and `resources/` (payment
    confirmations and their sidecars live under `resources/`, per
    contracts/payment-confirmations.md)."""
    roots = [workspace / "Sources"]
    projects = workspace / "Projects"
    if projects.is_dir():
        for p in sorted(projects.iterdir()):
            for sub in (PROJECT_SOURCES_DIR, PROJECT_RESOURCES_DIR):
                roots.extend(project_dirs(p, sub))
    return [r for r in roots if r.is_dir()]


def project_folder_warnings(workspace: Path) -> list[str]:
    """Soft check: a folder the framework names inside a project is spelled with a capital.

    Inside `Projects/<slug>/` every folder is lowercase. The tools still read
    a capital `Resources/` or `Sources/`, so this is a warning: the
    0.36.0 migration renames them (in two steps, for a synced checkout).
    """
    warnings: list[str] = []
    projects = workspace / "Projects"
    if not projects.is_dir():
        return warnings
    for project in sorted(p for p in projects.iterdir() if p.is_dir()):
        for name in PROJECT_FOLDER_NAMES:
            for folder in project_dirs(project, name):
                if folder.name != name:
                    warnings.append(
                        f"{folder.relative_to(workspace).as_posix()}/: a folder inside a project is "
                        f"lowercase (`{name}/`); the {PROJECT_FOLDER_MIGRATION} migration renames it")
    return warnings


def stray_ref_warnings(workspace: Path, registry: Path) -> list[str]:
    """Soft checks over `Sources/` trees: `.ref.md` outside the registry, any `.ref.txt`.

    Since 0.20.0 every `.ref.md` is a watcher and lives in the registry;
    document metadata is `<doc>.<ext>.meta.md`. `.ref.txt` is not read by
    anything any more.
    """
    warnings: list[str] = []
    registry_resolved = registry.resolve() if registry.exists() else registry
    for root in _sources_roots(workspace):
        for path in sorted(root.rglob("*")):
            if not path.is_file() or is_sync_artifact(path):
                continue
            rel = path.relative_to(workspace).as_posix()
            name = path.name.lower()
            if name.endswith(".ref.txt"):
                warnings.append(f"{rel}: `.ref.txt` is no longer supported ({LEGACY_REF_MIGRATION}); "
                                "convert it to a watcher ref in the registry or delete it")
            elif is_ref_name(path.name) and path.parent.resolve() != registry_resolved:
                stem = ref_stem(path.name)
                # A legacy `<doc>.<ext>.ref.md` sidecar sitting next to its document: name the rename.
                hint = (f"rename it to `{stem}{META_SUFFIX}`" if (path.parent / stem).is_file()
                        else f"document metadata belongs in <doc>.<ext>{META_SUFFIX}")
                warnings.append(
                    f"{rel}: stray .ref.md outside the registry — a .ref.md is a watcher "
                    f"definition ({registry.relative_to(workspace).as_posix()}/); {hint}"
                )
    return warnings


def validate_watchlist_refs(workspace: Path, framework: Path,
                            ) -> tuple[list[str], list[str], list[str]]:
    """Validate every ref in the registry. Returns (ok_labels, errors, warnings).

    Errors: schema (`check_ref_frontmatter`), an id that fails
    `WATCH_ID_PATTERN` once lowercased, two files whose lowercase stems
    collide. Warnings: `stray_ref_warnings` over the Sources trees. A
    filename's casing is the user's choice and is never warned about
    (`ha.ref.md`, `HA.ref.md` and `Ha.ref.md` are all the watcher `ha`).
    """
    from superagent.tools.sources_index import parse_canonical_ref

    registry = watchlist_path(workspace)
    refs = watch_ref_files(registry)
    warnings = stray_ref_warnings(workspace, registry) + project_folder_warnings(workspace)
    if not refs:
        return [], [], warnings
    packs = known_watch_packs(framework, workspace)
    oks: list[str] = []
    errors: list[str] = []
    by_id: dict[str, list[Path]] = {}
    for ref in refs:
        by_id.setdefault(watch_id_from_stem(ref_stem(ref.name)), []).append(ref)
    for ref in refs:
        label = ref.relative_to(workspace).as_posix()
        stem = ref_stem(ref.name)
        wid = watch_id_from_stem(stem)
        if not WATCH_ID_RE.match(wid):
            errors.append(f"{label}: id {wid!r} (filename stem, lowercased) must match "
                          f"{WATCH_ID_PATTERN}: lowercase letters, digits, `_` and `-` only")
            continue
        siblings = by_id[wid]
        if len(siblings) > 1:
            errors.append(f"{label}: watcher id {wid!r} is claimed by "
                          f"{len(siblings)} files ({', '.join(p.name for p in siblings)}); "
                          "ids resolve case-insensitively — rename one")
            continue
        fm, _body = parse_canonical_ref(ref)
        if fm is None:
            errors.append(f"{label}: missing or unparseable YAML frontmatter (`---` block)")
            continue
        errs = check_ref_frontmatter(fm, packs, label)
        if errs:
            errors.extend(errs)
        else:
            oks.append(label)
    return oks, errors, warnings


def validate_file(path: Path, framework: Path) -> list[str]:
    """Validate one memory file. Returns list of error strings (empty = clean)."""
    data, err = load_yaml(path)
    if err:
        return [f"{path.name}: parse failed: {err}"]
    return validate_data(path.name, data, framework)


# ------------------------------------------------ interaction-log soft checks

INTERACTION_LOG = "interaction-log.yaml"
#: Folder of the per-machine interaction-log files (`<machine>.yaml`), each
#: checked by the rules of the single file older workspaces carry.
INTERACTION_LOG_DIR = "interaction-log"


def schema_name(label: str) -> str:
    """The file name whose rules apply to `label` (a path relative to `_memory/`).

    `interaction-log/<machine>.yaml` follows the `interaction-log.yaml` rules;
    every other label is its own schema name.
    """
    parts = label.split("/")
    if len(parts) == 2 and parts[0] == INTERACTION_LOG_DIR and parts[1].endswith(".yaml"):
        return INTERACTION_LOG
    return label


def memory_yaml_files(memory_dir: Path) -> list[Path]:
    """Every memory file to validate: `_memory/*.yaml` plus each machine's interaction log.

    Sync conflict copies and files still arriving are left out: they are not
    memory files (`tools/heal.py` merges or reports them).
    """
    files = sorted(p for p in memory_dir.glob("*.yaml") if not is_sync_artifact(p))
    per_machine = memory_dir / INTERACTION_LOG_DIR
    if per_machine.is_dir():
        files.extend(sorted(p for p in per_machine.glob("*.yaml")
                            if not is_sync_artifact(p) and not p.name.startswith(("_", "."))))
    return files
LEGACY_SKILL_PREFIX = "superagent-"
CANONICAL_ILOG_KEYS = ("id", "ts", "skill")
PREVIEW_LIMIT = 8


def skill_stems(framework: Path, workspace: Path | None) -> set[str]:
    """Skill manifest stems: `superagent/skills/*.md` plus `<workspace>/_custom/skills/*.md`.

    A stem is the `.md` filename without its suffix (`migrate`, `browserctl`,
    `browserctl.<app>`). Underscore-prefixed framework files (`_manifest.yaml`,
    `_template.md`) are not skills.
    """
    stems: set[str] = set()
    framework_skills = framework / "skills"
    if framework_skills.is_dir():
        stems.update(
            p.stem for p in framework_skills.glob("*.md")
            if not p.name.startswith("_") and not is_sync_artifact(p)
        )
    if workspace is not None:
        custom_skills = workspace / "_custom" / "skills"
        if custom_skills.is_dir():
            stems.update(
                p.stem for p in custom_skills.glob("*.md")
                if not p.name.startswith("_") and not is_sync_artifact(p)
            )
    return stems


def _preview(values: dict[str, int]) -> str:
    items = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = ", ".join(f"{v!r} x{n}" for v, n in items[:PREVIEW_LIMIT])
    if len(items) > PREVIEW_LIMIT:
        shown += f", ... (+{len(items) - PREVIEW_LIMIT} more)"
    return shown


def check_interaction_log(rows: Any, stems: set[str], name: str = INTERACTION_LOG) -> list[str]:
    """Soft-check interaction-log rows. Returns WARNING strings (never errors).

    - `skill` values that are neither a stem nor null -> "not a skill stem".
    - `superagent-<stem>` values -> reported separately as the legacy prefixed alias.
    - Rows already in the canonical shape (no legacy `timestamp` key) that lack
      any of `id` / `ts` / `skill` -> "new-shape row(s) missing ...".

    Legacy `timestamp` / `type` / `subject` rows are append-only history:
    their shape is never flagged, only their `skill` value if they carry one.
    """
    if not isinstance(rows, list):
        return []
    unknown: dict[str, int] = {}
    prefixed: dict[str, int] = {}
    incomplete: list[int] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or is_placeholder_row(row):
            continue
        if "skill" in row and row["skill"] is not None:
            value = row["skill"]
            text = value if isinstance(value, str) else repr(value)
            if text in stems:
                pass
            elif (
                isinstance(value, str)
                and text.startswith(LEGACY_SKILL_PREFIX)
                and text[len(LEGACY_SKILL_PREFIX):] in stems
            ):
                prefixed[text] = prefixed.get(text, 0) + 1
            else:
                unknown[text] = unknown.get(text, 0) + 1
        if "timestamp" not in row:
            missing = [k for k in CANONICAL_ILOG_KEYS if k not in row]
            if missing:
                incomplete.append(i)
    warnings: list[str] = []
    if unknown:
        warnings.append(
            f"{name}: {sum(unknown.values())} row(s) use a 'skill' value that is not "
            f"a skill stem (framework or _custom overlay): {_preview(unknown)}"
        )
    if prefixed:
        warnings.append(
            f"{name}: {sum(prefixed.values())} row(s) use the legacy prefixed "
            f"'superagent-<stem>' skill alias: {_preview(prefixed)}"
        )
    if incomplete:
        shown = ", ".join(str(i) for i in incomplete[:PREVIEW_LIMIT])
        if len(incomplete) > PREVIEW_LIMIT:
            shown += f", ... (+{len(incomplete) - PREVIEW_LIMIT} more)"
        warnings.append(
            f"{name}: {len(incomplete)} new-shape row(s) missing one of "
            f"{'/'.join(CANONICAL_ILOG_KEYS)} (row index {shown})"
        )
    return warnings


# ------------------------------------------------------ signal-file soft checks
# Enums from templates/memory/action-signals.yaml and personal-signals.yaml
# (also the vocabulary tools/signals.py writes with).

ACTION_SIGNALS = "action-signals.yaml"
PERSONAL_SIGNALS = "personal-signals.yaml"
SIGNAL_TARGETS = ("tailor", "superagent")
SIGNAL_KINDS = ("explicit", "ambient", "artifact-critique", "artifact-rework", "correction",
                "wish", "frustration")
SIGNAL_STATUSES = ("captured", "processed", "declined")
#: "Open" everywhere = status NOT in this set (an off-enum status still counts as open).
SIGNAL_CLOSED_STATUSES = ("processed", "declined")
SIGNAL_REQUIRED_KEYS = ("id", "captured_at", "target", "kind", "status")
PSIG_CATEGORIES = ("fitness", "nutrition", "sleep", "mental-health", "relationships", "parenting",
                   "finances", "learning", "productivity", "mindfulness", "other")
PSIG_SOURCES = ("self-reflection", "partner-feedback", "family-feedback", "pattern-noticed")
PSIG_STATUSES = ("open", "practicing", "internalised", "deferred", "discarded")
PSIG_REQUIRED_KEYS = ("id", "captured_at", "category", "status")


def _row_label(row: dict[str, Any], index: int) -> str:
    return str(row["id"]) if row.get("id") else f"#{index}"


def _labels(labels: list[str]) -> str:
    shown = ", ".join(labels[:PREVIEW_LIMIT])
    if len(labels) > PREVIEW_LIMIT:
        shown += f", ... (+{len(labels) - PREVIEW_LIMIT} more)"
    return shown


def _check_signal_rows(rows: Any, name: str, required: tuple[str, ...],
                       enums: dict[str, tuple[str, ...]], banned: tuple[str, ...] = ()) -> list[str]:
    """Shared row checks: required keys present and non-empty, enum fields in range, banned keys absent.

    The template's example row (no id, no content) is skipped like any placeholder.
    """
    if not isinstance(rows, list):
        return []
    missing: list[str] = []
    off: dict[str, dict[str, int]] = {field: {} for field in enums}
    flagged: dict[str, list[str]] = {key: [] for key in banned}
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or is_placeholder_row(row):
            continue
        if row.get("id") is None and not row.get("captured_at") and not row.get("trigger_phrase"):
            continue  # the template's example row (id / captured_at null, empty text)
        label = _row_label(row, i)
        if any(row.get(k) in (None, "") for k in required):
            missing.append(label)
        for field, allowed in enums.items():
            value = row.get(field)
            if value not in (None, "") and value not in allowed:
                text = value if isinstance(value, str) else repr(value)
                off[field][text] = off[field].get(text, 0) + 1
        for key in banned:
            if key in row:
                flagged[key].append(label)
    warnings: list[str] = []
    if missing:
        warnings.append(f"{name}: {len(missing)} row(s) missing one of {'/'.join(required)} "
                        f"({_labels(missing)})")
    for field, values in off.items():
        if values:
            warnings.append(f"{name}: {sum(values.values())} row(s) with `{field}` outside "
                            f"{{{', '.join(enums[field])}}}: {_preview(values)}")
    for key, labels in flagged.items():
        if labels:
            warnings.append(f"{name}: {len(labels)} row(s) carry a non-schema `{key}` key "
                            f"(use `status`): {_labels(labels)}")
    return warnings


def check_action_signals(rows: Any, name: str = ACTION_SIGNALS) -> list[str]:
    """Soft-check action-signal rows against templates/memory/action-signals.yaml (WARNINGS only)."""
    return _check_signal_rows(
        rows, name, SIGNAL_REQUIRED_KEYS,
        {"target": SIGNAL_TARGETS, "kind": SIGNAL_KINDS, "status": SIGNAL_STATUSES},
        banned=("disposition",),
    )


def check_personal_signals(rows: Any, name: str = PERSONAL_SIGNALS) -> list[str]:
    """Soft-check personal-signal rows against templates/memory/personal-signals.yaml (WARNINGS only)."""
    return _check_signal_rows(
        rows, name, PSIG_REQUIRED_KEYS,
        {"category": PSIG_CATEGORIES, "source": PSIG_SOURCES, "status": PSIG_STATUSES},
    )


# Enums from templates/memory/asks.yaml (the writer is tools/asks.py).
ASKS = "asks.yaml"
ASK_STATUSES = ("open", "answered", "expired", "withdrawn")
ASK_TIERS = ("approve", "prepare", "owner")
ASK_REQUIRED_KEYS = ("id", "asked_at", "agent", "question", "status")


def check_asks(rows: Any, name: str = ASKS) -> list[str]:
    """Soft-check ask rows against templates/memory/asks.yaml (WARNINGS only)."""
    if not isinstance(rows, list):
        return []
    missing: list[str] = []
    off: dict[str, dict[str, int]] = {"status": {}, "tier": {}}
    enums = {"status": ASK_STATUSES, "tier": ASK_TIERS}
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or (not row.get("id") and not row.get("question")):
            continue  # the template's example row
        if any(row.get(k) in (None, "") for k in ASK_REQUIRED_KEYS):
            missing.append(_row_label(row, i))
        for field, allowed in enums.items():
            value = row.get(field)
            if value not in (None, "") and value not in allowed:
                text = value if isinstance(value, str) else repr(value)
                off[field][text] = off[field].get(text, 0) + 1
    warnings: list[str] = []
    if missing:
        warnings.append(f"{name}: {len(missing)} row(s) missing one of {'/'.join(ASK_REQUIRED_KEYS)} "
                        f"({_labels(missing)})")
    for field, values in off.items():
        if values:
            warnings.append(f"{name}: {sum(values.values())} row(s) with `{field}` outside "
                            f"{{{', '.join(enums[field])}}}: {_preview(values)}")
    return warnings


def warnings_for(name: str, data: Any, framework: Path, workspace: Path | None) -> list[str]:
    """Soft checks for one loaded memory file: interaction log, signals, asks."""
    if not isinstance(data, dict):
        return []
    if schema_name(name) == INTERACTION_LOG:
        return check_interaction_log(
            data.get(LIST_FILES[INTERACTION_LOG]), skill_stems(framework, workspace), name
        )
    if name == ACTION_SIGNALS:
        return check_action_signals(data.get(LIST_FILES[ACTION_SIGNALS]), name)
    if name == PERSONAL_SIGNALS:
        return check_personal_signals(data.get(LIST_FILES[PERSONAL_SIGNALS]), name)
    if name == ASKS:
        return check_asks(data.get(LIST_FILES[ASKS]), name)
    return []


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse CLI args."""
    parser = argparse.ArgumentParser(
        prog="validate",
        description="Validate Superagent workspace memory files against expected schema.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Workspace path (default: workspace next to framework).",
    )
    parser.add_argument(
        "--framework",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Framework path (default: parent of this script).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = parse_args(argv if argv is not None else sys.argv[1:])
    framework: Path = args.framework
    workspace: Path = args.workspace or framework.parent / "workspace"
    memory_dir = workspace / "_memory"
    if not memory_dir.is_dir():
        print(f"No _memory/ directory at {memory_dir}", file=sys.stderr)
        print("Run `uv run python superagent/tools/workspace_init.py` first.", file=sys.stderr)
        return 1

    yaml_files = memory_yaml_files(memory_dir)
    if not yaml_files:
        print(f"No YAML files in {memory_dir}", file=sys.stderr)
        return 1

    print(f"Validating {len(yaml_files)} files in {memory_dir}\n")
    total_errors = 0
    total_warnings = 0
    for path in yaml_files:
        label = path.relative_to(memory_dir).as_posix()
        data, err = load_yaml(path)
        if err:
            errs = [f"{label}: parse failed: {err}"]
            warns: list[str] = []
        else:
            errs = validate_data(label, data, framework)
            warns = warnings_for(label, data, framework, workspace)
        if errs:
            total_errors += len(errs)
            for e in errs:
                print(f"  ERROR  {e}")
        else:
            print(f"  OK     {label}")
        total_warnings += len(warns)
        for w in warns:
            print(f"  WARN   {w}")

    # Watcher registry (contracts/watchlist.md). Absent folder = feature off.
    ref_oks, ref_errs, ref_warns = validate_watchlist_refs(workspace, framework)
    if ref_oks or ref_errs or ref_warns:
        print()
        print(f"Validating {len(ref_oks) + len(ref_errs)} watcher ref(s) in "
              f"{watchlist_path(workspace).relative_to(workspace).as_posix()}/\n")
        for label in ref_oks:
            print(f"  OK     {label}")
        for e in ref_errs:
            print(f"  ERROR  {e}")
        for w in ref_warns:
            print(f"  WARN   {w}")
        total_errors += len(ref_errs)
        total_warnings += len(ref_warns)

    print()
    suffix = f" ({total_warnings} warning(s) — soft checks, exit code unaffected)" if total_warnings else ""
    n_files = len(yaml_files) + len(ref_oks) + len(ref_errs)
    if total_errors == 0:
        print(f"All {n_files} files clean.{suffix}")
        return 0
    print(f"{total_errors} error(s) found across {n_files} files.{suffix}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
