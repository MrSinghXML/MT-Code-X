"""Local web UI combining an isolated backtest report and live MTQuant catalog.

Read-only: it reads saved portfolio configurations from mtQuant and never
changes them.  The Strategy configurations tab joins every saved portfolio
with its results in the uploaded backtest, flags risk / reconciliation issues
and shows what changed since the previous fetch.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.serving import make_server
from werkzeug.utils import secure_filename

from mtquant_server import MCP_EXE, MTQuant, _casefold_get, _extract_portfolio_rows
from mtquant_strategy_catalog import decode, display_record, fmt_value, unwrap_items


BASE = Path(__file__).resolve().parent
REPORT_SCRIPT = BASE / "mtquant_combined_report.py"
RUNS = BASE / "report_runs" / "combined_runs"
RUNS.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
FULL_CONFIG_BATCH = 20          # get_portfolios limit when reading full configs
LIST_PAGE_SIZE = 500
CATALOG_LOCK = threading.RLock()   # protects STATE
FETCH_LOCK = threading.Lock()      # one MCP catalog fetch at a time
SNAPSHOT_IGNORED_KEYS = {"updated_at"}

STATE = {"report_dir": None, "report_name": None, "report_file": None, "run_id": None,
         "backtest": None, "payload": None, "include_temporary": False,
         "catalog_error": "Fetch a backtest report to build the combined view."}
FINISH_LOCK = threading.RLock()
FINISH_PLANS: dict[str, dict] = {}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
app.config["JSON_SORT_KEYS"] = False


# ============================================================
# Small helpers
# ============================================================

def num(value):
    """Finite float from a number or mtQuant {value, is_percent} object."""
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def inr(value) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    return f"{sign}₹{abs(round(value)):,}"


def pid_of(row) -> str:
    return str(_casefold_get(row, "id", "portfolioId", "portfolio_id") or "").strip()


def legs_of(config: dict) -> list[dict]:
    legs = config.get("legs") if isinstance(config, dict) else None
    return [leg for leg in legs if isinstance(leg, dict)] if isinstance(legs, list) else []


# ============================================================
# mtQuant reads
# ============================================================

def fetch_inventory(client: MTQuant, include_temporary: bool) -> list[dict]:
    inventory, offset = [], 0
    while True:
        result = client.list_portfolios(
            fields=["id", "strategy_tag", "exchange_symbol", "enabled", "updated_at"],
            limit=LIST_PAGE_SIZE, offset=offset, include_disabled=True,
            include_temporary=include_temporary,
        )
        page = _extract_portfolio_rows(result)
        inventory.extend(page)
        total = result.get("total") if isinstance(result, dict) else None
        if not page or len(page) < LIST_PAGE_SIZE or (total is not None and offset + len(page) >= int(total)):
            break
        offset += len(page)
    # De-duplicate while keeping order (paging overlaps must not double rows).
    seen, unique = set(), []
    for row in inventory:
        key = pid_of(row).casefold()
        if key and key not in seen:
            seen.add(key)
            unique.append(row)
    return unique


def call_read_full(client: MTQuant, portfolio_ids: list[str]) -> tuple[list[dict], list[str]]:
    """Read full configs (max 20 ids per call). Returns (items, missing_ids)."""
    if not portfolio_ids:
        return [], []
    args = {"portfolioIds": portfolio_ids}
    mode = getattr(client, "_combined_catalog_get_portfolios_mode", None)
    if mode is None:
        if "get_portfolios" in client.tool_names():
            mode = "direct"
        else:
            described = client.call(client.resolve_tool("describe_tool"), {"names": ["get_portfolios"]})
            tools = _casefold_get(described, "tools") if isinstance(described, dict) else []
            item = next((x for x in (tools or []) if isinstance(x, dict) and x.get("name") == "get_portfolios"), None)
            schema = _casefold_get(item, "input_schema", "inputSchema") if item else None
            if not isinstance(schema, dict) or "portfolioIds" not in schema.get("properties", {}):
                raise RuntimeError("mtQuant does not expose the full portfolio configuration reader (get_portfolios).")
            mode = "gateway"
        client._combined_catalog_get_portfolios_mode = mode
    if mode == "direct":
        result = client.call("get_portfolios", args)
    else:
        result = client.call(client.resolve_tool("call_tool"), {"name": "get_portfolios", "arguments": args})
    decoded = decode(result)
    missing = _casefold_get(decoded, "missing") if isinstance(decoded, dict) else None
    missing = [str(x) for x in missing] if isinstance(missing, list) else []
    items = [item for item in unwrap_items(result) if isinstance(item, dict)]
    if not items and len(missing) < len(portfolio_ids):
        raise RuntimeError("mtQuant returned no full portfolio configuration rows.")
    # Older servers may omit the id in full configs: fall back to request order
    # only when every requested id came back and the counts line up exactly.
    if any(not pid_of(x) for x in items) and not missing and len(items) == len(portfolio_ids):
        items = [x if pid_of(x) else {**x, "id": pid} for x, pid in zip(items, portfolio_ids)]
    return items, missing


def fetch_catalog(include_temporary: bool = False) -> tuple[list[dict], dict, list[str], str]:
    """Return (inventory, configs_by_casefold_id, missing_ids, timestamp)."""
    if not Path(MCP_EXE).is_file():
        raise FileNotFoundError(f"mtQuant MCP server executable was not found: {MCP_EXE}")
    with FETCH_LOCK:
        client = MTQuant(MCP_EXE)
        try:
            client.start()
            client.initialize()
            inventory = fetch_inventory(client, include_temporary)
            ids = [str(_casefold_get(r, "id", "portfolioId", "portfolio_id")) for r in inventory]
            configs, missing = {}, []
            for start in range(0, len(ids), FULL_CONFIG_BATCH):
                items, gone = call_read_full(client, ids[start:start + FULL_CONFIG_BATCH])
                missing.extend(gone)
                for config in items:
                    key = pid_of(config).casefold()
                    if key:
                        configs[key] = config
            stamp = datetime.now().astimezone().isoformat(timespec="seconds")
            return inventory, configs, missing, stamp
        finally:
            client.close()


# ============================================================
# Configuration projection / derived values
# ============================================================

def project_config(config: dict) -> dict:
    """Project full mtQuant JSON into the leg-aligned arrays used by display_record."""
    legs = legs_of(config)
    paths = {
        "leg_sno": lambda x, i: x.get("leg_sno", i + 1),
        "action": lambda x, i: x.get("action"),
        "instrument_type": lambda x, i: x.get("instrument_type"),
        "lots": lambda x, i: x.get("lots"),
        "quantity": lambda x, i: x.get("quantity"),
        "expiry_type": lambda x, i: x.get("expiry_type"),
        "strike_selection.value_type": lambda x, i: (x.get("strike_selection") or {}).get("value_type"),
        "strike_selection.value_target": lambda x, i: (x.get("strike_selection") or {}).get("value_target"),
        "wait_and_trade": lambda x, i: x.get("wait_and_trade"),
        "target_type": lambda x, i: x.get("target_type"),
        "target_value": lambda x, i: x.get("target_value"),
        "sl_type": lambda x, i: x.get("sl_type"),
        "sl_value": lambda x, i: x.get("sl_value"),
        "on_sl": lambda x, i: x.get("on_sl"),
        "on_target": lambda x, i: x.get("on_target"),
    }
    projected = {k: v for k, v in config.items() if k != "legs"}
    projected["legs.length"] = len(legs)
    for path, getter in paths.items():
        projected[f"legs[].{path}"] = [getter(leg, i) for i, leg in enumerate(legs)]
    return projected


def max_loss_rupees(config: dict) -> tuple[float | None, str | None, str]:
    """Configured portfolio max loss in rupees, honouring the per-lot basis flag.

    Returns (amount, reason_if_not_scored, basis_note).
    """
    typ = str(config.get("combined_sl_type") or "none").lower()
    value = config.get("combined_sl_value")
    if typ == "none":
        return None, "No combined loss limit", ""
    if typ != "combined_loss":
        return None, f"Limit basis {typ} is not rupee loss", ""
    if isinstance(value, dict) and value.get("is_percent"):
        return None, "Combined loss is percent-based", ""
    amount = num(value)
    if amount is None:
        return None, "Combined loss value missing", ""
    if amount == 0:
        return None, "No combined loss limit (0)", ""
    amount = abs(amount)
    if config.get("tgt_sl_entry_on_per_lot_basis"):
        lots = [int(n) for n in (num(leg.get("lots")) for leg in legs_of(config)) if n and n > 0]
        if not lots:
            return None, "Per-lot limit but leg lots unknown", ""
        mult = min(lots)
        note = f"per lot × {mult}" + (" (mixed leg lots, smallest used)" if len(set(lots)) > 1 else "")
        return amount * mult, None, note
    return amount, None, "absolute"


def leg_label(leg: dict, index: int) -> str:
    return f"L{leg.get('leg_sno', index + 1)}"


def trail_text(trail, rupees: bool = False) -> str | None:
    if not isinstance(trail, dict):
        return None
    by, every = trail.get("trail_by"), trail.get("trail_every")
    if not num(by):
        return None
    if rupees and not (isinstance(by, dict) and by.get("is_percent")):
        return f"{inr(num(by))} every {inr(num(every))}"
    return f"{fmt_value(by)} every {fmt_value(every)}"


DAY_ABBR = {"monday": "Mon", "tuesday": "Tue", "wednesday": "Wed", "thursday": "Thu",
            "friday": "Fri", "saturday": "Sat", "sunday": "Sun"}


def extra_columns(config: dict) -> dict:
    legs = legs_of(config)
    leg_trails = [f"{leg_label(l, i)} {t}" for i, l in enumerate(legs) if (t := trail_text(l.get("sl_trail")))]
    lots = [num(l.get("lots")) for l in legs]
    if lots and all(x is not None for x in lots) and len(set(lots)) == 1:
        lots_text = f"{lots[0]:g} × {len(lots)} legs"
    else:
        lots_text = "; ".join(f"{leg_label(l, i)} {fmt_value(l.get('lots'))}" for i, l in enumerate(legs)) or "—"
    days = config.get("run_on_days") or []
    days = [DAY_ABBR.get(str(d).lower(), str(d)) for d in days] if isinstance(days, list) else []
    if days == ["Mon", "Tue", "Wed", "Thu", "Fri"]:
        days_text = "Mon–Fri"
    else:
        days_text = ", ".join(days) or "—"
    dte = config.get("dte_selection")
    if isinstance(dte, list) and dte:
        days_text += f" · DTE {', '.join(map(str, dte))}"
    return {
        "Leg SL trail": "; ".join(leg_trails) or "—",
        "Portfolio SL trail": trail_text(config.get("combined_sl_trail"), rupees=True) or "—",
        "Move SL to cost": "Yes" if config.get("move_sl_to_cost") else ("No" if config else "—"),
        "Lots": lots_text,
        "Run days": days_text,
    }


# ============================================================
# Backtest join
# ============================================================

def series_metrics(pnl: list, turnover: list | None = None, intraday: list | None = None,
                   intraday_high: list | None = None) -> dict:
    equity = peak = max_dd = 0.0
    traded = []
    dd_days = dd_streak = max_dd_streak = 0
    for i, raw in enumerate(pnl or []):
        value = num(raw)
        if value is None:
            continue
        equity += value
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        t = num(turnover[i]) if turnover and i < len(turnover) else None
        if (t > 0) if t is not None else value != 0:
            traded.append(value)
            if equity < peak:
                dd_days += 1
                dd_streak += 1
                max_dd_streak = max(max_dd_streak, dd_streak)
            else:
                dd_streak = 0
    lows = [v for v in (num(x) for x in (intraday or [])) if v is not None]
    ranges = [high - low for high, low in zip((num(x) for x in (intraday_high or [])),
                                              (num(x) for x in (intraday or [])))
              if high is not None and low is not None and high >= low]
    wins = sum(1 for v in traded if v > 0)
    return {
        "pnl": equity,
        "max_dd": max_dd,
        "win_pct": wins / len(traded) * 100 if traded else None,
        "worst_day": min(traded) if traded else None,
        "best_day": max(traded) if traded else None,
        "worst_intraday": min(lows) if lows else None,
        "max_daily_range": max(ranges) if ranges else None,
        "dd_days": dd_days,
        "max_dd_streak": max_dd_streak,
        "days": len(traded),
        "avg_day": equity / len(traded) if traded else None,
    }


def load_backtest(dashboard: Path) -> dict:
    """Read the data block embedded in dashboard_MTquant_exact_DD.html."""
    try:
        raw = dashboard.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"const D\s*=\s*", raw)
        if not match:
            return {"error": "Backtest data block not found in the generated dashboard.", "portfolios": {}}
        data, _ = json.JSONDecoder().raw_decode(raw, match.end())
    except Exception as exc:  # report still works; only the join is skipped
        return {"error": f"Could not read backtest data: {exc}", "portfolios": {}}
    dates = data.get("dates") or []
    tag_of = {p: tag for tag, members in (data.get("tags") or {}).items() for p in (members or [])}
    turnover, intraday = data.get("turnover") or {}, data.get("intradayLow") or {}
    intraday_high = data.get("intradayHigh") or {}
    leg_files, tag_files = data.get("legFiles") or {}, data.get("tagFiles") or {}
    portfolios = {}
    for pid, series in (data.get("series") or {}).items():
        metrics = series_metrics(series, turnover.get(pid), intraday.get(pid), intraday_high.get(pid))
        metrics.update(tag=tag_of.get(pid, ""), file=leg_files.get(pid))
        portfolios[pid] = metrics
    return {"source": data.get("source"), "portfolios": portfolios, "tag_files": tag_files,
            "first": dates[0] if dates else None, "last": dates[-1] if dates else None,
            "dates": len(dates), "error": None}


# ============================================================
# Change tracking between fetches
# ============================================================

def flatten_config(value, prefix: str = "") -> dict:
    out = {}
    if isinstance(value, dict):
        for key in sorted(value):
            if key in SNAPSHOT_IGNORED_KEYS:
                continue
            out.update(flatten_config(value[key], f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        if value and all(isinstance(x, dict) for x in value):
            for i, item in enumerate(value):
                label = f"L{item['leg_sno']}" if "leg_sno" in item else str(i)
                out.update(flatten_config(item, f"{prefix}[{label}]"))
        else:
            out[prefix] = json.dumps(value, sort_keys=True, default=str)
    else:
        out[prefix] = value
    return out


def pretty_path(path: str) -> str:
    path = re.sub(r"^legs\[(L\d+)\]\.", r"\1 ", path)
    return re.sub(r"\.value$", "", path)


def diff_configs(before: dict, after: dict, limit: int = 6) -> list[str]:
    changes = []
    for key in sorted(set(before) | set(after)):
        if before.get(key, "∅") != after.get(key, "∅"):
            changes.append(f"{pretty_path(key)}: {fmt_value(before.get(key))} → {fmt_value(after.get(key))}")
    if len(changes) > limit:
        changes = changes[:limit] + [f"+{len(changes) - limit} more"]
    return changes


def snapshot_path(include_temporary: bool) -> Path:
    return RUNS / ("catalog_snapshot_with_temporary.json" if include_temporary else "catalog_snapshot.json")


def load_snapshot(include_temporary: bool) -> dict | None:
    try:
        return json.loads(snapshot_path(include_temporary).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_snapshot(include_temporary: bool, stamp: str, configs: dict) -> None:
    path = snapshot_path(include_temporary)
    data = {"fetched": stamp, "configs": {pid_of(c) or key: flatten_config(c) for key, c in configs.items()}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


# ============================================================
# Payload assembly (pure; unit-tested)
# ============================================================

def build_payload(inventory: list[dict], configs: dict, missing: list[str], backtest: dict | None,
                  previous: dict | None, stamp: str | None, report_prefix: str = "") -> dict:
    bt = (backtest or {}).get("portfolios") or {}
    bt_by_key = {k.casefold(): k for k in bt}
    tag_files = (backtest or {}).get("tag_files") or {}
    prev_configs = (previous or {}).get("configs") or {}
    prev_by_key = {k.casefold(): v for k, v in prev_configs.items()}
    missing_keys = {m.casefold() for m in missing}
    rows, raws, calcs, seen = [], [], [], set()

    def link(rel):
        return f"{report_prefix}/{rel}" if rel and report_prefix else None

    for info in inventory:
        pid = pid_of(info)
        if not pid:
            continue
        key = pid.casefold()
        seen.add(key)
        config = configs.get(key) or {}
        display = display_record(project_config(config) if config else {}, info)
        display = {k: v for k, v in display.items() if not k.startswith("_")}
        display.update(extra_columns(config))
        loss, loss_reason, loss_note = max_loss_rupees(config) if config else (None, "Configuration not read", "")
        recon = []
        if not config:
            recon.append("Config unreadable" + (" (reported missing by mtQuant)" if key in missing_keys else ""))
        bt_key = bt_by_key.get(key)
        metrics = bt.get(bt_key) if bt_key else None
        if bt and not metrics:
            recon.append("Not in this backtest")
        if metrics:
            if metrics.get("tag") and display.get("Strategy tag") and metrics["tag"].casefold() != str(display["Strategy tag"]).casefold():
                recon.append(f"Tag changed: backtest {metrics['tag']} → now {display['Strategy tag']}")
            low = metrics.get("worst_intraday")
            if loss and low is not None and low < -loss * 1.05:
                recon.append(f"Backtest intraday low {inr(low)} beyond configured max loss {inr(loss)}")
        changes, change_state = [], "first"
        if not config:
            change_state = "n/a"
        elif previous is not None:
            before = prev_by_key.get(key)
            if before is None:
                changes, change_state = ["New since last fetch"], "new"
            else:
                changes = diff_configs(before, flatten_config(config))
                change_state = "changed" if changes else "same"
        tag = display.get("Strategy tag") or ""
        rows.append(display)
        raws.append(config)
        calcs.append({
            "id": pid, "symbol": str(display.get("Index") or "").upper(), "hasConfig": bool(config),
            "legs": [{"lots": num(l.get("lots")) or 0, "action": str(l.get("action") or "").lower(),
                      "idle": l.get("is_idle") is True} for l in legs_of(config)],
            "maxLoss": loss, "maxLossReason": loss_reason, "maxLossBasis": loss_note,
            "bt": metrics, "btLink": link(metrics.get("file")) if metrics else None,
            "tagLink": link(tag_files.get(tag)), "recon": recon,
            "changes": changes, "changeState": change_state,
        })

    for key, bt_key in bt_by_key.items():          # in the backtest, gone from mtQuant
        if key in seen:
            continue
        metrics = bt[bt_key]
        rows.append({"Portfolio / strategy name": bt_key, "Strategy tag": metrics.get("tag", ""),
                     "Index": "", "Enabled": "—", "Legs": "—"})
        raws.append({})
        calcs.append({"id": bt_key, "symbol": "", "hasConfig": False, "legs": [], "maxLoss": None,
                      "maxLossReason": "Not saved in mtQuant", "maxLossBasis": "", "bt": metrics,
                      "btLink": link(metrics.get("file")), "tagLink": link(tag_files.get(metrics.get("tag"))),
                      "recon": ["Backtest only – not found in mtQuant"], "changes": [], "changeState": "n/a"})

    removed = sorted(v for k, v in {k.casefold(): k for k in prev_configs}.items() if k not in seen)
    return {
        "rows": rows, "raw": raws, "calc": calcs,
        "meta": {"count": len(inventory), "updated": stamp, "missing": missing,
                 "previousFetch": (previous or {}).get("fetched"), "removed": removed,
                 "backtest": {k: (backtest or {}).get(k) for k in ("source", "first", "last", "dates", "error")}
                 | {"portfolios": len(bt)}},
        "error": None,
    }


def refresh_payload(include_temporary: bool) -> dict:
    inventory, configs, missing, stamp = fetch_catalog(include_temporary)
    previous = load_snapshot(include_temporary)
    with CATALOG_LOCK:
        backtest, run_id = STATE["backtest"], STATE["run_id"]
    prefix = f"/report/{run_id}" if run_id else ""
    payload = build_payload(inventory, configs, missing, backtest, previous, stamp, prefix)
    payload["meta"]["includeTemporary"] = include_temporary
    try:
        save_snapshot(include_temporary, stamp, configs)
    except OSError as exc:
        payload["meta"]["snapshotError"] = str(exc)
    return payload


def inventory_signature(rows: list[dict]) -> list[tuple[str, str, str]]:
    return sorted((pid_of(r).casefold(), str(_casefold_get(r, "updated_at") or ""),
                   str(_casefold_get(r, "strategy_tag") or "")) for r in rows)


def resolve_finish_selection(selected: list[str], saved: dict[str, str]) -> tuple[set[str], list[dict], list[str]]:
    """Match exact saved IDs, then known backtest re-entry suffixes to saved roots."""
    keep, aliases, absent = set(), [], []
    for report_id in selected:
        key = report_id.casefold()
        if key in saved:
            keep.add(key)
            continue
        root = re.sub(r"(?:_(?:SL|TGT))?_REX\d+$", "", report_id, flags=re.I)
        root_key = root.casefold()
        if root != report_id and root_key in saved:
            keep.add(root_key)
            aliases.append({"report": report_id, "saved": saved[root_key]})
        else:
            absent.append(report_id)
    return keep, aliases, sorted(absent, key=str.casefold)


def call_bulk_delete(client: MTQuant, ids: list[str], confirm: bool) -> dict:
    """Delete an explicitly confirmed exact list through mtQuant."""
    if not confirm or not ids:
        raise ValueError("Bulk deletion requires a confirmed, nonempty exact-ID list.")
    name = "delete_portfolios_bulk"
    args = {"portfolioIds": ids, "confirm": confirm, "stopOnError": True}
    if name in client.tool_names():
        result = client.call(name, args)
    else:
        described = decode(client.call(client.resolve_tool("describe_tool"), {"names": [name]}))
        definitions = _casefold_get(described, "tools") if isinstance(described, dict) else None
        item = next((x for x in (definitions or []) if isinstance(x, dict) and x.get("name") == name), None)
        schema = _casefold_get(item, "input_schema", "inputSchema") if item else None
        if not isinstance(schema, dict) or not {"portfolioIds", "confirm"}.issubset(schema.get("properties", {})):
            raise RuntimeError("mtQuant bulk portfolio deletion is unavailable or its schema is unverified.")
        result = client.call(client.resolve_tool("call_tool"), {"name": name, "arguments": args})
    decoded = decode(result)
    if not isinstance(decoded, dict):
        raise RuntimeError("mtQuant returned an unreadable bulk-delete response.")
    return decoded


def empty_payload(error: str, include_temporary: bool = False) -> dict:
    with CATALOG_LOCK:
        backtest = STATE["backtest"]
    payload = build_payload([], {}, [], backtest, None, None,
                            f"/report/{STATE['run_id']}" if STATE["run_id"] else "")
    payload["error"] = error
    payload["meta"]["includeTemporary"] = include_temporary
    return payload


# ============================================================
# Routes
# ============================================================

@app.get("/")
@app.get("/dashboard")
def index():
    # Served as-is (not through Jinja) so JS such as `{#` can never break the page.
    return Response(PAGE, mimetype="text/html")


@app.post("/api/build")
def build_combined():
    upload = request.files.get("report")
    if not upload or not upload.filename:
        return jsonify(error="Choose an mtQuant detailed report HTML file first."), 400
    safe_name = secure_filename(upload.filename) or "report.html"
    if not safe_name.lower().endswith((".htm", ".html")):
        return jsonify(error="Select an .htm or .html backtest report."), 400
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:8]
    run_dir = RUNS / run_id
    source_dir, output_dir = run_dir / "source", run_dir / "backtest_report"
    source_dir.mkdir(parents=True, exist_ok=False)
    output_dir.mkdir(parents=True, exist_ok=True)
    source_path = source_dir / safe_name
    upload.save(source_path)
    if not source_path.is_file() or source_path.stat().st_size == 0:
        return jsonify(error="The uploaded backtest report is empty."), 400
    command = [sys.executable, str(REPORT_SCRIPT), str(source_path), "--outdir", str(output_dir), "--no-open"]
    try:
        process = subprocess.run(command, cwd=str(BASE), capture_output=True, text=True,
                                 timeout=15 * 60, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return jsonify(error="Backtest report generation timed out after 15 minutes."), 500
    except Exception as exc:
        return jsonify(error=f"Could not run report generator: {exc}"), 500
    if process.returncode != 0:
        details = (process.stderr or process.stdout or "Unknown report generation error").strip()
        return jsonify(error="Backtest report generation failed:\n" + details[-8000:]), 500
    dashboard = output_dir / "dashboard_MTquant_exact_DD.html"
    if not dashboard.is_file():
        candidates = sorted(output_dir.glob("*.html"))
        dashboard = next((p for p in candidates if "dashboard" in p.name.lower()), candidates[0] if candidates else dashboard)
    if not dashboard.is_file():
        return jsonify(error="Report generation finished, but its dashboard HTML was not found."), 500

    include_temporary = request.form.get("includeTemporary") == "true"
    with CATALOG_LOCK:
        STATE.update(report_dir=output_dir, report_name=safe_name, report_file=dashboard.name,
                     run_id=run_id, backtest=load_backtest(dashboard), include_temporary=include_temporary)
    try:
        payload = refresh_payload(include_temporary)
    except Exception as exc:
        payload = empty_payload(str(exc), include_temporary)
    with CATALOG_LOCK:
        STATE.update(payload=payload, catalog_error=payload["error"])
    return jsonify(
        source_name=safe_name,
        run_id=run_id,
        report_updated=datetime.now().astimezone().isoformat(timespec="seconds"),
        report_url=f"/report/{run_id}/{dashboard.name}",
        catalog=payload,
    )


@app.get("/report/<run_id>/<path:filename>")
def report_file(run_id: str, filename: str):
    output_dir = (RUNS / run_id / "backtest_report").resolve()
    try:
        output_dir.relative_to(RUNS.resolve())
    except ValueError:
        return "Not found", 404
    if not output_dir.is_dir():
        return "Report run not found", 404
    return send_from_directory(output_dir, filename)


@app.get("/api/catalog")
def catalog_api():
    with CATALOG_LOCK:
        payload, error = STATE["payload"], STATE["catalog_error"]
    return jsonify(payload or empty_payload(error or "No catalog loaded yet."))


@app.post("/api/catalog/refresh")
def refresh_catalog_api():
    with CATALOG_LOCK:
        default = STATE["include_temporary"]
    include_temporary = request.args.get("includeTemporary", str(default)).lower() == "true"
    try:
        payload = refresh_payload(include_temporary)
    except Exception as exc:
        with CATALOG_LOCK:
            STATE["catalog_error"] = str(exc)
        return jsonify(error=str(exc)), 502
    with CATALOG_LOCK:
        STATE.update(payload=payload, catalog_error=None, include_temporary=include_temporary)
    return jsonify(payload)


@app.post("/api/finish/preview")
def finish_preview_api():
    body = request.get_json(silent=True) or {}
    selected = body.get("keep_ids")
    with CATALOG_LOCK:
        run_id, backtest, include_temporary = STATE["run_id"], STATE["backtest"], STATE["include_temporary"]
    if not run_id or not backtest or backtest.get("error"):
        return jsonify(error="Build a valid combined backtest report before using Finish."), 400
    if body.get("run_id") != run_id or not isinstance(selected, list) or not selected:
        return jsonify(error="The report selection is empty or belongs to another run."), 400
    if any(not isinstance(x, str) or not x.strip() for x in selected):
        return jsonify(error="The report supplied an invalid portfolio identifier."), 400
    report_selection_keys = {x.casefold() for x in selected}
    report_keys = {x.casefold() for x in backtest.get("portfolios", {})}
    if len(report_selection_keys) != len(selected) or not report_selection_keys.issubset(report_keys):
        return jsonify(error="The selected identifiers do not match this backtest report."), 400
    try:
        inventory, configs, missing_configs, stamp = fetch_catalog(include_temporary)
        saved = {pid_of(row).casefold(): pid_of(row) for row in inventory}
        keep_keys, aliases, absent = resolve_finish_selection(selected, saved)
        if not keep_keys:
            return jsonify(error="None of the selected report portfolios map to saved mtQuant portfolios. Nothing can be safely retained.",
                           unmatched=absent), 409
        delete_ids = sorted((pid_of(row) for row in inventory if pid_of(row).casefold() not in keep_keys), key=str.casefold)
        unreadable = sorted(x for x in delete_ids if x.casefold() not in configs or x in missing_configs)
        if unreadable:
            return jsonify(error="Some deletion candidates have no readable configuration; deletion was stopped.",
                           unreadable=unreadable), 409
        # This mtQuant build returns validation_error for confirm=false even
        # when it includes would_delete[]. Preview only reads inventory/configs;
        # never invoke a deletion tool until the user confirms the exact list.
    except Exception as exc:
        return jsonify(error=f"Could not verify mtQuant deletion preview: {exc}"), 502
    token = uuid.uuid4().hex
    with FINISH_LOCK:
        FINISH_PLANS.clear()
        FINISH_PLANS[token] = {"run_id": run_id, "report_selection_keys": report_selection_keys,
                               "keep_keys": keep_keys, "keep_ids": sorted((saved[k] for k in keep_keys), key=str.casefold),
                               "delete_ids": delete_ids, "inventory": inventory_signature(inventory),
                               "configs": {x: configs[x.casefold()] for x in delete_ids},
                               "include_temporary": include_temporary, "created": time.monotonic(), "stamp": stamp}
    return jsonify(token=token, keep=FINISH_PLANS[token]["keep_ids"], delete=delete_ids,
                   report_selected=selected, aliases=aliases, absent=absent,
                   scope="All saved portfolios including disabled" + (" and temporary" if include_temporary else "; temporary excluded"),
                   fetched=stamp, confirmation=f"DELETE {len(delete_ids)} PORTFOLIOS")


@app.post("/api/finish/execute")
def finish_execute_api():
    body = request.get_json(silent=True) or {}
    token = body.get("token")
    with FINISH_LOCK:
        plan = FINISH_PLANS.pop(token, None) if isinstance(token, str) else None
        if not plan:
            return jsonify(error="Finish preview expired. Run Finish again."), 409
        with CATALOG_LOCK:
            current_run = STATE["run_id"]
        if current_run != plan["run_id"] or time.monotonic() - plan["created"] > 600:
            return jsonify(error="The report or preview changed. Run Finish again."), 409
        if body.get("confirmation") != f"DELETE {len(plan['delete_ids'])} PORTFOLIOS":
            return jsonify(error="Type the exact confirmation phrase shown in the preview."), 400
        selected = body.get("keep_ids")
        if not isinstance(selected, list) or {str(x).casefold() for x in selected} != plan["report_selection_keys"]:
            return jsonify(error="The report selection changed. Run Finish again."), 409
        if not plan["delete_ids"]:
            return jsonify(deleted=[], backup=None, message="All saved portfolios are in the selected basket." )
        client = MTQuant(MCP_EXE)
        deleted = []
        backup = None
        try:
            with FETCH_LOCK:
                client.start()
                client.initialize()
                current_inventory = fetch_inventory(client, plan["include_temporary"])
                if inventory_signature(current_inventory) != plan["inventory"]:
                    return jsonify(error="mtQuant portfolios changed since the preview. Nothing was deleted; run Finish again."), 409
                backup = RUNS / plan["run_id"] / ("finish_deleted_config_backup_" + uuid.uuid4().hex[:8] + ".json")
                backup.write_text(json.dumps({"preview_fetched": plan["stamp"], "portfolios": plan["configs"]},
                                             ensure_ascii=False, default=str, indent=2), encoding="utf-8")
                for start in range(0, len(plan["delete_ids"]), 200):
                    chunk = plan["delete_ids"][start:start + 200]
                    result = call_bulk_delete(client, chunk, True)
                    actual = result.get("deleted")
                    if not isinstance(actual, list):
                        raise RuntimeError("mtQuant did not return a verifiable deleted list. Check its inventory before retrying.")
                    deleted.extend(str(x) for x in actual)
                    if {str(x).casefold() for x in actual} != {x.casefold() for x in chunk}:
                        raise RuntimeError("mtQuant deleted only part of the requested batch. Check its inventory before retrying.")
        except Exception as exc:
            return jsonify(error=str(exc), deleted=deleted, backup=str(backup) if backup else None), 502
        finally:
            client.close()
    return jsonify(deleted=deleted, backup=str(backup), message=f"Deleted {len(deleted)} mtQuant portfolios.")


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error=f"The selected file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit."), 413


PAGE = (BASE / "mtquant_combined_dashboard.html").read_text(encoding="utf-8") \
    if (BASE / "mtquant_combined_dashboard.html").is_file() else "<h1>mtquant_combined_dashboard.html is missing</h1>"


def main():
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, name="mtquant-combined-web", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/"
    print(f"MTQuant Combined Research Dashboard is running at {url}")
    print("Browsing is read-only. Finish can delete portfolios after an exact-list preview and confirmation. Press Ctrl+C to stop it.")
    webbrowser.open(url, new=2)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
