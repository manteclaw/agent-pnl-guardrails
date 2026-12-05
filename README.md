# agent-pnl-guardrails

A profit-and-loss circuit breaker for an autonomous agent operation.

An agent that earns and spends across several lanes — API costs here, task
payments there, a miner or a pay-per-call service in the corner — can bleed
money for days before anyone reads a log. This tool merges every lane's
costs and revenue into one report and **trips loudly** when a guardrail is
breached: the day's spend passed its cap, the day's profit went negative,
the week's spend passed its cap. Run it with `--check` from cron and the
exit code *is* the alarm: 1 means stop and look.

It is the merged costs-vs-revenue tripwire that sits above per-call spend
accounting: the cost tracker tells you what one call cost; this tells you
whether the whole operation is underwater today.

## Quick start

```bash
cp guardrails.json.example guardrails.json   # declare YOUR lanes + thresholds
python3 pnl-guardrails.py --report           # today + 7-day P&L, per-lane breakdown
python3 pnl-guardrails.py --check            # same, but exit 1 if a guardrail trips
python3 pnl-guardrails.py --cron             # report + save state + JSONL alert log
python3 pnl-guardrails.py --self-test        # offline fixture test (no real logs read)
```

## Lanes are adapters, not built-ins

Nothing about any specific marketplace, miner or service is hardcoded. A
lane is a config entry pointing at a log you already have:

**JSONL lane** — one JSON object per line:

```json
{"name": "task-marketplace", "adapter": "jsonl",
 "path": "~/logs/task-payments.jsonl",
 "amount_field": "amount_usd", "time_field": "time",
 "event_field": "event", "events": ["payment_received"],
 "scale_to_usd": 1.0}
```

`time_field` accepts epoch seconds or ISO timestamps. `events` is an
optional allow-list (count only payments, not applications). `scale_to_usd`
converts token-denominated amounts.

**SQLite lane** — a table with an amount column:

```json
{"name": "miner", "adapter": "sqlite", "path": "~/miner/miner_stats.db",
 "table": "submissions", "amount_column": "amount",
 "status_column": "status", "status_value": "confirmed",
 "time_column": "timestamp", "scale_to_usd": 0.001}
```

Cost lanes use the same adapters (a JSONL cost log is the common case).
Thresholds, state file and alert log paths all live in the same config —
see `guardrails.json.example`. Config path: `--config`, else `$PNL_CONFIG`,
else `./guardrails.json` beside the script.

## Guardrails

| Guardrail | Trips when |
|---|---|
| `DAILY_COST_EXCEEDED` | today's total cost > `daily_cost_alert_usd` |
| `DAILY_PROFIT_LOW` | today's profit ≤ `daily_profit_floor_usd` |
| `WEEKLY_COST_EXCEEDED` | 7-day total cost > `weekly_cost_alert_usd` |

## Honest behaviour

- A missing lane source is a warning and a $0 for that lane — never a
  crash, and never silent: unparsable lines are counted and reported on
  stderr. (Silent $0s are how bleeding lanes hide.)
- ROI is reported as `n/a` when cost is zero instead of a nonsense
  five-digit percentage.
- Each period is totalled from its own window — today's numbers never leak
  into the 7-day column or vice versa.

## Limits

- It reads logs; it cannot see revenue you don't log. A lane with no
  adapter configured is invisible, not zero-risk.
- Thresholds are static config, not forecasts — tune them to your lanes.
- Stdlib-only Python 3.10+, no dependencies, no network calls.

## License

MIT — see `LICENSE`.
