"""Read-only MTQuant strategy/portfolio configuration catalog.

Connects to the installed mtQuant MCP server, reads saved portfolios and their
configuration fields in batches, and presents them in a filterable table.
No portfolio settings are changed.
"""
from __future__ import annotations

import csv
import json
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from mtquant_server import (
    MCP_EXE,
    MTQuant,
    _casefold_get,
    _decode_embedded_json,
    _extract_portfolio_rows,
)


FIELDS = [
    "portfolio_id", "strategy_tag", "exchange_symbol", "start_time", "end_time",
    "sqoff_time", "combined_wait_and_trade", "combined_sl_type", "combined_sl_value",
    "combined_target_type", "combined_target_value", "on_combined_sl", "on_combined_target",
    "reexecute_settings", "legs.length", "legs[].leg_sno", "legs[].instrument_type",
    "legs[].action", "legs[].lots", "legs[].quantity", "legs[].expiry_type",
    "legs[].strike_selection.value_type", "legs[].strike_selection.value_target",
    "legs[].wait_and_trade", "legs[].target_type", "legs[].target_value",
    "legs[].sl_type", "legs[].sl_value", "legs[].on_sl", "legs[].on_target",
]


def decode(value):
    value = _decode_embedded_json(value)
    if isinstance(value, dict):
        for key in ("items", "result", "data", "value", "structuredContent"):
            child = _casefold_get(value, key)
            if child is not None and key != "items":
                decoded = _decode_embedded_json(child)
                if isinstance(decoded, (dict, list)):
                    return decoded
    return value


def unwrap_items(value):
    value = decode(value)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        items = _casefold_get(value, "items", "portfolios", "results")
        items = _decode_embedded_json(items)
        if isinstance(items, list):
            return items
    return []


def call_read_many(client: MTQuant, portfolio_ids: list[str]) -> list[dict]:
    args = {"portfolioIds": portfolio_ids, "fields": FIELDS}
    available = client.tool_names()
    if "get_portfolios" in available:
        result = client.call("get_portfolios", args)
    else:
        described = client.call(client.resolve_tool("describe_tool"), {"names": ["get_portfolios"]})
        definitions = _casefold_get(described, "tools") if isinstance(described, dict) else None
        match = next((tool for tool in (definitions or []) if isinstance(tool, dict) and tool.get("name") == "get_portfolios"), None)
        schema = _casefold_get(match, "input_schema", "inputSchema") if match else None
        properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if not {"portfolioIds", "fields"}.issubset(properties):
            raise RuntimeError("This mtQuant version does not expose the verified bulk portfolio reader.")
        # Hidden portfolio tools are accessed through the documented MCP gateway.
        gateway = client.resolve_tool("call_tool")
        result = client.call(gateway, {"name": "get_portfolios", "arguments": args})
    items = unwrap_items(result)
    if not items and portfolio_ids:
        raise RuntimeError("mtQuant returned no portfolio configuration rows.")
    return [item for item in items if isinstance(item, dict)]


def fmt_value(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict) and "value" in value:
        rendered = fmt_value(value.get("value"))
        return rendered + ("%" if value.get("is_percent") else "")
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def fmt_leg_setting(kind: str, types, values, leg_numbers) -> str:
    types = types if isinstance(types, list) else []
    values = values if isinstance(values, list) else []
    leg_numbers = leg_numbers if isinstance(leg_numbers, list) else []
    out = []
    for index, value in enumerate(values):
        if value is None:
            continue
        number = leg_numbers[index] if index < len(leg_numbers) else index + 1
        typ = types[index] if index < len(types) and types[index] else ""
        out.append(f"L{number} {fmt_value(value)}{(' ' + str(typ)) if typ else ''}")
    return "; ".join(out) if out else "—"


def action_summary(row: dict) -> str:
    leg_sl = row.get("legs[].on_sl") or []
    leg_target = row.get("legs[].on_target") or []
    leg_nums = row.get("legs[].leg_sno") or []
    reentry, reexecute = [], []
    for index, actions in enumerate(leg_sl):
        if not isinstance(actions, list):
            continue
        for action in actions:
            if isinstance(action, dict) and str(action.get("action", "")).lower() in ("re_entry", "reentry"):
                num = leg_nums[index] if index < len(leg_nums) else index + 1
                reentry.append(f"L{num} x {action.get('max_count', 'unlimited')}")
    for index, actions in enumerate(leg_target):
        if not isinstance(actions, list):
            continue
        for action in actions:
            if isinstance(action, dict) and str(action.get("action", "")).lower() in ("re_execute", "reexecute"):
                num = leg_nums[index] if index < len(leg_nums) else index + 1
                reexecute.append(f"L{num} x {action.get('max_count', 'unlimited')}")
    settings = row.get("reexecute_settings") or {}
    portfolio_max = settings.get("portfolio_max_reexecute_count")
    portfolio_sl = settings.get("portfolio_on_sl_reexecute_count")
    portfolio_target = settings.get("portfolio_on_target_reexecute_count")
    parts = []
    if reentry:
        parts.append("Re-entry max: " + ", ".join(reentry))
    if reexecute:
        parts.append("Leg re-exec max: " + ", ".join(reexecute))
    if any(x is not None for x in (portfolio_max, portfolio_sl, portfolio_target)):
        parts.append(f"Portfolio re-exec max {fmt_value(portfolio_max)} (SL {fmt_value(portfolio_sl)}, target {fmt_value(portfolio_target)})")
    return "; ".join(parts) if parts else "None configured"


