"""Local research basket planner using an MTquant generated dashboard."""
from __future__ import annotations

import argparse
import json
import math
import re
import tkinter as tk
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


def load_dashboard(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    match = re.search(r"const D\s*=\s*(\{.*?\});\s*const TAGS", raw, re.S)
    if not match:
        raise ValueError("Select a generated dashboard_MTquant_exact_DD.html file.")
    return json.loads(match.group(1))


def classify(name: str) -> str:
    return "Trend" if any(x in name.lower() for x in ("buy", "7x", "18trend", "60t")) else "Non-trend"


def corr(a: list[float], b: list[float]) -> float:
    n = len(a)
    if n < 10:
        return 0.0
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((x - mb) ** 2 for x in b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / math.sqrt(va * vb) if va and vb else 0.0


def metrics(values: list[float]) -> dict:
    losses = [abs(x) for x in values if x < 0]
    wins = [x for x in values if x > 0]
    peak = equity = dd = 0.0
    for x in values:
        equity += x
        peak = max(peak, equity)
        dd = min(dd, equity - peak)
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    return {"pnl": sum(values), "dd": dd, "rr": (sum(wins) / len(wins) / avg_loss) if wins and avg_loss else 0.0,
            "worst": min(values, default=0), "days": len(values)}


def price_bucket(value: float) -> tuple[float, float | None, str]:
    if 0 <= value < 130:
        return 0, 130, "₹0–130"
    if 130 <= value < 160:
        return 130, 160, "₹130–160"
    if value >= 180:
        return 180, None, "₹180+"
    raise ValueError("₹160–180 has no bucket in the requested rules. Choose another price or define that bucket.")


def detect_instrument(data: dict) -> str:
    names = [str(data.get("source", "")), *map(str, data.get("tags", {}))]
    scores = {
        "NIFTY": sum(bool(re.search(r"(^|[^A-Z])(NIFTY|NF)([^A-Z]|$)", x.upper())) for x in names),
        "SENSEX": sum(bool(re.search(r"(^|[^A-Z])(SENSEX|SX)([^A-Z]|$)", x.upper())) for x in names),
        "MCX CRUDE": sum(bool(re.search(r"(MCX|CRUDE)", x.upper())) for x in names),
    }
    best = sorted(scores, key=scores.get, reverse=True)
    if scores[best[0]] == 0 or scores[best[0]] == scores[best[1]]:
        raise ValueError("The backtested index cannot be identified from the report name and strategy tags. Use a report with an identifiable NIFTY, SENSEX, or CRUDE tag/name.")
    return best[0]


def build(data: dict, capital: float, straddle: float, trend_pct: float, margin: float, ignore_3m: bool,
          min_rr: float, max_corr: float) -> tuple[list[dict], dict]:
    dates = data["dates"]
    instrument = detect_instrument(data)
    instrument_data = (data.get("instrumentData") or {}).get(instrument) or {}
    price = instrument_data.get("price") or data.get("straddlePriceProfile") or {}
    if not price:
        raise ValueError(f"This dashboard has no {instrument} straddle price history. Regenerate it with straddle data loaded.")
    lower, upper, bucket = price_bucket(straddle)
    def day_price(d, dte):
        item = (price.get(d) or {}).get(str(dte))
        if isinstance(item, dict):
            value = next((item[k] for k in ("09:16", "09:15", "price", "value") if k in item), None)
            if value is None:
                return None
            if isinstance(value, (list, tuple)):
                value = sum(float(x) for x in value) / len(value) if value else None
            return float(value) if value is not None else None
        return None
    cutoff = date.fromisoformat(dates[-1]) - timedelta(days=90)
    candidates = []
    matched_days = set()
    for tag, legs in data["tags"].items():
        vector = []
        matched = 0
        for i, day in enumerate(dates):
            total = 0.0
            for leg in legs:
                pnl = data["series"][leg][i]
                if pnl is None:
                    continue
                dte = data["dteProf"][data["legProf"][leg]][i]
                historical_price = day_price(day, dte)
                if historical_price is not None and historical_price >= lower and (upper is None or historical_price < upper):
                    total += float(pnl)
                    matched += 1
                    matched_days.add(i)
            vector.append(total)
        active = sum(1 for x in vector if x)
        if active < 12:
            continue
        recent = sum(x for i, x in enumerate(vector) if date.fromisoformat(dates[i]) >= cutoff)
        m = metrics(vector)
        if m["pnl"] <= 0 or m["rr"] < min_rr or (not ignore_3m and recent < 0):
            continue
        candidates.append({"tag": tag, "type": classify(tag), "legs": legs, "vector": vector,
                           "recent": recent, "active": active, **m})
    candidates.sort(key=lambda x: (x["pnl"] / max(abs(x["dd"]), 1)) * math.log1p(x["active"]), reverse=True)
    if capital < margin:
        raise ValueError("Capital is below the margin for one portfolio leg.")
    budgets = {"Trend": capital * trend_pct / 100, "Non-trend": capital * (100 - trend_pct) / 100}
    # Search compatible tag sets, then solve bounded sizing for each type.
    # The cap keeps the exact subset search responsive on large reports.
    pool = [x for x in candidates if len(x["legs"]) * margin <= min(capital * .25, budgets[x["type"]])][:16]
    compatible = [[abs(corr(a["vector"], b["vector"])) <= max_corr for b in pool] for a in pool]
    def size_group(group, budget):
        limit = int((budget + 1e-7) // margin)
        states = {0: {}}
        for idx in group:
            leg_count = len(pool[idx]["legs"])
            max_units = min(2, int((capital * .25 + 1e-7) // (leg_count * margin)))
            next_states = dict(states)
            for used_legs, plan in states.items():
                for units in range(1, max_units + 1):
                    total = used_legs + units * leg_count
                    if total <= limit and total not in next_states:
                        next_states[total] = {**plan, idx: units}
            states = next_states
        best = max(states)
        return best, states[best]
    best_used = -1
    best_plan = {}
    def search(pos, chosen):
        nonlocal best_used, best_plan
        if pos == len(pool):
            trend_legs, trend_plan = size_group([i for i in chosen if pool[i]["type"] == "Trend"], budgets["Trend"])
            nontrend_legs, nontrend_plan = size_group([i for i in chosen if pool[i]["type"] == "Non-trend"], budgets["Non-trend"])
            deployed = trend_legs + nontrend_legs
            if deployed > best_used:
                best_used = deployed
                best_plan = {**trend_plan, **nontrend_plan}
            return
        search(pos + 1, chosen)
        if all(compatible[pos][i] for i in chosen):
            search(pos + 1, chosen + [pos])
    search(0, [])
    selected = []
    used = {"Trend": 0.0, "Non-trend": 0.0}
    for idx, units in best_plan.items():
        row = dict(pool[idx])
        row["copies"] = units
        row["margin"] = units * len(row["legs"]) * margin
        selected.append(row)
        used[row["type"]] += row["margin"]
    selected.sort(key=lambda x: (x["type"], -x["margin"], x["tag"]))
    basket = metrics([sum(row["copies"] * row["vector"][i] for row in selected) for i in sorted(matched_days)]) if selected else metrics([])
    return selected, {"eligible_days": len(matched_days), "bucket": bucket, "instrument": instrument, "straddle_source": instrument_data.get("folder") or "dashboard embedded profile", "candidates": len(candidates), "searched": len(pool),
                      "allocated": sum(used.values()), "allocated_by_type": used, "margin_per_leg": margin, "basket": basket}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dashboard", nargs="?", type=Path)
    args = parser.parse_args()
    root = tk.Tk()
    root.title("MTquant Tomorrow Basket Planner")
    root.geometry("1000x720")
    frame = ttk.Frame(root, padding=12)
    frame.pack(fill="both", expand=True)
    path = tk.StringVar(value=str(args.dashboard or ""))
    fields = [("Total basket capital ₹ (1 crore = 10000000)", ""), ("Straddle price ₹", "120"), ("Trend allocation %", "50")]
    entries = []
    ttk.Label(frame, text="MTquant dashboard").grid(row=0, column=0, sticky="w")
    ttk.Entry(frame, textvariable=path, width=90).grid(row=0, column=1, sticky="ew")
    ttk.Button(frame, text="Browse", command=lambda: path.set(filedialog.askopenfilename(filetypes=[("MTquant dashboard", "*.html")]))).grid(row=0, column=2)
    for i, (label, default) in enumerate(fields, 1):
        ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w")
        e = ttk.Entry(frame, width=20); e.insert(0, default); e.grid(row=i, column=1, sticky="w"); entries.append(e)
    advanced = ttk.LabelFrame(frame, text="Selection criteria · editable", padding=8)
    advanced.grid(row=4, column=0, columnspan=3, sticky="ew", pady=8)
    opts = [("NIFTY margin per leg ₹", "250000"), ("SENSEX margin per leg ₹", ""), ("MCX CRUDE margin per leg ₹", ""), ("Minimum reward / risk", "1.20"), ("Maximum absolute correlation", "0.70")]
    opt_entries = []
    for i, (label, default) in enumerate(opts):
        ttk.Label(advanced, text=label).grid(row=i, column=0, sticky="w")
        e = ttk.Entry(advanced, width=15); e.insert(0, default); e.grid(row=i, column=1, sticky="w"); opt_entries.append(e)
    ignore = tk.BooleanVar(value=False)
    ttk.Checkbutton(advanced, text="Allow strategies with negative P&L in last 3 calendar months", variable=ignore).grid(row=len(opts), column=0, columnspan=2, sticky="w")
    output = tk.Text(frame, wrap="word")
    output.grid(row=6, column=0, columnspan=3, sticky="nsew")
    frame.columnconfigure(1, weight=1); frame.rowconfigure(6, weight=1)
    def run():
        try:
            if not entries[0].get().strip():
                raise ValueError("Enter the total capital available for tomorrow's basket.")
            cap, price, trend = (float(e.get()) for e in entries)
            data = load_dashboard(Path(path.get()))
            index = detect_instrument(data)
            margin_field = {"NIFTY": 0, "SENSEX": 1, "MCX CRUDE": 2}[index]
            if not opt_entries[margin_field].get().strip():
                raise ValueError(f"Enter the margin per leg for {index}.")
            margin = float(opt_entries[margin_field].get())
            rr, correlation = (float(e.get()) for e in opt_entries[3:])
            if cap <= 0 or price <= 0 or margin <= 0 or not 0 <= trend <= 100 or not 0 <= correlation <= 1 or rr < 0:
                raise ValueError("Enter positive capital, price and margin; allocation 0–100%; correlation 0–1.")
            rows, summary = build(data, cap, price, trend, margin, ignore.get(), rr, correlation)
            lines = [f"Straddle source: {summary['instrument']} · {summary['straddle_source']}", f"Historical days with matching strategy/DTE prices in {summary['bucket']}: {summary['eligible_days']}",
                     f"Eligible strategies: {summary['candidates']} · searched for deployment: {summary['searched']}",
                     f"Selected: {len(rows)} tags · {sum(len(x['legs']) * x['copies'] for x in rows)} sized legs × ₹{margin:,.0f} · capital ₹{summary['allocated']:,.0f} of ₹{cap:,.0f} ({summary['allocated']/cap:.0%})",
                     f"Capital mix: Trend ₹{summary['allocated_by_type']['Trend']:,.0f} · Non-trend ₹{summary['allocated_by_type']['Non-trend']:,.0f}",
                     f"Historical basket P&L ₹{summary['basket']['pnl']:,.0f} · close DD ₹{summary['basket']['dd']:,.0f}", ""]
            for row in rows:
                lines.append(f"{row['tag']}  [{row['type']}]  {len(row['legs'])} legs × {row['copies']} units · margin ₹{row['margin']:,.0f}  R/R {row['rr']:.2f}  modeled P&L ₹{row['pnl']*row['copies']:,.0f}  modeled DD ₹{row['dd']*row['copies']:,.0f}  3M ₹{row['recent']:,.0f}  active days {row['active']}")
            if not rows: lines.append("No strategy meets the current criteria. Adjust the inputs or criteria.")
            lines += ["", "Method: historical prices in the entered bucket, matched to each portfolio's date and DTE at 09:16; at least 12 active days per tag; positive P&L; reward/risk = average winning day ÷ average losing day; pairwise |Pearson correlation| limit. The planner maximizes capital deployed across up to 16 top eligible, mutually compatible tags, then sizes each within the trend and concentration limits.",
                      "Trend labels use default name rules (buy, 7x, 18trend, 60t). The standalone planner cannot read manual T/NT overrides saved in browser storage.",
                      "Margin per leg is an input, not fetched from MTquant. Each tag uses all its legs; a tag can never exceed 2 units or 25% of total capital, whichever is lower. Repeated units scale historical P&L and DD linearly; this is an assumption, not a fresh backtest. Capital can remain unused if no suitable independent tag fits its trend budget. Historical results are research estimates, not tomorrow's expected P&L or order instructions."]
            output.delete("1.0", "end"); output.insert("end", "\n".join(lines))
        except Exception as exc:
            messagebox.showerror("Basket planner", str(exc))
    ttk.Button(frame, text="Build basket", command=run).grid(row=5, column=0, columnspan=3, pady=8)
    root.mainloop()


if __name__ == "__main__":
    main()
