#!/usr/bin/env python3
"""
Agent P&L Guardrails — a profit-and-loss circuit breaker for an autonomous
agent operation.

Merges per-lane costs and revenue from YOUR logs (JSONL files and SQLite
databases, declared in a config file — no lane is built in), totals them for
today and the last 7 days, and trips loudly when a guardrail is breached:
daily cost over cap, daily profit at or below floor, weekly cost over cap.
`--check` exits 1 on any breach, so cron/systemd/CI can stop the line
instead of discovering a bleeding lane at month-end.

Usage:
    python3 pnl-guardrails.py --report    # print today + 7-day P&L (default)
    python3 pnl-guardrails.py --check     # report; exit 1 if any guardrail trips
    python3 pnl-guardrails.py --cron      # report; save state; log alerts as JSONL
    python3 pnl-guardrails.py --self-test # offline fixture test, no real logs read

Config: --config / $PNL_CONFIG / ./guardrails.json beside this script.
See guardrails.json.example for the lane adapter formats. State and alert
log paths come from the config (or --state / --alert-log).
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_CONFIG = {
    "thresholds": {
        "daily_cost_alert_usd": 1.0,
        "daily_profit_floor_usd": 0.0,
        "weekly_cost_alert_usd": 5.0,
    },
    "cost_lanes": [],     # each: {"name": ..., "adapter": "jsonl", ...}
    "revenue_lanes": [],  # each: {"name": ..., "adapter": "jsonl"|"sqlite", ...}
    "state_file": "pnl-state.json",
    "alert_log": "pnl-alerts.jsonl",
}


def warn(msg: str):
    print(f"[pnl] WARN: {msg}", file=sys.stderr)


# ---------- lane adapters ----------
# Every adapter returns the USD total for entries at/after `since`.
# A missing source file is a 0 with a warning, never a crash — and never a
# silent swallow: the original version used bare `except:` everywhere, so a
# corrupt log read as "$0 earned" with no trace.

def jsonl_total(lane: dict, since: datetime) -> float:
    path = Path(lane["path"]).expanduser()
    if not path.exists():
        warn(f"lane {lane.get('name', '?')}: source not found: {path}")
        return 0.0
    amount_field = lane.get("amount_field", "amount_usd")
    time_field = lane.get("time_field", "time")
    events = lane.get("events")  # optional allow-list on lane["event_field"]
    event_field = lane.get("event_field", "event")
    scale = float(lane.get("scale_to_usd", 1.0))
    cutoff = since.timestamp()
    total = 0.0
    bad = 0
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                bad += 1
                continue
            if events is not None and entry.get(event_field) not in events:
                continue
            ts = entry.get(time_field)
            if isinstance(ts, (int, float)):
                if ts < cutoff:
                    continue
            elif isinstance(ts, str):
                try:
                    if datetime.fromisoformat(ts) < since:
                        continue
                except ValueError:
                    bad += 1
                    continue
            total += float(entry.get(amount_field, 0) or 0)
    if bad:
        warn(f"lane {lane.get('name', '?')}: skipped {bad} unparsable line(s) in {path}")
    return round(total * scale, 4)


def sqlite_total(lane: dict, since: datetime) -> float:
    path = Path(lane["path"]).expanduser()
    if not path.exists():
        warn(f"lane {lane.get('name', '?')}: source not found: {path}")
        return 0.0
    table = lane["table"]
    amount_col = lane.get("amount_column", "amount")
    scale = float(lane.get("scale_to_usd", 1.0))
    where, params = [], []
    if lane.get("status_column") and lane.get("status_value") is not None:
        where.append(f"{lane['status_column']} = ?")
        params.append(lane["status_value"])
    if lane.get("time_column"):
        where.append(f"date({lane['time_column']}) >= date(?)")
        params.append(since.strftime("%Y-%m-%d"))
    sql = f"SELECT SUM({amount_col}) FROM {table}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    try:
        conn = sqlite3.connect(str(path))
        try:
            row = conn.execute(sql, params).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as e:
        warn(f"lane {lane.get('name', '?')}: sqlite error: {e}")
        return 0.0
    return round(float(row[0] or 0) * scale, 4)


ADAPTERS = {"jsonl": jsonl_total, "sqlite": sqlite_total}


def lane_total(lane: dict, since: datetime) -> float:
    adapter = ADAPTERS.get(lane.get("adapter", "jsonl"))
    if adapter is None:
        warn(f"lane {lane.get('name', '?')}: unknown adapter {lane.get('adapter')!r}")
        return 0.0
    return adapter(lane, since)


# ---------- report ----------

def period_totals(config: dict, since: datetime) -> dict:
    costs = {lane["name"]: lane_total(lane, since) for lane in config["cost_lanes"]}
    revenue = {lane["name"]: lane_total(lane, since) for lane in config["revenue_lanes"]}
    total_cost = round(sum(costs.values()), 4)
    total_rev = round(sum(revenue.values()), 4)
    profit = round(total_rev - total_cost, 4)
    # ROI is meaningless at zero cost; report None instead of dividing by a
    # epsilon floor (the original divided by max(cost, 0.0001) and printed
    # five-digit ROIs on near-zero spend).
    roi = round(profit / total_cost * 100, 2) if total_cost > 0 else None
    return {"costs": costs, "revenue": revenue, "cost_usd": total_cost,
            "revenue_usd": total_rev, "profit_usd": profit, "roi_pct": roi}


def build_report(config: dict) -> dict:
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=7)
    # Each period is totalled from ITS OWN window. (The original mixed
    # periods: the 7-day total reused the per-lane "today" figure for one
    # lane, and a log fallback counted all-time lines as today's revenue.)
    report = {
        "timestamp": now.isoformat(),
        "today": period_totals(config, today_start),
        "week": period_totals(config, week_start),
        "alerts": [],
    }
    th = config["thresholds"]
    t, w = report["today"], report["week"]
    if t["cost_usd"] > th["daily_cost_alert_usd"]:
        report["alerts"].append(
            f"DAILY_COST_EXCEEDED: ${t['cost_usd']:.2f} > ${th['daily_cost_alert_usd']:.2f}")
    if t["profit_usd"] <= th["daily_profit_floor_usd"]:
        report["alerts"].append(
            f"DAILY_PROFIT_LOW: ${t['profit_usd']:.2f} <= ${th['daily_profit_floor_usd']:.2f}")
    if w["cost_usd"] > th["weekly_cost_alert_usd"]:
        report["alerts"].append(
            f"WEEKLY_COST_EXCEEDED: ${w['cost_usd']:.2f} > ${th['weekly_cost_alert_usd']:.2f}")
    return report


def print_report(report: dict):
    t, w = report["today"], report["week"]
    print("=" * 50)
    print("  P&L GUARDRAILS REPORT")
    print("=" * 50)
    for label, p in (("Today", t), ("7-Day", w)):
        roi = f"{p['roi_pct']:.1f}%" if p["roi_pct"] is not None else "n/a (no cost)"
        print(f"\n{label}")
        print(f"  Revenue:  ${p['revenue_usd']:.4f}")
        print(f"  Cost:     ${p['cost_usd']:.4f}")
        print(f"  Profit:   ${p['profit_usd']:.4f}  (ROI: {roi})")
    print("\nBreakdown (today)")
    for name, val in t["revenue"].items():
        print(f"  revenue/{name:16s}: ${val:.4f}")
    for name, val in t["costs"].items():
        print(f"  cost/{name:19s}: ${val:.4f}")
    if report["alerts"]:
        print("\nALERTS:")
        for a in report["alerts"]:
            print(f"  !! {a}")
    else:
        print("\nAll guardrails clear")
    print("=" * 50)


def load_config(path: Path) -> dict:
    if not path.exists():
        print(f"[pnl] ERROR: config not found: {path}\n"
              "Copy guardrails.json.example to guardrails.json and declare your lanes.",
              file=sys.stderr)
        sys.exit(1)
    try:
        user = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        print(f"[pnl] ERROR: config is not valid JSON: {e}", file=sys.stderr)
        sys.exit(1)
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    config["thresholds"].update(user.get("thresholds", {}))
    config["cost_lanes"] = user.get("cost_lanes", [])
    config["revenue_lanes"] = user.get("revenue_lanes", [])
    for key in ("state_file", "alert_log"):
        if key in user:
            config[key] = user[key]
    for lane in config["cost_lanes"] + config["revenue_lanes"]:
        if "name" not in lane or "path" not in lane:
            print(f"[pnl] ERROR: every lane needs a 'name' and a 'path': {lane}",
                  file=sys.stderr)
            sys.exit(1)
    return config


def self_test() -> int:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        now = datetime.now()
        # Cost lane: $2.50 today, $1.00 eight days ago (outside both windows
        # for week? no — 8 days ago is outside the 7-day window too).
        cost_log = td / "costs.jsonl"
        cost_log.write_text("\n".join([
            json.dumps({"time": now.timestamp(), "cost_usd": 2.50}),
            json.dumps({"time": (now - timedelta(days=8)).timestamp(), "cost_usd": 1.00}),
            "not json",
        ]) + "\n")
        rev_log = td / "rev.jsonl"
        rev_log.write_text("\n".join([
            json.dumps({"time": now.timestamp(), "event": "paid", "amount_usd": 1.00}),
            json.dumps({"time": now.timestamp(), "event": "applied", "amount_usd": 99.0}),
            json.dumps({"time": (now - timedelta(days=3)).timestamp(),
                        "event": "paid", "amount_usd": 4.00}),
        ]) + "\n")
        db = td / "rev.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE submissions (amount REAL, status TEXT, timestamp TEXT)")
        conn.execute("INSERT INTO submissions VALUES (10.0, 'confirmed', ?)",
                     (now.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute("INSERT INTO submissions VALUES (7.0, 'pending', ?)",
                     (now.strftime("%Y-%m-%d %H:%M:%S"),))
        conn.commit(); conn.close()
        config = json.loads(json.dumps(DEFAULT_CONFIG))
        config["cost_lanes"] = [{"name": "api", "adapter": "jsonl", "path": str(cost_log),
                                 "amount_field": "cost_usd"}]
        config["revenue_lanes"] = [
            {"name": "tasks", "adapter": "jsonl", "path": str(rev_log),
             "events": ["paid"]},
            {"name": "miner", "adapter": "sqlite", "path": str(db),
             "table": "submissions", "amount_column": "amount",
             "status_column": "status", "status_value": "confirmed",
             "time_column": "timestamp", "scale_to_usd": 0.1},
        ]
        report = build_report(config)
        t, w = report["today"], report["week"]
        assert t["cost_usd"] == 2.50, t
        assert t["revenue"]["tasks"] == 1.00, t          # 'applied' excluded, old excluded
        assert t["revenue"]["miner"] == 1.00, t          # 10.0 * 0.1, pending excluded
        assert w["revenue"]["tasks"] == 5.00, w          # today + 3-days-ago
        assert w["cost_usd"] == 2.50, w                  # 8-days-ago outside week window
        assert t["profit_usd"] == -0.50, t
        assert any(a.startswith("DAILY_COST_EXCEEDED") for a in report["alerts"])
        assert any(a.startswith("DAILY_PROFIT_LOW") for a in report["alerts"])
        print("[pnl] self-test PASSED")
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="P&L circuit breaker for agent operations.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--report", action="store_true", help="(default) print the report")
    mode.add_argument("--check", action="store_true",
                      help="report; exit 1 if any guardrail trips")
    mode.add_argument("--cron", action="store_true",
                      help="report; save state; append alerts to the alert log")
    mode.add_argument("--self-test", action="store_true",
                      help="run the offline fixture test and exit")
    ap.add_argument("--config", default=os.environ.get(
        "PNL_CONFIG", str(Path(__file__).resolve().parent / "guardrails.json")))
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    config = load_config(Path(args.config))
    report = build_report(config)
    print_report(report)

    if args.cron:
        state_path = Path(config["state_file"]).expanduser()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(report, indent=2))
        if report["alerts"]:
            log_path = Path(config["alert_log"]).expanduser()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a") as f:
                for alert in report["alerts"]:
                    f.write(json.dumps({"time": report["timestamp"], "alert": alert,
                                        "profit_today_usd": report["today"]["profit_usd"]}) + "\n")
            print(f"[pnl] {len(report['alerts'])} alert(s) logged to {log_path}")
    if args.check and report["alerts"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
