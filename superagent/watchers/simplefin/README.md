# `simplefin` watcher pack

The SimpleFIN Bridge feed, wrapped as a watcher. Contract: `contracts/watchlist.md`; handler: `superagent/watchers/simplefin/handler.py` (the normalizer stays real code — this folder only declares how and when it runs).

## Detect is the harvest call

SimpleFIN has no cheap "did anything move?" endpoint that this pack uses today, so `detect.type: harvest` — the check *is* the pull, and the handler's delta (transactions inserted or updated) is the fingerprint. A balance that moved is no part of the delta (§ "Balances"). That means the "skip harvest when quiet" saving does not apply here; what the watchlist buys for this source is one lifecycle, one state file, one report, and pre-dispatch budget enforcement. A lighter `/accounts?balances-only=1` detect is a later optimization, not a day-one requirement.

## Cadence — daily and automatic, budget-protected

Since 0.20.0 the pack defaults capture the feed **daily, automatically**, plus on explicit request. The budget is what protects the API, not the cadence:

| Setting | Value | Why |
|---|---|---|
| `schedule` / `cycles` | `daily` / `[daily-update]` | The daily briefing sees fresh transactions and balances; a bank feed is cheap to pull once a day. |
| `capture_mode` | `automatic` | The `daily-update` check dispatches the harvest itself (budget permitting). `harvest --id simplefin` pulls on demand at any time; `--backfill` widens the window. |
| `budget` | 24 calls/day, 60 min apart, 90-day window | SimpleFIN's documented ceilings. Enforced BEFORE the call; a withheld harvest is counted as `budget_exceeded` and state is left untouched. |
| `min_check_interval_minutes` | `60` | A second `check` inside the hour is `skipped_throttled` before it reaches the budget. |
| `evict_after_days` | `null` | Two quiet weeks means no spending, not a dead source. |

A registry row (`Sources/Watchlist/Simplefin.ref.md`) may override any of these in its `watch:` block. The tool never widens `capture_mode` or shortens `schedule` on its own initiative — daily / automatic is a pack default the user set (applied to the live ref by the 0.20.0 migration), which is why the 0.19.0 "never widen" rule still holds.

## Balances

Every account of an `/accounts` answer carries its balance, its available balance and the time they became what they are. The handler keeps them from the answer it pulls anyway: no extra request, nothing against the budget.

- **Current figures**: `_memory/account-balances.yaml`, one row per account of the feed, keyed by the feed's account id (`account_id`): `source`, `account` (the id of the `accounts-index.yaml` row whose `simplefin_account_id` is that id, or null), `name`, `institution`, `currency`, `balance`, `available_balance` (null when the feed sends none), `balance_date` (when the figures became what they are, ISO 8601 UTC) and `seen_at` (when the feed last reported the account). Every pull replaces the rows it reports; an account the feed stops reporting keeps its last row, and its `seen_at` shows its age.
- **History**: `_memory/account-balances.history.jsonl`, append-only, one line each time a balance, an available balance or their date differs from the stored row, in the audit-trail row shape (`ts`, `row_id` = the account id, `old`, `new`; `tools/audit.py`). A trend is read from its `new` figures.
- **No change event.** A balance is no part of the run's delta, so a balance that moved makes no `changed` result, no alert and no hand-off to an agent. The run's row in `ingestion-log.yaml` carries the counts (`destination_summary.balances`: accounts reported, figures changed). Whoever needs a balance reads the file.
- **Read-only elsewhere.** `accounts-index.yaml` is only read, for the link. Both files are written with mode 600: they are personal financial data. A dry run writes neither.

## Two protocol shapes

SimpleFIN protocol 2 (2026-03) reports problems in `errlist` (`{code, msg, conn_id?, account_id?}`, such as `con.auth` for a connection that needs a new sign-in) and names an account's institution through `connections` and the account's `conn_id` / `conn_name`. Protocol 1 sent `errors` (plain strings) and an `org` object on each account. The handler names no version in its request, so the server chooses, and the handler reads both shapes: every problem of either list becomes one error line of the run (`<code>: <msg> (connection <name>)` for protocol 2), and it reaches `ingestion-log.yaml` and the watcher's state like any failed fetch.

## Known incident risk: a slow `/accounts` means a bad connection

One broken institution connection degrades the **whole** feed, not just its own accounts. Observed in a live workspace: with a connection in an "auth required" state attached, `/accounts` took about 29 s or timed out at 60 s; with that connection removed from the Bridge, the same call returned in about 2.5 s with zero errors.

Treat a slow or timing-out refresh as a symptom, not as load:

1. Do not retry in a loop — every retry burns one of the 24 daily calls.
2. Open the SimpleFIN Bridge dashboard and look for a connection flagged as needing re-authentication; fix or remove it there (an upstream action the user takes — the pack never writes upstream).
3. Re-run `harvest --id simplefin` once the connection list is healthy.

Pending transactions are included by default (`include_pending: true`); re-running after they post captures the final upstream id, and rows older than `stale_pending_days` that never posted are dropped by the handler.

## Files

- `pack.yaml` — the declarative manifest.
- Balances: `_memory/account-balances.yaml` and `_memory/account-balances.history.jsonl`, created by the handler at the first pull that reports a balance (§ "Balances").
- Credentials: `_memory/sensitive/simplefin-credentials.yaml`, written once by `uv run python superagent/watchers/simplefin/claim.py`. The pack points at it (`auth.ref`) and probes for it (`probe`); it never contains it.
