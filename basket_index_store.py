"""Local, date-addressed Basket Selection history.

Each imported date is one replaceable snapshot. Excel files are readable exports;
JSON snapshots preserve the original portfolio fields for later charting.
"""
from __future__ import annotations

import json
import gzip
import os
import re
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent / "basket_data"
SNAPSHOT_DB = ROOT / "basket_history.sqlite3"
INDEXES = ("NIFTY", "SENSEX", "NIFTY1DTE", "SENSEX1DTE", "CRUDEOIL", "NATURAL GAS", "SILVER", "SILVER M", "GOLD", "GLD", "GOLDM")
LOCK = threading.RLock()


def date_key(value: object) -> str:
    text = str(value or "").strip()
    numeric = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", text)
    if numeric:
        return f"{int(numeric[3]):04d}-{int(numeric[2]):02d}-{int(numeric[1]):02d}"
    match = re.match(r"^(\d{1,2})[-/ ]([A-Za-z]{3})[-/ ,]+(\d{4})", text)
    if match:
        month = {name: i for i, name in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}.get(match[2].title())
        if month:
            return f"{int(match[3]):04d}-{month:02d}-{int(match[1]):02d}"
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    return match[0] if match else ""


def _folder(index: str) -> Path:
    if index not in INDEXES:
        raise ValueError("Unknown index")
    return ROOT / index.replace(" ", "_")


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _snapshot_connection():
    ROOT.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(SNAPSHOT_DB, timeout=30)
    connection.execute("""CREATE TABLE IF NOT EXISTS basket_snapshots (
        index_name TEXT NOT NULL,
        snapshot_date TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        saved_at TEXT NOT NULL,
        payload_gzip BLOB NOT NULL,
        PRIMARY KEY (index_name, snapshot_date)
    )""")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def save_snapshot(index: str, snapshot_date: str = "", *, days: list[dict] | None = None,
                  source: str = "", state: dict | None = None) -> dict:
    """Save one point-in-time Build Basket snapshot, replacing same-day edits."""
    _folder(index)
    snapshot_date = date_key(snapshot_date) if snapshot_date else datetime.now().astimezone().date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", snapshot_date):
        raise ValueError("Invalid basket snapshot date")
    if days is not None and (not isinstance(days, list) or len(days) > 1000):
        raise ValueError("Expected at most 1000 report dates in a basket snapshot")
    if state is not None and not isinstance(state, dict):
        raise ValueError("Basket snapshot state must be an object")
    with LOCK, _snapshot_connection() as connection:
        row = connection.execute(
            "SELECT source, payload_gzip FROM basket_snapshots WHERE index_name=? AND snapshot_date=?",
            (index, snapshot_date),
        ).fetchone()
        previous = json.loads(gzip.decompress(row[1]).decode("utf-8")) if row else {}
        payload = {
            "index": index,
            "date": snapshot_date,
            "source": source or (row[0] if row else "") or previous.get("source", ""),
            "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "days": days if days is not None else previous.get("days", read_days(index)),
            "state": {**(previous.get("state") or {}), **(state or {})},
        }
        compressed = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
        connection.execute(
            "INSERT INTO basket_snapshots(index_name,snapshot_date,source,saved_at,payload_gzip) VALUES(?,?,?,?,?) "
            "ON CONFLICT(index_name,snapshot_date) DO UPDATE SET source=excluded.source,saved_at=excluded.saved_at,payload_gzip=excluded.payload_gzip",
            (index, snapshot_date, payload["source"], payload["saved_at"], compressed),
        )
    return {key: payload[key] for key in ("index", "date", "source", "saved_at")}


def read_snapshot(index: str, snapshot_date: str) -> dict:
    _folder(index)
    if date_key(snapshot_date) != snapshot_date:
        raise ValueError("Invalid basket snapshot date")
    with _snapshot_connection() as connection:
        row = connection.execute(
            "SELECT payload_gzip FROM basket_snapshots WHERE index_name=? AND snapshot_date=?",
            (index, snapshot_date),
        ).fetchone()
    if not row:
        raise FileNotFoundError("Basket snapshot not found")
    return json.loads(gzip.decompress(row[0]).decode("utf-8"))


def snapshot_dates(index: str) -> list[str]:
    _folder(index)
    with _snapshot_connection() as connection:
        return [row[0] for row in connection.execute(
            "SELECT snapshot_date FROM basket_snapshots WHERE index_name=? ORDER BY snapshot_date",
            (index,),
        )]


def remove_snapshot(index: str, snapshot_date: str) -> None:
    _folder(index)
    if date_key(snapshot_date) != snapshot_date:
        raise ValueError("Invalid basket snapshot date")
    with _snapshot_connection() as connection:
        connection.execute("DELETE FROM basket_snapshots WHERE index_name=? AND snapshot_date=?", (index, snapshot_date))


def read_days(index: str) -> list[dict]:
    folder = _folder(index)
    days = []
    for path in sorted(folder.glob("*.json")):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
            days.append(json.loads(path.read_text(encoding="utf-8")))
    return days