def combined_limit(kind, value):
    if str(kind or "none").lower() == "none" or value is None:
        return "None configured"
    if isinstance(value, dict) and value.get("value") in (None, 0, 0.0):
        return "None configured"
    return f"{fmt_value(value)} {kind}"


def display_record(row: dict, inventory: dict) -> dict:
    leg_numbers = row.get("legs[].leg_sno") or []
    actions = row.get("legs[].action") or []
    kinds = row.get("legs[].instrument_type") or []
    leg_count = row.get("legs.length") or len(leg_numbers)
    premium_type = row.get("legs[].strike_selection.value_type") or []
    premiums = row.get("legs[].strike_selection.value_target") or []
    # Prefix strike-selection values with their method to distinguish premiums
    # from other value-based strike selectors.
    premium_parts = []
    for i, value in enumerate(premiums):
        if value is None:
            continue
        n = leg_numbers[i] if i < len(leg_numbers) else i + 1
        typ = premium_type[i] if i < len(premium_type) else ""
        side = kinds[i].upper() if i < len(kinds) else "LEG"
        prefix = "premium" if typ == "nearest_premium" else str(typ or "value")
        premium_parts.append(f"L{n} {side}: {fmt_value(value)} ({prefix})")
    wait = row.get("legs[].wait_and_trade") or []
    wt_parts = [f"L{leg_numbers[i] if i < len(leg_numbers) else i+1}: {fmt_value(v)}"
                for i, v in enumerate(wait) if v is not None]
    combined_wt = row.get("combined_wait_and_trade")
    if combined_wt and combined_wt.get("value") not in (None, 0, 0.0):
        wt_parts.insert(0, f"Portfolio: {fmt_value(combined_wt)}")
    side_action = [f"{actions[i].upper()} {kinds[i].upper()}" for i in range(min(len(actions), len(kinds)))]
    return {
        "Portfolio / strategy name": inventory.get("id") or row.get("portfolio_id") or "",
        "Strategy tag": inventory.get("strategy_tag") or row.get("strategy_tag") or "",
        "Index": inventory.get("exchange_symbol") or row.get("exchange_symbol") or "",
        "Premium selector": "; ".join(premium_parts) or "—",
        "W&T": "; ".join(wt_parts) or "—",
        "Leg target": fmt_leg_setting("target", row.get("legs[].target_type"), row.get("legs[].target_value"), leg_numbers),
        "Leg SL": fmt_leg_setting("SL", row.get("legs[].sl_type"), row.get("legs[].sl_value"), leg_numbers),
        "Re-entry / re-execution": action_summary(row),
        "Portfolio max loss": combined_limit(row.get("combined_sl_type"), row.get("combined_sl_value")),
        "Portfolio max profit": combined_limit(row.get("combined_target_type"), row.get("combined_target_value")),
        "Legs": leg_count,
        "Leg actions": "; ".join(side_action) or "—",
        "Start": row.get("start_time") or "—",
        "Square-off": row.get("sqoff_time") or row.get("end_time") or "—",
        "Expiry": ", ".join(sorted({str(x) for x in (row.get("legs[].expiry_type") or []) if x})) or "—",
        "Enabled": "Yes" if inventory.get("enabled") else "No",
        "Updated": inventory.get("updated_at") or "—",
        "_raw": row,
        "_inventory": inventory,
    }


