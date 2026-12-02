#!/usr/bin/env -S UV_PROJECT_ENVIRONMENT=.venv uv run python
# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Migration 0.36.0: the validate helper. The logic is `run_validate` in `migrate.py` beside this file.

Inputs: `--workspace`. Exit codes: 0 done, 1 something is left (the report names it).
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path


def _migrate():
    spec = importlib.util.spec_from_file_location(
        "superagent_migration_0_36_0", Path(__file__).with_name("migrate.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    parser = argparse.ArgumentParser(prog="validate-0.36.0")
    parser.add_argument("--workspace", type=Path, required=True,
                        help="Path to the workspace root (folder holding _memory/).")
    parser.add_argument("--framework", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Report only; write nothing.")
    args = parser.parse_args(argv)
    return _migrate().run_validate(args.workspace, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