def _write_excel(index: str) -> None:
    folder = _folder(index)
    book = Workbook()
    summary = book.active
    summary.title = "Dates"
    summary.append(("Date", "Source HTM", "Imported at", "Portfolios", "Tags", "P&L"))
    tags = book.create_sheet("Strategy Tags")
    tags.append(("Date", "Strategy Tag", "P&L", "Portfolios", "Source HTM"))
    portfolios = book.create_sheet("Portfolios")
    portfolios.append(("Date", "Strategy Tag", "Portfolio Name", "P&L", "Low", "High", "Source HTM"))
    for day in read_days(index):
        date = day["date"]
        source = day.get("source", "")
        rows = day.get("LR") or []
        totals = defaultdict(lambda: [0.0, 0])
        for port in rows:
            tag = str(port.get("ST") or port.get("ON") or "UNTAGGED").strip()
            name = str(port.get("ON") or "").strip()
            pnl = float(port.get("PNL") or 0)
            totals[tag][0] += pnl
            if not re.search(r"_REX\d*$|SPLIT", name, re.I):
                totals[tag][1] += 1
            portfolios.append((date, tag, name, pnl, port.get("_min"), port.get("_max"), source))
        summary.append((date, source, day.get("imported_at", ""), len(rows), len(totals), sum(x[0] for x in totals.values())))
        for tag, (pnl, count) in sorted(totals.items()):
            tags.append((date, tag, pnl, count, source))
    for sheet in book:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = cell.font.copy(bold=True)
        for col in sheet.columns:
            letter = col[0].column_letter
            sheet.column_dimensions[letter].width = min(36, max(13, max(len(str(c.value or "")) for c in col[:250]) + 2))
    ROOT.mkdir(parents=True, exist_ok=True)
    target = ROOT / (index.replace(" ", "_") + ".xlsx")
    tmp = target.with_name(target.stem + ".tmp.xlsx")
    book.save(tmp)
    os.replace(tmp, target)


def import_days(index: str, raw_days: list[dict], source: str) -> dict:
    if not isinstance(raw_days, list) or len(raw_days) > 1000:
        raise ValueError("Expected at most 1000 report days")
    changed = []
    snapshot_days = []
    with LOCK:
        previous_days = read_days(index)
        previous_tags = {str(port.get("ST") or port.get("ON") or "UNTAGGED").strip()
                         for day in previous_days for port in day.get("LR", [])}
        imported_tags = set()
        for day in raw_days:
            if not isinstance(day, dict) or not isinstance(day.get("LR"), list):
                continue
            date = date_key(day.get("RD"))
            if not date:
                continue
            snapshot = dict(day)
            imported_tags.update(str(port.get("ST") or port.get("ON") or "UNTAGGED").strip() for port in day["LR"])
            snapshot.update(date=date, source=Path(source).name, imported_at=datetime.now().astimezone().isoformat(timespec="seconds"))
            _atomic_json(_folder(index) / f"{date}.json", snapshot)
            snapshot_days.append(snapshot)
            changed.append(date)
        if changed:
            _write_excel(index)
            save_snapshot(index, days=snapshot_days, source=Path(source).name)
        new_tags = sorted(imported_tags - previous_tags) if previous_days else []
        if new_tags:
            marker = _folder(index) / "new_tags.json"
            existing = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else []
            _atomic_json(marker, sorted(set(existing) | set(new_tags)))
    return {"index": index, "dates": sorted(set(changed)), "count": len(set(changed)),
            "new_tags": new_tags}


def remove_day(index: str, date: str) -> None:
    if date_key(date) != date:
        raise ValueError("Invalid date")
    with LOCK:
        (_folder(index) / f"{date}.json").unlink(missing_ok=True)
        _write_excel(index)


def add_tag(index: str, date: str, tag: str, ports: list[dict], source: str) -> None:
    if date_key(date) != date or not tag.strip() or not isinstance(ports, list):
        raise ValueError("Invalid tag update")
    with LOCK:
        path = _folder(index) / f"{date}.json"
        if path.exists():
            day = json.loads(path.read_text(encoding="utf-8"))
        else:
            day = {"RD": date, "date": date, "LR": [], "source": Path(source).name}
        known = {str(p.get("ST") or p.get("ON") or "UNTAGGED").strip().casefold() for d in read_days(index) for p in d.get("LR", [])}
        day["LR"] = [p for p in day["LR"] if str(p.get("ST") or p.get("ON") or "UNTAGGED").strip().casefold() != tag.strip().casefold()] + ports
        day["imported_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _atomic_json(path, day)
        _write_excel(index)
        if tag.strip().casefold() not in known:
            marker = _folder(index) / "new_tags.json"
            existing = json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else []
            _atomic_json(marker, sorted(set(existing) | {tag.strip()}))


def navigation() -> dict:
    result = {}
    for index in INDEXES:
        marker = _folder(index) / "new_tags.json"
        result[index] = {"dates": [d["date"] for d in read_days(index)], "snapshot_dates": snapshot_dates(index),
                         "new_tags": json.loads(marker.read_text(encoding="utf-8")) if marker.exists() else []}
    return result


def live_rows(index: str) -> list[dict]:
    _folder(index)
    path = ROOT / "live_strategy.xlsx"
    if not path.exists():
        return []
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book.active.values
        headers = [str(v or "") for v in next(rows)]
        wanted = ("Index", "Date", "User ID", "Strategy Tag", "Live P&L")
        positions = [headers.index(name) for name in wanted]
        aliases = {"NIFTY": "NIFTY", "SENSEX": "SENSEX", "NIFTY1DTE": "NIFTY1DTE", "SENSEX1DTE": "SENSEX1DTE"}
        return [{"index": row[positions[0]], "date": date_key(row[positions[1]]), "user": row[positions[2]], "tag": row[positions[3]], "pnl": row[positions[4]]}
                for row in rows if row[positions[0]] == aliases.get(index, index)]
    finally:
        book.close()