class StrategyCatalogApp:
    COLUMNS = [
        "Portfolio / strategy name", "Strategy tag", "Index", "Premium selector", "W&T",
        "Leg target", "Leg SL", "Re-entry / re-execution", "Portfolio max loss",
        "Portfolio max profit", "Legs", "Leg actions", "Start", "Square-off", "Expiry",
        "Enabled", "Updated",
    ]
    WIDTHS = [185, 130, 90, 250, 230, 220, 220, 310, 175, 175, 55, 180, 78, 90, 100, 70, 145]

    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("MTQuant Strategy Configuration Catalog")
        root.geometry("1600x850")
        root.minsize(1100, 600)
        self.rows: list[dict] = []
        self.tag_var = tk.StringVar(value="All tags")
        self.search_var = tk.StringVar()
        self.include_temporary = tk.BooleanVar(value=False)
        self.events: queue.Queue = queue.Queue()
        self.status_var = tk.StringVar(value="Ready. Press Refresh to read saved strategy configurations from mtQuant.")
        self._build_ui()
        self.root.after(100, self._poll_events)

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=34, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"), foreground="#183a58")
        header = ttk.Frame(self.root, padding=(14, 12, 14, 6))
        header.pack(fill="x")
        ttk.Label(header, text="MTQuant Strategy Configuration Catalog", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="Read only · all saved portfolios", foreground="#596a7b").pack(side="left", padx=16, pady=(5, 0))

        bar = ttk.Frame(self.root, padding=(14, 6, 14, 10))
        bar.pack(fill="x")
        ttk.Button(bar, text="Refresh from mtQuant", command=self.refresh).pack(side="left")
        ttk.Button(bar, text="Export CSV", command=self.export_csv).pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="Save JSON", command=self.export_json).pack(side="left", padx=(8, 12))
        ttk.Label(bar, text="Strategy tag").pack(side="left")
        self.tag_combo = ttk.Combobox(bar, textvariable=self.tag_var, state="readonly", width=24, values=["All tags"])
        self.tag_combo.pack(side="left", padx=(6, 14))
        self.tag_combo.bind("<<ComboboxSelected>>", lambda _e: self._render())
        ttk.Label(bar, text="Search").pack(side="left")
        search = ttk.Entry(bar, textvariable=self.search_var, width=30)
        search.pack(side="left", padx=(6, 14))
        self.search_var.trace_add("write", lambda *_: self._render())
        ttk.Checkbutton(bar, text="Include temporary / scratch portfolios", variable=self.include_temporary).pack(side="left")
        ttk.Label(self.root, text="Premium shows the configured strike-selection target. W&T, leg exits, and re-entry counts are configuration rules; they are not live fill values.", foreground="#556575", padding=(16, 0, 16, 8)).pack(anchor="w")

        frame = ttk.Frame(self.root, padding=(12, 0, 12, 0))
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=self.COLUMNS, show="headings", selectmode="browse")
        ybar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        xbar = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        for name, width in zip(self.COLUMNS, self.WIDTHS):
            self.tree.heading(name, text=name, command=lambda c=name: self._sort_column(c))
            self.tree.column(name, width=width, minwidth=65, stretch=False, anchor="w")
        self.tree.tag_configure("disabled", foreground="#8b6b68")
        self.tree.bind("<Double-1>", self._show_json)

        footer = ttk.Frame(self.root, padding=(14, 8, 14, 10))
        footer.pack(fill="x")
        ttk.Label(footer, textvariable=self.status_var).pack(side="left", fill="x", expand=True)
        ttk.Label(footer, text="Tip: double-click a row to inspect its fetched JSON fields.", foreground="#596a7b").pack(side="right")

    def refresh(self):
        if getattr(self, "loading", False):
            return
        self.loading = True
        self.status_var.set("Connecting to mtQuant. Reading portfolio inventory and configuration in batches…")
        threading.Thread(target=self._fetch_worker, args=(self.include_temporary.get(),), daemon=True).start()

    def _fetch_worker(self, include_temporary: bool):
        client = None
        try:
            if not Path(MCP_EXE).is_file():
                raise FileNotFoundError(f"mtQuant MCP server executable was not found: {MCP_EXE}")
            client = MTQuant(MCP_EXE)
            client.start()
            client.initialize()
            inventories = []
            offset = 0
            page_size = 500
            while True:
                raw = client.list_portfolios(
                    fields=["id", "strategy_tag", "exchange_symbol", "enabled", "updated_at"],
                    limit=page_size, offset=offset, include_disabled=True,
                    include_temporary=include_temporary,
                )
                page = _extract_portfolio_rows(raw)
                inventories.extend(page)
                total = raw.get("total") if isinstance(raw, dict) else None
                if not page or (total is not None and offset + len(page) >= int(total)) or len(page) < page_size:
                    break
                offset += len(page)
            ids = [str(_casefold_get(row, "id", "portfolioId", "portfolio_id") or "").strip() for row in inventories]
            ids = list(dict.fromkeys(x for x in ids if x))
            fetched = []
            for start in range(0, len(ids), 200):
                fetched.extend(call_read_many(client, ids[start:start + 200]))
                self.events.put(("progress", min(start + 200, len(ids)), len(ids)))
            by_id = {str(_casefold_get(row, "id", "portfolio_id") or "").casefold(): row for row in inventories}
            records = []
            for row in fetched:
                pid = str(_casefold_get(row, "id", "portfolio_id") or "").strip()
                inventory = by_id.get(pid.casefold(), {"id": pid})
                records.append(display_record(row, inventory))
            payload = {
                "source": "mtQuant MCP read-only portfolio configuration",
                "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "temporary_included": include_temporary,
                "portfolio_count": len(records),
                "portfolios": [{**r["_inventory"], **r["_raw"]} for r in records],
            }
            self.events.put(("done", records, payload))
        except Exception as exc:
            self.events.put(("error", str(exc)))
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass

    def _poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "progress":
                    self.status_var.set(f"Fetching portfolio configuration… {event[1]} of {event[2]}")
                elif event[0] == "done":
                    _, self.rows, self.payload = event
                    self.loading = False
                    tags = sorted({str(r.get("Strategy tag") or "") for r in self.rows if r.get("Strategy tag")})
                    self.tag_combo["values"] = ["All tags", *tags]
                    if self.tag_var.get() not in self.tag_combo["values"]:
                        self.tag_var.set("All tags")
                    self._render()
                    self.status_var.set(f"Loaded {len(self.rows)} portfolios. Fetched {self.payload['fetched_at']}. All fields are read only.")
                elif event[0] == "error":
                    self.loading = False
                    self.status_var.set("Could not load mtQuant configuration.")
                    messagebox.showerror("MTQuant Catalog", event[1])
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _visible_rows(self):
        selected_tag = self.tag_var.get()
        query = self.search_var.get().strip().casefold()
        rows = [r for r in self.rows if selected_tag == "All tags" or r.get("Strategy tag") == selected_tag]
        if query:
            rows = [r for r in rows if any(query in str(r.get(col, "")).casefold() for col in self.COLUMNS)]
        return rows

    def _render(self):
        if not hasattr(self, "tree"):
            return
        self.tree.delete(*self.tree.get_children())
        visible = self._visible_rows()
        for record in visible:
            values = [record.get(col, "") for col in self.COLUMNS]
            tags = () if record.get("Enabled") == "Yes" else ("disabled",)
            self.tree.insert("", "end", values=values, tags=tags)
        if self.rows:
            self.status_var.set(f"Showing {len(visible)} of {len(self.rows)} portfolios.")

    def _sort_column(self, column):
        self.rows.sort(key=lambda r: str(r.get(column, "")).casefold())
        self._render()

    def _selected_record(self):
        selection = self.tree.selection()
        if not selection:
            return None
        portfolio_id = self.tree.item(selection[0], "values")[0]
        return next((r for r in self.rows if r.get("Portfolio / strategy name") == portfolio_id), None)

    def _show_json(self, _event=None):
        record = self._selected_record()
        if not record:
            return
        raw = {**record.get("_inventory", {}), **record.get("_raw", {})}
        window = tk.Toplevel(self.root)
        window.title(f"Fetched JSON — {record.get('Portfolio / strategy name')}")
        window.geometry("900x650")
        box = tk.Text(window, wrap="none", font=("Consolas", 10))
        y = ttk.Scrollbar(window, orient="vertical", command=box.yview)
        x = ttk.Scrollbar(window, orient="horizontal", command=box.xview)
        box.configure(yscrollcommand=y.set, xscrollcommand=x.set)
        box.grid(row=0, column=0, sticky="nsew")
        y.grid(row=0, column=1, sticky="ns")
        x.grid(row=1, column=0, sticky="ew")
        window.rowconfigure(0, weight=1)
        window.columnconfigure(0, weight=1)
        box.insert("1.0", json.dumps(raw, ensure_ascii=False, indent=2, default=str))
        box.configure(state="disabled")

    def export_csv(self):
        rows = self._visible_rows()
        if not rows:
            messagebox.showinfo("MTQuant Catalog", "There are no rows to export.")
            return
        path = filedialog.asksaveasfilename(title="Export strategy catalog", defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile="mtquant_strategy_catalog.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=self.COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        self.status_var.set(f"Exported {len(rows)} rows to {path}")

    def export_json(self):
        if not getattr(self, "payload", None):
            messagebox.showinfo("MTQuant Catalog", "Fetch portfolio data before exporting JSON.")
            return
        path = filedialog.asksaveasfilename(title="Save fetched mtQuant portfolio JSON", defaultextension=".json", filetypes=[("JSON", "*.json")], initialfile="mtquant_strategy_catalog.json")
        if not path:
            return
        Path(path).write_text(json.dumps(self.payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        self.status_var.set(f"Saved fetched JSON to {path}")


def main():
    root = tk.Tk()
    StrategyCatalogApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
