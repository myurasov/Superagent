# SPDX-FileCopyrightText: 2026 Mikhail Yurasov
# SPDX-License-Identifier: Apache-2.0
"""Tests for the `simplefin` pack handler (`watchers/simplefin/handler.py`).

The handler is loaded BY FILE PATH exactly as `tools/watchlist.py` loads every
pack handler — never through a package import.

The emphasis is fetch-failure bookkeeping: a refresh that fails must land
on the RunResult so it reaches `ingestion-log.yaml` and `watchlist-state.yaml`.
A read timeout used to escape `except (HTTPError, URLError)` and kill the
run before anything was written, which made a failed refresh indistinguishable
from one that never happened.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest
import yaml

from superagent.tools import watchlist as wl

HANDLER_PATH = Path(__file__).resolve().parents[1] / "watchers" / "simplefin" / "handler.py"
simplefin = wl.import_handler_module(HANDLER_PATH)

ACCESS_URL = "https://user:pa:ss@bridge.example.com/simplefin"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _stage_credentials(ws: Path, access_url: str = ACCESS_URL) -> Path:
    """Write a credentials file in the shape `_load_access_url` expects."""
    path = ws / "_memory" / "sensitive" / "simplefin-credentials.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"access_url": access_url}))
    return path


def _accounts_payload(txn_id: str = "t1", pending: bool = False) -> dict:
    """One institution, one account, one transaction."""
    return {
        "errors": [],
        "accounts": [
            {
                "id": "acc1",
                "name": "Checking",
                "currency": "USD",
                "org": {"name": "Test Bank"},
                "transactions": [
                    {
                        "id": txn_id,
                        "amount": "-12.34",
                        "posted": 1756200000,
                        "transacted_at": 1756200000,
                        "description": "COFFEE SHOP",
                        "payee": "Coffee Shop",
                        "pending": pending,
                    }
                ],
            }
        ],
    }


def _ingestor(ws: Path):
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    _stage_credentials(ws)
    return SimpleFinIngestor(ws)


# ---------------------------------------------------------------------------
# fetch-failure bookkeeping
# ---------------------------------------------------------------------------


def test_run_records_read_timeout_as_error_instead_of_raising(tmp_path: Path) -> None:
    """A read timeout is a recorded run error, not a traceback."""

    ingestor = _ingestor(tmp_path / "ws")
    with patch.object(
        simplefin, "http_get_json", side_effect=TimeoutError("The read operation timed out")
    ):
        result = ingestor.run({"recency_window_days": 5, "timeout": 7}, dry_run=True)

    assert len(result.errors) == 1
    assert "timed out after 7s" in result.errors[0]
    assert result.items_pulled == 0
    assert result.items_inserted == 0
    # The run still completes and reports its timing.
    assert result.finished_at


@pytest.mark.parametrize(
    ("exc", "needle"),
    [
        (HTTPError("http://x", 403, "Forbidden", {}, None), "403"),
        (URLError("Tunnel connection failed"), "Tunnel connection failed"),
    ],
)
def test_run_records_http_and_url_errors(tmp_path: Path, exc: Exception, needle: str) -> None:
    """Pre-existing HTTP / network error handling keeps working."""

    ingestor = _ingestor(tmp_path / "ws")
    with patch.object(simplefin, "http_get_json", side_effect=exc):
        result = ingestor.run({"recency_window_days": 5}, dry_run=True)

    assert len(result.errors) == 1
    assert needle in result.errors[0]
    assert result.items_pulled == 0


def test_run_error_message_names_the_window(tmp_path: Path) -> None:
    """Errors identify which chunk failed, so multi-chunk backfills stay legible."""

    ingestor = _ingestor(tmp_path / "ws")
    with patch.object(simplefin, "http_get_json", side_effect=TimeoutError()):
        result = ingestor.run({"recency_window_days": 5}, dry_run=True)

    assert result.errors[0].startswith("fetch ")
    assert ".." in result.errors[0]


def test_cli_refuses_a_live_run_and_points_at_watchlist_harvest(tmp_path: Path, capsys) -> None:
    """Live pulls go through the watchlist so budget counters and state stay consistent."""
    ws = tmp_path / "ws"
    _stage_credentials(ws)
    with patch.object(simplefin, "http_get_json") as spy:
        rc = _run_cli(ws)
    assert rc == 2
    assert not spy.called, "no API call happens on a refused live run"
    err = capsys.readouterr().err
    assert "watchlist harvest --id simplefin" in err
    with pytest.raises(SystemExit):
        _run_cli(ws, "--backfill")  # the flag moved to `watchlist harvest --backfill`


# ---------------------------------------------------------------------------
# timeout plumbing
# ---------------------------------------------------------------------------


def test_run_defaults_to_the_module_timeout(tmp_path: Path) -> None:

    ingestor = _ingestor(tmp_path / "ws")
    with patch.object(simplefin, "http_get_json", return_value=_accounts_payload()) as spy:
        ingestor.run({"recency_window_days": 5}, dry_run=True)

    assert spy.call_args.kwargs["timeout"] == simplefin.DEFAULT_HTTP_TIMEOUT


def test_run_honors_a_configured_timeout(tmp_path: Path) -> None:

    ingestor = _ingestor(tmp_path / "ws")
    with patch.object(simplefin, "http_get_json", return_value=_accounts_payload()) as spy:
        ingestor.run({"recency_window_days": 5, "timeout": 240}, dry_run=True)

    assert spy.call_args.kwargs["timeout"] == 240


def test_cli_timeout_flag_reaches_the_config_row(tmp_path: Path) -> None:
    from superagent.tools.ingest._base import RunResult
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    _stage_credentials(ws)
    captured: dict = {}

    def _fake_run(self, config_row, dry_run=False):
        captured.update(config_row)
        return RunResult(source="simplefin", started_at="t0", finished_at="t1")

    argv = ["ingest-simplefin", "--workspace", str(ws), "--timeout", "42", "--dry-run"]
    with patch.object(SimpleFinIngestor, "run", _fake_run), patch.object(simplefin.sys, "argv", argv):
        rc = simplefin.main()

    assert rc == 0
    assert captured["timeout"] == 42


def test_cli_without_timeout_flag_leaves_it_unset(tmp_path: Path) -> None:
    """Absent flag means the ingestor falls back to DEFAULT_HTTP_TIMEOUT."""
    from superagent.tools.ingest._base import RunResult
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    _stage_credentials(ws)
    captured: dict = {}

    def _fake_run(self, config_row, dry_run=False):
        captured.update(config_row)
        return RunResult(source="simplefin", started_at="t0", finished_at="t1")

    argv = ["ingest-simplefin", "--workspace", str(ws), "--dry-run"]
    with patch.object(SimpleFinIngestor, "run", _fake_run), patch.object(simplefin.sys, "argv", argv):
        simplefin.main()

    assert captured["timeout"] is None


# ---------------------------------------------------------------------------
# happy path (baseline coverage for a previously untested module)
# ---------------------------------------------------------------------------


def test_run_normalizes_and_inserts_transactions(tmp_path: Path) -> None:
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value=_accounts_payload()),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
    ):
        result = ingestor.run({"recency_window_days": 5})

    assert result.errors == []
    assert result.items_pulled == 1
    assert result.items_inserted == 1
    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    assert rows[0]["external_id"] == "simplefin:acc1:t1"
    assert rows[0]["amount"] == -12.34
    assert rows[0]["institution"] == "Test Bank"
    assert rows[0]["pending"] is False


def test_run_skips_transactions_already_in_the_index(tmp_path: Path) -> None:
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value=_accounts_payload()),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
    ):
        ingestor.run({"recency_window_days": 5})
        result = ingestor.run({"recency_window_days": 5})

    assert result.items_pulled == 1
    assert result.items_inserted == 0
    assert result.items_skipped == 1


# ---------------------------------------------------------------------------
# balances
#
# Every account of an `/accounts` answer carries its balance. The handler keeps
# the current figures in `account-balances.yaml` and one history line per
# change, at no extra request, and a balance is no part of the run's delta.
# ---------------------------------------------------------------------------

BALANCE_DATE = 1764547200  # 2025-12-01T00:00:00+00:00


def _balances_payload(balance: str | None = "100.23", available: str | None = "75.23",
                      date: int = BALANCE_DATE, txn_id: str = "t1") -> dict:
    """`_accounts_payload` with the balance fields of the protocol on its account."""
    payload = _accounts_payload(txn_id)
    account = payload["accounts"][0]
    if balance is not None:
        account["balance"] = balance
    if available is not None:
        account["available-balance"] = available
    account["balance-date"] = date
    return payload


def _pull(ws: Path, payload: dict, *, dry_run: bool = False):
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value=payload),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
    ):
        return ingestor.run({"recency_window_days": 5}, dry_run=dry_run)


def _balances(ws: Path) -> list[dict]:
    return yaml.safe_load((ws / "_memory" / "account-balances.yaml").read_text())["accounts"]


def _balance_history(ws: Path) -> list[dict]:
    path = ws / "_memory" / "account-balances.history.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_run_keeps_each_accounts_balance(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    result = _pull(ws, _balances_payload())

    assert result.errors == []
    assert result.destination_summary["balances"] == {"accounts": 1, "changed": 1}
    (row,) = _balances(ws)
    assert row["seen_at"] == result.started_at
    del row["seen_at"]
    assert row == {
        "account_id": "acc1", "source": "simplefin", "account": None, "name": "Checking",
        "institution": "Test Bank", "currency": "USD", "balance": 100.23,
        "available_balance": 75.23, "balance_date": "2025-12-01T00:00:00+00:00",
    }
    path = ws / "_memory" / "account-balances.yaml"
    assert path.read_text().startswith("# [Do not change manually — managed by Superagent]\n")
    assert yaml.safe_load(path.read_text())["schema_version"] == 1
    (line,) = _balance_history(ws)
    assert (line["kind"], line["row_id"], line["who"], line["old"]) == ("create", "acc1", "simplefin", None)
    assert line["new"] == {"balance": 100.23, "available_balance": 75.23,
                           "balance_date": "2025-12-01T00:00:00+00:00"}
    for name in ("account-balances.yaml", "account-balances.history.jsonl"):
        assert (ws / "_memory" / name).stat().st_mode & 0o777 == 0o600, "personal financial data"
    assert not (ws / "_memory" / "account-balances.yaml.tmp").exists()


def test_a_balance_that_moved_is_one_history_line_and_no_part_of_the_delta(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _pull(ws, _balances_payload())
    same = _pull(ws, _balances_payload())
    assert same.destination_summary["balances"] == {"accounts": 1, "changed": 0}
    assert len(_balance_history(ws)) == 1, "the same figures again add no line"

    moved = _pull(ws, _balances_payload(balance="90.00", available=None, date=BALANCE_DATE + 3600))
    assert moved.destination_summary["balances"] == {"accounts": 1, "changed": 1}
    assert (moved.items_inserted, moved.items_updated) == (0, 0), (
        "a balance that moved raises no change event: the watchlist reads these two counts")
    (row,) = _balances(ws)
    assert (row["balance"], row["available_balance"]) == (90.0, None)
    assert row["balance_date"] == "2025-12-01T01:00:00+00:00"
    create, update = _balance_history(ws)
    assert update["kind"] == "update" and update["old"] == create["new"]
    assert update["new"] == {"balance": 90.0, "available_balance": None,
                             "balance_date": "2025-12-01T01:00:00+00:00"}


def test_a_balance_row_names_the_linked_account_and_only_reads_the_accounts_index(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    index = ws / "_memory" / "accounts-index.yaml"
    index.parent.mkdir(parents=True)
    text = yaml.safe_dump({"accounts": [
        {"id": "savings", "simplefin_account_id": "other"},
        {"id": "checking", "simplefin_account_id": "acc1"},
        {"id": "manual-only"},
    ]})
    index.write_text(text)
    _pull(ws, _balances_payload())
    assert _balances(ws)[0]["account"] == "checking"
    assert index.read_text() == text, "the accounts index is only read"
    # An index that cannot be read keeps the link the row has; a link that is gone is dropped.
    index.write_text("accounts: [\n")
    _pull(ws, _balances_payload(balance="1.00"))
    assert _balances(ws)[0]["account"] == "checking"
    index.write_text(yaml.safe_dump({"accounts": [{"id": "checking"}]}))
    _pull(ws, _balances_payload(balance="2.00"))
    assert _balances(ws)[0]["account"] is None


def test_a_dry_run_keeps_no_balance_and_says_what_would_change(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    result = _pull(ws, _balances_payload(), dry_run=True)
    assert result.destination_summary["balances"] == {"accounts": 1, "changed": 1}
    assert not (ws / "_memory" / "account-balances.yaml").exists()
    assert _balance_history(ws) == []


def test_an_account_without_a_readable_balance_is_left_out(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    none = _pull(ws, _accounts_payload())
    assert none.destination_summary["balances"] == {"accounts": 0, "changed": 0}
    assert not (ws / "_memory" / "account-balances.yaml").exists(), "no balance, no file"
    bad = _pull(ws, _balances_payload(balance="n/a"))
    assert bad.errors == [] and bad.destination_summary["balances"]["accounts"] == 0
    # An available balance that cannot be read does not cost the balance itself.
    _pull(ws, _balances_payload(available="n/a", date=0))
    (row,) = _balances(ws)
    assert (row["balance"], row["available_balance"], row["balance_date"]) == (100.23, None, None)


def test_an_account_the_feed_stops_reporting_keeps_its_last_row(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _pull(ws, _balances_payload())
    other = _balances_payload(balance="5.00", txn_id="t2")
    other["accounts"][0]["id"] = "acc2"
    other["accounts"][0]["name"] = "Savings"
    _pull(ws, other)
    assert [(r["account_id"], r["balance"]) for r in _balances(ws)] == [("acc1", 100.23), ("acc2", 5.0)]
    assert [line["row_id"] for line in _balance_history(ws)] == ["acc1", "acc2"]
    # A stored file that no longer parses is rebuilt from the pull; the history stays.
    (ws / "_memory" / "account-balances.yaml").write_text("accounts: [\n")
    assert _pull(ws, other).errors == []
    assert [r["account_id"] for r in _balances(ws)] == ["acc2"]
    assert [line["row_id"] for line in _balance_history(ws)] == ["acc1", "acc2", "acc2"]


def test_balances_that_cannot_be_stored_are_an_error_of_the_run_and_cost_no_transaction(
        tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "_memory" / "account-balances.yaml").mkdir(parents=True)  # the store cannot be read
    result = _pull(ws, _balances_payload())
    assert len(result.errors) == 1 and result.errors[0].startswith("balances not stored: ")
    assert result.items_inserted == 1
    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    assert rows[0]["external_id"] == "simplefin:acc1:t1"


# ---------------------------------------------------------------------------
# two protocol shapes
#
# Protocol 2 reports problems in `errlist` and names the institution through
# `connections`; protocol 1 sent `errors` and an `org` object. The request
# names no version, so the handler reads both.
# ---------------------------------------------------------------------------


def _protocol_2_payload() -> dict:
    """`_balances_payload` in the shape of protocol 2: `errlist`, `connections`, no `org`."""
    payload = _balances_payload()
    del payload["errors"]
    account = payload["accounts"][0]
    del account["org"]
    account.update({"conn_id": "CON-1", "conn_name": "Test Bank - Sam"})
    payload["connections"] = [{"conn_id": "CON-1", "name": "Test Bank - Sam", "org_id": "ORG-1",
                               "org_name": "Test Bank", "sfin_url": "https://sfin.example.com"},
                              {"conn_id": "CON-2", "name": "Other Bank - Sam", "org_id": "ORG-2",
                               "sfin_url": "https://sfin.example.com"}]
    payload["errlist"] = []
    return payload


def test_a_protocol_2_answer_names_the_institution_and_keeps_the_balance(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    result = _pull(ws, _protocol_2_payload())
    assert result.errors == []
    assert result.destination_summary["institutions"] == ["Test Bank"]
    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    assert rows[0]["institution"] == "Test Bank"
    assert _balances(ws)[0]["institution"] == "Test Bank"


def test_a_connection_that_needs_a_sign_in_is_an_error_of_the_run_in_either_shape(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    payload = _protocol_2_payload()
    payload["errlist"] = [
        {"code": "con.auth", "msg": "Authentication required", "conn_id": "CON-2"},
        {"code": "act.failed", "msg": "Failed to get all transactions.\nTry again later.", "account_id": "acc9"},
        {"code": "gen.", "msg": ""},
        "not an entry",
    ]
    payload["errors"] = ["Authentication required", "Something else went wrong"]
    result = _pull(ws, payload)
    assert result.errors == [
        "con.auth: Authentication required (connection Other Bank - Sam)",
        "act.failed: Failed to get all transactions. Try again later. (account acc9)",
        "gen.: no message",
        "Something else went wrong",
    ], "both lists are read, and a string that repeats an entry's message is told once"
    assert result.items_inserted == 1, "the accounts that did answer are still taken"
    old_shape = _accounts_payload("t2")
    old_shape["errors"] = ["Connection to Test Bank may need attention"]
    assert _pull(ws, old_shape).errors == ["Connection to Test Bank may need attention"]


def test_error_lines_and_institution_names_take_what_the_answer_has() -> None:
    assert simplefin.error_lines({}) == [] and simplefin.error_lines({"errlist": None, "errors": None}) == []
    long = simplefin.error_lines({"errlist": [{"code": "gen.api", "msg": "x" * 1000}]})
    assert len(long[0]) == simplefin.ERROR_LINE_MAX
    unknown = simplefin.error_lines({"errlist": [{"code": "con.auth", "msg": "Sign in", "conn_id": "CON-9"}]})
    assert unknown == ["con.auth: Sign in (connection CON-9)"]
    name = simplefin.institution_name
    assert name({"org": {"name": "Test Bank"}, "conn_name": "Test Bank - Sam"}) == "Test Bank"
    assert name({"conn_id": "C", "conn_name": "Test Bank - Sam"}, {"C": {"name": "Test Bank (Sam)"}}) == "Test Bank (Sam)"
    assert name({"conn_name": "Test Bank - Sam"}) == "Test Bank - Sam"
    assert name({"org": "Test Bank"}) == "?" and name({}) == "?"


def test_split_access_url_handles_a_colon_in_the_password() -> None:
    split_access_url = simplefin.split_access_url

    base, user, password = split_access_url(ACCESS_URL)
    assert base == "https://bridge.example.com/simplefin"
    assert user == "user"
    assert password == "pa:ss"


# ---------------------------------------------------------------------------
# pending -> posted reconciliation
#
# SimpleFin re-issues a pending transaction under a NEW id when it posts, so
# the stored pending row (date coerced to 1970-01-01 by posted=0) is never
# deduped away. The reconciliation pass marks it superseded_by its posted
# twin and copies the real date onto it.
# ---------------------------------------------------------------------------


def _stored_row(external_id: str, **overrides) -> dict:
    """A transactions.yaml row in the shape `_normalize` emits.

    Defaults describe the orphaned-pending case: pending, date 1970-01-01.
    """
    row = {
        "external_id": external_id,
        "date": "1970-01-01",
        "transacted_at": "2026-08-18",
        "payee": "Coffee Shop",
        "description": "COFFEE SHOP",
        "memo": None,
        "amount": -12.34,
        "currency": "USD",
        "category": "uncategorized",
        "pending": True,
        "account_id": "acc1",
        "account_label": "Checking",
        "institution": "Test Bank",
        "source": "simplefin",
        "extra": {},
    }
    row.update(overrides)
    return row


def _posted_twin(external_id: str, **overrides) -> dict:
    """The posted counterpart: same account/amount/payee, a real date."""
    row = _stored_row(external_id, date="2026-08-20", transacted_at="2026-08-20", pending=False)
    row.update(overrides)
    return row


def _stage_index(ws: Path, rows: list[dict]) -> Path:
    path = ws / "_memory" / "transactions.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"schema_version": 1, "transactions": rows}))
    return path


def _run_cli(ws: Path, *extra: str) -> int:

    argv = ["ingest-simplefin", "--workspace", str(ws), *extra]
    with patch.object(simplefin.sys, "argv", argv):
        return simplefin.main()


def test_run_reconciles_pending_orphan_against_posted_twin(tmp_path: Path) -> None:
    """End-of-run pass: orphan gets superseded_by + the posted date; counts surface."""
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    posted_date = simplefin.unix_to_iso_date(1756200000)  # the payload's posted ts
    _stage_index(ws, [_stored_row("simplefin:acc1:p1", transacted_at=posted_date)])
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value=_accounts_payload()),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
    ):
        result = ingestor.run({"recency_window_days": 5})

    assert result.items_updated == 1
    assert result.destination_summary["reconciliation"] == {
        "matched": 1,
        "ambiguous_skipped": 0,
        "excluded": 0,
        "ambiguous_ids": [],
        "excluded_ids": [],
        "stale_marked": 0,
        "stale_ids": [],
    }
    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    orphan = next(r for r in rows if r["external_id"] == "simplefin:acc1:p1")
    assert orphan["superseded_by"] == "simplefin:acc1:t1"
    assert orphan["date"] == posted_date
    # No data loss: everything else on the pending row stays intact.
    assert orphan["pending"] is True
    assert orphan["amount"] == -12.34
    assert orphan["payee"] == "Coffee Shop"


def test_reconcile_skips_ambiguous_double_match(tmp_path: Path, capsys) -> None:
    """Two equally-plausible posted twins -> no merge, counted as ambiguous."""
    ws = tmp_path / "ws"
    _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
        _posted_twin("simplefin:acc1:t2"),
    ])

    assert _run_cli(ws, "--reconcile") == 0

    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    assert all("superseded_by" not in r for r in rows)
    assert "reconciled=0 ambiguous_skipped=1 excluded=0" in capsys.readouterr().out


def test_reconcile_exclude_flag_holds_a_row_out(tmp_path: Path, capsys) -> None:
    """--reconcile-exclude keeps a named row untouched even with a clean match."""
    ws = tmp_path / "ws"
    _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
    ])

    rc = _run_cli(ws, "--reconcile", "--reconcile-exclude", "simplefin:acc1:p1")

    assert rc == 0
    rows = yaml.safe_load((ws / "_memory" / "transactions.yaml").read_text())["transactions"]
    orphan = next(r for r in rows if r["external_id"] == "simplefin:acc1:p1")
    assert "superseded_by" not in orphan
    assert orphan["date"] == "1970-01-01"
    assert "reconciled=0 ambiguous_skipped=0 excluded=1" in capsys.readouterr().out


def test_reconcile_is_idempotent(tmp_path: Path, capsys) -> None:
    """A second pass over an already-reconciled store is a no-op."""
    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
    ])

    assert _run_cli(ws, "--reconcile") == 0
    after_first = idx.read_text()
    orphan = next(
        r for r in yaml.safe_load(after_first)["transactions"]
        if r["external_id"] == "simplefin:acc1:p1"
    )
    assert orphan["superseded_by"] == "simplefin:acc1:t1"
    assert orphan["date"] == "2026-08-20"

    capsys.readouterr()  # drop the first run's output
    assert _run_cli(ws, "--reconcile") == 0
    assert idx.read_text() == after_first
    assert "reconciled=0" in capsys.readouterr().out


def test_reconcile_dry_run_prints_matches_but_writes_nothing(tmp_path: Path, capsys) -> None:
    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
    ])
    before = idx.read_text()
    log = ws / "_memory" / "ingestion-log.yaml"
    log.write_text(yaml.safe_dump({"runs": []}))

    assert _run_cli(ws, "--reconcile-dry-run") == 0

    assert idx.read_text() == before
    assert yaml.safe_load(log.read_text())["runs"] == []  # no log row either
    out = capsys.readouterr().out
    assert "simplefin:acc1:p1 -> simplefin:acc1:t1" in out
    assert "nothing written" in out


def test_reconcile_counts_reach_the_ingestion_log(tmp_path: Path) -> None:
    """The one-shot repair writes the same summary row the ingest run does."""
    ws = tmp_path / "ws"
    _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
    ])
    log = ws / "_memory" / "ingestion-log.yaml"
    log.write_text(yaml.safe_dump({"runs": []}))

    assert _run_cli(ws, "--reconcile") == 0

    runs = yaml.safe_load(log.read_text())["runs"]
    assert len(runs) == 1
    assert runs[0]["items_updated"] == 1
    assert runs[0]["destination_summary"]["reconciliation"] == {
        "matched": 1,
        "ambiguous_skipped": 0,
        "excluded": 0,
        "ambiguous_ids": [],
        "excluded_ids": [],
        "stale_marked": 0,
        "stale_ids": [],
    }


# ---------------------------------------------------------------------------
# amount tolerance + surfaced ids
#
# A posted card charge may exceed its pending authorization by a tip; the
# matcher tolerates a small ABSOLUTE delta (never a percentage) and keeps
# the uniqueness rule. Skipped orphans are named so the user can act.
# ---------------------------------------------------------------------------


def test_reconcile_tolerates_a_small_absolute_amount_delta() -> None:
    _plan_reconciliation = simplefin._plan_reconciliation

    plan = _plan_reconciliation([
        _stored_row("simplefin:acc1:p1", amount=-12.34),
        _posted_twin("simplefin:acc1:t1", amount=-13.34),  # +$1.00 tip
    ])
    assert [m["posted_id"] for m in plan["matches"]] == ["simplefin:acc1:t1"]


def test_reconcile_rejects_amount_delta_beyond_tolerance() -> None:
    _plan_reconciliation = simplefin._plan_reconciliation

    plan = _plan_reconciliation([
        _stored_row("simplefin:acc1:p1", amount=-12.34),
        _posted_twin("simplefin:acc1:t1", amount=-13.35),  # one cent past $1.00
    ])
    assert plan["matches"] == []
    assert plan["ambiguous"] == 0


def test_reconcile_rejects_a_sign_flip_even_within_tolerance() -> None:
    _plan_reconciliation = simplefin._plan_reconciliation

    plan = _plan_reconciliation([
        _stored_row("simplefin:acc1:p1", amount=-0.40),
        _posted_twin("simplefin:acc1:t1", amount=0.40),  # a refund, not the twin
    ])
    assert plan["matches"] == []


def test_reconcile_tolerance_keeps_the_uniqueness_rule() -> None:
    """Two posted rows inside the tolerance band -> ambiguous, not a guess."""
    _plan_reconciliation = simplefin._plan_reconciliation

    plan = _plan_reconciliation([
        _stored_row("simplefin:acc1:p1", amount=-12.34),
        _posted_twin("simplefin:acc1:t1", amount=-12.34),
        _posted_twin("simplefin:acc1:t2", amount=-13.00),
    ])
    assert plan["matches"] == []
    assert plan["ambiguous"] == 1
    assert plan["ambiguous_ids"] == ["simplefin:acc1:p1"]


def test_reconcile_plan_names_excluded_ids() -> None:
    _plan_reconciliation = simplefin._plan_reconciliation

    plan = _plan_reconciliation(
        [_stored_row("simplefin:acc1:p1"), _posted_twin("simplefin:acc1:t1")],
        exclude={"simplefin:acc1:p1"},
    )
    assert plan["excluded"] == 1
    assert plan["excluded_ids"] == ["simplefin:acc1:p1"]


def test_reconcile_dry_run_lists_ambiguous_and_stale_ids(tmp_path: Path, capsys) -> None:
    """--reconcile-dry-run prints the skipped orphans and the would-be stale ones."""

    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p1"),
        _posted_twin("simplefin:acc1:t1"),
        _posted_twin("simplefin:acc1:t2"),
        _stored_row("simplefin:acc1:p9", payee="Hardware Store", description="HARDWARE",
                    transacted_at="2026-07-01"),
    ])
    before = idx.read_text()

    with patch.object(simplefin, "_today", return_value=dt.date(2026, 9, 6)):
        assert _run_cli(ws, "--reconcile-dry-run") == 0

    out = capsys.readouterr().out
    assert "ambiguous: simplefin:acc1:p1" in out
    assert "stale: simplefin:acc1:p9" in out
    # An ambiguous orphan that is also past the threshold retires too: it is
    # still listed as ambiguous so the user can resolve it by hand.
    assert "stale: simplefin:acc1:p1" in out
    assert "ambiguous_skipped=1" in out
    assert "stale_marked=2" in out
    assert "nothing written" in out
    assert idx.read_text() == before


# ---------------------------------------------------------------------------
# stale-pending retirement
#
# Orphans that never find a twin are flagged `stale_pending: true` once their
# transacted_at is older than `stale_pending_days`. Additive; never a delete.
# ---------------------------------------------------------------------------

def _today() -> dt.date:
    """Pinned 'now' for the stale-pending tests (2026-09-06)."""
    return dt.date(2026, 9, 6)


def test_mark_stale_pending_flags_old_orphans_and_is_idempotent() -> None:
    mark_stale_pending = simplefin.mark_stale_pending

    rows = [_stored_row("simplefin:acc1:p1", transacted_at="2026-08-01")]

    assert mark_stale_pending(rows, days=14, today=_today()) == 1
    assert rows[0]["stale_pending"] is True
    # Everything else on the row is untouched: the flag is additive.
    assert rows[0]["date"] == "1970-01-01"
    assert rows[0]["pending"] is True
    assert rows[0]["amount"] == -12.34

    assert mark_stale_pending(rows, days=14, today=_today()) == 0
    assert rows[0]["stale_pending"] is True


def test_mark_stale_pending_never_touches_superseded_rows() -> None:
    mark_stale_pending = simplefin.mark_stale_pending

    rows = [
        _stored_row("simplefin:acc1:p1", transacted_at="2026-01-05",
                    superseded_by="simplefin:acc1:t1"),
    ]
    assert mark_stale_pending(rows, days=14, today=_today()) == 0
    assert "stale_pending" not in rows[0]


def test_mark_stale_pending_boundary_is_strictly_older_than_days() -> None:
    mark_stale_pending = simplefin.mark_stale_pending

    # today 2026-09-06, days 14 -> cutoff 2026-08-23. Exactly 14 days old
    # is NOT stale; 15 days old is.
    on_cutoff = _stored_row("simplefin:acc1:p1", transacted_at="2026-08-23")
    past_cutoff = _stored_row("simplefin:acc1:p2", transacted_at="2026-08-22")
    with_time = _stored_row("simplefin:acc1:p3", transacted_at="2026-08-22T23:59:00+00:00")

    assert mark_stale_pending([on_cutoff, past_cutoff, with_time], days=14, today=_today()) == 2
    assert "stale_pending" not in on_cutoff
    assert past_cutoff["stale_pending"] is True
    assert with_time["stale_pending"] is True


def test_mark_stale_pending_ignores_non_orphans_and_unparseable_anchors() -> None:
    mark_stale_pending = simplefin.mark_stale_pending

    rows = [
        _posted_twin("simplefin:acc1:t1", date="2026-01-01", transacted_at="2026-01-01"),
        _stored_row("simplefin:acc1:p1", date="2026-01-01", transacted_at="2026-01-01"),
        _stored_row("simplefin:acc1:p2", transacted_at=None),
        _stored_row("simplefin:acc1:p3", transacted_at="not-a-date"),
    ]
    assert mark_stale_pending(rows, days=14, today=_today()) == 0
    assert all("stale_pending" not in r for r in rows)


def test_apply_reconciliation_clears_a_stale_flag_when_the_twin_arrives() -> None:
    _apply_reconciliation = simplefin._apply_reconciliation
    _plan_reconciliation = simplefin._plan_reconciliation

    rows = [
        _stored_row("simplefin:acc1:p1", stale_pending=True),
        _posted_twin("simplefin:acc1:t1"),
    ]
    plan = _plan_reconciliation(rows)
    assert _apply_reconciliation(rows, plan["matches"]) == 1
    assert rows[0]["superseded_by"] == "simplefin:acc1:t1"
    assert "stale_pending" not in rows[0]


def test_run_marks_stale_orphans_after_reconciliation_and_saves(tmp_path: Path) -> None:
    """A fetch that inserts nothing still persists newly-flagged stale rows."""
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    posted_date = simplefin.unix_to_iso_date(1756200000)
    idx = _stage_index(ws, [
        # The payload's row is already stored -> inserted=0.
        _posted_twin("simplefin:acc1:t1", date=posted_date, transacted_at=posted_date),
        # An orphan with no twin, 30 days before "today".
        _stored_row("simplefin:acc1:p9", payee="Hardware Store", description="HARDWARE",
                    amount=-80.00, transacted_at="2026-08-07"),
    ])
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value=_accounts_payload()),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
        patch.object(simplefin, "_today", return_value=_today()),
    ):
        result = ingestor.run({"recency_window_days": 5, "stale_pending_days": 21})

    assert result.items_inserted == 0
    assert result.items_updated == 1
    recon = result.destination_summary["reconciliation"]
    assert recon["stale_marked"] == 1
    assert recon["stale_ids"] == ["simplefin:acc1:p9"]
    rows = yaml.safe_load(idx.read_text())["transactions"]
    orphan = next(r for r in rows if r["external_id"] == "simplefin:acc1:p9")
    assert orphan["stale_pending"] is True
    assert orphan["date"] == "1970-01-01"  # kept; only the flag was added


def test_run_honours_a_longer_stale_pending_days_override(tmp_path: Path) -> None:
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p9", payee="Hardware Store", description="HARDWARE",
                    amount=-80.00, transacted_at="2026-08-07"),  # 30 days old
    ])
    before = idx.read_text()
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value={"errors": [], "accounts": []}),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
        patch.object(simplefin, "_today", return_value=_today()),
    ):
        result = ingestor.run({"recency_window_days": 5, "stale_pending_days": 60})

    assert result.destination_summary["reconciliation"]["stale_marked"] == 0
    assert idx.read_text() == before


def test_run_dry_run_reports_stale_candidates_without_writing(tmp_path: Path) -> None:
    SimpleFinIngestor = simplefin.SimpleFinIngestor

    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p9", payee="Hardware Store", description="HARDWARE",
                    amount=-80.00, transacted_at="2026-08-07"),
    ])
    before = idx.read_text()
    ingestor = _ingestor(ws)
    with (
        patch.object(simplefin, "http_get_json", return_value={"errors": [], "accounts": []}),
        patch.object(SimpleFinIngestor, "_refresh_domains", return_value=[]),
        patch.object(simplefin, "_today", return_value=_today()),
    ):
        result = ingestor.run({"recency_window_days": 5}, dry_run=True)

    recon = result.destination_summary["reconciliation"]
    assert recon["stale_marked"] == 1
    assert recon["stale_ids"] == ["simplefin:acc1:p9"]
    assert result.items_updated == 0
    assert idx.read_text() == before


def test_reconcile_only_honours_the_stale_pending_days_flag(tmp_path: Path, capsys) -> None:

    ws = tmp_path / "ws"
    idx = _stage_index(ws, [
        _stored_row("simplefin:acc1:p9", transacted_at="2026-08-07"),  # 30 days old
    ])
    before = idx.read_text()

    with patch.object(simplefin, "_today", return_value=_today()):
        assert _run_cli(ws, "--reconcile", "--stale-pending-days", "45") == 0
    assert "stale_marked=0" in capsys.readouterr().out
    assert idx.read_text() == before

    # Without the flag the default (14d) applies and the row is flagged.
    with patch.object(simplefin, "_today", return_value=_today()):
        assert _run_cli(ws, "--reconcile") == 0
    assert "stale_marked=1" in capsys.readouterr().out
    rows = yaml.safe_load(idx.read_text())["transactions"]
    assert rows[0]["stale_pending"] is True
