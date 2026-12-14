"""Date-wise return and drawdown per strategy tag from a backtest HTML report.

Hierarchy in the report's inline `$_json`:
    day (RD)  ->  run (ON = leg, ST = strategy tag)  ->  option legs (LD)

A *strategy tag* (ST) is a bunch of legs (ON). This script rolls the legs up into
their tag and reports date-wise return + drawdown at both levels, and breaks both
down by days-to-expiry bucket.

Usage:
    python crude_strategy_report.py                           # pick the file interactively
    python crude_strategy_report.py C:\\some\\folder            # pick from that folder
    python crude_strategy_report.py report.html [-o outdir]
    python crude_strategy_report.py report.html --dte 7-4     # only DTE 7..4 days
    python crude_strategy_report.py report.html --dte 3-0,7-4 # two buckets
    python crude_strategy_report.py report.html --dte-min 0 --dte-max 3
    python crude_strategy_report.py --dir D:\\reports --latest  # newest file, no prompt
"""

import argparse
import hashlib
import json
import math
import re
import sys
import webbrowser
from html import escape
from pathlib import Path

import pandas as pd

MMP_TIME = re.compile(r"\(([\d:]+)\)")

# (label, high, low) — inclusive, ordered far-from-expiry -> expiry day
DTE_BUCKETS = [
    ("15-8", 15, 8),
    ("7-2",7, 2),
    ("1-0",1, 0),
    ("0", 0, 0)
   
]
DTE_OTHER = "31+"          # this report reaches DTE 32
DTE_ORDER = [DTE_OTHER] + [b[0] for b in DTE_BUCKETS]

# Default MCX straddle-data folder on the user's machine.
# --straddle can still be used to override this path.
DEFAULT_STRADDLE_FOLDER = Path(r"D:\DATA\Straddle-Chart-X\DATA\MCX-CRUDE")

def find_straddle_folder(script_path=None):
    """Discover portable straddle data beside the script or its parent folders."""
    base = Path(script_path).resolve().parent if script_path else Path(__file__).resolve().parent
    candidates = []
    for root in (base, *list(base.parents)[:3]):
        candidates.extend((root / "Straddle-Chart-X" / "DATA" / "MCX-CRUDE",
                           root / "DATA" / "MCX-CRUDE"))
    candidates.append(DEFAULT_STRADDLE_FOLDER)
    for path in candidates:
        if path.is_dir() and any(path.rglob("*.csv")):
            return path
    return None


INSTRUMENT_FOLDERS = {"NIFTY": "NSE-NIFTY", "SENSEX": "BSE-SENSEX", "MCX CRUDE": "MCX-CRUDE", "NATURAL GAS": "MCX-NATURALGAS"}

def find_instrument_folder(instrument, script_path=None):
    folder_name = INSTRUMENT_FOLDERS[instrument]
    base = Path(script_path).resolve().parent if script_path else Path(__file__).resolve().parent
    for root in (base, *list(base.parents)[:4]):
        for folder in (root / "Straddle-Chart-X" / "DATA" / folder_name,
                       root / "DATA" / folder_name):
            if folder.is_dir() and any(folder.rglob("*.csv")):
                return folder
    legacy = Path(r"D:\DATA\Straddle-Chart-X\DATA") / folder_name
    return legacy if legacy.is_dir() and any(legacy.rglob("*.csv")) else None


def load_instrument_data(override=None):
    datasets = {}
    for instrument in INSTRUMENT_FOLDERS:
        folder = Path(override) if override and instrument == "MCX CRUDE" else find_instrument_folder(instrument)
        profile, decay = {}, None
        if folder:
            profile, decay = load_cached_straddle_data(folder, instrument)
        datasets[instrument] = {"price": profile or None, "decay": decay, "available": bool(profile or decay), "folder": str(folder) if folder else None}
    return datasets


def report_instrument(tags, portfolios=()) -> str:
    """Infer the source index from portfolio names, then strategy tags."""
    def identify(names):
        kinds = set()
        for item in names:
            value = str(item).strip().upper()
            if value.startswith(("SENSEX", "SENT", "SEN", "SX")):
                kinds.add("SENSEX")
            elif value.startswith(("NIFTY", "NF")):
                kinds.add("NIFTY")
            elif value.startswith(("NATURAL", "NATGAS", "NGAS", "MCX-NG", "MCX_NG")):
                kinds.add("NATURAL GAS")
            elif value.startswith(("MCX", "CRUDE")):
                kinds.add("MCX CRUDE")
        return next(iter(kinds)) if len(kinds) == 1 else None

    return identify(portfolios) or identify(tags) or "NIFTY"


def load_cached_straddle_data(folder: Path, instrument: str = "NIFTY"):
    """Reuse unchanged CSV-derived profiles across report uploads."""
    folder = Path(folder).resolve()
    files = sorted(folder.rglob("*.csv"))
    signature = hashlib.sha256()
    signature.update((str(folder) + "|" + instrument).encode("utf-8"))
    for file in files:
        stat = file.stat()
        signature.update(f"{file.relative_to(folder)}|{stat.st_size}|{stat.st_mtime_ns}\n".encode("utf-8"))
    cache_dir = Path(__file__).resolve().parent / "report_runs" / "straddle_cache"
    cache_path = cache_dir / (hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:16] + ".json")
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if cached.get("version") == 3 and cached.get("signature") == signature.hexdigest():
            return cached["price"], cached["decay"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    profile = load_straddle_profile(folder)
    decay_df = load_straddle_decay(folder, close_time="20:00" if instrument in ("MCX CRUDE", "NATURAL GAS") else "15:30")
    decay = ({str(pd.Timestamp(d).date()): float(v)
              for d, v in zip(decay_df["date"], decay_df["decay_pct"])}
             if len(decay_df) else None)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        temp_path = cache_path.with_suffix(".tmp")
        temp_path.write_text(json.dumps({"version": 3, "signature": signature.hexdigest(),
                                         "price": profile, "decay": decay}), encoding="utf-8")
        temp_path.replace(cache_path)
    except OSError:
        pass  # The report still works if its cache location is unavailable.
    return profile, decay


# Straddle-decay buckets: % change in the day's straddle price from the
# 09:16 open window to the 15:30 close window. Positive = straddle rose.
# 5%-wide bins centred on multiples of 5, from -50% to +50%.
def _build_decay_buckets() -> list:
    out = []
    for c in range(-50, 51, 5):
        label = "0%" if c == 0 else f"{'+' if c > 0 else ''}{c}%"
        out.append({"label": label, "lo": c - 2.5, "hi": c + 2.5})
    return out


DECAY_BUCKETS = _build_decay_buckets()


def dte_bucket(dte: int) -> str:
    for label, hi, lo in DTE_BUCKETS:
        if lo <= dte <= hi:
            return label
    return DTE_OTHER


def add_dte_bucket(df: pd.DataFrame) -> pd.DataFrame:
    df["dte_bucket"] = pd.Categorical(
        df["dte"].map(dte_bucket), categories=DTE_ORDER, ordered=True
    )
    return df


def parse_dte_filter(spec: str) -> list:
    """Accept '7-4', '4-7', '3', '3-0,7-4' or a bucket label -> list of (lo, hi)."""
    ranges = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if part == DTE_OTHER or part.endswith("+"):
            ranges.append((int(part.rstrip("+")), 10**6))
            continue
        nums = [int(n) for n in re.findall(r"\d+", part)]
        if not nums:
            raise ValueError(f"cannot parse --dte value {part!r}")
        ranges.append((min(nums), max(nums)))
    return ranges


def apply_dte_filter(df: pd.DataFrame, ranges: list) -> pd.DataFrame:
    mask = False
    for lo, hi in ranges:
        mask = mask | df["dte"].between(lo, hi)
    return df[mask].reset_index(drop=True)


HTML_GLOBS = ("*.htm", "*.html")

LOCKED = []          # outputs Excel had open, collected so one lock can't kill the run


def save(df, path: Path, **kw) -> None:
    """to_csv that survives the file being open in Excel."""
    try:
        df.to_csv(path, **kw)
    except PermissionError:
        LOCKED.append(Path(path).name)


def list_reports(folder: Path) -> list:
    """Every .htm/.html in `folder`, newest first."""
    files = {f for g in HTML_GLOBS for f in folder.glob(g)}
    return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)


def default_folder() -> Path:
    """Where to start looking: cwd if it holds reports, else Downloads."""
    cwd = Path.cwd()
    if list_reports(cwd):
        return cwd
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else cwd


def gui_pick(folder: Path):
    """Native open-file dialog. Returns None if tkinter is unavailable."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    try:
        chosen = filedialog.askopenfilename(
            title="Select backtest HTML report",
            initialdir=str(folder),
            filetypes=[("HTML report", "*.htm *.html"), ("All files", "*.*")],
        )
    finally:
        root.destroy()
    return Path(chosen) if chosen else None


def gui_pick_vix(folder: Path):
    """Native open-file dialog for an optional VIX/CVIX Excel file."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    try:
        chosen = filedialog.askopenfilename(
            title="Select VIX / CVIX Excel file (Cancel to skip)",
            initialdir=str(folder),
            filetypes=[("Excel workbook", "*.xlsx *.xls"), ("All files", "*.*")],
        )
    finally:
        root.destroy()
    return Path(chosen) if chosen else None


def console_pick_vix(folder: Path):
    """Optional console picker for VIX/CVIX workbooks."""
    files = sorted([*folder.glob("*.xlsx"), *folder.glob("*.xls")],
                   key=lambda f: f.stat().st_mtime, reverse=True)
    if not files:
        print(f"no Excel VIX/CVIX files in {folder} (VIX filter disabled)")
        return None
    print("\nVIX / CVIX Excel files in", folder, ":\n")
    for i, f in enumerate(files, 1):
        print(f"  [{i:>2}] {f.name}")
    print("  [ 0] skip VIX filter")
    while True:
        try:
            raw = input(f"\npick 0-{len(files)}: ").strip().strip("﻿")
        except EOFError:
            return None
        if raw == "0" or raw == "":
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(files):
            return files[int(raw) - 1]
        print("  ?")


def pick_vix(target, folder, use_gui: bool = True):
    """Resolve an optional VIX/CVIX workbook; None means VIX filtering is off."""
    if target is not None:
        target = Path(target)
        if not target.is_file():
            raise SystemExit(f"VIX file not found: {target}")
        return target
    folder = Path(folder) if folder else default_folder()
    if not folder.is_dir():
        raise SystemExit(f"not a folder: {folder}")
    chosen = gui_pick_vix(folder) if use_gui else None
    if chosen is None and not use_gui:
        chosen = console_pick_vix(folder)
    # GUI cancellation intentionally means no VIX filter.
    return chosen


def load_vix(path: Path) -> pd.DataFrame:
    """Load a VIX/CVIX workbook with Date + CVIX/VIX columns."""
    x = pd.read_excel(path)
    cols = {str(c).strip().lower(): c for c in x.columns}
    date_col = cols.get("date")
    vix_col = cols.get("cvix") or cols.get("vix")
    if date_col is None or vix_col is None:
        raise SystemExit(
            f"VIX file must contain Date and CVIX (or VIX) columns; found: {list(x.columns)}"
        )
    regime_col = cols.get("regime")
    keep = [date_col, vix_col] + ([regime_col] if regime_col is not None else [])
    out = x[keep].copy()
    out.columns = ["date", "vix"] + (["regime"] if regime_col is not None else [])
    out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.normalize()
    out["vix"] = pd.to_numeric(out["vix"], errors="coerce")
    if "regime" in out.columns:
        out["regime"] = out["regime"].astype(str).str.strip()
    out = out.dropna(subset=["date", "vix"]).drop_duplicates("date", keep="last")
    return out.sort_values("date").reset_index(drop=True)


def gui_pick_straddle(folder: Path):
    """Native folder dialog for an optional straddle-data folder (decay filter)."""
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    root = tk.Tk()
    root.withdraw()
    try:
        chosen = filedialog.askdirectory(
            title="Select folder of straddle.csv files for the decay filter (Cancel to skip)",
            initialdir=str(folder),
        )
    finally:
        root.destroy()
    return Path(chosen) if chosen else None


def console_pick_straddle(folder: Path):
    """Optional console picker for the straddle-data folder."""
    print(f"\nstraddle-decay filter: folder of straddle.csv files (searched under {folder})")
    try:
        raw = input("path (blank to skip): ").strip().strip("\ufeff")
    except EOFError:
        return None
    if not raw:
        return None
    p = Path(raw)
    if not p.is_dir():
        print(f"  not a folder: {p} (decay filter disabled)")
        return None
    return p


def pick_straddle(target, folder, use_gui: bool = True):
    """Resolve the straddle-data folder. The configured MCX path is used automatically when it exists."""
    if target is not None:
        target = Path(target)
        if not target.is_dir():
            raise SystemExit(f"straddle folder not found: {target}")
        return target
    # For MCX CRUDE, use the user's configured data location without prompting.
    if DEFAULT_STRADDLE_FOLDER.is_dir():
        return DEFAULT_STRADDLE_FOLDER
    folder = Path(folder) if folder else default_folder()
    chosen = gui_pick_straddle(folder) if use_gui else None
    if chosen is None and not use_gui:
        chosen = console_pick_straddle(folder)
    # cancellation intentionally means no decay filter
    return chosen


def load_straddle_decay(folder: Path, open_time: str = "09:16", close_time: str = "15:30",
                         window_min: int = 5) -> pd.DataFrame:
    """Per-date % change in straddle price from the open window to the close window.

    Reads every *.csv under `folder` with Date/Time/STRADDLE columns (one row
    per minute). For each date, averages STRADDLE over the `window_min`
    minutes either side of `open_time` and of `close_time`; decay_pct is
    (close_mean/open_mean - 1) * 100 — positive means the straddle rose.
    """
    files = list(folder.rglob("*.csv"))
    frames = []
    for f in files:
        try:
            d = pd.read_csv(f)
        except Exception:
            continue
        cols = {str(c).strip().lower(): c for c in d.columns}
        if not {"date", "time", "straddle"} <= cols.keys():
            continue
        sub = d[[cols["date"], cols["time"], cols["straddle"]]].copy()
        sub.columns = ["date", "time", "straddle"]
        frames.append(sub)
    if not frames:
        return pd.DataFrame(columns=["date", "decay_pct"])

    all_df = pd.concat(frames, ignore_index=True)
    all_df["date"] = pd.to_datetime(all_df["date"], dayfirst=True, errors="coerce")
    tod = pd.to_datetime(all_df["time"].astype(str).str.strip(), format="%H:%M:%S", errors="coerce")
    tod = tod.fillna(pd.to_datetime(all_df["time"].astype(str).str.strip(), format="%H:%M", errors="coerce"))
    all_df["minutes"] = tod.dt.hour * 60 + tod.dt.minute
    all_df["straddle"] = pd.to_numeric(all_df["straddle"], errors="coerce")
    all_df = all_df.dropna(subset=["date", "minutes", "straddle"])

    def to_minutes(t: str) -> int:
        h, m = t.split(":")
        return int(h) * 60 + int(m)

    open_m, close_m = to_minutes(open_time), to_minutes(close_time)
    rows = []
    for dt, g in all_df.groupby(all_df["date"].dt.normalize()):
        o = g.loc[g["minutes"].between(open_m - window_min, open_m + window_min), "straddle"]
        c = g.loc[g["minutes"].between(close_m - window_min, close_m + window_min), "straddle"]
        if o.empty or c.empty:
            continue
        o_mean = o.mean()
        if not o_mean:
            continue
        rows.append({"date": dt, "decay_pct": round(float((c.mean() / o_mean - 1.0) * 100.0), 3)})
    return pd.DataFrame(rows).sort_values("date").reset_index(drop=True)


def load_straddle_profile(folder: Path) -> dict:
    """Nearest observed straddle within two minutes of each selectable time."""
    files = list(folder.rglob("*.csv"))
    rows = []
    for f in files:
        try:
            d = pd.read_csv(f)
        except Exception:
            continue
        cols = {str(c).strip().lower(): c for c in d.columns}
        if not {"date", "dte", "straddle"} <= cols.keys():
            continue
        if "time" not in cols:
            continue
        sub = d[[cols["date"], cols["dte"], cols["time"], cols["straddle"]]].copy()
        sub.columns = ["date", "dte", "time", "straddle"]
        sub["date"] = pd.to_datetime(sub["date"], dayfirst=True, errors="coerce").dt.normalize()
        sub["dte"] = pd.to_numeric(sub["dte"], errors="coerce")
        sub["straddle"] = pd.to_numeric(sub["straddle"], errors="coerce")
        clock = sub["time"].astype(str).str.extract(r"^(\d{1,2}):(\d{2})")
        sub["minute"] = pd.to_numeric(clock[0], errors="coerce") * 60 + pd.to_numeric(clock[1], errors="coerce")
        sub = sub.dropna(subset=["date", "dte", "straddle", "minute"])
        sub = sub[sub["straddle"] > 0]
        if not sub.empty:
            rows.append(sub)
    if not rows:
        return {}
    all_df = pd.concat(rows, ignore_index=True)
    profile = {}
    for target, minute in (("09:16", 556), ("10:00", 600), ("13:30", 810), ("15:30", 930), ("20:00", 1200)):
        near = all_df[(all_df["minute"] - minute).abs() <= 2].copy()
        if near.empty:
            continue
        near["distance"] = (near["minute"] - minute).abs()
        groups = ["date", "dte"]
        near = near[near["distance"] == near.groupby(groups)["distance"].transform("min")]
        # If equally near observations exist, use the earlier timestamp.
        near = near[near["minute"] == near.groupby(groups)["minute"].transform("min")]
        grouped = near.groupby(groups, as_index=False).agg(low=("straddle", "min"), high=("straddle", "max"),
                                                            source_minute=("minute", "first"))
        for _, r in grouped.iterrows():
            date_key = str(pd.Timestamp(r["date"]).date())
            dte_key = str(int(r["dte"]))
            source_minute = int(r["source_minute"])
            source_time = f"{source_minute // 60:02}:{source_minute % 60:02}"
            profile.setdefault(date_key, {}).setdefault(dte_key, {})[target] = [
                round(float(r["low"]), 4), round(float(r["high"]), 4), source_time]
    return profile


def console_pick(folder: Path):
    """Numbered menu of the reports in `folder`."""
    files = list_reports(folder)
    if not files:
        print(f"no .htm/.html files in {folder}")
        return None
    print(f"\nHTML reports in {folder}:\n")
    for i, f in enumerate(files, 1):
        size = f.stat().st_size / 1e6
        stamp = pd.Timestamp(f.stat().st_mtime, unit="s", tz="UTC").tz_convert(None)
        print(f"  [{i:>2}] {f.name:<50} {size:>7.1f} MB   {stamp:%Y-%m-%d %H:%M}")
    while True:
        try:
            # ﻿: a BOM arrives when the answer is piped in from PowerShell
            raw = input(f"\npick 1-{len(files)} (blank to cancel): ").strip().strip("﻿")
        except EOFError:                       # no console attached
            print("no input available; use --latest or pass the file path")
            return None
        if not raw:
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(files):
            return files[int(raw) - 1]
        print("  ?")


def pick_html(target, folder, latest: bool, use_gui: bool = True) -> Path:
    """Resolve the report path from an arg, a folder, or an interactive prompt."""
    if target is not None:
        target = Path(target)
        if target.is_file():
            return target
        if target.is_dir():
            folder, target = target, None      # a folder arg means "pick from here"
        else:
            raise SystemExit(f"not found: {target}")

    folder = Path(folder) if folder else default_folder()
    if not folder.is_dir():
        raise SystemExit(f"not a folder: {folder}")

    if latest:
        files = list_reports(folder)
        if not files:
            raise SystemExit(f"no .htm/.html files in {folder}")
        print(f"latest report in {folder}: {files[0].name}")
        return files[0]

    chosen = gui_pick(folder) if use_gui else None
    if chosen is None:
        chosen = console_pick(folder)          # dialog cancelled or no tkinter
    if chosen is None or not chosen.is_file():
        raise SystemExit("no file selected")
    return chosen


def load_runs(html_path: Path) -> list:
    """Pull the `$_json` array out of the report's inline <script>."""
    txt = html_path.read_text(encoding="utf-8", errors="replace")
    start = txt.index("[", txt.index("$_json"))
    data, _ = json.JSONDecoder().raw_decode(txt, start)
    return data


def add_curve(df: pd.DataFrame, by: str) -> pd.DataFrame:
    """Cumulative equity, running peak and drawdown within each group."""
    df = df.sort_values([by, "date"], ignore_index=True)
    g = df.groupby(by, sort=False)
    df["cum_pnl"] = g["pnl"].cumsum()
    df["peak"] = g["cum_pnl"].cummax().clip(lower=0)
    df["drawdown"] = df["cum_pnl"] - df["peak"]        # <= 0, equity-curve DD
    df["max_dd_so_far"] = g["drawdown"].cummin()
    return df


def build_option_legs(data: list) -> pd.DataFrame:
    """Deepest level: every individual option leg of every run."""
    rows = []
    for day in data:
        for run in day["LR"]:
            for leg in run["LD"]:
                if not leg.get("Det"):  # padding rows carry Det=None
                    continue
                entry, _, exit_ = (leg.get("Ft") or "").partition(" - ")
                rows.append(
                    {
                        "date": day["RD"],
                        "tag": run["ST"],
                        "leg": run["ON"],
                        "dte": run["DTE"],
                        "option": leg["Det"],
                        "entry_price": leg["Ent"],
                        "exit_price": leg["Ext"],
                        "pnl": leg["PNL"],
                        "qty": leg["Qt"],
                        "lots": leg["Lt"],
                        "brokerage": 0,
                        "exit_reason": leg["Er"],
                        "entry_time": entry or None,
                        "exit_time": exit_ or None,
                    }
                )
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"], format="%d-%b-%Y")
    df = add_dte_bucket(df)
    return df.sort_values(["tag", "leg", "date", "option"], ignore_index=True)


def build_leg_daily(data: list) -> pd.DataFrame:
    """One row per (date, leg): each ON run inside its strategy tag."""
    rows = []
    for day in data:
        for run in day["LR"]:
            legs = [l for l in run["LD"] if l.get("Det")]
            times = MMP_TIME.findall(run.get("MMP") or "")
            rows.append(
                {
                    "date": day["RD"],
                    "weekday": day["Day"],
                    "tag": run["ST"],
                    "leg": run["ON"],
                    "pnl": run["PNL"],
                    "option_legs": len(legs),
                    "lots": sum(l["Lt"] for l in legs),
                    "brokerage": round(sum(l["Brk"] for l in legs), 2),
                    # Entry + exit turnover for all option legs in this portfolio run.
                    # Used by the live dashboard for user-adjustable slippage and brokerage.
                    "turnover": round(sum((float(l.get("Ent") or 0) + float(l.get("Ext") or 0)) * float(l.get("Qt") or 0) for l in legs), 2),
                    "dte": run["DTE"],
                    "vix_start": run["VST"],
                    "vix_end": run["VND"],
                    "intraday_max": run["_max"],
                    "intraday_min": run["_min"],
                    "max_time": times[0] if len(times) > 0 else None,
                    "min_time": times[1] if len(times) > 1 else None,
                    "sl_legs": sum(l["Er"] == "OnSL" for l in legs),
                    "underlying_move": run.get("UC"),
                }
            )
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"], format="%d-%b-%Y")
    df["intraday_dd"] = df["intraday_min"].clip(upper=0)
    df = add_dte_bucket(df)
    return add_curve(df, "leg")


def build_tag_daily(leg_daily: pd.DataFrame) -> pd.DataFrame:
    """Roll the legs up into their strategy tag, date-wise."""
    df = (
        leg_daily.groupby(["tag", "date"], as_index=False)
        .agg(
            weekday=("weekday", "first"),
            pnl=("pnl", "sum"),
            legs=("leg", "nunique"),
            option_legs=("option_legs", "sum"),
            lots=("lots", "sum"),
            brokerage=("brokerage", "sum"),
            dte=("dte", "max"),
            vix_start=("vix_start", "first"),
            # legs run on their own MTM clocks, so this is a worst-case bound
            # on the tag's intraday adverse excursion, not an exact figure
            intraday_dd_bound=("intraday_dd", "sum"),
            best_leg=("pnl", "max"),
            worst_leg=("pnl", "min"),
            sl_legs=("sl_legs", "sum"),
        )
        .round(2)
    )
    return add_curve(add_dte_bucket(df), "tag")


def summarise(daily: pd.DataFrame, by: str, dd_col: str) -> pd.DataFrame:
    out = []
    for name, d in daily.groupby(by, sort=False):
        wins = d.loc[d.pnl > 0, "pnl"]
        losses = d.loc[d.pnl < 0, "pnl"]
        dd = d["drawdown"]
        under = dd < 0
        streak = under.groupby((~under).cumsum()).cumsum()  # days below prior peak
        row = {
            by: name,
            "days": len(d),
            "from": d["date"].min().date(),
            "to": d["date"].max().date(),
            "total_pnl": round(d["pnl"].sum(), 2),
            "avg_pnl": round(d["pnl"].mean(), 2),
            "median_pnl": round(d["pnl"].median(), 2),
            "std_pnl": round(d["pnl"].std(), 2),
            "win_days": len(wins),
            "loss_days": len(losses),
            "win_rate_%": round(100 * len(wins) / len(d), 2),
            "avg_win": round(wins.mean(), 2) if len(wins) else 0.0,
            "avg_loss": round(losses.mean(), 2) if len(losses) else 0.0,
            "profit_factor": round(wins.sum() / -losses.sum(), 2) if losses.sum() else None,
            "best_day": round(d["pnl"].max(), 2),
            "worst_day": round(d["pnl"].min(), 2),
            "max_dd": round(dd.min(), 2),
            "max_dd_date": d.loc[dd.idxmin(), "date"].date(),
            "max_dd_days": int(streak.max()),
            "return_to_dd": round(d["pnl"].sum() / -dd.min(), 2) if dd.min() < 0 else None,
            "worst_intraday_dd": round(d[dd_col].min(), 2),
            "avg_intraday_dd": round(d[dd_col].mean(), 2),
            "sl_hit_days": int((d["sl_legs"] > 0).sum()),
        }
        if by == "leg":
            row["tag"] = d["tag"].iloc[0]
        out.append(row)
    return pd.DataFrame(out).sort_values("total_pnl", ascending=False, ignore_index=True)


def dte_summary(daily: pd.DataFrame, by: str, dd_col: str) -> pd.DataFrame:
    """Return + DD per (group, DTE bucket).

    The equity curve is rebuilt inside each bucket, so `max_dd` is the drawdown you
    would have suffered trading *only* the days in that DTE band — not a slice of
    the full-period curve.
    """
    out = []
    for bucket, sub in daily.groupby("dte_bucket", observed=True, sort=True):
        s = summarise(add_curve(sub.copy(), by), by, dd_col)
        s.insert(0, "dte_bucket", bucket)
        out.append(s)
    res = pd.concat(out, ignore_index=True)
    res["dte_bucket"] = pd.Categorical(res["dte_bucket"], categories=DTE_ORDER, ordered=True)
    return res.sort_values([by, "dte_bucket"], ignore_index=True)


ALL_DTE = "All DTE"


def write_grid_xlsx(
    tag_dte: pd.DataFrame,
    leg_dte: pd.DataFrame,
    tag_summary: pd.DataFrame,
    leg_summary: pd.DataFrame,
    leg_counts: pd.Series,
    path: Path,
) -> None:
    """pnl/DD grid: one row per tag (and per leg on sheet 2), a column pair per DTE band.

    Band labels are written as text so Excel does not read '13-8' as 13-Aug.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    buckets = [b for b in DTE_ORDER if b in set(tag_dte["dte_bucket"])] + [ALL_DTE]
    money = '#,##0;[Red]-#,##0'
    bold = Font(bold=True)
    centre = Alignment(horizontal="center", vertical="center")
    head_fill = PatternFill("solid", fgColor="DDEBF7")
    edge = Side(style="thin", color="B0B0B0")

    def band_lookup(df: pd.DataFrame, key: str, summary: pd.DataFrame) -> dict:
        """{(name, bucket): (pnl, dd)} including the un-filtered All-DTE pair."""
        out = {
            (r[key], str(r["dte_bucket"])): (r["total_pnl"], r["max_dd"])
            for _, r in df.iterrows()
        }
        out.update({(r[key], ALL_DTE): (r["total_pnl"], r["max_dd"]) for _, r in summary.iterrows()})
        return out

    wb = Workbook()

    def build_sheet(title, left_headers, rows, lookup):
        """rows: list of (left_cell_values, name). left_headers labels column A/B."""
        ws = wb.create_sheet(title)
        n_left = len(left_headers)
        # column A is labelled on row 2, column B on row 1 — as in the target layout
        a2 = ws.cell(row=2, column=1, value=left_headers[0])
        a2.font, a2.fill = bold, head_fill
        b1 = ws.cell(row=1, column=n_left, value=left_headers[-1])
        b1.font, b1.fill, b1.alignment = bold, head_fill, centre
        ws.cell(row=2, column=n_left).fill = head_fill

        for i, bucket in enumerate(buckets):               # merged band label + pnl/DD pair
            c0 = n_left + 1 + 2 * i
            ws.merge_cells(start_row=1, start_column=c0, end_row=1, end_column=c0 + 1)
            top = ws.cell(row=1, column=c0, value=bucket)
            top.font, top.alignment, top.fill = bold, centre, head_fill
            top.border = Border(left=edge, top=edge, bottom=edge, right=edge)
            for j, sub in enumerate(("pnl", "DD")):
                c = ws.cell(row=2, column=c0 + j, value=sub)
                c.font, c.alignment, c.fill = bold, centre, head_fill
                c.border = Border(left=edge if j == 0 else None, bottom=edge)

        for r, (left_vals, name) in enumerate(rows, start=3):
            for col, val in enumerate(left_vals, 1):
                cell = ws.cell(row=r, column=col, value=val)
                if isinstance(val, (int, float)):
                    cell.alignment = Alignment(horizontal="center")
            for i, bucket in enumerate(buckets):
                pnl, dd = lookup.get((name, bucket), (None, None))
                c0 = n_left + 1 + 2 * i
                for j, val in enumerate((pnl, dd)):
                    cell = ws.cell(row=r, column=c0 + j, value=val)
                    cell.number_format = money
                    if j == 0:
                        cell.border = Border(left=edge)

        ws.freeze_panes = ws.cell(row=3, column=n_left + 1)
        ws.column_dimensions["A"].width = max(14, len(left_headers[0]) + 4)
        ws.column_dimensions["B"].width = 20
        for i in range(len(buckets) * 2):
            ws.column_dimensions[get_column_letter(n_left + 1 + i)].width = 11
        return ws

    tag_rows = [([int(leg_counts.get(t, 0)), t], t) for t in tag_summary["tag"]]
    build_sheet("By Tag", ["Legs", "Strategy"], tag_rows, band_lookup(tag_dte, "tag", tag_summary))

    ordered = leg_summary.sort_values(
        ["tag", "total_pnl"], ascending=[True, False], ignore_index=True
    )
    leg_rows = [([r["tag"], r["leg"]], r["leg"]) for _, r in ordered.iterrows()]
    build_sheet("By Leg", ["Tag", "Leg"], leg_rows, band_lookup(leg_dte, "leg", leg_summary))

    del wb["Sheet"]
    wb.save(path)


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<script src="https://cdn.sheetjs.com/xlsx-0.20.3/package/dist/xlsx.full.min.js"></script>
<style>
:root{
  --bg:#f6f7f9; --card:#fff; --ink:#14181f; --muted:#666f7d; --line:#e3e6ea;
  --pos:#0b8457; --neg:#c0392b; --accent:#2f5fd0; --shadow:0 1px 3px rgba(0,0,0,.07);
}
@media (prefers-color-scheme:dark){
  :root{ --bg:#14171c; --card:#1c2027; --ink:#e8eaee; --muted:#95a0b0; --line:#2c323b;
         --pos:#35c98d; --neg:#f0705e; --accent:#7aa2f7; --shadow:0 1px 3px rgba(0,0,0,.4); }
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.5 "Segoe UI",Roboto,system-ui,sans-serif;padding:22px}
h1{font-size:20px;margin:0 0 4px}
.sub{color:var(--muted);font-size:12.5px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;
  padding:16px;margin-bottom:16px;box-shadow:var(--shadow)}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;
  color:var(--muted);margin:0 0 12px;font-weight:600}
.controls{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:14px}
button{font:inherit;font-size:12.5px;padding:5px 11px;border-radius:6px;cursor:pointer;
  border:1px solid var(--line);background:var(--card);color:var(--ink)}
button:hover{border-color:var(--accent)}
button.on{background:var(--accent);border-color:var(--accent);color:#fff}
.sep{width:1px;height:22px;background:var(--line);margin:0 4px}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:7px 10px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line)}
th{font-size:11.5px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);
  font-weight:600;position:sticky;top:0;background:var(--card)}
th.k,td.k{text-align:left}
th.sortable{cursor:pointer;user-select:none}
th.sortable:hover{color:var(--accent)}
tbody tr:hover{background:rgba(127,127,127,.07)}
td.cell{font-weight:600;border-radius:4px}
.tagrow td.k{font-weight:600}
.legrow td.k{padding-left:24px;color:var(--muted);font-weight:400}
.chips{display:flex;flex-wrap:wrap;gap:10px}
.chip{border:1px solid var(--line);border-radius:8px;padding:9px 13px;min-width:150px}
.chip .n{font-size:11.5px;color:var(--muted)}
.chip .v{font-size:17px;font-weight:700;font-variant-numeric:tabular-nums}
.pos{color:var(--pos)} .neg{color:var(--neg)}
.legend{display:flex;align-items:center;gap:7px;font-size:11.5px;color:var(--muted)}
.swatch{width:100px;height:9px;border-radius:5px}
svg{display:block;max-width:100%;height:auto}
.note{font-size:12px;color:var(--muted);margin-top:10px;line-height:1.55}
</style></head><body>
<div class="sub" id="sub"></div>

<div class="card"><h2>Overall, all DTE</h2><div class="chips" id="chips"></div></div>

<div class="card">
  <h2>Metric by strategy tag &times; DTE band</h2>
  <div class="controls" id="metricBtns"></div>
  <div class="controls">
    <span class="legend"><span>worse</span>
      <span class="swatch" id="swatch"></span><span>better</span></span>
    <span class="sep"></span>
    <button id="lvl" class="on">show legs</button>
  </div>
  <div class="scroll"><table id="matrix"></table></div>
  <div class="note" id="mnote"></div>
</div>

<div class="card"><h2 id="chartTitle">Chart</h2><div id="chart"></div></div>

<div class="card">
  <h2>Every row of summary_by_tag_dte</h2>
  <div class="controls" id="tagFilter"></div>
  <div class="scroll"><table id="full"></table></div>
</div>

<script>
const D = __DATA__;
const BANDS = D.buckets, TAGS = D.tags.map(t=>t.name);

const METRICS = [
  {k:"total_pnl",   l:"Total P&L",      f:"money", better:"high", div:true},
  {k:"avg_pnl",     l:"Avg / day",      f:"money", better:"high", div:true},
  {k:"max_dd",      l:"Max DD",         f:"money", better:"high", div:false},
  {k:"return_to_dd",l:"Return / DD",    f:"num2",  better:"high", div:true},
  {k:"win_rate",    l:"Win rate %",     f:"pct",   better:"high", div:true, mid:50},
  {k:"profit_factor",l:"Profit factor", f:"num2",  better:"high", div:true, mid:1},
  {k:"worst_day",   l:"Worst day",      f:"money", better:"high", div:false},
  {k:"max_dd_days", l:"Days under peak",f:"int",   better:"low",  div:false},
  {k:"days",        l:"Trading days",   f:"int",   better:"high", div:false}
];
let metric = METRICS[0], showLegs = true;
const hidden = new Set();

const inr = n => n==null ? "–" : Math.round(n).toLocaleString("en-IN");
const fmt = (v,f) => v==null ? "–"
  : f==="money" ? inr(v) : f==="pct" ? v.toFixed(1)+"%"
  : f==="int" ? Math.round(v).toLocaleString("en-IN") : v.toFixed(2);
const cls = v => v==null ? "" : v>0 ? "pos" : v<0 ? "neg" : "";

/* colour: green above the metric's neutral point, red below, intensity by magnitude */
function tint(v, m, span){
  if(v==null) return "transparent";
  const mid = m.mid ?? 0;
  const d = (m.better==="low" ? -(v-mid) : v-mid);
  const a = span ? Math.min(1, Math.abs(d)/span)*0.72 : 0;
  const c = d>=0 ? "11,132,87" : "192,57,43";
  return `rgba(${c},${a.toFixed(3)})`;
}
const rowsFor = lvl => lvl==="tag" ? D.tags : D.legs;
const val = (row,band,key) => (row.bands[band]||{})[key] ?? null;

function span(key,m){
  const all=[];
  for(const r of D.tags.concat(D.legs))
    for(const b of BANDS){ const v=val(r,b,key); if(v!=null) all.push(Math.abs(v-(m.mid??0))); }
  return all.length ? Math.max(...all) : 0;
}

function drawMatrix(){
  const s = span(metric.k, metric);
  let h = `<thead><tr><th class="k">Strategy</th><th>Legs</th>`;
  for(const b of BANDS) h += `<th>${b==="All DTE"?b:b+" DTE"}</th>`;
  h += `</tr></thead><tbody>`;
  for(const t of D.tags){
    if(hidden.has(t.name)) continue;
    h += `<tr class="tagrow"><td class="k">${t.name}</td><td>${t.legs}</td>`;
    for(const b of BANDS){
      const v = val(t,b,metric.k);
      h += `<td class="cell" style="background:${tint(v,metric,s)}"
             title="${t.name} — ${b}\n${tip(t,b)}">${fmt(v,metric.f)}</td>`;
    }
    h += `</tr>`;
    if(showLegs) for(const g of D.legs.filter(x=>x.tag===t.name)){
      h += `<tr class="legrow"><td class="k">${g.name}</td><td></td>`;
      for(const b of BANDS){
        const v = val(g,b,metric.k);
        h += `<td class="cell" style="background:${tint(v,metric,s)}"
               title="${g.name} — ${b}\n${tip(g,b)}">${fmt(v,metric.f)}</td>`;
      }
      h += `</tr>`;
    }
  }
  document.getElementById("matrix").innerHTML = h + `</tbody>`;
  document.getElementById("swatch").style.background =
    "linear-gradient(90deg,rgba(192,57,43,.72),rgba(127,127,127,.10),rgba(11,132,87,.72))";
  document.getElementById("mnote").textContent = metric.k==="max_dd"
    ? "Max DD is the deepest trough of the equity curve rebuilt from that band's days only — not a slice of the full-period curve. All DTE uses every day."
    : "Hover any cell for that band's days, win rate, profit factor and worst day.";
}
function tip(r,b){
  const d = r.bands[b]; if(!d) return "no days";
  return [`P&L ${inr(d.total_pnl)}`, `days ${d.days}`,
          `win ${d.win_rate?.toFixed(1)}%`,
          `PF ${d.profit_factor==null?"–":d.profit_factor.toFixed(2)}`,
          `max DD ${inr(d.max_dd)}`, `worst day ${inr(d.worst_day)}`].join("\n");
}

function drawChart(){
  const live = D.tags.filter(t=>!hidden.has(t.name));
  const bands = BANDS.filter(b=>b!=="All DTE");
  const W=940, H=330, L=78, R=14, T=14, B=54;
  const iw=W-L-R, ih=H-T-B, gw=iw/bands.length, bw=Math.min(30,(gw-14)/Math.max(1,live.length));
  let lo=0, hi=0;
  for(const t of live) for(const b of bands){ const v=val(t,b,metric.k);
    if(v!=null){ lo=Math.min(lo,v); hi=Math.max(hi,v); } }
  if(hi===lo) hi=lo+1;
  const y = v => T+ih-((v-lo)/(hi-lo))*ih;
  const hue = ["#2f5fd0","#0b8457","#d4820a","#8e44ad","#c0392b","#16a085"];
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img">`;
  for(let i=0;i<=4;i++){
    const v=lo+(hi-lo)*i/4, yy=y(v);
    s += `<line x1="${L}" x2="${W-R}" y1="${yy}" y2="${yy}" stroke="var(--line)"/>`
       + `<text x="${L-8}" y="${yy+4}" text-anchor="end" font-size="10.5"
            fill="var(--muted)">${fmt(v,metric.f)}</text>`;
  }
  if(lo<0) s += `<line x1="${L}" x2="${W-R}" y1="${y(0)}" y2="${y(0)}" stroke="var(--muted)"/>`;
  bands.forEach((b,bi)=>{
    const x0=L+bi*gw;
    s += `<text x="${x0+gw/2}" y="${H-32}" text-anchor="middle" font-size="11.5"
           fill="var(--ink)">${b}</text>`;
    live.forEach((t,ti)=>{
      const v=val(t,b,metric.k); if(v==null) return;
      const x=x0+(gw-bw*live.length)/2+ti*bw, yv=y(v), y0=y(Math.max(lo,0));
      s += `<rect x="${x}" y="${Math.min(yv,y0)}" width="${bw-2}"
             height="${Math.max(1,Math.abs(y0-yv))}" fill="${hue[ti%6]}" rx="2"
             opacity=".9"><title>${t.name} ${b}: ${fmt(v,metric.f)}</title></rect>`;
    });
  });
  live.forEach((t,ti)=>{
    const x=L+ti*168;
    s += `<rect x="${x}" y="${H-16}" width="10" height="10" rx="2" fill="${hue[ti%6]}"/>`
       + `<text x="${x+15}" y="${H-7}" font-size="11" fill="var(--ink)">${t.name}</text>`;
  });
  document.getElementById("chart").innerHTML = s+`</svg>`;
  document.getElementById("chartTitle").textContent = metric.l+" by DTE band";
}

const COLS = [
  ["name","Strategy / leg","k"],["dte_bucket","DTE band","k"],["days","Days"],
  ["total_pnl","Total P&L"],["avg_pnl","Avg/day"],["win_rate","Win %"],
  ["profit_factor","PF"],["max_dd","Max DD"],["max_dd_days","DD days"],
  ["return_to_dd","Ret/DD"],["worst_day","Worst day"],["best_day","Best day"],
  ["sl_hit_days","SL days"]
];
let sortK="total_pnl", sortAsc=false;
function drawFull(){
  let rows = D.rows.filter(r=>!hidden.has(r.tag) && (showLegs || r.level==="tag"));
  rows.sort((a,b)=>{
    const x=a[sortK], y=b[sortK];
    if(typeof x==="string") return sortAsc ? x.localeCompare(y) : y.localeCompare(x);
    return sortAsc ? (x??-1e18)-(y??-1e18) : (y??-1e18)-(x??-1e18);
  });
  let h = "<thead><tr>";
  for(const [k,l,c] of COLS)
    h += `<th class="sortable ${c||""}" data-k="${k}">${l}${sortK===k?(sortAsc?" ↑":" ↓"):""}</th>`;
  h += "</tr></thead><tbody>";
  for(const r of rows){
    h += `<tr class="${r.level==="tag"?"tagrow":"legrow"}">`;
    for(const [k,,c] of COLS){
      const v = r[k];
      if(c==="k"){ h += `<td class="k">${v}</td>`; continue; }
      const f = k==="win_rate" ? "pct"
        : ["days","max_dd_days","sl_hit_days"].includes(k) ? "int"
        : ["profit_factor","return_to_dd"].includes(k) ? "num2" : "money";
      h += `<td class="${f==="money"?cls(v):""}">${fmt(v,f)}</td>`;
    }
    h += "</tr>";
  }
  document.getElementById("full").innerHTML = h+"</tbody>";
  document.querySelectorAll("#full th").forEach(th=>th.onclick=()=>{
    const k=th.dataset.k; sortAsc = (k===sortK) ? !sortAsc : false; sortK=k; drawFull();
  });
}

function drawChips(){
  document.getElementById("chips").innerHTML = D.tags.map(t=>{
    const a=t.bands["All DTE"]||{};
    return `<div class="chip"><div class="n">${t.name} &middot; ${t.legs} legs</div>
      <div class="v ${cls(a.total_pnl)}">${inr(a.total_pnl)}</div>
      <div class="n">DD ${inr(a.max_dd)} &middot; win ${a.win_rate?.toFixed(1)}%</div></div>`;
  }).join("");
}

function render(){
  updateHistoryButtons(); drawMatrix(); drawChart(); drawFull(); }

document.getElementById("metricBtns").innerHTML = METRICS
  .map((m,i)=>`<button data-i="${i}" class="${i===0?"on":""}">${m.l}</button>`).join("");
document.querySelectorAll("#metricBtns button").forEach(b=>b.onclick=()=>{
  document.querySelectorAll("#metricBtns button").forEach(x=>x.classList.remove("on"));
  b.classList.add("on"); metric = METRICS[+b.dataset.i]; render();
});
document.getElementById("lvl").onclick = e => {
  showLegs = !showLegs; e.target.classList.toggle("on", showLegs);
  e.target.textContent = showLegs ? "show legs" : "tags only"; render();
};
document.getElementById("tagFilter").innerHTML =
  TAGS.map(t=>`<button class="on" data-t="${t}">${t}</button>`).join("");
document.querySelectorAll("#tagFilter button").forEach(b=>b.onclick=()=>{
  const t=b.dataset.t;
  if(hidden.has(t)) hidden.delete(t); else hidden.add(t);
  b.classList.toggle("on", !hidden.has(t)); render();
});
document.getElementById("sub").textContent =
  `${D.source} · ${D.dates} trading days, ${D.from} to ${D.to} · `+
  `${D.tags.length} strategy tags, ${D.legs.length} legs${D.filter?" · DTE filter "+D.filter:""}`;
drawChips(); render();
</script></body></html>
"""


def write_html_report(
    tag_dte: pd.DataFrame,
    leg_dte: pd.DataFrame,
    tag_summary: pd.DataFrame,
    leg_summary: pd.DataFrame,
    leg_counts: pd.Series,
    daily: pd.DataFrame,
    source: str,
    dte_filter: str,
    path: Path,
) -> None:
    """Self-contained interactive page for the tag x DTE-band summary."""
    keep = ["days", "total_pnl", "avg_pnl", "win_rate_%", "profit_factor", "max_dd",
            "max_dd_days", "return_to_dd", "worst_day", "best_day", "sl_hit_days"]

    def clean(rec: dict) -> dict:
        out = {}
        for k, v in rec.items():
            key = "win_rate" if k == "win_rate_%" else k
            out[key] = None if pd.isna(v) else v
        return out

    def entities(dte: pd.DataFrame, summary: pd.DataFrame, key: str) -> tuple:
        """(nested per-name bands, flat rows) with All DTE folded in as a band."""
        nested, flat = [], []
        for _, srow in summary.iterrows():
            name = srow[key]
            bands = {}
            for _, r in dte[dte[key] == name].iterrows():
                bands[str(r["dte_bucket"])] = clean({k: r[k] for k in keep})
                flat.append(
                    {"level": key, "name": name, "tag": srow.get("tag", name),
                     "dte_bucket": str(r["dte_bucket"]), **clean({k: r[k] for k in keep})}
                )
            bands[ALL_DTE] = clean({k: srow[k] for k in keep})
            flat.append({"level": key, "name": name, "tag": srow.get("tag", name),
                         "dte_bucket": ALL_DTE, **clean({k: srow[k] for k in keep})})
            nested.append({"name": name, "tag": srow.get("tag", name),
                           "legs": int(leg_counts.get(name, 0)), "bands": bands})
        return nested, flat

    tags, tag_rows = entities(tag_dte, tag_summary, "tag")
    legs, leg_rows = entities(leg_dte, leg_summary, "leg")
    buckets = [b for b in DTE_ORDER if b in set(tag_dte["dte_bucket"])] + [ALL_DTE]

    payload = {
        "source": source,
        "dates": int(daily["date"].nunique()),
        "from": str(daily["date"].min().date()),
        "to": str(daily["date"].max().date()),
        "filter": dte_filter or "",
        "buckets": buckets,
        "tags": tags,
        "legs": legs,
        "rows": tag_rows + leg_rows,
    }
    title = "Strategy tag × DTE band — return and drawdown"
    html = HTML_TEMPLATE.replace("__DATA__", json.dumps(payload)).replace("__TITLE__", title)
    path.write_text(html, encoding="utf-8")


DASHBOARD_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
*{box-sizing:border-box}
:root{
  --bg:#f3f5f8; --card:#fff; --line:#e2e7ee; --ink:#1b2733; --muted:#64748b;
  --accent:#132c46; --accent2:#0d2035; --accentSoft:#eef3f8;
  --green:#0b7a4b; --greenBg:#e7f5ee; --red:#b6362c; --redBg:#fbeae8;
  --radius:9px; --shadow:0 1px 2px rgba(16,24,40,.05), 0 2px 6px rgba(16,24,40,.06);
}
body{margin:0;background:var(--bg);color:var(--ink);
  font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{padding:18px 20px;max-width:1600px;margin:0 auto}
h1{font-size:19px;margin:0 0 8px;font-weight:700;letter-spacing:-.01em;color:var(--accent2)}
.sub{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:16px}
.chip{background:var(--accentSoft);color:#3b5169;border:1px solid var(--line);
  border-radius:999px;padding:3px 11px;font-size:11px;font-weight:600;letter-spacing:.01em;
  white-space:nowrap}
.chip.src{background:var(--accent2);color:#fff;border-color:var(--accent2);font-weight:700}


.weekday-picks{display:flex;flex-wrap:wrap;gap:5px}
.weekday-picks label{display:flex;align-items:center;gap:3px;padding:4px 5px;border:1px solid var(--line);border-radius:5px;font-size:11px;cursor:pointer;white-space:nowrap;background:#fbfcfd}
.weekday-picks label:has(input:checked){border-color:var(--accent);background:var(--accentSoft);color:var(--accent);font-weight:600}
.weekday-picks input{accent-color:var(--accent);margin:0}
/* ---- filter bar ---- */
.filters{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:0;
  background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  box-shadow:var(--shadow);margin-bottom:16px;overflow:hidden}
.fblock{min-width:0;padding:14px 18px;border-left:1px solid var(--line)}
.fblock:first-child{border-left:none}
.flabel{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;
  color:var(--muted);margin-bottom:9px}
.tagSearch{width:100%;font:inherit;padding:6px 9px;border:1px solid var(--line);
  border-radius:6px;margin-bottom:7px;color:var(--ink);background:#fbfcfd}
.tagSearch:focus{outline:none;border-color:var(--accent);background:#fff}
.tagType{margin-left:auto;max-width:92px;padding:3px 5px;font-size:10px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink)}
.typeToggle{margin-left:8px;vertical-align:middle;min-width:34px;padding:3px 6px;border:1px solid #9bd3b5;border-radius:5px;background:#e8f6ee;color:#087443;font-size:10px;font-weight:800;line-height:1.2;cursor:pointer}
.typeToggle.nontrend{border-color:#efca8a;background:#fff5df;color:#94600b}
.typeToggle.unclassified{border-color:#c8d0db;background:#f0f2f5;color:#606b7a}
.typeToggle:hover{filter:brightness(.96)}
.allocationGrid{margin:0 0 16px}
.allocationGrid .riskScore{grid-column:span 4}
@media(max-width:1100px){.allocationGrid .riskScore{grid-column:span 2}}
@media(max-width:680px){.allocationGrid .riskScore{grid-column:1}}
.tagEmpty{padding:14px 4px;color:var(--muted);font-size:11.5px;text-align:center}
.taglist{display:flex;flex-direction:column;gap:0;max-height:280px;overflow-y:auto;
  border:1px solid var(--line);border-radius:6px;padding:4px 8px;min-width:250px;background:#fbfcfd}
.taglist label{display:flex;align-items:center;gap:7px;cursor:pointer;padding:2px 0;
  font-size:12.5px;white-space:nowrap}
.taglist input{accent-color:var(--accent);width:15px;height:15px;cursor:pointer;flex:none}
.taglist .cnt{color:#8a97a8;font-size:11px;margin-left:auto;padding-left:12px}
.tagblock{border-bottom:1px solid var(--line);padding:5px 0}
.tagblock:last-child{border-bottom:none}
.tagRow{display:flex;align-items:center;gap:7px}
.expandBtn{display:flex;align-items:center;gap:5px;cursor:pointer;background:none;border:none;
  color:#4f6b85;font-size:11px;font-weight:600;margin:3px 0 0 22px;padding:2px 5px 2px 2px;
  border-radius:4px;user-select:none;font:inherit}
.expandBtn:hover{background:var(--accentSoft);color:var(--accent)}
.expandBtn .chev-mini{display:inline-block;font-size:9px;transition:transform .18s ease;
  color:#9db2c6}
.expandBtn.open .chev-mini{transform:rotate(90deg)}
.expandBtn.open{color:var(--accent)}
.leglist{display:grid;grid-template-rows:0fr;transition:grid-template-rows .2s ease;
  margin-left:22px}
.leglist.open{grid-template-rows:1fr}
.leglist>.inner{overflow:hidden}
.leglistBody{display:flex;flex-direction:column;gap:0;margin:5px 0 2px;padding:6px 9px;
  background:var(--accentSoft);border:1px solid var(--line);border-radius:6px}
.legActions{display:flex;gap:10px;padding-bottom:5px;margin-bottom:3px;border-bottom:1px solid var(--line)}
.legActions a{font-size:10.5px;color:var(--accent);cursor:pointer;text-decoration:none;font-weight:600}
.legActions a:hover{text-decoration:underline}
.legrow{display:flex;align-items:center;gap:6px;cursor:pointer;padding:3px 2px;
  font-size:11.5px;white-space:nowrap;border-radius:3px}
.legrow:hover{background:#e7edf4}
.legrow input{accent-color:var(--accent);width:13px;height:13px;cursor:pointer;flex:none}
.legrow.off{opacity:.65}
.legrow.off span{color:var(--red);text-decoration:line-through}
.rmBtn{font-size:10.5px;padding:3px 5px;border:1px solid #e8c1bc;background:var(--redBg);
  color:var(--red);border-radius:4px;cursor:pointer;line-height:1;font-weight:600}
.rmBtn:hover{background:#f6d3ce;border-color:var(--red)}
.rmBtn2{font-size:10.5px;padding:3px 5px;border:1px solid #e8c1bc;background:var(--redBg);
  color:var(--red);border-radius:4px;cursor:pointer;line-height:1;font-weight:600}
.rmBtn2:hover{background:#f6d3ce;border-color:var(--red)}
td.selcol,td.unselcol{padding:5px 4px;text-align:center}
input.rowSel,input.rowUnsel{width:14px;height:14px;cursor:pointer}
input.rowSel{accent-color:var(--accent)}
input.rowUnsel{accent-color:var(--red)}
/* An unselected row stays visible.  The visual strike line must NEVER block
   Select / Unselect / Remove / Open controls. */
tr.unselected-row{position:relative}
tr.unselected-row::after{
  content:"";position:absolute;left:0;right:0;top:50%;height:1px;
  background:rgba(214,93,86,.58);pointer-events:none;z-index:1;
}
tr.unselected-row td{position:relative}
tr.unselected-row button,
tr.unselected-row input,
tr.unselected-row a{position:relative;z-index:2}
.historyBar{display:flex;align-items:center;gap:6px;margin-top:8px;flex-wrap:wrap}
.historyBar button{font-size:10.5px;padding:3px 8px}
.historyBar button:disabled{opacity:.45;cursor:not-allowed}
#historyInfo{font-size:10.5px;color:var(--muted);white-space:nowrap}
.tblSearch{font:inherit;font-size:10.5px;width:100%;min-width:0;padding:4px 6px;border:1px solid var(--line);
  border-radius:5px;background:#fff;color:var(--ink);margin:0}
.tblSearch:focus{outline:none;border-color:var(--accent)}
.nameHead{padding:0!important;min-width:145px;vertical-align:middle}
.nameHeadTop{padding:5px 6px;border-bottom:1px solid var(--line);background:#fbfcfd}
.nameHeadBottom{padding:7px 8px;cursor:pointer;user-select:none;text-align:center;font-weight:700}
.nameHeadBottom:hover{color:var(--accent)}
.nameHead.active .nameHeadBottom{color:var(--accent)}
.openLink{font-size:10.5px;font-weight:700;color:var(--accent);text-decoration:none;white-space:nowrap}
.openLink:hover{text-decoration:underline}
.tblToolbar{display:flex;align-items:center;gap:7px;padding:9px 12px;background:#fafbfd;
  border-bottom:1px solid var(--line)}
.tblToolbar .tlbl{font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;
  letter-spacing:.04em;margin-right:2px}
.tblToolbar button{font-size:10.5px;padding:3px 8px}
.riskToggleControl{display:inline-flex;align-items:center;gap:4px;margin-left:3px;color:var(--muted);font-size:10.5px;white-space:nowrap;cursor:pointer}.riskToggleControl input{margin:0;accent-color:var(--accent)}
.tblToolbar .selCount{font-size:11px;color:var(--green);font-weight:600}
#restoreLegs{font-size:11px;padding:2px 9px;margin-left:6px;border-radius:5px}
.mini{display:flex;gap:5px;margin-top:8px;flex-wrap:wrap}
button{font:inherit;font-size:11.5px;padding:5px 10px;border:1px solid var(--line);background:#fff;
  border-radius:6px;cursor:pointer;color:#334;transition:border-color .15s,color .15s,background .15s,box-shadow .15s}
button:hover{border-color:var(--accent);color:var(--accent);box-shadow:0 1px 3px rgba(19,44,70,.12)}
button.on{background:var(--accent);border-color:var(--accent);color:#fff}
input[type=number]{font:inherit;width:74px;padding:6px 7px;border:1px solid var(--line);
  border-radius:6px;text-align:center}
input[type=number]:focus,input[type=date]:focus{outline:none;border-color:var(--accent)}
.dterow{display:flex;gap:8px;align-items:center}
.dterow span{color:var(--muted);font-size:12px}
.daterow{display:flex;gap:14px}
.datefield{display:flex;flex-direction:column;gap:4px}
.datefield span{font-size:11px;font-weight:700;color:#4f6b85;text-transform:uppercase;letter-spacing:.03em}
.datefield input[type=date]{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;
  color:var(--ink);width:128px;background:#fbfcfd}


.riskSection{margin-bottom:18px}
.riskSection .riskGrid{align-items:start}
.riskSection .riskScore,.riskSection .riskBox{grid-column:span 4}
.riskGrid{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:12px;align-items:stretch}
.riskScore{grid-column:span 3;min-width:0}
.riskBox{grid-column:span 4;min-width:0;overflow:hidden}
.riskBox:nth-child(4),.riskBox:nth-child(5){grid-column:span 6}
.riskScore,.riskBox{border:1px solid var(--line);border-radius:var(--radius);background:var(--card);box-shadow:var(--shadow);padding:12px}
.riskScore.good{background:var(--greenBg);border-color:#b8dccb}.riskScore.warn{background:#fff8df;border-color:#e6c878}.riskScore.danger{background:var(--redBg);border-color:#e2aaa4}
.riskLabel,.riskTitle{font-weight:800;font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin-bottom:7px}
.riskValue{font-size:25px;font-weight:800;color:var(--ink);margin-bottom:6px}.riskScore.good .riskValue{color:var(--green)}.riskScore.warn .riskValue{color:#9a6b00}.riskScore.danger .riskValue{color:var(--red)}
.riskNote{font-size:10.5px;color:var(--muted);line-height:1.4;margin-top:6px}
.riskTableWrap{width:100%;overflow-x:auto;overscroll-behavior-inline:contain}
.riskTable{width:100%;border-collapse:collapse;font-size:11px;table-layout:auto}
.riskTable th,.riskTable td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:normal;overflow-wrap:anywhere;line-height:1.35}
.riskTable th{font-size:10px;color:var(--muted);text-transform:uppercase;vertical-align:bottom}
.riskTable td.good{color:var(--green);font-weight:700}.riskTable td.warn{color:#9a6b00;font-weight:700}.riskTable td.danger{color:var(--red);font-weight:800}
.riskBox .riskTitle{line-height:1.35}
.riskFlagsHidden .riskFlagsCol{display:none!important}.basketRisk.riskHidden{display:none!important}
.basketRisk{margin:0 0 16px}.riskFlagList{display:flex;flex-wrap:wrap;gap:5px}.riskFlag{display:inline-block;border:1px solid #e6ca7f;background:#fff7df;color:#855b08;border-radius:12px;padding:3px 7px;font-size:10px;font-weight:700;line-height:1.3}.riskFlag.danger{border-color:#e2aaa4;background:#fff0ee;color:#a33227}.riskFlag.neutral{border-color:#c8d0db;background:#f0f2f5;color:#606b7a}.riskFlagsCell{min-width:180px}.riskFlagsCell .riskFlag{margin:1px 2px 1px 0}.riskSummaryGrid .riskScore,.riskSummaryGrid .riskBox{grid-column:span 3}
@media(max-width:1100px){.riskGrid{grid-template-columns:repeat(2,minmax(0,1fr))}.riskScore{grid-column:span 2}.riskBox,.riskBox:nth-child(4),.riskBox:nth-child(5){grid-column:span 1}.riskSection .riskScore,.riskSection .riskBox{grid-column:span 1}}
@media(max-width:680px){.riskGrid{grid-template-columns:minmax(0,1fr)}.riskScore,.riskBox,.riskBox:nth-child(4),.riskBox:nth-child(5){grid-column:1}.riskScore{min-height:100px}}
@media(max-width:1100px){.riskSummaryGrid .riskScore,.riskSummaryGrid .riskBox{grid-column:span 2}}@media(max-width:680px){.riskSummaryGrid .riskScore,.riskSummaryGrid .riskBox{grid-column:1}}
/* ---- KPI tiles ---- */
.detailPinArea{margin-bottom:18px}
.detailPinControl{display:flex;justify-content:flex-end;align-items:center;margin:0 0 6px}
.detailPinControl label{display:flex;align-items:center;gap:6px;padding:4px 9px;border:1px solid var(--line);
  border-radius:6px;background:var(--card);color:var(--muted);font-size:11px;cursor:pointer;user-select:none}
.detailPinControl input{accent-color:var(--accent);margin:0}
.detailPinArea.pinned{position:sticky;top:0;z-index:50;max-height:calc(100vh - 8px);overflow-y:auto;
  padding:7px;background:var(--bg);border:1px solid var(--line);border-radius:var(--radius);box-shadow:0 5px 18px rgba(16,24,40,.16)}
.tiles{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:0}
@media(max-width:1100px){.tiles{grid-template-columns:repeat(3,1fr)}}
@media(max-width:700px){.tiles{grid-template-columns:repeat(2,1fr)}}
.tile{height:108px;display:flex;flex-direction:column;border-radius:var(--radius);overflow:hidden;background:var(--card);border:1px solid var(--line);
  box-shadow:var(--shadow)}
.tile .h{background:var(--greenBg);color:#0d5c3a;font-weight:700;
  text-align:center;padding:8px 8px;font-size:11.5px;text-transform:uppercase;letter-spacing:.03em;
  border-bottom:1px solid var(--line)}
.tile .v{flex:1;text-align:center;padding:8px 6px;font-size:16px;line-height:1.3;font-weight:700;color:var(--green)}
.tile .v small{font-size:11px;font-weight:500;color:var(--muted)}
.sharePct{display:inline-block;margin-top:3px;font-size:10.5px;font-weight:700;color:inherit}
.tile.bad .h{background:var(--redBg);color:#7a281f}
.tile.bad .v{color:var(--red)}
.analysisControls{display:flex;flex-wrap:wrap;align-items:end;gap:9px;padding:12px}
.analysisControls label{display:flex;flex-direction:column;gap:4px;font-size:11px;color:var(--muted)}
.analysisControls input{width:105px;padding:6px;border:1px solid var(--line);border-radius:5px}
.analysisControls select,#ddBasis{padding:6px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink)}
#ddBasis{width:100%;font-size:11px}
.analysisResult{padding:0 12px 12px;font-size:12px;line-height:1.6}

/* ---- correlation alert ---- */
.corrAlert{display:flex;align-items:flex-start;gap:11px;padding:11px 14px;margin:0 0 16px;
  border:1px solid var(--line);border-radius:var(--radius);background:var(--card);box-shadow:var(--shadow)}
.corrAlert.high{border-color:#e2aaa4;background:var(--redBg)}
.corrAlert.warn{border-color:#e6c878;background:#fff8df}
.corrAlert.ok{border-color:#b8dccb;background:var(--greenBg)}
.corrAlert.warn .ctitle{color:#9a6b00}
.corrAlert .ico{font-size:18px;line-height:1.2;flex:none}
.corrAlert .ctitle{font-weight:800;font-size:12.5px;margin-bottom:2px}
.corrAlert .ctext{font-size:11.5px;color:var(--muted);line-height:1.45}
.corrAlert.high .ctitle{color:var(--red)}
.corrAlert.ok .ctitle{color:var(--green)}
.corrPairs{margin-top:5px;font-size:11.5px;color:var(--ink)}
.corrPair{display:inline-block;margin:3px 7px 0 0;padding:3px 7px;border-radius:999px;background:rgba(192,57,43,.10);
  border:1px solid rgba(192,57,43,.22);font-weight:700}

/* ---- section headers ---- */
.sec{border-radius:var(--radius);overflow:hidden;margin-bottom:16px;border:1px solid var(--line);
  background:var(--card);box-shadow:var(--shadow)}
.sec>.bar{display:flex;align-items:center;justify-content:center;position:relative;
  padding:12px;color:#fff;font-weight:700;font-size:13.5px;cursor:pointer;letter-spacing:.01em;
  background:linear-gradient(#1c3d5c,#132c46)}
.sec.pink>.bar{background:linear-gradient(#5c3350,#3d2138)}
.sec.purple>.bar{background:linear-gradient(#33355c,#232048)}
.sec>.bar .chev{position:absolute;right:14px;font-size:15px;transition:transform .15s;opacity:.85}
.sec.closed>.bar .chev{transform:rotate(180deg)}
.sec.closed>.body{display:none}
.sec>.body{padding:0;overflow-x:auto}
.wideTableScroll{width:100%;overflow-x:auto}
.tableSlider{display:flex;align-items:center;gap:10px;padding:7px 12px;background:#f7f9fc;border-top:1px solid var(--line);color:#53677a;font-size:11px}
.tableSlider input{flex:1;min-width:80px;cursor:pointer;accent-color:#1c3d5c}

/* ---- tables ---- */
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums;table-layout:auto}
th,td{padding:6px 7px;text-align:center;border:1px solid var(--line);white-space:nowrap;font-size:11.5px}
th{background:#f7f8fa;font-weight:700;color:#334;font-size:10.5px;line-height:1.25;
  white-space:normal;max-width:92px;vertical-align:bottom}
th.sortable{cursor:pointer;user-select:none}
th.sortable:hover{background:var(--accentSoft);color:var(--accent)}
th.sortable.active{background:#dbe6f2;color:var(--accent)}
.ratioPopup{position:fixed;z-index:1000;width:230px;padding:12px;background:#fff;border:1px solid var(--line);border-radius:9px;box-shadow:0 8px 28px #162c4650;color:#234}
.ratioPopup[hidden]{display:none}
.ratioPopup label{display:block;font-size:12px;margin:8px 0 3px}
.ratioPopup select,.ratioPopup input{box-sizing:border-box;width:100%;padding:6px;border:1px solid var(--line);border-radius:5px;background:#fff;color:#234}
.ratioPopup .mini{display:flex;gap:6px;margin-top:10px}
th .arrow{display:inline-block;margin-left:3px;font-size:9px;color:var(--accent)}
td.name{font-weight:700;background:#fafbfc;text-align:left}
td.pf{text-align:left;font-weight:600;white-space:normal;min-width:150px;font-size:11px;color:#333}
td.dd{white-space:normal;max-width:92px}
.pos{color:var(--green);font-weight:600}
.neg{color:var(--red);font-weight:600}
.maxDayPct{display:block;margin-top:2px;font-size:10px;font-weight:700;color:var(--muted)}
.loss3m-row{background:var(--redBg)!important}
.loss3m-row td.name{background:var(--redBg)!important;color:var(--red)}
.loss3m-name{color:var(--red)!important}
.loss3m-badge{display:inline-block;margin-left:7px;padding:2px 6px;border-radius:10px;
  background:var(--redBg);color:var(--red);font-size:9.5px;font-weight:700;
  border:1px solid #efc5c1;vertical-align:middle}
.loss3mLegend{display:flex;align-items:center;gap:8px;margin:7px 0 10px;
  font-size:11px;color:var(--muted)}
.loss3mLegend .loss3m-badge{margin-left:0}
td .d{display:block;font-size:10px;font-weight:400;color:var(--muted);margin-top:1px;white-space:normal}
td.dd .d{max-width:92px}

/* ---- tabs + charts ---- */
.tabs{display:flex;gap:2px;margin-bottom:0}
.tab{flex:1;text-align:center;padding:13px 8px;font-weight:600;font-size:13px;color:#c9d8e6;
  background:linear-gradient(#274864,#1a3348);cursor:pointer;border-radius:6px 6px 0 0}
.tab.on{background:linear-gradient(#132c46,#0d2035);color:#fff}
.panel{background:var(--card);border:1px solid var(--line);border-top:none;
  border-radius:0 0 var(--radius) var(--radius);padding:14px}
.chartwrap{position:relative}
.chartrow{display:flex;align-items:stretch}
.chartscroll{flex:1 1 auto;min-width:0;overflow-x:auto;overflow-y:hidden;border:1px solid var(--line);
  border-right:none;border-radius:6px 0 0 6px;cursor:grab}
.chartscroll.dragging{cursor:grabbing}
.chartaxis{flex:none;width:62px;border:1px solid var(--line);border-radius:0 6px 6px 0;background:#fbfcfd}
svg{display:block}
svg text{user-select:none}
.hint{color:var(--muted);font-size:11.5px;margin-top:8px}
.empty{padding:40px;text-align:center;color:var(--muted)}
.cm td{font-weight:600}
.cxtip{position:absolute;pointer-events:none;display:none;z-index:30;background:#fff;
  border:1px solid var(--accent);border-radius:6px;padding:7px 14px;box-shadow:0 4px 14px rgba(16,24,40,.18);
  font-size:13px;text-align:center;white-space:nowrap}
.cxtip .v{font-weight:700;font-size:15.5px;margin-bottom:2px}
.cxtip .v.pos{color:var(--green)}
.cxtip .v.neg{color:var(--red)}
.cxtip .d{color:var(--accent);font-size:11.5px}

.filters.five-cols{display:grid;grid-template-columns:minmax(210px,1.12fr) minmax(250px,1.45fr) minmax(260px,1.47fr) minmax(190px,.85fr) minmax(150px,.72fr);align-items:stretch;overflow:visible}
.filtercol{min-width:0;border-left:1px solid var(--line)}
.filtercol:first-child{border-left:none}
.filtercol>.fblock{padding:12px 12px;border-left:0;border-bottom:1px solid var(--line);min-width:0}
.filtercol>.fblock:last-child{border-bottom:0}
.filtercol .taglist{min-width:0}
.filtercol .dterow{flex-wrap:wrap}
.dte-presets{display:flex;flex-wrap:wrap;gap:4px;align-items:center}
.dte-presets #presets{display:flex;flex-wrap:wrap;gap:4px}
.weekday-picks{display:flex;flex-wrap:wrap;gap:4px}
.weekday-picks .weekday-btn{padding:4px 7px;min-width:34px;font-size:11px;border-radius:5px}
.weekday-picks .weekday-btn.on{background:#edf3fa;color:#385472;border-color:#b6c9dd;font-weight:600}
.weekday-picks .weekday-btn:not(.on){background:#fff;color:#8996a7;border-color:#e2e7ee}
.compact-range{display:flex;flex-wrap:wrap;align-items:center;gap:5px;margin-top:6px}
.compact-range input{min-width:0;width:52px;max-width:72px;flex:1 1 52px;padding:6px 8px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink);font:inherit}
.compact-range button{flex:0 0 auto;padding:5px 6px;font-size:10px}
.col-4 .compact-range{flex-wrap:nowrap;gap:4px}
.col-4 .compact-range input{padding:6px 5px;text-align:center;appearance:textfield;-moz-appearance:textfield}
.col-4 .compact-range input::-webkit-inner-spin-button,.col-4 .compact-range input::-webkit-outer-spin-button{-webkit-appearance:none;margin:0}
.col-5 .fblock{padding-left:8px;padding-right:9px}
.col-5 .dterow{justify-content:flex-start;flex-wrap:wrap;gap:5px}
.col-5 .dterow input{width:70px;min-width:58px;flex:0 1 70px}
.col-5 .flabel{text-align:left}
.decay-dropdown{position:relative;width:100%}
.decay-trigger{width:100%;text-align:left;display:flex;justify-content:space-between;align-items:center;padding:6px 9px}
.decay-menu{position:absolute;top:calc(100% + 3px);left:0;right:0;max-height:185px;overflow-y:auto;background:var(--card);border:1px solid var(--line);border-radius:6px;box-shadow:0 5px 16px rgba(0,0,0,.13);z-index:100}
.decay-menu[hidden]{display:none}
.decay-option{display:block;width:100%;text-align:left;border:0;border-radius:0;padding:5px 9px;background:var(--card);font-size:11px}
.decay-option:hover,.decay-option.active{background:var(--accentSoft)}
.marginPopoverWrap{position:relative}
#marginSettingsButton{font-size:10px;padding:5px 7px;white-space:nowrap}
#marginPopover{position:absolute;right:0;top:calc(100% + 6px);width:275px;z-index:200;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:10px;box-shadow:0 14px 35px #122e4550;padding:13px}
#marginPopover[hidden],#straddleTooltip[hidden]{display:none}
#marginPopover h3{margin:0 0 9px;font-size:13px}
#marginPopover label{display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:11px;margin:8px 0}
#marginPopover input{width:112px;padding:6px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink)}
.straddleAnalysisLayout{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(350px,.85fr);gap:14px;align-items:start;margin:10px 12px 14px}
.straddleGraphWrap{min-width:0;overflow-x:auto;border:1px solid var(--line);border-radius:9px;background:var(--card)}
.straddleGraphWrap svg{display:block}
.straddleGraphWrap .zoneBackground{fill:#f2f6f8;pointer-events:none}.straddleGraphWrap .zoneBackground.alt{fill:#eaf0f3}
#zoneCustomPanel{position:fixed;z-index:900;right:18px;bottom:18px;width:min(710px,calc(100vw - 36px));max-height:75vh;overflow:auto;background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:12px;box-shadow:0 18px 55px #17334b55;padding:16px}
#zoneCustomPanel[hidden]{display:none}.zoneCustomHead{display:flex;align-items:center;justify-content:space-between}.zoneCustomHead strong{font-size:16px}#zoneCustomTags{margin:8px 0;color:var(--muted);font-size:12px}#zoneCustomStats{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}#zoneCustomStats span{background:var(--accentSoft);padding:7px;border-radius:6px;font-size:11px}#zoneCustomStats b{font-size:13px}.zoneCustomCharts{display:grid;grid-template-columns:1fr 1fr;gap:10px}.zoneCustomCharts>div{min-width:0}.zoneCustomCharts svg{width:100%;height:140px}@media(max-width:650px){.zoneCustomCharts{grid-template-columns:1fr}}
.straddleGraphWrap .zoneDivider{stroke:#9eb4bf;stroke-width:1.5;stroke-dasharray:4 4;pointer-events:none}
#straddleRangeEditor{display:flex;align-items:center;flex-wrap:wrap;gap:7px;padding:7px 10px;background:var(--accentSoft);border:1px solid var(--line);border-radius:8px;font-size:11px}
#straddleRangeEditor[hidden]{display:none!important}#straddleRangeInputs{display:flex;gap:6px;flex-wrap:wrap}#straddleRangeInputs label{display:flex;flex-direction:row;align-items:center;gap:4px}#straddleRangeInputs input{width:65px}#straddleRangeError{color:#b1423c}
.straddleGraphWrap .zoneTagLabel{font-size:10px;font-weight:800;fill:#153d3b;letter-spacing:.15px;pointer-events:none}.straddleGraphWrap .zoneNameStrip{opacity:.94}
.straddleGraphWrap .pnlBar{transition:filter .15s,opacity .15s;cursor:default}
.analysisControls label[hidden]{display:none!important}
.straddleGraphWrap .pnlBar:hover{filter:none}.straddleGraphWrap [data-pick-tag]{cursor:pointer}.straddleGraphWrap .pnlBar:hover .zoneReturnTrack{stroke:#245b70;stroke-width:1.5}.analysisControls [hidden]{display:none!important}
.straddleMatrix{overflow:auto;max-height:430px;border:1px solid var(--line);border-radius:9px}
.matrixToolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:9px;background:var(--card);font-size:11px;position:sticky;top:0;z-index:4}
.matrixToolbar label{display:flex;align-items:center;gap:5px}.matrixToolbar select{max-width:105px;padding:4px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink)}
.straddleMatrix th button{border:0;background:transparent;color:inherit;font-weight:700;font-size:11px;white-space:nowrap;cursor:pointer;padding:2px}
.straddleMatrix th button:hover{color:#167c6d;text-decoration:underline}
.straddleMatrix table{border-collapse:collapse;width:100%;font-size:11px}
.straddleMatrix th,.straddleMatrix td{border:1px solid var(--line);padding:9px 8px;white-space:nowrap;text-align:right}
.straddleMatrix th:first-child,.straddleMatrix td:first-child{text-align:left;position:sticky;left:0;background:var(--card);z-index:1}
.straddleMatrix th{background:var(--accentSoft);position:sticky;top:0;z-index:2}
.straddleMatrix td small{display:block;color:var(--muted);margin-top:3px}
.straddleMatrix .positive{color:#08784d;font-weight:700}.straddleMatrix .negative{color:#be4745;font-weight:700}
#straddleTooltip{position:fixed;z-index:10000;pointer-events:none;min-width:220px;max-width:290px;background:#17344b;color:white;padding:12px 14px;border-radius:9px;box-shadow:0 12px 26px #102b4360;font-size:12px;line-height:1.6}
#straddleTooltip b{font-size:14px}#straddleTooltip .tipgrid{display:grid;grid-template-columns:1fr auto;column-gap:14px;margin-top:6px}#straddleTooltip .tipgrid span:nth-child(even){text-align:right;font-weight:700}
@media(max-width:1100px){.straddleAnalysisLayout{grid-template-columns:1fr}}
.source-status{font-size:10.5px;color:var(--muted);margin-top:6px;overflow-wrap:anywhere}
.col-4 .selector-row{display:flex;align-items:center;gap:7px;min-width:0}
.col-4 .selector-row .flabel{margin:0;white-space:nowrap}
.col-4 .selector-row select{width:110px;max-width:100%;min-width:0;padding:4px 6px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--ink);font:inherit;font-size:11px}
.col-4 .index-time-row{gap:5px}
.col-4 .index-time-row #instrumentSelect{flex:1 1 100px;width:auto}
.col-4 .index-time-row #straddleTime{flex:0 0 72px;width:72px;padding-left:4px;padding-right:2px}
.col-4 .selector-row input[type=file]{width:115px;max-width:100%;min-width:0;font:inherit;font-size:10px}
#correlationToggle,#allocationToggle{background:#d2f3df;border-color:#8ed2a7;color:#145b34;font-weight:700}
.actionButtons{display:flex;align-items:center;gap:8px}
#correlationToggle:hover,#correlationToggle[aria-expanded="true"],#allocationToggle:hover,#allocationToggle[aria-expanded="true"]{background:#bfeccd;border-color:#72c392}
@media(max-width:1100px){.filters.five-cols{grid-template-columns:repeat(3,minmax(0,1fr))}.filtercol:nth-child(4){border-left:0}}
@media(max-width:680px){.filters.five-cols{grid-template-columns:1fr}.filtercol{border-left:0;border-bottom:1px solid var(--line)}}
</style></head><body><div class="wrap">

<div class="filters five-cols">
  <div class="filtercol col-1">
  <div class="fblock">
    <div class="flabel">Strategy tags &mdash; pick one or many</div>
    <input type="text" id="tagSearch" class="tagSearch" placeholder="Search tags&hellip;">
    <div class="mini"><label for="trendFilter">Type</label><select id="trendFilter"><option value="all">All types</option><option value="trend">Trend</option><option value="nontrend">Non-trend</option></select></div>
    <div class="taglist" id="taglist"></div>
    <div class="mini"><button id="selAll">all</button><button id="selNone">none</button></div>
    <div class="mini"><input id="minTagCagr" type="number" step="0.1" value="20" aria-label="Minimum strategy CAGR percentage" style="width:70px" title="Minimum strategy CAGR percentage"><span>% CAGR</span><button id="removeBelowCagr" type="button">Remove tags below</button></div>
    <div id="cagrRemoveStatus" class="source-status" role="status"></div>
  </div>
  </div>
  <div class="filtercol col-2">
  <div class="fblock">
    <div class="flabel">Days to expiry (DTE)</div>
    <div class="dterow">
      <span>min</span><input type="number" id="dmin" min="0" max="400">
      <span>max</span><input type="number" id="dmax" min="0" max="400">
    </div>
    <div class="mini dte-presets"><span id="presets"></span><button id="dreset">full range</button></div>
    <div class="flabel" style="margin:12px 0 6px">Trading weekdays</div>
    <div class="weekday-picks" id="weekdayPicks" aria-label="Filter by weekdays">
      <button type="button" class="weekday-btn on" data-day="1" aria-pressed="true">Mon</button>
      <button type="button" class="weekday-btn on" data-day="2" aria-pressed="true">Tue</button>
      <button type="button" class="weekday-btn on" data-day="3" aria-pressed="true">Wed</button>
      <button type="button" class="weekday-btn on" data-day="4" aria-pressed="true">Thu</button>
      <button type="button" class="weekday-btn on" data-day="5" aria-pressed="true">Fri</button>
      <button type="button" class="weekday-btn on" data-day="6" aria-pressed="true">Sat</button>
      <button type="button" class="weekday-btn on" data-day="0" aria-pressed="true">Sun</button>
    </div>
    <div class="mini"><button id="weekdayAll" type="button">all days</button><button id="weekdayNone" type="button">clear</button></div>
    <div class="mini"><button id="monthlyExpiryToggle" type="button" aria-pressed="false">Monthly expiries only</button></div>
    <div id="monthlyExpiryStatus" class="source-status"></div>
    <div class="mini"><button id="removeLoss3m" type="button" title="Remove active portfolios whose filtered P&L is negative over the last 3 months">Remove 3M loss portfolios</button><button id="removeDates" type="button">Remove Dates</button></div>
    <div class="mini"><button id="excludeCas" type="button" aria-pressed="false">Exclude CAS: 1 Aug–6 Dec 2026</button><button id="excludePreBudget" type="button" aria-pressed="false">Exclude Pre-budget: 14–31 Jan (all years)</button></div>
    <div class="mini"><button id="removeTopProfit" type="button">Exclude top 5 profit days</button><button id="removeTopLoss" type="button">Exclude top 5 loss days</button></div>
  </div>
  </div>
  <div class="filtercol col-3">
  <div class="fblock">
    <div class="flabel">Date Range</div>
    <div class="daterow">
      <label class="datefield"><span>Start Date</span><input type="date" id="dateStart"></label>
      <label class="datefield"><span>End Date</span><input type="date" id="dateEnd"></label>
    </div>
    <div class="mini" id="datePresets"></div>
    <div class="mini"><button id="fullHistoryDd" type="button" aria-pressed="false">Keep full-history Max DD</button></div>
    <div id="fullHistoryDdStatus" class="source-status"></div>

  </div>
  <div class="fblock">
    <div class="flabel">Selection</div>
    <div id="selinfo" style="font-size:12.5px;color:#456;line-height:1.7"></div>
    <div class="historyBar">
      <button id="undoBtn" type="button" disabled title="Undo last portfolio/strategy action">&#8630; Undo</button>
      <button id="redoBtn" type="button" disabled title="Redo last undone action">&#8631; Redo</button>
      <span id="historyInfo">0 back / 0 forward</span>
    </div>
  </div>
  </div>
  <div class="filtercol col-4">
  <div class="fblock" id="straddlePriceBlock">
    <div class="selector-row index-time-row"><label class="flabel" for="instrumentSelect">INDEX</label>
    <select id="instrumentSelect" aria-label="INDEX"><option value="NIFTY">NIFTY</option><option value="SENSEX">SENSEX</option><option value="MCX CRUDE">MCX CRUDE</option><option value="NATURAL GAS">NATURAL GAS</option></select>
    <select id="straddleTime" aria-label="Straddle time" title="Straddle time"><option value="09:16">09:16</option><option value="10:00">10:00</option><option value="13:30">13:30</option></select></div>
    <div class="flabel">Straddle Data</div>
    <div class="compact-range">
      <input type="number" id="smin" min="0" step="0.1" placeholder="min" aria-label="Straddle minimum">
      <input type="number" id="smax" min="0" step="0.1" placeholder="max" aria-label="Straddle maximum">
      <button id="sreset" type="button">full range</button>
    </div>
    <span id="straddleFileName" hidden>__STRADDLE_SOURCE_STATUS__</span>
    <div id="straddleStatus" class="source-status" role="status"></div>
    <input type="file" id="straddleFiles" webkitdirectory directory multiple accept=".csv" hidden>
  </div>
  <div class="fblock" id="vixBlock">
    <div class="selector-row"><label class="flabel" for="vixFile">VIX / CVIX</label>
    <input type="file" id="vixFile" accept=".xlsx,.xls,.csv"></div>
    <div class="source-status" id="vixFileName">Not selected</div>
    <span id="vixStatus" hidden></span>
    <div class="compact-range">
      <input type="number" id="vmin" min="0" step="0.01" placeholder="min" aria-label="VIX minimum">
      <input type="number" id="vmax" min="0" step="0.01" placeholder="max" aria-label="VIX maximum">
      <button id="vreset" type="button">full range</button>
    </div>
    <div class="mini" id="vixPresets"></div>
  </div>
  <div class="fblock" id="decayBlock" style="display:none">
    <div class="flabel" id="decayLabel">Straddle Decay (09:16&rarr;15:30)</div>
    <div class="decay-dropdown" id="decayDropdown"><button id="decayTrigger" class="decay-trigger" type="button" aria-expanded="false">None <span>▾</span></button><div id="decayMenu" class="decay-menu" hidden></div></div>
    <div id="decayStatus" class="source-status" role="status"></div>
  </div>
  </div>
  <div class="filtercol col-5">
  <div class="fblock">
    <div class="flabel">Slippage</div>
    <div class="dterow"><span>% of turnover</span><input type="number" id="slippage" min="0" step="0.01" value="0"></div>
  </div>
  <div class="fblock">
    <div class="flabel">Brokerage</div>
    <div class="dterow"><span>₹ / crore</span><input type="number" id="brokerage" min="0" step="100" value="0"></div>
  </div>
  <div class="fblock">
    <div class="flabel">Margin / Amount per portfolio</div>
    <div class="dterow marginPopoverWrap"><span>₹</span><input type="number" id="marginAmount" min="0" step="1000" placeholder="Enter margin"><button id="marginSettingsButton" type="button" aria-expanded="false" aria-controls="marginPopover">Set margin</button>
    <div id="marginPopover" hidden><h3>Margin per portfolio</h3><div class="source-status">Defaults are editable. Values are saved in this browser.</div>
      <label>NIFTY ₹<input type="number" min="1" step="1000" data-margin-index="NIFTY"></label>
      <label>SENSEX ₹<input type="number" min="1" step="1000" data-margin-index="SENSEX"></label>
      <label>MCX CRUDE ₹<input type="number" min="1" step="1000" data-margin-index="MCX CRUDE"></label>
      <label>NATURAL GAS ₹<input type="number" min="1" step="1000" data-margin-index="NATURAL GAS"></label>
    </div></div>
  </div>
  <div class="fblock">
    <label class="flabel" for="ddBasis">Max DD basis</label>
    <select id="ddBasis" aria-label="Max drawdown basis"><option value="close">Daily close P&amp;L</option><option value="intraday">Intraday low bound</option></select>
    <div class="source-status">Full basket: reported day low. Filtered basket: bound from portfolio lows.</div>
  </div>
  <div class="fblock actionButtons"><button id="correlationToggle" type="button" aria-expanded="false" aria-controls="correlationSection">Correlation</button><button id="allocationToggle" type="button" aria-expanded="false" aria-controls="allocationSection">Allocation</button><button id="straddleAnalysisToggle" type="button" aria-expanded="false" aria-controls="straddleAnalysisSection">Straddle Analysis</button></div>
  </div>
</div>

<div class="sec riskSection" id="straddleAnalysisSection" hidden><div class="bar"><span>Straddle-wise P&amp;L</span></div><div class="body">
  <div class="analysisControls"><label>Index<select id="analysisIndex"></select></label><label>Straddle time<select id="analysisStraddleTime"></select></label><label>View<select id="analysisStraddleTag"></select></label><label>Chart type<select id="straddleChartType"><option value="zones">Zone strips</option><option value="bar">Bar chart</option><option value="waterfall">Waterfall</option><option value="histogram">Histogram</option><option value="stacked">Stacked bar</option><option value="pareto">Pareto</option></select></label><label id="zoneSortLabel" hidden>Sort tags in each zone<select id="zoneTagSort"><option value="return">Return % · high to low</option><option value="pnl">P&amp;L · high to low</option><option value="dd">Drawdown · low to high</option><option value="wins">Winning days · high to low</option><option value="name">Tag name · A to Z</option></select></label><label>P&amp;L measure<select id="analysisPnlMeasure"><option value="total">Total P&amp;L</option><option value="average">Average daily P&amp;L</option></select></label><button id="straddleZoomOut" type="button" aria-label="Zoom out">−</button><button id="straddleZoomIn" type="button" aria-label="Zoom in">+</button><button id="straddleZoomReset" type="button">Reset zoom</button><button id="openBasketResearch" type="button">Build baskets ↗</button></div>
  <div id="straddleAnalysisSummary" class="source-status"></div><div id="straddleChartMeaning" class="source-status"></div><div class="analysisControls"><button id="editStraddleRanges" type="button" aria-expanded="false">Edit ranges</button><div id="straddleRangeEditor" hidden><span id="straddleRangeCaption"></span><div id="straddleRangeInputs"></div><button id="saveStraddleRanges" type="button">Apply ranges</button><button id="resetStraddleRanges" type="button">Reset defaults</button><span id="straddleRangeError" role="status"></span></div></div><div id="zoneScaleNote" class="source-status" hidden></div>
  <div class="straddleAnalysisLayout"><div class="straddleGraphWrap"><div id="straddlePnlGraph"></div></div><div class="straddleMatrix"><div class="matrixToolbar"><strong>Strategy × straddle range</strong><label>Sort values <select id="matrixSortMetric"><option value="total">P&amp;L ₹</option><option value="return">Return %</option></select></label></div><table id="straddleMatrixTable"></table></div></div><div id="straddleTooltip" hidden></div><div id="zoneCustomPanel" hidden><div class="zoneCustomHead"><strong>Selected strategy basket</strong><button id="zoneCustomClose" type="button">Close</button></div><div id="zoneCustomTags"></div><div id="zoneCustomStats"></div><div class="zoneCustomCharts"><div><strong>Equity curve</strong><div id="zoneCustomEquity"></div></div><div><strong>Daily intraday bounds</strong><div id="zoneCustomLow"></div></div></div><button id="zoneCustomBuild" type="button">Build custom basket ↗</button><div class="source-status">Candle wicks use summed portfolio highs and lows; timestamps may differ.</div></div>
  
</div></div>
<div id="correlationSection" hidden>
<div id="corrAlert" class="corrAlert ok"></div>
<div id="loss3mLegend" class="loss3mLegend">
  <span class="loss3m-badge">3M LOSS</span>
  <span>Red highlight means net P&amp;L is negative over the last 3 months of the selected date range.</span>
</div>
<div class="sec riskSection"><div class="bar"><span>Risk &amp; Diversification</span><span class="chev">↕</span></div><div class="body" id="riskPanel"></div></div>
</div>

<div class="detailPinArea" id="detailPinArea">
  <div class="detailPinControl"><label><input type="checkbox" id="pinDetails"> Keep details visible while scrolling</label></div>
  <div class="tiles" id="tiles"></div>
</div>
<div class="sec riskSection" id="allocationSection" hidden><div class="bar"><span>Allocation</span><span class="chev">↕</span></div><div class="body">
  <div class="riskGrid allocationGrid" id="trendAllocation"></div>
  <div class="sec" id="secMaxLoss"><div class="bar" data-t="secMaxLoss"><span>Basket Daily Max Loss Calculator</span><span class="chev">&#9662;</span></div>
  <div class="body"><div class="analysisControls"><label>Historical coverage<select id="maxLossCoverage"><option value="0.90">90%</option><option value="0.95" selected>95%</option><option value="0.99">99%</option></select></label>
    <button id="calculateMaxLoss" type="button">Suggest max loss</button>
    <label for="maxLossLimit">Editable max-loss limit (₹)<input id="maxLossLimit" type="number" min="1" step="100" placeholder="Calculate suggestion"></label>
    <button id="analyzeMaxLoss" type="button">Analyze this limit</button></div>
    <div class="source-status" id="maxLossSuggested">Suggested limit appears after you calculate it; edit the amount to compare a different stop.</div>
    <div class="analysisResult" id="maxLossResult">Select the basket, date range and cost filters, then calculate. The calculator compares days that touched the threshold with those same days’ recorded closing P&amp;L. A close is historical context, not a simulated fill.</div></div></div>
  <div class="sec" id="secMaxProfit"><div class="bar" data-t="secMaxProfit"><span>Basket Daily Max Profit Calculator</span><span class="chev">&#9662;</span></div>
  <div class="body"><div class="analysisControls"><label>Target hit coverage<select id="maxProfitCoverage"><option value="0.90">90%</option><option value="0.95" selected>95%</option><option value="0.99">99%</option></select></label>
    <button id="calculateMaxProfit" type="button">Suggest max profit</button>
    <label for="maxProfitTarget">Editable profit target (₹)<input id="maxProfitTarget" type="number" min="1" step="100" placeholder="Calculate suggestion"></label>
    <button id="analyzeMaxProfit" type="button">Analyze this target</button></div>
    <div class="source-status" id="maxProfitSuggested">Suggested target appears after calculation; it is set to the selected share of days reaching the intraday high.</div>
    <div class="analysisResult" id="maxProfitResult">Select the basket, date range and cost filters, then calculate. The calculator compares days that reached the target with those same days’ recorded closing P&amp;L. A close is historical context, not a simulated fill.</div></div></div>
<div class="sec" id="secMonte"><div class="bar" data-t="secMonte"><span>Monte Carlo Analysis</span><span class="chev">&#9662;</span></div>
  <div class="body"><div class="analysisControls"><button id="runMonte" type="button">Run 1,000 simulations</button></div>
  <div class="analysisResult" id="monteResult">Select one strategy tag to assess that strategy, or keep several tags to assess their combined portfolio. Enter Margin / Amount per portfolio, then run the analysis. It shows resampled P&amp;L risk and a chronological 70/30 holdout check for possible curve fitting.</div></div></div>
</div></div>
<div class="sec basketRisk riskHidden" id="basketRiskSection"><div class="bar"><span>Basket Risk Flags</span><span class="chev">↕</span></div><div class="body" id="basketRiskSummary"></div></div>
<div class="sec" id="secPf"><div class="bar" data-t="secPf">
  <span id="pfTitle">Portfolio Wise Breakup</span><span class="chev">&#9662;</span></div>
  <div class="body">
    <div class="tblToolbar">
      <span class="tlbl">Rows</span>
      <button type="button" data-scope="pf" data-act="all">select all</button>
      <button type="button" data-scope="pf" data-act="none">select none</button>
      <button type="button" data-scope="pf" data-act="toggle" id="pfToggleBtn">selected only</button>
      <label class="riskToggleControl"><input type="checkbox" id="mergeRex"> merge _REX with original</label>
      <label class="riskToggleControl">Strategy tag <select id="pfTagFilter"><option value="">All tags</option></select></label>
      <span class="selCount" id="pfSelCount"></span>
    </div>
    <div class="wideTableScroll" id="pfScroll"><table id="pfTable"></table></div>
    <label class="tableSlider">Scroll columns <input type="range" id="pfSlider" min="0" max="0" value="0" aria-label="Scroll portfolio columns left and right"><span id="pfSliderPosition">Left</span></label>
  </div></div>

<div class="sec pink" id="secSt"><div class="bar" data-t="secSt">
  <span id="stTitle">Strategy Wise Breakup</span><span class="chev">&#9662;</span></div>
  <div class="body">
    <div class="tblToolbar">
      <span class="tlbl">Rows</span>
      <button type="button" data-scope="st" data-act="all">select all</button>
      <button type="button" data-scope="st" data-act="none">select none</button>
      <button type="button" data-scope="st" data-act="toggle" id="stToggleBtn">selected only</button>
      <label class="riskToggleControl"><input type="checkbox" id="showRiskFlags"> show risk flags</label>
      <span class="selCount" id="stSelCount"></span>
    </div>
    <div class="wideTableScroll" id="stScroll"><table id="stTable"></table></div>
    <label class="tableSlider">Scroll columns <input type="range" id="stSlider" min="0" max="0" value="0" aria-label="Scroll strategy columns left and right"><span id="stSliderPosition">Left</span></label>
  </div></div>

<div class="tabs" id="tabs"></div>
<div class="panel" id="panel"></div>

<div class="sec purple" id="secMonthly"><div class="bar" data-t="secMonthly">
  <span>Monthly Breakup</span><span class="chev">&#9662;</span></div>
  <div class="body"><div class="wideTableScroll" id="monthlyScroll"><table id="monthlyTable"></table></div>
  <label class="tableSlider">Scroll columns <input type="range" id="monthlySlider" min="0" max="0" value="0" aria-label="Scroll monthly columns left and right"><span id="monthlySliderPosition">Left</span></label></div></div>
</div>
<script>
const D = __DATA__;
function bindTableSlider(prefix){
  const box=document.getElementById(prefix+"Scroll"),slider=document.getElementById(prefix+"Slider"),position=document.getElementById(prefix+"SliderPosition");
  if(!box||!slider||!position)return;
  const update=()=>{const max=Math.max(0,box.scrollWidth-box.clientWidth);slider.max=String(max);slider.value=String(Math.min(max,box.scrollLeft));slider.disabled=max===0;position.textContent=max===0?"All columns visible":box.scrollLeft<=1?"Left":box.scrollLeft>=max-1?"Right":`${Math.round(box.scrollLeft/max*100)}%`;};
  slider.addEventListener("input",()=>{box.scrollLeft=Number(slider.value);update();});
  box.addEventListener("scroll",update,{passive:true});
  new MutationObserver(()=>requestAnimationFrame(update)).observe(box.querySelector("table"),{childList:true,subtree:true});
  if(window.ResizeObserver)new ResizeObserver(update).observe(box);
  window.addEventListener("resize",update);
  requestAnimationFrame(update);
}
for(const prefix of ["pf","st","monthly"])bindTableSlider(prefix);
const TAGS = Object.keys(D.tags);
const picked = new Set(TAGS);
/* Manual classifications are shared across report files in this browser origin,
   keyed by normalized strategy tag rather than the individual report name. */
const TAG_TYPE_KEY="mtquant-tag-types-global-v1";
const LEGACY_TAG_TYPE_KEY="mtquant-tag-types-v2:"+D.source;
let manualTagTypes={},tagRules={trend:["buy","7x","18trend","60t"],nontrend:[]};
try{manualTagTypes=JSON.parse(localStorage.getItem(TAG_TYPE_KEY)||"{}")}catch{manualTagTypes={}}
/* Keep any existing per-report overrides when first moving to shared storage. */
try{const old=JSON.parse(localStorage.getItem(LEGACY_TAG_TYPE_KEY)||"{}");for(const [t,v] of Object.entries(old)){const k=String(t).trim().toLowerCase();if(!Object.prototype.hasOwnProperty.call(manualTagTypes,k)&&["trend","nontrend"].includes(v))manualTagTypes[k]=v}}catch{}
const normalizedTag=t=>String(t).trim().toLowerCase();
const manualTagType=t=>manualTagTypes[normalizedTag(t)];
function saveTagTypes(){try{localStorage.setItem(TAG_TYPE_KEY,JSON.stringify(manualTagTypes))}catch{}}
function tagType(t){
  if(["trend","nontrend"].includes(manualTagType(t)))return manualTagType(t);
  return D.tagSlTypes?.[normalizedTag(t)]?.type||"unclassified";
}
/* ORIGINAL REMOVE STATE — do not merge this with the new Unselect feature.
   legOff is the pre-existing portfolio remove/tag-list checkbox state.
   Strategy Remove continues to use picked.delete(tag), exactly as before. */
const legOff = new Set();

/* NEW UNSELECT STATE — separate and reversible, rows stay visible with a red strike-through. */
const pfUnsel = new Set();
const tagUnsel = new Set();
let pfRows = []; // the rendered portfolio groups are also needed by checkbox handlers
const expanded = new Set();   // tags whose portfolio list is currently open — starts empty (hidden)
/* scratch "select" checkboxes on each breakup table — separate from legOff/picked;
   used only to isolate/compare a handful of rows via the "selected only" toggle */
const pfRowSel = new Set(), stRowSel = new Set();
let pfShowSelOnly = false, stShowSelOnly = false;

/* ---------- 5-step undo / redo ----------
   History stores only portfolio/strategy composition + row-selection state.
   DTE, dates, costs, VIX, straddle, searches, sorting and all other filters are
   intentionally NOT stored, so Undo/Redo never forces the user to rebuild filters. */
const HISTORY_LIMIT = 5;
const undoStack = [], redoStack = [];

function compositionSnapshot(){
  return {
    picked:[...picked],
    legOff:[...legOff],
    pfUnsel:[...pfUnsel],
    tagUnsel:[...tagUnsel],
    pfRowSel:[...pfRowSel],
    stRowSel:[...stRowSel]
  };
}
function sameSnapshot(a,b){ return JSON.stringify(a)===JSON.stringify(b); }
function restoreComposition(s){
  picked.clear(); s.picked.forEach(x=>picked.add(x));
  legOff.clear(); s.legOff.forEach(x=>legOff.add(x));
  pfUnsel.clear(); s.pfUnsel.forEach(x=>pfUnsel.add(x));
  tagUnsel.clear(); s.tagUnsel.forEach(x=>tagUnsel.add(x));
  pfRowSel.clear(); s.pfRowSel.forEach(x=>pfRowSel.add(x));
  stRowSel.clear(); s.stRowSel.forEach(x=>stRowSel.add(x));
}
function pushUndo(before){
  const now=compositionSnapshot();
  if(sameSnapshot(before,now)) return;
  undoStack.push(before);
  if(undoStack.length>HISTORY_LIMIT) undoStack.shift();
  redoStack.length=0;
  updateHistoryButtons();
}
function runHistoryAction(fn){
  const before=compositionSnapshot();
  fn();
  pushUndo(before);
}
function updateHistoryButtons(){
  const u=document.getElementById("undoBtn"), r=document.getElementById("redoBtn"),
        info=document.getElementById("historyInfo");
  if(u) u.disabled=undoStack.length===0;
  if(r) r.disabled=redoStack.length===0;
  if(info) info.textContent=`${undoStack.length} back / ${redoStack.length} forward`;
}
function undoAction(){
  if(!undoStack.length) return;
  const current=compositionSnapshot(), prev=undoStack.pop();
  redoStack.push(current);
  if(redoStack.length>HISTORY_LIMIT) redoStack.shift();
  restoreComposition(prev);
  renderTaglist(); render(); updateHistoryButtons();
}
function redoAction(){
  if(!redoStack.length) return;
  const current=compositionSnapshot(), next=redoStack.pop();
  undoStack.push(current);
  if(undoStack.length>HISTORY_LIMIT) undoStack.shift();
  restoreComposition(next);
  renderTaglist(); render(); updateHistoryButtons();
}
let dmin = D.dteMin, dmax = D.dteMax, tab = 0;
let mergeRexPortfolios=false;
let pfTagFilter="";
let monthlyExpiryOnly=false;
let excludeCas=false,excludePreBudget=false;
let dateStartIdx = 0, dateEndIdx = D.dates.length-1;   // inclusive date-index window
const selectedWeekdays = new Set([0,1,2,3,4,5,6]);
const dateWeekdays = D.dates.map(d => new Date(d+"T12:00:00").getDay());
function weekdayPass(i){
  const d=D.dates[i],md=d.slice(5);
  return selectedWeekdays.has(dateWeekdays[i]) && !removedDates.has(d)
    && !(excludeCas&&d>="2026-08-01"&&d<="2026-12-06")
    && !(excludePreBudget&&md>="01-14"&&md<="01-31")
    && (!monthlyExpiryOnly || isMonthlyExpiryDate(i));
}
let slippage = 0;              // percentage of complete entry+exit turnover
let brokeragePerCr = 0;    // INR per INR 1 crore of turnover
let marginAmount = 0;           // user-entered margin / amount used for Return % and DD %
let drawdownMode = "close";      // optional conservative intraday-low bound
let fullHistoryDd=false;
let maxLossSignature = null;     // invalidates a calculated threshold after basket/filter changes
let vixMin = null, vixMax = null; // optional numeric VIX/CVIX range
let straddleMin = null, straddleMax = null; // optional intraday STRADDLE price range
let straddleTime = "09:16";
const removedDates = new Set(["2026-02-03", "2025-04-09", "2026-08-11"].filter(d=>D.dates.includes(d)));
const topDayExclusions={profit:new Set(),loss:new Set()};
let decayBucket = null;        // optional {label,lo,hi} straddle-decay bucket, or null = no filter

const f2 = v => v==null||isNaN(v) ? "-" : v.toFixed(2);
const sgn = v => v>0 ? "pos" : v<0 ? "neg" : "";
const MON=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
function dstr(i){ if(i==null) return ""; const p=D.dates[i].split("-");
  return p[2]+"-"+MON[+p[1]-1]+"-"+p[0]; }

/* ---------- selection ---------- */
const legsOf = t => D.tags[t];
/* ORIGINAL Remove and NEW Unselect are independent.
   - legOff = original portfolio Remove / tag-list leg checkbox behaviour.
   - pfUnsel = new Portfolio Unselect.
   - tagUnsel = new Strategy Unselect. */
const activeLegsRawOf = t => legsOf(t).filter(L => !legOff.has(L) && !pfUnsel.has(L));
const activeLegsOf = t => tagUnsel.has(t) ? [] : activeLegsRawOf(t);
/* always iterate TAGS, not the Set — a Set reorders when an item is removed and re-added */
const sel = () => TAGS.filter(t => picked.has(t));
/* every tag mapped back to its leg for portfolio and strategy relationships */
const legTag = {}; TAGS.forEach(t=>legsOf(t).forEach(L=>{ legTag[L]=t; }));
/* the "selected only" toolbar toggle on each breakup table is a real filter,
   not just a display filter — it narrows tags (stShowSelOnly + stRowSel) and/or
   legs within each tag (pfShowSelOnly + pfRowSel), and both tables plus every
   tile/chart/monthly-breakup number are built from these same two functions,
   so "selected only" affects the whole dashboard consistently everywhere. */
/* Ratio and name filters apply to the same portfolio/strategy set used by every
   dashboard calculation. Sort order remains display-only. */
const portfolioRatioPass = L => !ratioFilters.pf.sharpe&&!ratioFilters.pf.sortino ||
  ratioPass({s:stats(series([L]))},ratioFilters.pf);
const displayLegsOfTag = t => {
  const legs = activeLegsRawOf(t).filter(L=>pfNameMatches(L)&&portfolioRatioPass(L));
  return pfShowSelOnly ? legs.filter(L=>pfRowSel.has(L)) : legs;
};
const strategyRatioPass = t => !ratioFilters.st.sharpe&&!ratioFilters.st.sortino ||
  ratioPass({s:stats(series(displayLegsOfTag(t)))},ratioFilters.st);
const displayTags = () => (stShowSelOnly ? sel().filter(t=>stRowSel.has(t)) : sel())
  .filter(t=>stNameMatches(t)&&strategyRatioPass(t));
const selectedTypeFilter=()=>document.getElementById("trendFilter")?.value||"all";
const effectiveTags = () => displayTags().filter(t=>!tagUnsel.has(t)&&
  (selectedTypeFilter()==="all"||tagType(t)===selectedTypeFilter()));
const effectiveLegsOfTag = t => tagUnsel.has(t) ? [] : displayLegsOfTag(t);
const pickedLegs = () => effectiveTags().flatMap(effectiveLegsOfTag);
const legsForTag = t => effectiveLegsOfTag(t);
/* The combined dashboard uses this exact calculation-aware portfolio selection
   when preparing its explicit mtQuant deletion preview. */
window.mtquantFinishSelection=()=>({
  ids:[...new Set(pickedLegs().filter(L=>!pfTagFilter||legsOf(pfTagFilter).includes(L)))],
  portfolioTagFilter:pfTagFilter,
  source:D.source
});
/* a leg's own DTE on date i — instruments in one report can run different expiry
   cycles (crude at 15 DTE while natural gas is at 21 on the same date), so DTE is
   per leg-day, never per date */
const dteOf = (L,i) => D.dteProf[D.legProf[L]][i];
/* ---------- VIX / CVIX filter ---------- */
function vixPass(i){
  if(!D.vix) return true;
  if(vixMin==null && vixMax==null) return true;
  const v=Number(D.vix[D.dates[i]]);
  if(!isFinite(v)) return false;
  if(vixMin!=null && v<vixMin) return false;
  if(vixMax!=null && v>vixMax) return false;
  return true;
}

const monthlyExpiryCache=new Map();
function isMonthlyExpiryDate(i){
  const cacheKey=instrumentSelect.value+":"+i;
  if(monthlyExpiryCache.has(cacheKey))return monthlyExpiryCache.get(cacheKey);
  const [year,month,day]=D.dates[i].split("-").map(Number);
  const instrument=instrumentSelect.value;
  const weekday=instrument==="NIFTY"?(D.dates[i]<"2025-09-01"?4:2):instrument==="SENSEX"?(D.dates[i]<"2025-09-01"?2:4):null;
  if(weekday==null){monthlyExpiryCache.set(cacheKey,false);return false;}
  const date=new Date(Date.UTC(year,month-1,day));
  const last=new Date(Date.UTC(year,month,0));
  let lastWeekday=last.getUTCDate()-((last.getUTCDay()-weekday+7)%7);
  // Exchange holiday shifts expiry to an earlier trading day. Use an earlier
  // report date only when it actually contains an expiry (DTE 0) observation.
  while(lastWeekday>0){
    const key=`${year}-${String(month).padStart(2,"0")}-${String(lastWeekday).padStart(2,"0")}`;
    const idx=D.dates.indexOf(key);
    if(idx>=0){
      const hasExpiry=Object.keys(D.tags).some(t=>D.tags[t].some(L=>D.series[L]?.[idx]!=null&&dteOf(L,idx)===0));
      if(hasExpiry){const result=i===idx;monthlyExpiryCache.set(cacheKey,result);return result;}
    }
    lastWeekday-=7;
  }
  monthlyExpiryCache.set(cacheKey,false);return false;
}
const expiryToggle=document.getElementById("monthlyExpiryToggle");
expiryToggle.onclick=()=>{monthlyExpiryOnly=!monthlyExpiryOnly;expiryToggle.setAttribute("aria-pressed",String(monthlyExpiryOnly));expiryToggle.textContent=monthlyExpiryOnly?"Show all expiry dates":"Monthly expiries only";document.getElementById("monthlyExpiryStatus").textContent=monthlyExpiryOnly?`${D.dates.filter((_,i)=>isMonthlyExpiryDate(i)).length} monthly expiry dates for ${instrumentSelect.value}`:"";render();};

/* ---------- straddle-price range filter ---------- */
function straddlePricePass(i, dte){
  if(!D.straddlePriceProfile || (straddleMin==null && straddleMax==null)) return true;
  const range=straddlePriceRange(i,dte);
  if(!range) return false;
  const lo = straddleMin==null ? -Infinity : straddleMin;
  const hi = straddleMax==null ? Infinity : straddleMax;
  // The requested price interval must overlap the actually observed interval.
  return Number(range[1]) >= lo && Number(range[0]) <= hi;
}
function straddlePriceRange(i,dte){
  const day=D.straddlePriceProfile?.[D.dates[i]];
  if(!day)return null;
  const exact=day[String(Math.trunc(dte))]?.[straddleTime];
  if(exact)return exact;
  const keys=Object.keys(day);
  return keys.length===1?day[keys[0]]?.[straddleTime]||null:null;
}

/* ---------- straddle-decay filter ---------- */
function decayPass(i){
  if(!D.straddleDecay || !decayBucket) return true;
  const v=Number(D.straddleDecay[D.dates[i]]);
  if(!isFinite(v)) return false;
  return v>=decayBucket.lo && v<=decayBucket.hi;
}

/* daily totals for a set of legs, keeping only leg-days whose own DTE is in range,
   whose date falls inside the Start Date / End Date window, and whose VIX and
   straddle-decay bucket match the optional filters. */
function canUseReportedBasketLow(legs){
  if(!D.reportDayMin || straddleMin!=null || straddleMax!=null ||
     dmin>D.dteMin || dmax<D.dteMax)return false;
  const all=Object.keys(D.series);
  return legs.length===all.length && new Set(legs).size===all.length &&
    legs.every(L=>Object.prototype.hasOwnProperty.call(D.series,L));
}
function canUseReportedBasketHigh(legs){
  if(!D.reportDayMax || straddleMin!=null || straddleMax!=null ||
     dmin>D.dteMin || dmax<D.dteMax)return false;
  const all=Object.keys(D.series);
  return legs.length===all.length && new Set(legs).size===all.length &&
    legs.every(L=>Object.prototype.hasOwnProperty.call(D.series,L));
}
function series(legs, rangeStart=dateStartIdx, rangeEnd=dateEndIdx){
  const out=[];
  const fullBasket=canUseReportedBasketLow(legs);
  const fullBasketHigh=canUseReportedBasketHigh(legs);
  for(let i=rangeStart;i<=rangeEnd;i++){
    if(removedDates.has(D.dates[i])) continue;
    if(!weekdayPass(i)) continue;
    if(!vixPass(i)) continue;
    if(!decayPass(i)) continue;
    let gross=null, lowGross=0, highGross=0, lowComplete=true, highComplete=true, totalTurnover=0;
    for(const L of legs){
      const v=D.series[L][i];
      if(v==null){lowComplete=false;highComplete=false;continue;}
      const d=dteOf(L,i);
      if(d<dmin||d>dmax) continue;
      if(!straddlePricePass(i,d)) continue;
      gross=(gross||0)+v;
      const rawLow=D.intradayLow?.[L]?.[i];
      if(rawLow==null || !Number.isFinite(Number(rawLow)))lowComplete=false;
      else lowGross+=Math.min(0,Number(rawLow),v);
      const rawHigh=D.intradayHigh?.[L]?.[i];
      if(rawHigh==null || !Number.isFinite(Number(rawHigh)))highComplete=false;
      else highGross+=Math.max(Number(rawHigh),v);
      totalTurnover += (D.turnover[L]?.[i] ?? 0);
    }
    if(gross!==null){
      // Apply slippage once to the complete round-trip turnover, not independently
      // to entry and exit. Brokerage is also based on entry + exit turnover.
      const slipCost = totalTurnover * (slippage/100);
      const brokerage = totalTurnover * (brokeragePerCr/10000000);
      const cost=slipCost+brokerage;
      const reported=fullBasket ? Number(D.reportDayMin[D.dates[i]]) : NaN;
      const source=Number.isFinite(reported)?"reported":lowComplete?"bound":"missing";
      const dailyLow=source==="reported"?reported-cost:source==="bound"?lowGross-cost:null;
      const reportedHigh=fullBasketHigh?Number(D.reportDayMax[D.dates[i]]):NaN;
      const highSource=Number.isFinite(reportedHigh)?"reported":highComplete?"bound":"missing";
      const dailyHigh=highSource==="reported"?reportedHigh-cost:highSource==="bound"?highGross-cost:null;
      out.push([i, gross-cost, dailyLow, source, cost, dailyHigh, highSource]);
    }
  }
  return out;
}

/* ---------- recent 3-month performance ---------- */
/*
   Past 3 months are measured backwards from the currently selected End Date.
   The calculation uses the same DTE filter, slippage, brokerage and effective
   portfolio selection as the main dashboard.
*/
function threeMonthStartIdx(){
  if(!D.dates.length) return 0;
  const endStr=D.dates[Math.max(0,dateEndIdx)];
  const end=new Date(endStr+"T00:00:00");
  const start=new Date(end);
  start.setMonth(start.getMonth()-3);
  const startStr=start.toISOString().slice(0,10);
  for(let i=0;i<D.dates.length;i++){
    if(D.dates[i]>=startStr && i>=dateStartIdx) return i;
  }
  return dateStartIdx;
}
function stats3m(legs){
  const start=threeMonthStartIdx();
  return stats(series(legs).filter(([i])=>i>=start && i<=dateEndIdx));
}
function loss3mInfo(legs){
  const s=stats3m(legs);
  return {loss:s.days>0 && s.pnl<0,pnl:s.pnl,days:s.days};
}
function loss3mBadge(legs){
  const r=loss3mInfo(legs);
  return r.loss ? `<span class="loss3m-badge">3M LOSS ${f2(r.pnl)}</span>` : "";
}

/* ---------- statistics ---------- */
function stats(sr){
  const n=sr.length;
  const st={days:n,pnl:0,win:0,loss:0,winSum:0,lossSum:0,maxP:null,maxPd:null,
            maxL:null,maxLd:null,wStreak:0,lStreak:0,dd:0,ddDays:0,
            losingDaysInDD:0,ddFrom:null,ddTo:null,ddTrough:null};
  if(!n) return st;
  let w=0,l=0,cum=0,peak=0,peakI=null,troughI=null,bestDD=0,bestPeak=null,bestPeakValue=0;
  for(const [i,v,dayLow] of sr){
    st.pnl+=v;
    if(v>0){ st.win++; st.winSum+=v; w++; l=0; if(w>st.wStreak) st.wStreak=w; }
    else if(v<0){ st.loss++; st.lossSum+=v; l++; w=0; if(l>st.lStreak) st.lStreak=l; }
    else { w=0; l=0; }
    if(st.maxP==null||v>st.maxP){ st.maxP=v; st.maxPd=i; }
    if(st.maxL==null||v<st.maxL){ st.maxL=v; st.maxLd=i; }

    /* Daily-close mode follows the existing MTquant DD algorithm:
       1. Build cumulative P&L from the supplied daily series.
       2. Track the running peak.
       3. At every observation, compare current drawdown with the best DD.
       4. The DD amount is the deepest trough. The displayed DD period ends
          when the cumulative P&L recovers to the prior peak. DD days are the
          number of trading intervals from the peak to that recovery.
       5. Losing days in DD is a separate count of negative daily observations
          from the peak through the deepest trough.
       Intraday mode additionally checks the selected portfolios' combined
       daily low bound before adding each day's closing P&L. Costs are already
       reflected in both values by series(). */
    if(drawdownMode==="intraday"){
      // Each selected portfolio's daily minimum may occur at a different time.
      // Their sum is a conservative basket bound, not synchronized basket MTM.
      const low=dayLow==null?Math.min(0,v):Math.min(0,dayLow,v);
      const intraDD=cum+low-peak;
      if(intraDD<bestDD){bestDD=intraDD;peakI=bestPeak;troughI=i;bestPeakValue=peak;}
    }
    cum+=v;
    if(cum>peak){ peak=cum; bestPeak=i; }
    const d=cum-peak;
    if(d<bestDD){ bestDD=d; peakI=bestPeak; troughI=i; bestPeakValue=peak; }
  }
  st.dd=bestDD; st.ddFrom=peakI ?? (drawdownMode==="intraday"?sr[0][0]:null); st.ddTrough=troughI;
  if(troughI!=null){
    /* MTquant interpretation: the DD amount is measured at the deepest
       trough, but the displayed DD period runs until the equity curve
       recovers to the previous peak. DD days are the number of trading
       observations/intervals from peak to that recovery date. */
    const peakValue = drawdownMode==="intraday" ? bestPeakValue
      : sr.filter(([i])=>i<=peakI).reduce((a,[,v])=>a+v,0);
    let running = drawdownMode==="intraday" ? 0
      : sr.filter(([i])=>i<=troughI).reduce((a,[,v])=>a+v,0);
    let recoveryI = null;
    for(const [i,v] of sr){
      if(drawdownMode==="intraday"){
        running+=v;
        if(i>=troughI && running>=peakValue){recoveryI=i;break;}
        continue;
      }
      if(i<=troughI) continue;
      running += v;
      if(running>=peakValue){ recoveryI=i; break; }
    }
    st.ddTo = recoveryI ?? troughI;
    st.ddDays = Math.max(0, st.ddTo - (peakI ?? (drawdownMode==="intraday"?sr[0][0]:st.ddTo)));

    /* Separate metric: actual negative-P&L days inside the drawdown
       decline, peak excluded and deepest trough included. */
    let c=0;
    for(const [i,v] of sr) if(i>(peakI??-1) && i<=troughI && v<0) c++;
    st.losingDaysInDD=c;
  }
  st.avg   = st.pnl/n;
  /* Annualized daily ratios, zero risk-free/target rate. Use the filtered
     net P&L observations already supplied by series(). */
  const variance = n>1 ? sr.reduce((sum,[,v])=>sum+(v-st.avg)**2,0)/(n-1) : 0;
  const downside = sr.reduce((sum,[,v])=>sum+Math.min(0,v)**2,0)/n;
  st.sharpe = variance>0 ? Math.sqrt(252)*st.avg/Math.sqrt(variance) : null;
  st.sortino = downside>0 ? Math.sqrt(252)*st.avg/Math.sqrt(downside) : null;
  st.winPc = 100*st.win/n;
  st.lossPc= 100*st.loss/n;
  st.avgWin  = st.win  ? st.winSum/st.win   : 0;
  st.avgLoss = st.loss ? st.lossSum/st.loss : 0;
  const risk = Math.abs(st.avgLoss);
  st.rr  = risk ? st.avgWin/risk : null;
  st.exp = risk ? st.avg/risk    : null;
  return st;
}

const riskQuantile=(values,q)=>{const a=values.filter(Number.isFinite).sort((x,y)=>x-y);return a.length?a[Math.max(0,Math.min(a.length-1,Math.ceil(q*a.length)-1))]:null;};
function riskVixRegimeFlag(sr){
  if(!D.vix)return null;
  const vals=sr.map(([i])=>Number(D.vix[D.dates[i]])).filter(Number.isFinite),cut=riskQuantile(vals,.5);
  if(cut==null)return null;
  const lo=[],hi=[];
  for(const [i,v] of sr){const x=Number(D.vix[D.dates[i]]);if(!Number.isFinite(x))continue;(x<=cut?lo:hi).push(v);}
  if(lo.length<10||hi.length<10)return null;
  const a=lo.reduce((s,v)=>s+v,0),b=hi.reduce((s,v)=>s+v,0),gross=Math.max(0,a)+Math.max(0,b);
  const share=gross?100*Math.max(Math.max(0,a),Math.max(0,b))/gross:0;
  return share>=80?`VIX-regime dependence: ${share.toFixed(0)}% of positive regime P&amp;L in one half (median ${f2(cut)})`:null;
}
function riskFlagItems(st,legs,sr){
  const flags=[];
  if(st.lStreak>=5)flags.push({level:"danger",text:`Loss streak: ${st.lStreak} days`});
  const ddPct=legs>0?pctOnMargin(st.dd,legs):null;
  if(ddPct!=null&&ddPct<=-10)flags.push({level:"danger",text:`DD ${ddPct.toFixed(1)}% of margin`});
  if(st.ddDays>=60)flags.push({level:"warn",text:`Long DD recovery: ${st.ddDays} days`});
  const losses=sr.map(([,v])=>v).filter(v=>v<0).map(Math.abs).sort((a,b)=>a-b);
  const medianLoss=riskQuantile(losses,.5);
  if(st.maxL<0&&medianLoss>0&&Math.abs(st.maxL)>=3*medianLoss)flags.push({level:"warn",text:`Tail loss ${f2(Math.abs(st.maxL)/medianLoss)}× median loss`});
  const wins=sr.filter(([,v])=>v>0).map(([,v])=>v).sort((a,b)=>b-a);
  const grossWins=wins.reduce((a,v)=>a+v,0),top5=wins.slice(0,5).reduce((a,v)=>a+v,0);
  const topShare=grossWins>0?100*top5/grossWins:null;
  if(wins.length>=5&&topShare>=50)flags.push({level:"warn",text:`Top 5 days = ${topShare.toFixed(0)}% of winning P&amp;L`});
  const monthlyLosses={};for(const [i,v] of sr)if(v<0){const key=D.dates[i].slice(0,7);monthlyLosses[key]=(monthlyLosses[key]||0)+Math.abs(v);}
  const lossTotal=Object.values(monthlyLosses).reduce((a,v)=>a+v,0),worstMonth=Object.entries(monthlyLosses).sort((a,b)=>b[1]-a[1])[0];
  if(worstMonth&&lossTotal>0&&worstMonth[1]/lossTotal>=.5)flags.push({level:"warn",text:`Loss concentration: ${Math.round(100*worstMonth[1]/lossTotal)}% in ${worstMonth[0]}`});
  const recent=sr.slice(-20),prior=sr.slice(-40,-20);
  if(recent.length===20&&prior.length===20){const r=recent.reduce((a,[,v])=>a+v,0)/20,p=prior.reduce((a,[,v])=>a+v,0)/20;if((p>0&&r<p*.5)||r<0&&p>=0)flags.push({level:"warn",text:`Recent deterioration: 20D avg ₹${f2(r)} vs prior ₹${f2(p)}`});}
  const dailyLows=sr.filter(([, ,low])=>low!=null&&Number.isFinite(Number(low)));
  const excursionThreshold=Math.max(1,2*(medianLoss||0));
  const deepExcursions=dailyLows.filter(([,v,low])=>v-Number(low)>=excursionThreshold).length;
  if(deepExcursions>=3)flags.push({level:"warn",text:`Intraday-to-close gap: ${deepExcursions} days exceed ₹${f2(excursionThreshold)}`});
  const groups={},expiry={profit:0,loss:0,n:0};let weekdayProfitTotal=0,weekdayLossTotal=0;
  for(const [i,v] of sr){const w=dateWeekdays[i];groups[w]??={profit:0,loss:0,winDays:0,lossDays:0};if(v>0){groups[w].profit+=v;groups[w].winDays++;weekdayProfitTotal+=v;}if(v<0){groups[w].loss+=Math.abs(v);groups[w].lossDays++;weekdayLossTotal+=Math.abs(v);}if(isMonthlyExpiryDate(i)){expiry.n++;if(v>0)expiry.profit+=v;if(v<0)expiry.loss+=Math.abs(v);}}
  const weekdayLeader=Object.entries(groups).map(([d,x])=>({d:Number(d),...x})).sort((a,b)=>Math.max(b.profit/Math.max(weekdayProfitTotal,1),b.loss/Math.max(weekdayLossTotal,1))-Math.max(a.profit/Math.max(weekdayProfitTotal,1),a.loss/Math.max(weekdayLossTotal,1)))[0];
  if(weekdayLeader&&((weekdayProfitTotal&&weekdayLeader.profit/weekdayProfitTotal>=.65&&weekdayLeader.winDays>=10)||(weekdayLossTotal&&weekdayLeader.loss/weekdayLossTotal>=.65&&weekdayLeader.lossDays>=10)))flags.push({level:"warn",text:`Weekday concentration: ${["Sun","Mon","Tue","Wed","Thu","Fri","Sat"][weekdayLeader.d]}`});
  if(expiry.n>=5&&((weekdayProfitTotal>0&&expiry.profit/weekdayProfitTotal>=.7)||(weekdayLossTotal>0&&expiry.loss/weekdayLossTotal>=.7)))flags.push({level:"warn",text:`Monthly-expiry concentration: ${expiry.n} expiry days`});
  const grossPnl=st.pnl+sr.reduce((a,[,,,,cost])=>a+(Number(cost)||0),0),costs=sr.reduce((a,[,,,,cost])=>a+(Number(cost)||0),0);
  const doubledCostPnl=grossPnl-2*costs;
  if(grossPnl>0&&costs/grossPnl>=.25)flags.push({level:"warn",text:`Costs consume ${(100*costs/grossPnl).toFixed(0)}% of gross P&amp;L`});
  if(st.pnl>0&&doubledCostPnl<=st.pnl*.5)flags.push({level:"warn",text:`At 2× configured costs P&amp;L falls to ₹${f2(doubledCostPnl)}`});
  const vixFlag=riskVixRegimeFlag(sr);if(vixFlag)flags.push({level:"warn",text:vixFlag});
  return flags;
}
function basketSpecificRiskFlags(legs){
  const flags=[],tags=effectiveTags();if(tags.length<2)return flags;
  const vecs=Object.fromEntries(tags.map(t=>[t,tagDailyVector(t)]));
  const n=vecs[tags[0]]?.length||0;if(!n)return flags;
  const totals=Array(n).fill(0);for(const t of tags)for(let i=0;i<n;i++)totals[i]+=vecs[t][i];
  const tailCuts=Object.fromEntries(tags.map(t=>[t,riskQuantile(vecs[t],.05)]));
  let sharedTail=0;for(let i=0;i<n;i++)if(tags.filter(t=>tailCuts[t]!=null&&tailCuts[t]<0&&vecs[t][i]<=tailCuts[t]).length>=2)sharedTail++;
  if(sharedTail>=3)flags.push({level:"danger",text:`Shared tail losses: ${sharedTail} days with ≥2 tags in their worst 5%`});
  const rc=riskContributionRows(),maxRisk=rc[0];
  if(maxRisk&&maxRisk.pct>=50)flags.push({level:"warn",text:`Risk concentration: ${maxRisk.tag} contributes ${maxRisk.pct.toFixed(0)}%`});
  const capitalShares=tags.map(t=>({tag:t,share:100*effectiveLegsOfTag(t).length/Math.max(1,legs)}));
  const mismatch=rc.map(r=>({tag:r.tag,risk:r.pct,capital:capitalShares.find(x=>x.tag===r.tag)?.share||0,diff:r.pct-(capitalShares.find(x=>x.tag===r.tag)?.share||0)})).sort((a,b)=>b.diff-a.diff)[0];
  if(mismatch&&mismatch.diff>=20)flags.push({level:"warn",text:`Capital/risk imbalance: ${mismatch.tag} uses ${mismatch.capital.toFixed(0)}% capital, drives ${mismatch.risk.toFixed(0)}% risk`});
  const lossIdx=totals.map((v,i)=>v<0?i:-1).filter(i=>i>=0);
  if(lossIdx.length>=10){
    const full=[],down=[];for(let a=0;a<tags.length;a++)for(let b=a+1;b<tags.length;b++){
      const c=pearson(vecs[tags[a]],vecs[tags[b]]);if(c!=null)full.push(Math.abs(c));
      const conditional=pearson(lossIdx.map(i=>vecs[tags[a]][i]),lossIdx.map(i=>vecs[tags[b]][i]));if(conditional!=null)down.push(Math.abs(conditional));
    }
    const avgFull=full.length?full.reduce((a,v)=>a+v,0)/full.length:null,avgDown=down.length?down.reduce((a,v)=>a+v,0)/down.length:null;
    if(avgFull!=null&&avgDown!=null&&avgDown>=.5&&avgDown-avgFull>=.2)flags.push({level:"danger",text:`Diversification weakens on basket-loss days: |corr| ${avgFull.toFixed(2)} → ${avgDown.toFixed(2)}`});
  }
  const dateIndices=datesForRisk().map(d=>D.dates.indexOf(d));
  const vectorStats=values=>stats(values.map((v,i)=>[dateIndices[i],v,null]));
  const base=vectorStats(totals),baseCagr=cagrOnMargin(base.pnl,legs),baseDD=base.dd;
  let mostSensitive=null;
  for(const t of tags){
    const rest=totals.map((v,i)=>v-vecs[t][i]),restLegs=Math.max(0,legs-effectiveLegsOfTag(t).length),omitted=vectorStats(rest),omitCagr=restLegs?cagrOnMargin(omitted.pnl,restLegs):null;
    const cagrDelta=baseCagr!=null&&omitCagr!=null?Math.abs(omitCagr-baseCagr)/Math.max(1,Math.abs(baseCagr)):0;
    const ddDelta=Math.abs(omitted.dd-baseDD)/Math.max(1,Math.abs(baseDD));
    const score=Math.max(cagrDelta,ddDelta);if(score>=(mostSensitive?.score||0))mostSensitive={tag:t,score,baseCagr,omitCagr,baseDD,omitDD:omitted.dd};
  }
  if(mostSensitive&&mostSensitive.score>=.3)flags.push({level:"warn",text:`Basket sensitive to removing ${mostSensitive.tag}: CAGR ${pctFmt(mostSensitive.baseCagr)} → ${pctFmt(mostSensitive.omitCagr)}, DD ₹${f2(mostSensitive.baseDD)} → ₹${f2(mostSensitive.omitDD)}`});
  const lossByMonth={};for(let i=0;i<n;i++)if(totals[i]<0){const month=D.dates[dateIndices[i]]?.slice(0,7);if(month)lossByMonth[month]=(lossByMonth[month]||0)+Math.abs(totals[i]);}
  const grossLoss=Object.values(lossByMonth).reduce((a,v)=>a+v,0),peakLossMonth=Object.entries(lossByMonth).sort((a,b)=>b[1]-a[1])[0];
  if(peakLossMonth&&grossLoss&&peakLossMonth[1]/grossLoss>=.5)flags.push({level:"warn",text:`Basket loss clustering: ${Math.round(100*peakLossMonth[1]/grossLoss)}% of losses in ${peakLossMonth[0]}`});
  return flags;
}
function riskFlagsHtml(st,legs,sr){
  const flags=riskFlagItems(st,legs,sr);
  return flags.length?flags.map(f=>`<span class="riskFlag ${f.level}">${f.text}</span>`).join(""):`<span class="riskFlag neutral">No threshold flags</span>`;
}
function renderBasketRisk(sr,st,legs){
  const el=document.getElementById("basketRiskSummary");if(!el)return;
  const worst=st.maxL==null?0:st.maxL;
  const lowRows=sr.filter(([, ,low])=>low!=null&&Number.isFinite(Number(low)));
  const worstLow=lowRows.length?Math.min(...lowRows.map(([, ,low])=>Number(low))):null;
  const lowIsReported=lowRows.length>0&&lowRows.every(([, , ,source])=>source==="reported");
  const basketFlags=[...riskFlagItems(st,legs,sr),...basketSpecificRiskFlags(legs)];
  const flags=basketFlags.length?basketFlags.map(f=>`<span class="riskFlag ${f.level}">${f.text}</span>`).join(""):`<span class="riskFlag neutral">No threshold flags</span>`;
  el.innerHTML=`<div class="riskGrid riskSummaryGrid">
    <div class="riskScore ${st.dd<=0?"warn":"good"}"><div class="riskLabel">Basket max drawdown</div><div class="riskValue">₹${f2(st.dd)}</div><div class="riskNote">${drawdownMode==="intraday"?"Selected intraday bound":"Daily close"} · ${st.ddDays} trading days</div></div>
    <div class="riskScore ${worst<0?"warn":"good"}"><div class="riskLabel">Worst daily P&amp;L</div><div class="riskValue">₹${f2(worst)}</div><div class="riskNote">${st.maxLd==null?"No date":"on "+dstr(st.maxLd)}</div></div>
    ${worstLow==null?"":`<div class="riskScore warn"><div class="riskLabel">Worst intraday ${lowIsReported?"low":"low bound"}</div><div class="riskValue">₹${f2(worstLow)}</div><div class="riskNote">${lowIsReported?"Reported synchronized basket low":"Portfolio lows summed; may not be simultaneous"}</div></div>`}
    <div class="riskScore ${st.lStreak>=5?"danger":st.lStreak>=3?"warn":"good"}"><div class="riskLabel">Longest losing streak</div><div class="riskValue">${st.lStreak} days</div><div class="riskNote">Consecutive negative daily P&amp;L observations</div></div>
    <div class="riskBox"><div class="riskTitle">Flags to review</div><div class="riskFlagList">${flags}</div><div class="riskNote">Historical diagnostics only; flags are not forecasts or loss limits. Current basket: ${legs} portfolios across ${st.days} trading days. Parameter sensitivity cannot be checked because this report contains no alternative parameter runs. VIX regime checks require uploaded VIX/CVIX data.</div></div>
  </div>`;
}

/* ---------- KPI tiles ---------- */
function tile(name,val,sub,bad){
  return `<div class="tile${bad?" bad":""}"><div class="h">${name}</div>
    <div class="v">${val}${sub?` <small>${sub}</small>`:""}</div></div>`;
}
function maxDaySharePct(value,total){
  const a=Math.abs(Number(value)||0), b=Math.abs(Number(total)||0);
  return b>0 ? (a/b)*100 : null;
}
function drawTiles(st,nLegs,sr){
  const t=[];
  const maxProfitPct=maxDaySharePct(st.maxP,st.winSum);
  const maxLossPct=maxDaySharePct(st.maxL,st.lossSum);
  const maxProfitSub=`(${dstr(st.maxPd)})<br><span class="sharePct">${maxProfitPct==null?"&ndash;":maxProfitPct.toFixed(2)+"%"} of total profit</span>`;
  const maxLossSub=`(${dstr(st.maxLd)})<br><span class="sharePct">${maxLossPct==null?"&ndash;":maxLossPct.toFixed(2)+"%"} of total loss</span>`;
  const overallCagr=cagrOnMargin(st.pnl,nLegs);
  t.push(tile("Overall Profit and Loss", f2(st.pnl),
    `<br>CAGR: ${pctFmt(overallCagr)}`, st.pnl<0));
  t.push(tile("Avg Day PNL", f2(st.avg), "", st.avg<0));
  t.push(tile("Avg Portfolio PNL", f2(nLegs? st.avg/nLegs : 0), "", st.avg<0));
  t.push(tile("Max Profit", f2(st.maxP), maxProfitSub, st.maxP<0));
  t.push(tile("Max Loss", f2(st.maxL), maxLossSub, true));
  t.push(tile("Total Days", st.days, "", false));
  t.push(tile("Win% (Days)", f2(st.winPc), `(${st.win})`, false));
  t.push(tile("Loss% (Days)", f2(st.lossPc), `(${st.loss})`, true));
  t.push(tile("Max Winning Streak", st.wStreak, "", false));
  t.push(tile("Max Losing Streak", st.lStreak, "", true));
  t.push(tile("Avg Profit On Win Days", f2(st.avgWin), "", false));
  t.push(tile("Avg Loss On Loss Days", f2(st.avgLoss), "", true));
  t.push(tile("Reward To Risk Ratio", f2(st.rr), "", false));
  t.push(tile("Expectancy", f2(st.exp), "", st.exp<0));
  const ddPct=pctOnMargin(st.dd,nLegs);
  const reportedLow=sr.length>0 && sr.every(([, , ,source])=>source==="reported");
  t.push(tile(drawdownMode==="intraday"?(reportedLow?"Max Drawdown (Reported Intraday)":"Max Drawdown (Intraday Bound)"):"Max Drawdown (Days)", `${f2(st.dd)} (${st.ddDays})`,
        `${st.ddTo!=null ? `<br>${dstr(st.ddFrom)} to ${dstr(st.ddTo)}` : ""}<br>DD: ${pctFmt(ddPct)} · Losing days: ${st.losingDaysInDD}`, true));

  document.getElementById("tiles").innerHTML = t.join("");
}
function renderTrendAllocation(){
  const el=document.getElementById("trendAllocation");if(!el)return;
  const totals={trend:{tags:0,legs:0},nontrend:{tags:0,legs:0},unclassified:{tags:0,legs:0}};
  for(const t of effectiveTags()){
    const kind=tagType(t);
    const count=effectiveLegsOfTag(t).length;
    if(!count)continue;
    totals[kind].tags++;totals[kind].legs+=count;
  }
  const allLegs=totals.trend.legs+totals.nontrend.legs+totals.unclassified.legs;
  const capital=allLegs*marginAmount;
  const card=(kind,label,color)=>{
    const x=totals[kind],pct=allLegs?100*x.legs/allLegs:0,amount=x.legs*marginAmount;
    return `<div class="riskScore ${color}"><div class="riskLabel">${label} allocation</div><div class="riskValue">${pct.toFixed(1)}%</div><div class="riskNote">${x.tags} tags · ${x.legs} portfolios · ${marginAmount>0?`₹${amount.toLocaleString("en-IN",{maximumFractionDigits:0})} of ₹${capital.toLocaleString("en-IN",{maximumFractionDigits:0})}`:"Enter margin per portfolio to show capital"}</div></div>`;
  };
  el.innerHTML=card("trend","Trend","good")+card("nontrend","Non-trend","warn")+card("unclassified","Unclassified","neutral");
}

/* ---------- breakup tables ---------- */
/* Overall P&L, Return %, CAGR, then Max DD right after it (per user request), then the rest.
   Each column carries the stats-object key it sorts by. "Action" (remove
   button, portfolio rows only) is spliced in after Max DD by the callers
   below — it isn't a stat, so it isn't part of this array. */
const COLS = [
  {l:"Overall Profit And Loss", k:"pnl"},
  {l:"Return %",                k:"returnPct"},
  {l:"CAGR",                    k:"cagr"},
  {l:"Max Drawdown (Days)",     k:"dd"},
  {l:"DD %",                    k:"ddPct"},
  {l:"Sharpe Ratio",            k:"sharpe"},
  {l:"Sortino Ratio",           k:"sortino"},
  {l:"Avg Day PNL",             k:"avg"},
  {l:"Max Profit",              k:"maxP"},
  {l:"Max Loss",                k:"maxL"},
  {l:"Total Days",              k:"days"},
  {l:"Win% (Days)",             k:"winPc"},
  {l:"Loss% (Days)",            k:"lossPc"},
  {l:"Max Winning Streak",      k:"wStreak"},
  {l:"Max Losing Streak",       k:"lStreak"},
  {l:"Avg Profit On Win Days",  k:"avgWin"},
  {l:"Avg Loss On Loss Days",   k:"avgLoss"},
  {l:"Reward To Risk Ratio",    k:"rr"},
  {l:"Expectancy",              k:"exp"},
];
function pctOnMargin(value, legs){
  const m=Number(marginAmount);
  const n=Math.max(1,Number(legs)||1);
  return m>0 ? (value/m)*100/n : null;
}
function pctFmt(v){ return v==null || !isFinite(v) ? "&ndash;" : v.toFixed(2)+"%"; }
function cagrOnMargin(value,legs){
  const r=pctOnMargin(value,legs);
  const start=D.dates[dateStartIdx], end=D.dates[dateEndIdx];
  if(r==null || !start || !end || dateEndIdx<=dateStartIdx) return null;
  const days=(new Date(end+"T00:00:00")-new Date(start+"T00:00:00"))/86400000;
  if(!isFinite(days) || days<=0 || (1+r/100)<=0) return null;
  return (Math.pow(1+r/100,365.25/days)-1)*100;
}
function runMonteCarlo(){
  const el=document.getElementById("monteResult");
  const sr=series(pickedLegs()), capital=marginAmount*pickedLegs().length;
  if(sr.length<10 || !(capital>0)){
    el.textContent="Select at least 10 trading days and enter a positive Margin / Amount to run the analysis.";return;
  }
  const daily=sr.map(([,v,low])=>[v,low]), n=daily.length, block=5;
  const start=D.dates[sr[0][0]], end=D.dates[sr[n-1][0]];
  const years=(new Date(end+"T00:00:00")-new Date(start+"T00:00:00"))/86400000/365.25;
  if(!(years>0)){el.textContent="The selected date span must be greater than zero.";return;}
  let seed=20261108;
  const rand=()=>{seed=(1664525*seed+1013904223)>>>0;return seed/4294967296;};
  const cagrs=[], dds=[];
  for(let sim=0;sim<1000;sim++){
    let pnl=0,peak=0,worst=0;
    for(let k=0;k<n;){
      const first=Math.floor(rand()*Math.max(1,n-block+1));
      for(let j=0;j<block&&k<n;j++,k++){
        const [v,low]=daily[first+j];
        if(drawdownMode==="intraday")worst=Math.min(worst,pnl+(low==null?Math.min(0,v):Math.min(0,low,v))-peak);
        pnl+=v;peak=Math.max(peak,pnl);worst=Math.min(worst,pnl-peak);
      }
    }
    cagrs.push(capital+pnl>0 ? (Math.pow((capital+pnl)/capital,1/years)-1)*100 : -100);
    dds.push(-worst/capital*100);
  }
  cagrs.sort((a,b)=>a-b);dds.sort((a,b)=>a-b);
  const q=(a,p)=>a[Math.floor((a.length-1)*p)];
  const split=Math.floor(n*.7),train=stats(sr.slice(0,split)),holdout=stats(sr.slice(split));
  const lossChance=100*cagrs.filter(v=>v<0).length/cagrs.length;
  const topFive=daily.map(([v])=>v).sort((a,b)=>b-a).slice(0,5).reduce((a,b)=>a+b,0);
  const concentration=stats(sr).pnl>0 ? 100*topFive/stats(sr).pnl : null;
  const holdoutDate=D.dates[sr[split][0]];
  const signal=train.avg<=0
    ? "The earlier period was not profitable; this split does not support a robust profit claim."
    : holdout.avg<=0
      ? "Warning: the later period lost money after the earlier period was profitable."
      : holdout.avg<train.avg*.25
        ? "Warning: average daily P&L fell by more than 75% in the later period."
        : "No large deterioration in average daily P&L was observed in this split.";
  el.innerHTML=`<b>Curve-fit fragility screen:</b> ${signal}<br>`+
    `<b>Earlier 70%:</b> ${train.days} filtered days, P&amp;L ${f2(train.pnl)}, average/day ${f2(train.avg)}.<br>`+
    `<b>Later 30% from ${holdoutDate}:</b> ${holdout.days} filtered days, P&amp;L ${f2(holdout.pnl)}, average/day ${f2(holdout.avg)}.<br>`+
    `<b>Best five days:</b> ${concentration==null?"&ndash;":concentration.toFixed(1)+"%"} of total net P&amp;L. `+
    `<b>Resampled chance of a loss:</b> ${lossChance.toFixed(1)}%.<br>`+
    `<b>Resampled CAGR:</b> 5th ${pctFmt(q(cagrs,.05))}, median ${pctFmt(q(cagrs,.5))}, 95th ${pctFmt(q(cagrs,.95))}. `+
    `<b>Maximum DD:</b> median ${pctFmt(q(dds,.5))}, 95th ${pctFmt(q(dds,.95))}.<br>`+
    `<span class="hint">1,000 five-day block resamples of the same ${n} filtered days; fixed seed. Max DD uses the selected ${drawdownMode==="intraday"?"conservative intraday-low bound":"daily-close"} basis. This cannot prove a strategy is or is not curve fitted. The later period is a valid out-of-sample test only if the rules were frozen before ${holdoutDate} and this period was not used to choose or tune them. With ${holdout.days} later observations, uncertainty remains substantial.</span>`;
}
function maxLossKey(sr){
  return JSON.stringify([pickedLegs(),sr,document.getElementById("maxLossCoverage").value,
    document.getElementById("maxLossLimit").value]);
}
function maxLossRows(sr){
  return sr.filter(([, ,low])=>low!=null).map(([i,close,low,source])=>({i,close,loss:Math.max(0,-low),source}));
}
let maxProfitSignature=null;
function maxProfitKey(sr){
  return JSON.stringify([pickedLegs(),sr,document.getElementById("maxProfitCoverage").value,
    document.getElementById("maxProfitTarget").value]);
}
function maxProfitRows(sr){
  return sr.filter(row=>row[5]!=null).map(row=>({i:row[0],close:row[1],profit:row[5],source:row[6]}));
}
function analyzeMaxLoss(sr=series(pickedLegs()),suggested=null){
  const el=document.getElementById("maxLossResult"),limit=Number(document.getElementById("maxLossLimit").value);
  const lows=maxLossRows(sr);
  if(!pickedLegs().length || !lows.length){
    el.textContent="Select at least one portfolio with intraday-low data in the current filters.";maxLossSignature=null;return;
  }
  const coverage=Number(document.getElementById("maxLossCoverage").value);
  if(!Number.isFinite(limit)||limit<=0){
    el.textContent="Enter a max-loss limit greater than zero, or calculate a suggested limit first.";maxLossSignature=null;return;
  }
  const hits=lows.filter(x=>x.loss>=limit);
  const worst=[...lows].sort((a,b)=>b.loss-a.loss)[0];
  const recorded=lows.every(x=>x.source==="reported");
  const basis=recorded?"mtQuant’s recorded full-basket daily Min P&amp;L":"the sum of selected portfolios’ daily adverse lows";
  const sourceWorst=recorded?Math.max(0,-Number(D.reportDayMin[D.dates[worst.i]])):null;
  const stopPnl=-limit*hits.length;
  const closeTotal=hits.reduce((sum,x)=>sum+x.close,0);
  const closeAvg=hits.length?closeTotal/hits.length:null;
  const sortedCloses=hits.map(x=>x.close).sort((a,b)=>a-b);
  const closeMedian=!sortedCloses.length?null:sortedCloses.length%2
    ? sortedCloses[(sortedCloses.length-1)/2]
    : (sortedCloses[sortedCloses.length/2-1]+sortedCloses[sortedCloses.length/2])/2;
  const outcomes={below:0,at:0,slight:0,partial:0,large:0,green:0};
  const tolerance=Math.max(0.01,limit*0.000001);
  for(const day of hits){
    const recovery=day.close+limit;
    if(day.close < -limit-tolerance)outcomes.below++;
    else if(Math.abs(recovery)<=tolerance)outcomes.at++;
    else if(day.close>=0)outcomes.green++;
    else if(recovery<=limit*0.10)outcomes.slight++;
    else if(recovery<=limit*0.50)outcomes.partial++;
    else outcomes.large++;
  }
  const recoveryAvg=hits.length?closeAvg+limit:null;
  const recoveryMedian=closeMedian==null?null:closeMedian+limit;
  const suggestedText=suggested==null?null:`Suggested threshold (${(coverage*100).toFixed(0)}% coverage): ₹${f2(suggested)}. `;
  document.getElementById("maxLossSuggested").textContent=suggestedText
    ? suggestedText+`Editable limit currently: ₹${f2(limit)}.`
    : `Editable limit: ₹${f2(limit)}. Suggested threshold for ${(coverage*100).toFixed(0)}% coverage: calculate suggestion.`;
  const hitPct=100*hits.length/lows.length;
  const recoveryGroups=hits.length
    ? `Among hit days: ${outcomes.below} closed below the limit; ${outcomes.at} closed near the limit; ${outcomes.slight} recovered up to 10% of the limit but remained negative; ${outcomes.partial} recovered 10–50% but remained negative; ${outcomes.large} recovered over 50% but remained negative; ${outcomes.green} closed positive.`
    : "No day in this filtered sample touched the editable limit.";
  el.innerHTML=`${suggestedText?`<b>${suggestedText}</b>`:""}`+
    `<b>Editable limit touched or exceeded on ${hits.length} of ${lows.length} days with intraday data (${hitPct.toFixed(1)}%).</b><br>`+
    `Hypothetical stop P&amp;L if each hit day closed exactly at the limit: ₹${f2(stopPnl)} (${hits.length} &times; −₹${f2(limit)}). `+
    `Recorded closing P&amp;L on those same days: total ₹${f2(closeTotal)}, average ₹${f2(closeAvg)}, median ₹${f2(closeMedian)}. `+
    `Average close versus the stop line: ₹${f2(recoveryAvg)}; median: ₹${f2(recoveryMedian)}.<br>`+
    `${recoveryGroups}<br>`+
    `Worst intraday ${recorded?"reported low after configured costs":"low bound"}: ₹${f2(worst.loss)} on ${dstr(worst.i)}${recorded?` (source Min PNL before added costs: ₹${f2(sourceWorst)})`:""}.`+
    `${lows.length<sr.length?` ${sr.length-lows.length} days lacked intraday lows and were excluded.`:""}<br>`+
    `<span class="hint">Suggested limit is the ${(coverage*100).toFixed(0)}th percentile of ${basis}, adjusted by configured full-day costs. ${recorded?"The reported full-basket low is synchronized.":"For a subset, individual portfolio lows may occur at different times; the summed low is only a bound."} Touch and closing P&amp;L are historical daily observations: they do not show the time/path after the threshold, exact stop fills, slippage at exit, or guaranteed capped losses.</span>`;
  maxLossSignature=maxLossKey(sr);
}
function calculateMaxLoss(){
  const el=document.getElementById("maxLossResult"),sr=series(pickedLegs()),lows=maxLossRows(sr);
  if(!pickedLegs().length||!lows.length){
    el.textContent="Select at least one portfolio with intraday-low data in the current filters.";maxLossSignature=null;return;
  }
  const coverage=Number(document.getElementById("maxLossCoverage").value);
  const sorted=[...lows].sort((a,b)=>a.loss-b.loss);
  const suggestion=sorted[Math.max(0,Math.ceil(coverage*sorted.length)-1)].loss;
  document.getElementById("maxLossLimit").value=suggestion.toFixed(2);
  analyzeMaxLoss(sr,suggestion);
}
function analyzeMaxProfit(sr=series(pickedLegs()),suggested=null){
  const el=document.getElementById("maxProfitResult"),target=Number(document.getElementById("maxProfitTarget").value);
  const highs=maxProfitRows(sr);
  if(!pickedLegs().length||!highs.length){
    el.textContent="Select at least one portfolio with intraday-high data in the current filters.";maxProfitSignature=null;return;
  }
  const coverage=Number(document.getElementById("maxProfitCoverage").value);
  if(!Number.isFinite(target)||target<=0){
    el.textContent="Enter a profit target greater than zero, or calculate a suggested target first.";maxProfitSignature=null;return;
  }
  const hits=highs.filter(x=>x.profit>=target);
  const worst=[...highs].sort((a,b)=>a.profit-b.profit)[0];
  const recorded=highs.every(x=>x.source==="reported");
  const basis=recorded?"mtQuant’s synchronized full-basket daily Max P&amp;L":"the sum of selected portfolios’ daily favorable highs";
  const targetPnl=target*hits.length;
  const closeTotal=hits.reduce((sum,x)=>sum+x.close,0);
  const closeAvg=hits.length?closeTotal/hits.length:null;
  const sortedCloses=hits.map(x=>x.close).sort((a,b)=>a-b);
  const closeMedian=!sortedCloses.length?null:sortedCloses.length%2
    ? sortedCloses[(sortedCloses.length-1)/2]
    : (sortedCloses[sortedCloses.length/2-1]+sortedCloses[sortedCloses.length/2])/2;
  const outcomes={red:0,largeGiveback:0,partialGiveback:0,slightGiveback:0,at:0,above:0};
  const tolerance=Math.max(0.01,target*0.000001);
  for(const day of hits){
    if(day.close<0)outcomes.red++;
    else if(day.close>target+tolerance)outcomes.above++;
    else if(Math.abs(day.close-target)<=tolerance)outcomes.at++;
    else if(day.close<target*0.50)outcomes.largeGiveback++;
    else if(day.close<target*0.90)outcomes.partialGiveback++;
    else outcomes.slightGiveback++;
  }
  const suggestedText=suggested==null?null:`Suggested target (${(coverage*100).toFixed(0)}% target-hit coverage): ₹${f2(suggested)}. `;
  document.getElementById("maxProfitSuggested").textContent=suggestedText
    ? suggestedText+`Editable target currently: ₹${f2(target)}.`
    : `Editable target: ₹${f2(target)}. Suggested target for ${(coverage*100).toFixed(0)}% target-hit coverage: calculate suggestion.`;
  const hitPct=100*hits.length/highs.length;
  const outcomeText=hits.length
    ? `Among hit days: ${outcomes.red} closed negative; ${outcomes.largeGiveback} closed positive but kept under 50% of the target; ${outcomes.partialGiveback} kept 50–90%; ${outcomes.slightGiveback} kept 90–100%; ${outcomes.at} closed near the target; ${outcomes.above} closed above the target.`
    : "No day in this filtered sample reached the editable target.";
  const worstLabel=recorded?"lowest synchronized reported intraday high":"lowest favorable-high bound";
  el.innerHTML=`${suggestedText?`<b>${suggestedText}</b>`:""}`+
    `<b>Editable target reached or exceeded on ${hits.length} of ${highs.length} days (${hitPct.toFixed(1)}%).</b><br>`+
    `Hypothetical target P&amp;L if each hit day closed exactly at +₹${f2(target)}: ₹${f2(targetPnl)} (${hits.length} &times; +₹${f2(target)}). `+
    `Recorded closing P&amp;L on those same days: total ₹${f2(closeTotal)}, average ₹${f2(closeAvg)}, median ₹${f2(closeMedian)}. `+
    `Average close versus the target: ₹${f2(closeAvg==null?null:closeAvg-target)}; median: ₹${f2(closeMedian==null?null:closeMedian-target)}.<br>`+
    `${outcomeText}<br>`+
    `${worstLabel}: ₹${f2(worst.profit)} on ${dstr(worst.i)}.`+
    `${highs.length<sr.length?` ${sr.length-highs.length} days lacked intraday highs and were excluded.`:""}<br>`+
    `<span class="hint">The suggested target is the ${(100-coverage*100).toFixed(0)}th percentile of ${basis}, so it aims to be reached on the selected share of historical days. ${recorded?"The full-basket high is synchronized.":"For a subset, individual portfolio highs may occur at different times; their sum is an optimistic bound, not observed simultaneous basket P&amp;L."} Intraday-high and closing P&amp;L are daily observations: they do not show the path after the target, exact fills, exit costs at that time, or guaranteed target execution.</span>`;
  maxProfitSignature=maxProfitKey(sr);
}
function calculateMaxProfit(){
  const el=document.getElementById("maxProfitResult"),sr=series(pickedLegs()),highs=maxProfitRows(sr);
  if(!pickedLegs().length||!highs.length){
    el.textContent="Select at least one portfolio with intraday-high data in the current filters.";maxProfitSignature=null;return;
  }
  const coverage=Number(document.getElementById("maxProfitCoverage").value);
  const sorted=[...highs].sort((a,b)=>a.profit-b.profit);
  const index=Math.max(0,Math.ceil((1-coverage)*sorted.length)-1);
  const suggestion=sorted[index].profit;
  if(suggestion<=0){
    document.getElementById("maxProfitTarget").value="";
    document.getElementById("maxProfitSuggested").textContent=`No positive target appears in the ${(coverage*100).toFixed(0)}% target-hit range; the selected historical percentile is ₹${f2(suggestion)}.`;
    el.textContent="A positive target cannot be suggested at this coverage from the current sample. Choose a lower target-hit coverage or enter a target manually.";
    maxProfitSignature=null;return;
  }
  document.getElementById("maxProfitTarget").value=suggestion.toFixed(2);
  analyzeMaxProfit(sr,suggestion);
}
function maxDayPctOfTotal(value,total){
  const v=Number(value), t=Number(total);
  return isFinite(v) && isFinite(t) && Math.abs(t)>1e-12 ? (v/t)*100 : null;
}
function maxDayCell(value,date,total,cls){
  const pct=maxDayPctOfTotal(value,total);
  return `<td class="${cls}">${f2(value)}<span class="d">${dstr(date)}</span><span class="maxDayPct">${pctFmt(pct)}</span></td>`;
}
function bodyCells(s,legs){
  const retPct=pctOnMargin(s.pnl,legs);
  const cagr=cagrOnMargin(s.pnl,legs);
  const ddPct=pctOnMargin(s.dd,legs);
  return [
    `<td class="${sgn(s.pnl)}">${f2(s.pnl)}</td>`,
    `<td class="${retPct==null?"":sgn(retPct)}">${pctFmt(retPct)}</td>`,
    `<td class="${cagr==null?"":sgn(cagr)}">${pctFmt(cagr)}</td>`,
    `<td class="neg dd">${f2(s.dd)} (${s.ddDays})<span class="d">${
        s.ddTo!=null ? dstr(s.ddFrom)+" To "+dstr(s.ddTo) : ""}</span></td>`,
    `<td class="neg">${pctFmt(ddPct)}</td>`,
    `<td class="${sgn(s.sharpe)}">${f2(s.sharpe)}</td>`,
    `<td class="${sgn(s.sortino)}">${f2(s.sortino)}</td>`,
    `<td class="${sgn(s.avg)}">${f2(s.avg)}</td>`,
    maxDayCell(s.maxP,s.maxPd,s.pnl,"pos"),
    maxDayCell(s.maxL,s.maxLd,s.pnl,"neg"),
    `<td>${s.days}</td>`,
    `<td class="pos">${f2(s.winPc)}<span class="d">(${s.win})</span></td>`,
    `<td class="neg">${f2(s.lossPc)}<span class="d">(${s.loss})</span></td>`,
    `<td class="pos">${s.wStreak}</td>`,
    `<td class="neg">${s.lStreak}</td>`,
    `<td class="pos">${f2(s.avgWin)}</td>`,
    `<td class="neg">${f2(s.avgLoss)}</td>`,
    `<td>${f2(s.rr)}</td>`,
    `<td class="${sgn(s.exp)}">${f2(s.exp)}</td>`
  ];
}
/* sort state per table: dir 1 = high-to-low (▼, the default on first click of
   a column), dir -1 = low-to-high (▲). Clicking the same column again flips it. */
let pfSort = {key:null, dir:1};
let stSort = {key:null, dir:1};
const ratioFilters={pf:{sharpe:null,sortino:null},st:{sharpe:null,sortino:null}};
function ratioPass(row,filters){
  return ["sharpe","sortino"].every(key=>{
    const f=filters[key];if(!f)return true;
    const v=row.s[key];if(v==null||!Number.isFinite(v))return false;
    return f.op==="gt" ? v>f.a : f.op==="lt" ? v<f.a : v>=f.a && v<=f.b;
  });
}
function toggleSort(state,key){
  if(state.key===key) state.dir=-state.dir; else { state.key=key; state.dir=1; }
}
function thCell(label,key,state){
  if(key==="dd" && drawdownMode==="intraday")label="Max DD (Intraday Bound)";
  const active = state.key===key;
  const arrow = active ? `<span class="arrow">${state.dir===1?"&#9660;":"&#9650;"}</span>` : "";
  const ratio=key==="sharpe"||key==="sortino";
  return `<th class="sortable${active?" active":""}" data-key="${key}"${ratio?' title="Sort and filter"':''}>${label}${ratio?' &#9662;':''}${arrow}</th>`;
}
function nameSearchTh(label, inputId, placeholder, state){
  const active = state.key==="name";
  const arrow = active ? `<span class="arrow">${state.dir===1?"&#9660;":"&#9650;"}</span>` : "";
  return `<th class="nameHead${active?" active":""}">
    <div class="nameHeadTop"><input type="search" id="${inputId}" class="tblSearch tblHeadSearch"
      placeholder="${placeholder}" autocomplete="off"></div>
    <div class="nameHeadBottom" data-name-sort="1">${label}${arrow}</div>
  </th>`;
}
function sortRows(rows,state){
  if(!state.key) return rows;
  const key=state.key;
  rows.sort((a,b)=>{
    const av = key==="name" ? a.name : a.s[key], bv = key==="name" ? b.name : b.s[key];
    let c;
    if(key==="name") c = String(av).localeCompare(String(bv));
    else c = (av==null?-Infinity:av) - (bv==null?-Infinity:bv);
    return state.dir===1 ? -c : c;
  });
  return rows;
}
const ratioPopup=document.createElement("div");
ratioPopup.className="ratioPopup";ratioPopup.hidden=true;
ratioPopup.setAttribute("role","dialog");
document.body.appendChild(ratioPopup);
function openRatioPopup(scope,key,anchor){
  const f=ratioFilters[scope][key], state=scope==="pf"?pfSort:stSort;
  ratioPopup.innerHTML=`<strong>${key==="sharpe"?"Sharpe":"Sortino"} Ratio</strong>
    <div class="mini"><button type="button" data-sort="desc">High to low</button><button type="button" data-sort="asc">Low to high</button></div>
    <label>Filter</label><select id="ratioOp"><option value="none">All values</option><option value="gt">Greater than</option><option value="lt">Less than</option><option value="between">In between</option></select>
    <label>Value</label><input id="ratioA" type="number" step="any" placeholder="Enter value">
    <label id="ratioBLabel">Upper value</label><input id="ratioB" type="number" step="any" placeholder="Enter upper value">
    <div class="mini"><button type="button" data-action="apply">Apply</button><button type="button" data-action="clear">Clear</button><button type="button" data-action="close">Close</button></div>`;
  const op=ratioPopup.querySelector("#ratioOp"),a=ratioPopup.querySelector("#ratioA"),b=ratioPopup.querySelector("#ratioB");
  op.value=f?.op||"none";a.value=f?.a??"";b.value=f?.b??"";
  const sync=()=>{const show=op.value==="between";b.hidden=!show;ratioPopup.querySelector("#ratioBLabel").hidden=!show;};
  op.onchange=sync;sync();
  ratioPopup.querySelectorAll("[data-sort]").forEach(btn=>btn.onclick=()=>{
    state.key=key;state.dir=btn.dataset.sort==="desc"?1:-1;ratioPopup.hidden=true;render();
  });
  ratioPopup.querySelector('[data-action="apply"]').onclick=()=>{
    if(op.value==="none")ratioFilters[scope][key]=null;
    else{
      const lo=Number(a.value),hi=Number(b.value);
      if(a.value===""||!Number.isFinite(lo)||(op.value==="between"&&(b.value===""||!Number.isFinite(hi)||hi<lo))){
        alert("Enter valid values; the upper value must be at least the lower value.");return;
      }
      ratioFilters[scope][key]={op:op.value,a:lo,b:hi};
    }
    ratioPopup.hidden=true;render();
  };
  ratioPopup.querySelector('[data-action="clear"]').onclick=()=>{ratioFilters[scope][key]=null;ratioPopup.hidden=true;render();};
  ratioPopup.querySelector('[data-action="close"]').onclick=()=>{ratioPopup.hidden=true;};
  const rect=anchor.getBoundingClientRect();
  ratioPopup.style.left=Math.max(8,Math.min(rect.left,window.innerWidth-250))+"px";
  ratioPopup.style.top=Math.max(8,Math.min(rect.bottom+4,window.innerHeight-285))+"px";
  ratioPopup.hidden=false;op.focus();
}
document.addEventListener("click",e=>{if(!ratioPopup.hidden&&!ratioPopup.contains(e.target)&&!e.target.closest('th[data-key="sharpe"],th[data-key="sortino"]'))ratioPopup.hidden=true;});
document.addEventListener("keydown",e=>{if(e.key==="Escape")ratioPopup.hidden=true;});
let pfAllNames=[], stAllNames=[];   // every row currently in each table, regardless of the "selected only" filter
let pfSearchTerm="", stSearchTerm="";
function nameMatchesSearch(name, term){
  const parts=term.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if(!parts.length) return true;
  const n=String(name).toLowerCase();
  return parts.every(p=>n.includes(p));
}
function pfNameMatches(name){ return nameMatchesSearch(name, pfSearchTerm); }
function stNameMatches(name){ return nameMatchesSearch(name, stSearchTerm); }
function updateToolbar(prefix, rowSel, showOnly){
  const toggleBtn=document.getElementById(prefix+"ToggleBtn");
  if(toggleBtn) toggleBtn.classList.toggle("on", showOnly);
  const cntEl=document.getElementById(prefix+"SelCount");
  if(cntEl) cntEl.textContent = rowSel.size ? `${rowSel.size} selected` : "";
}
function drawTables(){
  /* Select is a scratch selection and only becomes a dashboard filter when the
     existing "selected only" button is ON.  Unselect is different: it removes
     the row from calculations immediately, but the row itself stays visible. */

  /* Keep unselected strategies and their child portfolios visible, while
     pickedLegs() excludes them from basket calculations. */
  const tagsForPf = displayTags().filter(t=>selectedTypeFilter()==="all"||tagType(t)===selectedTypeFilter());
  /* ORIGINAL Remove must still physically remove the portfolio row from this table.
     NEW Unselect does not: it stays visible with the red strike line. */
  const pfCandidates = tagsForPf.flatMap(t=>legsOf(t).filter(L=>!legOff.has(L)));
  const rexRoot=name=>name.replace(/_REX\d*$/i,"");
  const pfGroups=new Map();
  const pfGroupTags=new Map();
  for(const L of pfCandidates){
    const root=mergeRexPortfolios?rexRoot(L):L;
    if(!pfGroups.has(root))pfGroups.set(root,[]);
    pfGroups.get(root).push(L);
  }
  for(const t of tagsForPf) for(const L of legsOf(t).filter(L=>!legOff.has(L))){
    const root=mergeRexPortfolios?rexRoot(L):L;
    if(!pfGroupTags.has(root))pfGroupTags.set(root,new Set());
    pfGroupTags.get(root).add(t);
  }
  pfRows = [...pfGroups.entries()].map(([name,groupLegs])=>{
    const st=stats(series(groupLegs));
    st.returnPct=pctOnMargin(st.pnl,groupLegs.length); st.cagr=cagrOnMargin(st.pnl,groupLegs.length); st.ddPct=pctOnMargin(st.dd,groupLegs.length);
    return {name, s:st, legs:groupLegs.length, groupLegs, tags:[...(pfGroupTags.get(name)||[])]};
  });
  pfRows=pfRows.filter(r=>ratioPass(r,ratioFilters.pf));
  const pfTagChoices=[...new Set(pfRows.flatMap(r=>r.tags))].sort((a,b)=>a.localeCompare(b));
  const pfTagSelect=document.getElementById("pfTagFilter");
  pfTagSelect.innerHTML=`<option value="">All tags</option>${pfTagChoices.map(t=>`<option value="${t.replace(/&/g,"&amp;").replace(/\"/g,"&quot;").replace(/</g,"&lt;")}">${t}</option>`).join("")}`;
  if(pfTagFilter && !pfTagChoices.includes(pfTagFilter)) pfTagFilter="";
  pfTagSelect.value=pfTagFilter;
  pfTagSelect.onchange=e=>{pfTagFilter=e.target.value;render();};
  sortRows(pfRows,pfSort);
  let pfShown = pfShowSelOnly ? pfRows.filter(r=>r.groupLegs.some(L=>pfRowSel.has(L))) : pfRows;
  pfShown = pfShown.filter(r=>pfNameMatches(r.name) && (!pfTagFilter || r.tags.includes(pfTagFilter)));
  pfAllNames = pfShown.map(r=>r.name);
  const shownPfCount = pfShown.length;
  let h=`<thead><tr>${nameSearchTh("Portfolio Name","pfSearch","Search portfolio...",pfSort)}<th>Strategy Tag</th>${
        thCell(COLS[0].l,COLS[0].k,pfSort)}${thCell(COLS[1].l,COLS[1].k,pfSort)}<th>Select</th><th>Unselect</th><th>Action</th><th>Open</th>${
        COLS.slice(2).map(c=>thCell(c.l,c.k,pfSort)).join("")}</tr></thead><tbody>`;
  for(const row of pfShown){
    const parentUnselected=row.groupLegs.every(L=>tagUnsel.has(legTag[L]));
    const c=bodyCells(row.s,row.legs), checked=row.groupLegs.some(L=>pfRowSel.has(L)), unselected=parentUnselected||row.groupLegs.every(L=>pfUnsel.has(L));
    const href = D.legFiles && D.legFiles[row.name];
    const r3=loss3mInfo(row.groupLegs);
    const rowCls=[r3.loss ? "loss3m-row" : "", unselected ? "unselected-row" : ""].filter(Boolean).join(" ");
    const nameCls=r3.loss ? "name loss3m-name" : "name";
    const mergedNames=row.groupLegs.length>1?`<span class="d">${row.groupLegs.join(", ")}</span>`:"";
    h += `<tr class="${rowCls}"><td class="${nameCls}">${row.name}${mergedNames}${loss3mBadge(row.groupLegs)}</td><td>${row.tags.join(", ")||"&ndash;"}</td>${c[0]}${c[1]}` +
         `<td class="selcol"><input type="checkbox" class="rowSel" data-name="${row.name}" ${checked?"checked":""}></td>` +
         `<td class="unselcol"><input type="checkbox" class="rowUnsel" data-name="${row.name}" ${unselected?"checked":""} ${parentUnselected?'disabled title="Restore the strategy tag first"':''}></td>` +
         `<td><button class="rmBtn" data-legs="${row.groupLegs.join("|")}">${row.groupLegs.length>1?"remove group":"remove"}</button></td>` +
         `<td>${href?`<a class="openLink" href="${href}" target="_blank" rel="noopener" aria-label="Open ${row.name}" title="Open ${row.name}">&#8599;</a>`:`<span class="d">&ndash;</span>`}</td>${
         c.slice(2).join("")}</tr>`;
  }
  document.getElementById("pfTable").innerHTML = h+"</tbody>";
  const removedTotal = legOff.size;
  document.getElementById("pfTitle").innerHTML =
    `Portfolio Wise Breakup (${shownPfCount})` + (mergeRexPortfolios?" — _REX merged":"") + (removedTotal ? ` &mdash; ${removedTotal} removed` : "");
  updateToolbar("pf", pfRowSel, pfShowSelOnly);

  /* Strategy rows use displayTags(), not effectiveTags(), so a NEW-Unselected
     strategy remains visible with a red strike-through. Original Remove still
     behaves exactly as before by removing the tag from picked. */
  const tags = displayTags();
  let stRows=[];
  for(const t of tags){
    const rawActive=activeLegsRawOf(t), rowLegs=displayLegsOfTag(t);
    const removed = legsOf(t).filter(L=>legOff.has(L)).length;
    const unselectedPf = legsOf(t).filter(L=>pfUnsel.has(L)).length;
    const notSel = pfShowSelOnly ? rawActive.length-rowLegs.length : 0;
    const pfTxt = (rowLegs.length ? rowLegs.join(", ") : `<em>none active</em>`) +
      (removed ? `<span class="d">${removed} of ${legsOf(t).length} removed</span>` : "") +
      (unselectedPf ? `<span class="d">${unselectedPf} of ${legsOf(t).length} unselected</span>` : "") +
      (notSel ? `<span class="d">${notSel} not in portfolio selection</span>` : "");
    const tagSr=series(rowLegs),st=stats(tagSr);
    st.returnPct=pctOnMargin(st.pnl,rowLegs.length);
    st.cagr=cagrOnMargin(st.pnl,rowLegs.length);
    st.ddPct=pctOnMargin(st.dd,rowLegs.length);
    const riskVisible=!!document.getElementById("showRiskFlags")?.checked;
    stRows.push({name:t, pf:pfTxt, s:st, legs:rowLegs.length, riskFlags:riskVisible?riskFlagsHtml(st,rowLegs.length,tagSr):""});
  }
  stRows=stRows.filter(r=>ratioPass(r,ratioFilters.st));
  sortRows(stRows,stSort);
  stRows = stRows.filter(r=>stNameMatches(r.name));
  stAllNames = stRows.map(r=>r.name);
  let s=`<thead><tr>${nameSearchTh("Strategy Name","stSearch","Search strategy...",stSort)}<th class="riskFlagsCol">Risk flags</th><th>Portfolios</th>${
        thCell(COLS[0].l,COLS[0].k,stSort)}${thCell(COLS[1].l,COLS[1].k,stSort)}<th>Select</th><th>Unselect</th><th>Action</th><th>Open</th>${
        COLS.slice(2).map(c=>thCell(c.l,c.k,stSort)).join("")}</tr></thead><tbody>`;
  for(const row of stRows){
    const c=bodyCells(row.s,row.legs), checked=stRowSel.has(row.name), unselected=tagUnsel.has(row.name);
    const href = D.tagFiles && D.tagFiles[row.name];
    const rowLegs=displayLegsOfTag(row.name);
    const r3=loss3mInfo(rowLegs);
    const rowCls=[r3.loss ? "loss3m-row" : "", unselected ? "unselected-row" : ""].filter(Boolean).join(" ");
    const nameCls=r3.loss ? "name loss3m-name" : "name";
    const assignedType=tagType(row.name),isManual=!!manualTagType(row.name);
    const typeLabel=assignedType==="trend"?"T":assignedType==="nontrend"?"NT":"?";
    const slInfo=D.tagSlTypes?.[normalizedTag(row.name)];
    const typeTitle=`${isManual?"Manual override":slInfo?`Auto-assigned from highest leg SL ${slInfo.maxLegSl}% (45% cutoff; settings fetched ${D.tagSlFetched||"unknown"})`:"No percentage leg SL found in saved settings"}: ${assignedType==="trend"?"Trend":assignedType==="nontrend"?"Non-trend":"Unclassified"}. Click to toggle Trend / Non-trend.`;
    const typeButton=`<button type="button" class="typeToggle ${assignedType}" data-type-tag="${row.name}" title="${typeTitle}" aria-label="${row.name}: ${typeTitle}">${typeLabel}</button>`;
    s += `<tr class="${rowCls}"><td class="${nameCls}">${row.name}${typeButton}${loss3mBadge(rowLegs)}</td><td class="riskFlagsCell riskFlagsCol">${row.riskFlags}</td><td class="pf">${row.pf}</td>${c[0]}${c[1]}` +
         `<td class="selcol"><input type="checkbox" class="rowSel" data-name="${row.name}" ${checked?"checked":""}></td>` +
         `<td class="unselcol"><input type="checkbox" class="rowUnsel" data-name="${row.name}" ${unselected?"checked":""}></td>` +
         `<td><button class="rmBtn2" data-tag="${row.name}">remove</button></td>` +
         `<td>${href?`<a class="openLink" href="${href}" target="_blank" rel="noopener" aria-label="Open ${row.name}" title="Open ${row.name}">&#8599;</a>`:`<span class="d">&ndash;</span>`}</td>${
         c.slice(2).join("")}</tr>`;
  }
  document.getElementById("stTable").innerHTML = s+"</tbody>";
  document.getElementById("stTitle").textContent = `Strategy Wise Breakup (${stRows.length})`;
  updateToolbar("st", stRowSel, stShowSelOnly);

  /* Header searches live inside <thead>, so render() recreates them.
     Restore the text and caret after recalculating the dashboard. */
  const pfSearchEl=document.getElementById("pfSearch");
  if(pfSearchEl){
    pfSearchEl.value=pfSearchTerm;
    pfSearchEl.oninput=e=>{
      pfSearchTerm=e.target.value.toLowerCase();
      const caret=e.target.selectionStart ?? pfSearchTerm.length;
      render();
      const next=document.getElementById("pfSearch");
      if(next){
        next.focus();
        try{ next.setSelectionRange(caret,caret); }catch(_){}
      }
    };
    pfSearchEl.onclick=e=>e.stopPropagation();
  }
  const stSearchEl=document.getElementById("stSearch");
  if(stSearchEl){
    stSearchEl.value=stSearchTerm;
    stSearchEl.oninput=e=>{
      stSearchTerm=e.target.value.toLowerCase();
      const caret=e.target.selectionStart ?? stSearchTerm.length;
      render();
      const next=document.getElementById("stSearch");
      if(next){
        next.focus();
        try{ next.setSelectionRange(caret,caret); }catch(_){}
      }
    };
    stSearchEl.onclick=e=>e.stopPropagation();
  }

  /* Return the leg count in the current dashboard calculation set. */
  return pickedLegs().length;
}

/* ---------- charts ---------- */
/* Charts render two sibling pieces: a scrollable/zoomable/pannable "plot" (the
   bars or lines) and a fixed-width "axis" column of value labels that never
   scrolls, zooms, or pans with it — dragging or zooming the chart must not
   move the axis. */
const AXIS_W = 62;
function axisSvg(lo,hi,y,H,badge){
  let s=`<svg width="${AXIS_W}" height="${H}" viewBox="0 0 ${AXIS_W} ${H}">`;
  for(let i=0;i<=5;i++){ const yy=y(lo+(hi-lo)*i/5);
    s+=`<text x="6" y="${yy+4}" font-size="10.5" fill="#7a8a80">${f2(lo+(hi-lo)*i/5)}</text>`; }
  if(badge){
    s+=`<rect x="2" y="${badge.y-9}" width="58" height="17" rx="2" fill="${badge.color}"/>`
     + `<text x="31" y="${badge.y+3.5}" font-size="10.5" fill="#fff" text-anchor="middle">${badge.text}</text>`;
  }
  s+=`<g id="cxbadge" style="display:none">
        <rect x="2" y="0" width="58" height="17" rx="2" fill="#2c3e50"/>
        <text x="31" y="3.5" font-size="10.5" fill="#fff" text-anchor="middle"></text>
      </g>`;
  return s+`</svg>`;
}
function barChart(pairs,labelFor){
  const n=pairs.length; if(!n) return null;
  const bw=Math.max(4,Math.min(14,Math.floor(1100/n))), gap=Math.max(1,Math.round(bw*0.25));
  const W=Math.max(1100,n*(bw+gap)+20), H=330, T=12, B=42, ih=H-T-B;
  let lo=0,hi=0; for(const [,v] of pairs){ lo=Math.min(lo,v); hi=Math.max(hi,v); }
  if(hi===lo) hi=lo+1;
  const y=v=>T+ih-((v-lo)/(hi-lo))*ih, y0=y(0);
  let s=`<svg id="cxsvg" width="100%" height="${H}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">`;
  for(let i=0;i<=5;i++){ const yy=y(lo+(hi-lo)*i/5);
    s+=`<line x1="0" x2="${W}" y1="${yy}" y2="${yy}" stroke="#e6ebe8"/>`; }
  s+=`<line x1="0" x2="${W}" y1="${y0}" y2="${y0}" stroke="#b9c7bf" stroke-dasharray="3 3"/>`;
  pairs.forEach(([i,v],k)=>{
    const x=k*(bw+gap)+4, yv=y(v);
    s+=`<rect x="${x}" y="${Math.min(yv,y0)}" width="${bw}" height="${Math.max(1,Math.abs(y0-yv))}"
        fill="${v>=0?"#5cb85c":"#e74c3c"}" stroke="${v>=0?"#3d8b3d":"#c0392b"}" stroke-width=".6">
        <title>${labelFor(i)}: ${f2(v)}</title></rect>`;
  });
  s+=`<line id="cxline" x1="0" y1="${T}" x2="0" y2="${H-B}" stroke="#888" stroke-dasharray="4 3" style="display:none"/>`;
  s+=`</svg>`;
  const total = pairs.reduce((a,[,v])=>a+v,0);
  const axis = axisSvg(lo,hi,y,H,{y:y(total), color: total>=0?"#0b8457":"#c0392b", text:f2(total)});
  const wire = (scrollC, axisC, tip, wrapEl) => {
    const svg = scrollC.querySelector("svg"), line = svg.querySelector("#cxline");
    const badgeG = axisC.querySelector("#cxbadge"), badgeR = badgeG.querySelector("rect"), badgeT = badgeG.querySelector("text");
    scrollC.addEventListener("mousemove", e=>{
      const rect = scrollC.getBoundingClientRect();
      const scaleX = svg.getBoundingClientRect().width / W;
      const localX = (e.clientX-rect.left+scrollC.scrollLeft)/scaleX;
      let k = Math.round((localX-4)/(bw+gap));
      k = Math.max(0, Math.min(n-1, k));
      const [i,v] = pairs[k];
      const cx = k*(bw+gap)+4+bw/2;
      line.setAttribute("x1",cx); line.setAttribute("x2",cx); line.style.display="";
      badgeG.style.display="";
      badgeR.setAttribute("y", y(v)-9); badgeT.setAttribute("y", y(v)+3.5);
      badgeT.textContent = f2(v); badgeR.setAttribute("fill", v>=0?"#0b8457":"#2c3e50");
      const wrapRect = wrapEl.getBoundingClientRect();
      tip.style.display = "block";
      tip.innerHTML = `<div class="v ${v>=0?"pos":"neg"}">${f2(v)}</div><div class="d">${labelFor(i)}</div>`;
      let leftPx = (e.clientX-wrapRect.left)+14, tw=tip.offsetWidth;
      if(leftPx+tw > wrapEl.clientWidth) leftPx = (e.clientX-wrapRect.left)-tw-14;
      tip.style.left = leftPx+"px";
      tip.style.top = Math.max(2,(e.clientY-wrapRect.top)-50)+"px";
    });
    scrollC.addEventListener("mouseleave", ()=>{
      line.style.display="none"; badgeG.style.display="none"; tip.style.display="none";
    });
  };
  return {plot:s, axis, wire};
}
function lineChart(pairs,fill){
  const n=pairs.length; if(!n) return null;
  const W=Math.max(1100,n*3+20), H=330, T=12, B=42, ih=H-T-B, iw=W-8;
  let lo=0,hi=0; for(const [,v] of pairs){ lo=Math.min(lo,v); hi=Math.max(hi,v); }
  if(hi===lo) hi=lo+1;
  const x=k=>4+k*(iw/Math.max(1,n-1)), y=v=>T+ih-((v-lo)/(hi-lo))*ih;
  let s=`<svg id="cxsvg" width="100%" height="${H}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">`;
  for(let i=0;i<=5;i++){ const yy=y(lo+(hi-lo)*i/5);
    s+=`<line x1="0" x2="${W}" y1="${yy}" y2="${yy}" stroke="#e6ebe8"/>`; }
  const pts=pairs.map(([,v],k)=>`${x(k)},${y(v)}`).join(" ");
  if(fill) s+=`<polygon points="${x(0)},${y(0)} ${pts} ${x(n-1)},${y(0)}"
      fill="rgba(231,76,60,.18)"/>`;
  s+=`<polyline points="${pts}" fill="none" stroke="${fill?"#c0392b":"#0b8457"}" stroke-width="1.6"/>`;
  s+=`<line id="cxline" x1="0" y1="${T}" x2="0" y2="${H-B}" stroke="#888" stroke-dasharray="4 3" style="display:none"/>`;
  s+=`</svg>`;
  const last=pairs[n-1][1];
  const axis = axisSvg(lo,hi,y,H,{y:y(last), color: fill?"#c0392b":"#0b8457", text:f2(last)});
  const wire = (scrollC, axisC, tip, wrapEl) => {
    const svg = scrollC.querySelector("svg"), line = svg.querySelector("#cxline");
    const badgeG = axisC.querySelector("#cxbadge"), badgeR = badgeG.querySelector("rect"), badgeT = badgeG.querySelector("text");
    scrollC.addEventListener("mousemove", e=>{
      const rect = scrollC.getBoundingClientRect();
      const scaleX = svg.getBoundingClientRect().width / W;
      const localX = (e.clientX-rect.left+scrollC.scrollLeft)/scaleX;
      let k = Math.round((localX-4)/(iw/Math.max(1,n-1)));
      k = Math.max(0, Math.min(n-1, k));
      const [i,v] = pairs[k];
      const cx = x(k);
      line.setAttribute("x1",cx); line.setAttribute("x2",cx); line.style.display="";
      badgeG.style.display="";
      badgeR.setAttribute("y", y(v)-9); badgeT.setAttribute("y", y(v)+3.5);
      badgeT.textContent = f2(v); badgeR.setAttribute("fill", v>=0?"#0b8457":"#2c3e50");
      const wrapRect = wrapEl.getBoundingClientRect();
      tip.style.display = "block";
      tip.innerHTML = `<div class="v ${v>=0?"pos":"neg"}">${f2(v)}</div><div class="d">${dstr(i)}</div>`;
      let leftPx = (e.clientX-wrapRect.left)+14, tw=tip.offsetWidth;
      if(leftPx+tw > wrapEl.clientWidth) leftPx = (e.clientX-wrapRect.left)-tw-14;
      tip.style.left = leftPx+"px";
      tip.style.top = Math.max(2,(e.clientY-wrapRect.top)-50)+"px";
    });
    scrollC.addEventListener("mouseleave", ()=>{
      line.style.display="none"; badgeG.style.display="none"; tip.style.display="none";
    });
  };
  return {plot:s, axis, wire};
}
const CORR_ALERT_THRESHOLD = 0.85;
const CORR_WARN_THRESHOLD = 0.70;
const ROLL_WINDOWS = [30, 60];

/* Build a daily P&L vector for one strategy over the CURRENT filters.
   A day with no qualifying trade is deliberately represented as 0. This makes
   the correlation answer "do these strategies make money on the same days?"
   rather than silently dropping non-trading days. */
function tagDailyVector(t, lo=dmin, hi=dmax, start=dateStartIdx, end=dateEndIdx){
  const legs=effectiveLegsOfTag(t), out=[];
  for(let i=start;i<=end;i++){
    if(!weekdayPass(i) || !vixPass(i) || !decayPass(i)) continue;
    let v=0;
    for(const L of legs){
      const x=D.series[L]?.[i];
      if(x==null) continue;
      const d=dteOf(L,i);
     if(d<lo || d>hi || removedDates.has(D.dates[i]) || !straddlePricePass(i,d)) continue;
      v+=x - (D.turnover[L]?.[i] ?? 0)*(slippage/100+brokeragePerCr/10000000);
    }
    out.push(v);
  }
  return out;
}

function pearson(xs,ys){
  const n=Math.min(xs.length,ys.length);
  if(n<3) return null;
  let mx=0,my=0;
  for(let i=0;i<n;i++){mx+=xs[i];my+=ys[i];}
  mx/=n; my/=n;
  let sxy=0,sxx=0,syy=0;
  for(let i=0;i<n;i++){
    const dx=xs[i]-mx,dy=ys[i]-my;
    sxy+=dx*dy;sxx+=dx*dx;syy+=dy*dy;
  }
  return (sxx&&syy) ? sxy/Math.sqrt(sxx*syy) : null;
}

function correlationPairs(){
  const tags=effectiveTags(), vecs={};
  for(const t of tags) vecs[t]=tagDailyVector(t);
  const pairs=[];
  for(let ai=0;ai<tags.length;ai++) for(let bi=ai+1;bi<tags.length;bi++){
    const a=tags[ai],b=tags[bi],c=pearson(vecs[a],vecs[b]);
    if(c!=null) pairs.push({a,b,c,n:vecs[a].length});
  }
  return pairs.sort((x,y)=>Math.abs(y.c)-Math.abs(x.c));
}

function rollingCorrelation(a,b,window){
  const va=tagDailyVector(a),vb=tagDailyVector(b);
  if(va.length<window || vb.length<window) return null;
  return pearson(va.slice(-window),vb.slice(-window));
}

function diversificationScore(){
  const pairs=correlationPairs().filter(p=>p.c!=null);
  if(!pairs.length) return null;
  const avg=pairs.reduce((s,p)=>s+Math.abs(p.c),0)/pairs.length;
  return Math.max(0,Math.min(100,100*(1-avg)));
}

function riskContributionRows(){
  const tags=effectiveTags();
  if(tags.length<2) return [];
  const V=tags.map(t=>tagDailyVector(t));
  const n=V[0]?.length||0;
  if(n<3) return [];
  const means=V.map(v=>v.reduce((s,x)=>s+x,0)/n);
  const cov=Array.from({length:tags.length},()=>Array(tags.length).fill(0));
  for(let i=0;i<tags.length;i++) for(let j=0;j<tags.length;j++){
    let s=0; for(let k=0;k<n;k++) s+=(V[i][k]-means[i])*(V[j][k]-means[j]);
    cov[i][j]=s/(n-1);
  }
  const rc=[];
  let total=0;
  for(let i=0;i<tags.length;i++){
    let x=0; for(let j=0;j<tags.length;j++) x+=cov[i][j];
    const raw=Math.abs(x);
    rc.push({tag:tags[i],raw,vol:Math.sqrt(Math.max(0,cov[i][i]))});
    total+=raw;
  }
  if(!total) return rc.map(r=>({...r,pct:0}));
  return rc.map(r=>({...r,pct:100*r.raw/total})).sort((a,b)=>b.pct-a.pct);
}

function lossOverlapRows(){
  const tags=effectiveTags();
  if(tags.length<2)return [];
  const vectors=Object.fromEntries(tags.map(t=>[t,tagDailyVector(t)]));
  const rows=[];
  for(let a=0;a<tags.length;a++)for(let b=a+1;b<tags.length;b++){
    let both=0,lossA=0,lossB=0;
    for(let i=0;i<vectors[tags[a]].length;i++){
      const x=vectors[tags[a]][i],y=vectors[tags[b]][i];
      if(x<0)lossA++;if(y<0)lossB++;if(x<0&&y<0)both++;
    }
    rows.push({a:tags[a],b:tags[b],both,rateA:lossA?100*both/lossA:0,rateB:lossB?100*both/lossB:0});
  }
  return rows.sort((x,y)=>y.both-x.both||Math.max(y.rateA,y.rateB)-Math.max(x.rateA,x.rateB));
}

function worstDrawdownTagRows(){
  const tags=effectiveTags();
  if(tags.length<2)return {rows:[],date:null,total:0,source:""};
  const vectors=Object.fromEntries(tags.map(t=>[t,tagDailyVector(t)]));
  const n=vectors[tags[0]]?.length||0;
  if(n<2)return {rows:[],date:null,total:0,source:""};
  let cum=0,peak=0,worst=0,worstIndex=-1;
  for(let i=0;i<n;i++){
    cum+=tags.reduce((s,t)=>s+vectors[t][i],0);peak=Math.max(peak,cum);
    const dd=cum-peak;if(dd<worst){worst=dd;worstIndex=i;}
  }
  if(worstIndex<0)return {rows:[],date:null,total:0,source:""};
  const contributions=tags.map(t=>({tag:t,loss:Math.max(0,-vectors[t][worstIndex])}));
  const total=contributions.reduce((s,r)=>s+r.loss,0);
  const rows=contributions.map(r=>({...r,pct:total?100*r.loss/total:0}))
    .filter(r=>r.loss>0).sort((a,b)=>b.loss-a.loss);
  return {rows,date:datesForRisk()[worstIndex],total,source:"daily close P&L on the basket's worst close-to-peak drawdown day"};
}
function datesForRisk(){
  const out=[];
  for(let i=dateStartIdx;i<=dateEndIdx;i++)if(weekdayPass(i)&&vixPass(i)&&decayPass(i))out.push(D.dates[i]);
  return out;
}

function correlationClass(c){
  if(c==null) return "neutral";
  if(Math.abs(c)>=CORR_ALERT_THRESHOLD) return "danger";
  if(Math.abs(c)>=CORR_WARN_THRESHOLD) return "warn";
  return "good";
}

function drawCorrelationAlert(){
  const el=document.getElementById("corrAlert"); if(!el) return;
  const tags=effectiveTags();
  if(tags.length<2){
    el.className="corrAlert ok";
    el.innerHTML=`<div class="ico">ℹ️</div><div><div class="ctitle">Correlation alert</div><div class="ctext">Select at least two strategy tags to check for redundancy.</div></div>`;
    return;
  }
  const pairs=correlationPairs();
  const high=pairs.filter(p=>Math.abs(p.c)>=CORR_ALERT_THRESHOLD);
  const warn=pairs.filter(p=>Math.abs(p.c)>=CORR_WARN_THRESHOLD && Math.abs(p.c)<CORR_ALERT_THRESHOLD);
  if(!high.length){
    el.className=warn.length ? "corrAlert warn" : "corrAlert ok";
    const text=warn.length
      ? `${warn.length} pair${warn.length===1?"":"s"} are above ${CORR_WARN_THRESHOLD.toFixed(2)} but below the high-redundancy threshold.`
      : `No selected tag pair has absolute Pearson daily-P&L correlation of ${CORR_ALERT_THRESHOLD.toFixed(2)} or higher.`;
    el.innerHTML=`<div class="ico">${warn.length?"⚠️":"✓"}</div><div><div class="ctitle">${warn.length?"Moderate correlation detected":"No highly correlated strategy tags detected"}</div><div class="ctext">${text} Non-trading days are treated as zero P&L, and the alert follows the current DTE, date and portfolio filters.</div></div>`;
    return;
  }
  const pairHtml=high.slice(0,6).map(p=>{
    const r30=rollingCorrelation(p.a,p.b,30), r60=rollingCorrelation(p.a,p.b,60);
    return `<span class="corrPair"><b>${p.a}</b> ↔ <b>${p.b}</b>: <strong>${p.c.toFixed(2)}</strong>${r30==null?"":` · 30D ${r30.toFixed(2)}`}${r60==null?"":` · 60D ${r60.toFixed(2)}`}</span>`;
  }).join("");
  el.className="corrAlert high";
  el.innerHTML=`<div class="ico">⚠️</div><div><div class="ctitle">HIGH REDUNDANCY — ${high.length} pair${high.length===1?"":"s"}</div><div class="ctext">Absolute Pearson daily-P&L correlation ≥ ${CORR_ALERT_THRESHOLD.toFixed(2)}. Review these strategies before treating them as independent sources of return.</div><div class="corrPairs">${pairHtml}</div></div>`;
}

function drawRiskDiversification(){
  const el=document.getElementById("riskPanel"); if(!el) return;
  const tags=effectiveTags(), pairs=correlationPairs(), score=diversificationScore(), rc=riskContributionRows();
  const overlap=lossOverlapRows(), worst=worstDrawdownTagRows();
  if(tags.length<2){ el.innerHTML=`<div class="empty">Select at least two strategy tags for diversification analysis.</div>`; return; }
  const scoreClass=score==null?"neutral":score>=75?"good":score>=55?"warn":"danger";
  const scoreText=score==null?"-":score.toFixed(0)+" / 100";
  const topPairs=pairs.slice(0,5).map(p=>{
    const cls=correlationClass(p.c);
    const r30=rollingCorrelation(p.a,p.b,30),r60=rollingCorrelation(p.a,p.b,60);
    return `<tr><td>${p.a}</td><td>${p.b}</td><td class="${cls}">${p.c.toFixed(2)}</td><td>${r30==null?"-":r30.toFixed(2)}</td><td>${r60==null?"-":r60.toFixed(2)}</td></tr>`;
  }).join("");
  const topRisk=rc.slice(0,5).map(r=>`<tr><td>${r.tag}</td><td>${r.pct.toFixed(1)}%</td><td>${f2(r.vol)}</td></tr>`).join("");
  const topOverlap=overlap.slice(0,8).map(r=>`<tr><td>${r.a}</td><td>${r.b}</td><td>${r.both}</td><td>${r.rateA.toFixed(1)}%</td><td>${r.rateB.toFixed(1)}%</td></tr>`).join("");
  const worstRows=worst.rows.slice(0,8).map(r=>`<tr><td>${r.tag}</td><td>${f2(-r.loss)}</td><td>${r.pct.toFixed(1)}%</td></tr>`).join("");
  el.innerHTML=`<div class="riskGrid">
    <div class="riskScore ${scoreClass}"><div class="riskLabel">Diversification Score</div><div class="riskValue">${scoreText}</div><div class="riskNote">Higher = less redundant. Based on average absolute pairwise daily-P&L correlation.</div></div>
    <div class="riskBox"><div class="riskTitle">Most correlated pairs</div><div class="riskTableWrap"><table class="riskTable"><thead><tr><th>Strategy A</th><th>Strategy B</th><th>Full</th><th>30D</th><th>60D</th></tr></thead><tbody>${topPairs||`<tr><td colspan="5">No usable pairs</td></tr>`}</tbody></table></div></div>
    <div class="riskBox"><div class="riskTitle">Risk concentration</div><div class="riskTableWrap"><table class="riskTable"><thead><tr><th>Strategy</th><th>Risk share</th><th>Daily vol</th></tr></thead><tbody>${topRisk||`<tr><td colspan="3">No usable risk data</td></tr>`}</tbody></table></div><div class="riskNote">Risk share uses the absolute variance contribution of each selected strategy's daily P&L.</div></div>
    <div class="riskBox"><div class="riskTitle">Shared losing days</div><div class="riskTableWrap"><table class="riskTable"><thead><tr><th>Strategy A</th><th>Strategy B</th><th>Both lose</th><th>Of A loss days</th><th>Of B loss days</th></tr></thead><tbody>${topOverlap||`<tr><td colspan="5">No shared losing days in the current filters</td></tr>`}</tbody></table></div><div class="riskNote">A day counts as a loss when that tag's filtered net daily P&amp;L is below zero. Dates with no trade count as zero.</div></div>
    <div class="riskBox"><div class="riskTitle">Tags losing on worst basket DD day ${worst.date?`(${worst.date})`:""}</div><div class="riskTableWrap"><table class="riskTable"><thead><tr><th>Strategy</th><th>Loss that day</th><th>Share of tag losses</th></tr></thead><tbody>${worstRows||`<tr><td colspan="3">No negative close-to-peak drawdown found</td></tr>`}</tbody></table></div><div class="riskNote">Basket DD ${f2(worst.total)}. Attribution is by closing daily P&amp;L on the worst drawdown day; this does not claim synchronized intraday attribution.</div></div>
  </div>`;
}

function corrMatrix(){
  const tags=effectiveTags();
  if(tags.length<2) return `<div class="empty">pick at least two strategy tags</div>`;
  const vecs={};
  for(const t of tags) vecs[t]=tagDailyVector(t);
  let h=`<table class="cm"><thead><tr><th></th>${tags.map(t=>`<th>${t}</th>`).join("")}</tr></thead><tbody>`;
  for(let ai=0;ai<tags.length;ai++){
    const a=tags[ai]; h+=`<tr><td class="name">${a}</td>`;
    for(let bi=0;bi<tags.length;bi++){
      const b=tags[bi], c=ai===bi?1:pearson(vecs[a],vecs[b]);
      const bg=c==null?"transparent":`rgba(${c>=0?"11,132,87":"192,57,43"},${(Math.abs(c)*0.7).toFixed(3)})`;
      h+=`<td style="background:${bg}">${c==null?"-":c.toFixed(2)}</td>`;
    }
    h+=`</tr>`;
  }
  return h+`</tbody></table>`;
}
const TABS=["Day PNL","Week PNL","Cumulative PNL","Drawdown","Correlation Matrix"];
/* charts render at 100% width (adapts to the screen/container automatically).
   Scrolling the mouse wheel over the chart zooms in around the cursor; scrolling
   back out returns to fit-to-screen; double-click resets. Holding the RIGHT mouse
   button and dragging pans the chart left/right — the fixed axis column beside it
   is a separate element entirely, so panning or zooming the chart never moves it. */
let chartDrag = null;   // {container, startX, startScroll} while a right-button drag is in progress
document.addEventListener("mousemove", e=>{
  if(!chartDrag) return;
  chartDrag.container.scrollLeft = chartDrag.startScroll - (e.clientX-chartDrag.startX);
});
document.addEventListener("mouseup", e=>{
  if(e.button===2 && chartDrag){ chartDrag.container.classList.remove("dragging"); chartDrag=null; }
});
function wireChartInteractions(container){
  const svg = container && container.querySelector("svg");
  if(!svg) return;
  let zoom = 1;
  container.addEventListener("wheel", e=>{
    e.preventDefault();
    const rect = container.getBoundingClientRect();
    const before = container.scrollWidth || 1;
    const ratio = (e.clientX - rect.left + container.scrollLeft) / before;
    zoom = Math.min(6, Math.max(1, zoom + (e.deltaY<0 ? 0.2 : -0.2)));
    svg.style.width = (zoom*100)+"%";
    requestAnimationFrame(()=>{
      container.scrollLeft = ratio*(container.scrollWidth||1) - (e.clientX-rect.left);
    });
  }, {passive:false});
  container.addEventListener("dblclick", ()=>{
    zoom=1; svg.style.width="100%"; container.scrollLeft=0;
  });
  container.addEventListener("contextmenu", e=> e.preventDefault());
  container.addEventListener("mousedown", e=>{
    if(e.button!==2) return;                 // right mouse button only
    chartDrag = {container, startX:e.clientX, startScroll:container.scrollLeft};
    container.classList.add("dragging");
    e.preventDefault();
  });
}
const ZOOM_HINT = " Scroll to zoom in/out, hold the right mouse button and drag to pan, double-click to reset.";
function chartBlock(result, hint){
  if(!result) return `<div class="empty">no days in this selection</div>`;
  return `<div class="chartwrap"><div class="chartrow"><div class="chartscroll">${result.plot}</div>` +
         `<div class="chartaxis">${result.axis}</div></div>` +
         `<div class="cxtip"></div></div>` +
         `<div class="hint">${hint}</div>`;
}
function dailyDrawdownSeries(sr){
  let close=0,peak=0;
  return sr.map(([i,v,low])=>{
    let dd=0;
    if(drawdownMode==="intraday")dd=Math.min(0,close+(low==null?Math.min(0,v):Math.min(0,low,v))-peak);
    close+=v;peak=Math.max(peak,close);
    return [i,Math.min(dd,close-peak)];
  });
}
function drawPanel(){
  const legs=pickedLegs(), sr=series(legs), P=document.getElementById("panel");
  const lbl=i=>dstr(i);
  let result=null;
  if(tab===0){
    result=barChart(sr,lbl);
    P.innerHTML=chartBlock(result,
      `One bar per trading day, green profit / red loss. Hover for the date and amount.${ZOOM_HINT}`);
  } else if(tab===1){
    const wk=new Map();
    for(const [i,v] of sr){
      const d=new Date(D.dates[i]+"T00:00:00");
      d.setDate(d.getDate()-((d.getDay()+6)%7));          /* back to Monday */
      const k=d.toISOString().slice(0,10);
      wk.set(k,(wk.get(k)||0)+v);
    }
    const keys=[...wk.keys()].sort();
    const pairs=keys.map((k,j)=>[j,wk.get(k)]);
    result=barChart(pairs,j=>"week of "+keys[j]);
    P.innerHTML=chartBlock(result,
      `Calendar weeks, Monday start. ${keys.length} weeks.${ZOOM_HINT}`);
  } else if(tab===2){
    let c=0; const cum=sr.map(([i,v])=>{ c+=v; return [i,c]; });
    result=lineChart(cum,false);
    P.innerHTML=chartBlock(result,
      `Cumulative P&L of the selected tags over the filtered days.${ZOOM_HINT}`);
  } else if(tab===3){
    const dd=dailyDrawdownSeries(sr);
    result=lineChart(dd,true);
    P.innerHTML=chartBlock(result,
      `${drawdownMode==="intraday"?(sr.every(([, , ,source])=>source==="reported")?"Reported full-basket intraday low below the prior closing equity peak.":"Conservative daily intraday-low bound below the prior closing equity peak; individual lows may occur at different times."):"Underwater curve: distance below the running equity peak, rebuilt on the filtered days only."}${ZOOM_HINT}`);
  } else {
    P.innerHTML=corrMatrix()+
      `<div class="hint">Pearson correlation of daily P&L between the selected strategy tags. The alert bar flags absolute correlation ≥ ${CORR_ALERT_THRESHOLD.toFixed(2)}.</div>`;
  }
  const scrollC=P.querySelector(".chartscroll");
  wireChartInteractions(scrollC);
  if(result && result.wire){
    const wrapEl=P.querySelector(".chartwrap"), axisC=P.querySelector(".chartaxis"), tip=P.querySelector(".cxtip");
    result.wire(scrollC, axisC, tip, wrapEl);
  }
}

/* ---------- monthly breakup ---------- */
/* Year rows x Jan-Dec columns. Each cell is that month's total P&L, with its
   worst intra-month drawdown underneath in parentheses. The Total column sums
   the year's P&L and shows the single worst monthly drawdown of that year. */
function monthlyTable(sr){
  const cell={}, years=new Set();
  for(const [i,v,low] of sr){
    const ds=D.dates[i], y=ds.slice(0,4), m=+ds.slice(5,7);
    years.add(y);
    (cell[y+"-"+m] ||= []).push([v,low]);
  }
  if(!years.size) return `<div class="empty">no days in this selection</div>`;
  let h=`<thead><tr><th>Year</th>${MON.map(m=>`<th>${m}</th>`).join("")}<th>Total</th></tr></thead><tbody>`;
  for(const y of [...years].sort()){
    let rowTotal=0, rowDD=0;
    h+=`<tr><td class="name">${y}</td>`;
    for(let m=1;m<=12;m++){
      const vals=cell[y+"-"+m];
      if(vals){
        let pnl=0,c=0,pk=0,dd=0;
        for(const [v,low] of vals){
          pnl+=v;
          if(drawdownMode==="intraday")dd=Math.min(dd,c+(low==null?Math.min(0,v):Math.min(0,low,v))-pk);
          c+=v;pk=Math.max(pk,c);dd=Math.min(dd,c-pk);
        }
        h+=`<td class="${sgn(pnl)}">${f2(pnl)}<span class="d">(${f2(dd)})</span></td>`;
        rowTotal+=pnl; rowDD=Math.min(rowDD,dd);
      } else {
        h+=`<td>0.00<span class="d">(-)</span></td>`;
      }
    }
    h+=`<td class="${sgn(rowTotal)}">${f2(rowTotal)}<span class="d">(${f2(rowDD)})</span></td></tr>`;
  }
  return h+`</tbody>`;
}

/* ---------- render ---------- */
function render(){
  /* 3M loss badges in the filter/tag list are calculated from the live
     DTE/date/cost selection. Rebuild the list on every render so changing
     DTE (e.g. All DTE -> 10-0) immediately recalculates both strategy and
     individual-leg 3M P&L and the red/normal state. */
  renderTaglist();
  if(!document.getElementById("zoneCustomPanel").hidden)updateZoneCustomPanel();
  if(!document.getElementById("straddleAnalysisSection").hidden)renderStraddleAnalysis();
  if(!document.getElementById("correlationSection").hidden){
    drawCorrelationAlert();
    drawRiskDiversification();
  }
  const sr=series(pickedLegs());
  const ddSeries=fullHistoryDd?series(pickedLegs(),0,dateEndIdx):sr;
  if(maxLossSignature && maxLossSignature!==maxLossKey(sr)){
    maxLossSignature=null;
    document.getElementById("maxLossResult").textContent="Basket or filters changed. Calculate again for the current selection.";
  }
  if(maxProfitSignature && maxProfitSignature!==maxProfitKey(sr)){
    maxProfitSignature=null;
    document.getElementById("maxProfitResult").textContent="Basket or filters changed. Calculate again for the current selection.";
  }
  const unselectedCount=pfUnsel.size+tagUnsel.size;
  const unselectedInfo = unselectedCount
    ? ` &middot; <b>${pfUnsel.size}</b> portfolio${pfUnsel.size===1?"":"s"} + <b>${tagUnsel.size}</b> strateg${tagUnsel.size===1?"y":"ies"} unselected <button id="restoreUnselected" type="button">restore unselected</button>`
    : "";
  document.getElementById("selinfo").innerHTML =
    `<b>${effectiveTags().length}</b> active of ${picked.size} picked tags &middot; <b>${pickedLegs().length}</b> active legs${unselectedInfo}<br>`+
    `DTE <b>${dmin}</b> to <b>${dmax}</b> &middot; <b>${sr.length}</b> of ${D.dates.length} dates`;
  const rb=document.getElementById("restoreUnselected");
  if(rb) rb.onclick=()=>{
    runHistoryAction(()=>{ pfUnsel.clear(); tagUnsel.clear(); });
    render();
  };
  if(!picked.size){
    document.getElementById("tiles").innerHTML="";
    document.getElementById("basketRiskSummary").innerHTML="<div class=\"empty\">Pick at least one strategy tag to calculate basket risk.</div>";
    document.getElementById("pfTable").innerHTML="";
    document.getElementById("stTable").innerHTML="";
    document.getElementById("monthlyTable").innerHTML="";
    document.getElementById("riskPanel").innerHTML="<div class=\"empty\">No data in the current selection.</div>";
    updateToolbar("pf", pfRowSel, pfShowSelOnly);
    updateToolbar("st", stRowSel, stShowSelOnly);
    document.getElementById("panel").innerHTML = `<div class="empty">pick at least one strategy tag</div>`;
    return;
  }
  const nLegs=drawTables();
  if(!sr.length){
    document.getElementById("tiles").innerHTML="";
    document.getElementById("basketRiskSummary").innerHTML="<div class=\"empty\">No trading days match the current selection.</div>";
    document.getElementById("monthlyTable").innerHTML="";
    const reason = !effectiveTags().length ? "all currently picked strategies are unselected"
      : (pfShowSelOnly||stShowSelOnly) ? "no portfolios match the current \"selected only\" filter — check some rows or turn it off"
      : "no trading days in this DTE range";
    document.getElementById("panel").innerHTML = `<div class="empty">${reason}</div>`;
    return;
  }
  const displayStats=stats(sr);
  if(fullHistoryDd){const longStats=stats(ddSeries);displayStats.dd=longStats.dd;displayStats.ddDays=longStats.ddDays;displayStats.ddFrom=longStats.ddFrom;displayStats.ddTo=longStats.ddTo;displayStats.losingDaysInDD=longStats.losingDaysInDD;}
  drawTiles(displayStats,nLegs,sr);
  renderTrendAllocation();
  if(document.getElementById("showRiskFlags").checked)renderBasketRisk(sr,displayStats,nLegs);
  drawPanel();
  document.getElementById("monthlyTable").innerHTML = monthlyTable(sr);
}

/* ---------- wiring ---------- */
document.getElementById("runMonte").onclick=runMonteCarlo;
document.getElementById("calculateMaxLoss").onclick=calculateMaxLoss;
document.getElementById("analyzeMaxLoss").onclick=()=>analyzeMaxLoss();
document.getElementById("maxLossLimit").oninput=()=>{
  maxLossSignature=null;
  document.getElementById("maxLossSuggested").textContent="Limit edited. Click Analyze this limit to refresh the threshold-hit and closing-P&L history.";
  document.getElementById("maxLossResult").textContent="The limit changed. Analyze it again to refresh the historical comparison.";
};
document.getElementById("maxLossCoverage").onchange=()=>{
  maxLossSignature=null;
  document.getElementById("maxLossSuggested").textContent="Coverage changed. Calculate a new suggestion, or keep your edited limit and analyze it.";
  document.getElementById("maxLossResult").textContent="Coverage changed. Calculate again for the current basket.";
};
document.getElementById("calculateMaxProfit").onclick=calculateMaxProfit;
document.getElementById("analyzeMaxProfit").onclick=()=>analyzeMaxProfit();
document.getElementById("maxProfitTarget").oninput=()=>{
  maxProfitSignature=null;
  document.getElementById("maxProfitSuggested").textContent="Target edited. Click Analyze this target to refresh the target-hit and closing-P&L history.";
  document.getElementById("maxProfitResult").textContent="The target changed. Analyze it again to refresh the historical comparison.";
};
document.getElementById("maxProfitCoverage").onchange=()=>{
  maxProfitSignature=null;
  document.getElementById("maxProfitSuggested").textContent="Target-hit coverage changed. Calculate a new suggestion, or keep your edited target and analyze it.";
  document.getElementById("maxProfitResult").textContent="Target-hit coverage changed. Calculate a new suggestion or analyze your target again.";
};
/* tag list: a master checkbox per tag, plus (when a tag has >1 portfolio) an
   expandable panel listing that tag's individual portfolios so one or more can
   be unchecked to remove them from every calculation, and re-checked to bring
   them back. `expanded` remembers which panels are open across re-renders —
   without it, rebuilding the list on every click would snap every panel shut.
   `tagSearchTerm` narrows the visible list by name only — it never touches
   `picked`, so a tag stays selected (and still counts toward everything) even
   while a search hides it from view. */
let tagSearchTerm = "";
function renderTaglist(){
  const typeFilter=selectedTypeFilter();
  const shown = TAGS.filter(t => (!tagSearchTerm || t.toLowerCase().includes(tagSearchTerm)) &&
    (typeFilter==="all"||tagType(t)===typeFilter));
  if(!shown.length){
    document.getElementById("taglist").innerHTML =
      `<div class="tagEmpty">No tags match &ldquo;${tagSearchTerm}&rdquo;</div>`;
    return;
  }
  document.getElementById("taglist").innerHTML = shown.map(t=>{
    const legs=legsOf(t), onCount=legs.length-legs.filter(L=>legOff.has(L)).length;
    const cntTxt = onCount===legs.length ? `${legs.length} legs` : `${onCount}/${legs.length} legs`;
    const isOpen = expanded.has(t);
    const legsHtml = legs.map(L=>{
      const l3=loss3mInfo([L]);
      return `<label class="legrow${legOff.has(L)?" off":""}${l3.loss?" loss3m-row":""}">
         <input type="checkbox" ${legOff.has(L)?"":"checked"} data-leg="${L}">
         <span class="${l3.loss?"loss3m-name":""}">${L}</span>${l3.loss?loss3mBadge([L]):""}
       </label>`;
    }).join("");
    const panel = legs.length>1
      ? `<button type="button" class="expandBtn${isOpen?" open":""}" data-e="${t}">
           <span class="chev-mini">&#9656;</span>portfolios (${onCount}/${legs.length})</button>
         <div class="leglist${isOpen?" open":""}" id="legs-${t}"><div class="inner">
           <div class="leglistBody">
             <div class="legActions">
               <a data-act="all" data-t="${t}">select all</a>
               <a data-act="none" data-t="${t}">select none</a>
             </div>${legsHtml}
           </div></div></div>`
      : "";
    /* Strategy 3M loss must follow the same active/effective portfolio
       selection used everywhere else in the dashboard, including DTE. */
     const tagLegs=effectiveLegsOfTag(t);
     const t3=loss3mInfo(tagLegs);
     const tagNameCls=t3.loss ? "loss3m-name" : "";
     const tagBadge=t3.loss ? loss3mBadge(tagLegs) : "";
     return `<div class="tagblock">
       <div class="tagRow"><label><input type="checkbox" ${picked.has(t)?"checked":""} data-t="${t}">
         <span class="${tagNameCls}">${t}</span>${tagBadge}<span class="cnt">${cntTxt}</span></label></div>
       ${panel}</div>`;
  }).join("");

  document.querySelectorAll("#taglist input[data-t]").forEach(cb=>cb.onchange=()=>{
    cb.checked ? picked.add(cb.dataset.t) : picked.delete(cb.dataset.t); render();
  });
  document.querySelectorAll("#taglist input[data-leg]").forEach(cb=>cb.onchange=()=>{
    const L=cb.dataset.leg;
    cb.checked ? legOff.delete(L) : legOff.add(L);
    renderTaglist(); render();
  });
  /* expand/collapse toggles its own panel directly (no full rebuild) so the
     click that opens it can't be undone by a re-render triggered elsewhere */
  document.querySelectorAll(".expandBtn").forEach(el=>el.onclick=()=>{
    const t=el.dataset.e, box=document.getElementById("legs-"+t);
    const opening = !expanded.has(t);
    opening ? expanded.add(t) : expanded.delete(t);
    el.classList.toggle("open", opening);
    box.classList.toggle("open", opening);
  });
  document.querySelectorAll(".legActions a").forEach(a=>a.onclick=()=>{
    const t=a.dataset.t, legs=legsOf(t);
    if(a.dataset.act==="all") legs.forEach(L=>legOff.delete(L));
    else legs.forEach(L=>legOff.add(L));
    renderTaglist(); render();
  });
}
renderTaglist();
document.getElementById("tagSearch").oninput = e=>{
  tagSearchTerm = e.target.value.trim().toLowerCase();
  renderTaglist();
};
document.getElementById("trendFilter").onchange=()=>{renderTaglist();render();};
document.getElementById("mergeRex").onchange=e=>{mergeRexPortfolios=e.target.checked;render();};
function applyRiskVisibility(){
  const show=document.getElementById("showRiskFlags").checked;
  document.getElementById("stTable").classList.toggle("riskFlagsHidden",!show);
  document.getElementById("basketRiskSection").classList.toggle("riskHidden",!show);
}
document.getElementById("showRiskFlags").onchange=()=>{applyRiskVisibility();if(document.getElementById("showRiskFlags").checked)render();};
applyRiskVisibility();
const setAll=v=>{ TAGS.forEach(t=> v?picked.add(t):picked.delete(t)); renderTaglist(); render(); };
document.getElementById("selAll").onclick=()=>setAll(true);
document.getElementById("selNone").onclick=()=>setAll(false);
document.getElementById("removeBelowCagr").onclick=()=>{
  const raw=document.getElementById("minTagCagr").value.trim();
  const threshold=Number(raw), status=document.getElementById("cagrRemoveStatus");
  if(raw==="" || !Number.isFinite(threshold)){
    status.textContent="Enter a valid CAGR percentage.";return;
  }
  if(!(marginAmount>0)){
    status.textContent="Enter a positive Margin / Amount per portfolio to calculate CAGR.";return;
  }
  const candidates=sel().filter(t=>!tagUnsel.has(t) && (!stShowSelOnly||stRowSel.has(t)));
  const removable=[],unavailable=[];
  for(const t of candidates){
    const legs=displayLegsOfTag(t);
    const s=stats(series(legs));
    const cagr=legs.length && s.days ? cagrOnMargin(s.pnl,legs.length) : null;
    const returnPct=legs.length && s.days ? pctOnMargin(s.pnl,legs.length) : null;
    if(cagr==null && returnPct!=null && returnPct<=-100 && threshold>-100)removable.push(t);
    else if(cagr==null || !Number.isFinite(cagr))unavailable.push(t);
    else if(cagr<threshold)removable.push(t);
  }
  if(removable.length){
    runHistoryAction(()=>removable.forEach(t=>picked.delete(t)));
    renderTaglist();render();
  }
  status.textContent=`Removed ${removable.length} strategy tag${removable.length===1?"":"s"} below ${threshold.toFixed(2)}% CAGR${removable.length?": "+removable.join(", "):""}. ${unavailable.length?unavailable.length+" tag(s) had no calculable CAGR and were kept. ":""}Use Undo to restore the removed tags.`;
};

/* quick "remove" button on each row of the Portfolio Wise Breakup table —
   unchecks that portfolio's box in the tag list and recalculates everything.
   Clicking a sortable column header on either table re-sorts its rows.
   The "Select" checkbox in each row is a separate scratch selection used only
   to isolate a handful of rows via the "selected only" toolbar toggle — it
   does not affect any calculation. */
document.getElementById("pfTable").addEventListener("click", e=>{
  if(e.target.closest(".tblHeadSearch")) return;
  if(e.target.closest("[data-name-sort]")){ toggleSort(pfSort,"name"); render(); return; }
  const b=e.target.closest(".rmBtn");
  if(b){
    const names=(b.dataset.legs||b.dataset.leg||"").split("|").filter(Boolean);
    runHistoryAction(()=>{
      /* Remove works even if the row is currently Unselected.
         Remove remains the ORIGINAL action: after removal the row disappears.
         Clearing pfUnsel only prevents a stale Unselect flag if Undo/Redo later restores states. */
      names.forEach(n=>{pfUnsel.delete(n);pfRowSel.delete(n);legOff.add(n);});
    });
    renderTaglist(); render(); return;
  }
  const th=e.target.closest("th[data-key]");
  if(th){ if(th.dataset.key==="sharpe"||th.dataset.key==="sortino")openRatioPopup("pf",th.dataset.key,th);else{toggleSort(pfSort, th.dataset.key);render();} }
});
document.getElementById("pfTable").addEventListener("change", e=>{
  const selCb=e.target.closest("input.rowSel");
  const unselCb=e.target.closest("input.rowUnsel");
  if(selCb){
    const row=pfRows.find(r=>r.name===selCb.dataset.name);
    const names=row?row.groupLegs:[selCb.dataset.name];
    runHistoryAction(()=>{
      names.forEach(n=>{if(selCb.checked)pfRowSel.add(n);else pfRowSel.delete(n);});
    });
    if(selCb.checked || pfShowSelOnly) render();
    else updateToolbar("pf", pfRowSel, pfShowSelOnly);
    return;
  }
  if(unselCb){
    const row=pfRows.find(r=>r.name===unselCb.dataset.name);
    const names=row?row.groupLegs:[unselCb.dataset.name];
    runHistoryAction(()=>{
      names.forEach(n=>{if(unselCb.checked)pfUnsel.add(n);else pfUnsel.delete(n);});
    });
    render();
  }
});
document.getElementById("stTable").addEventListener("click", e=>{
  if(e.target.closest(".tblHeadSearch")) return;
  const typeButton=e.target.closest("button.typeToggle");
  if(typeButton){
    const t=typeButton.dataset.typeTag,current=tagType(t);
    manualTagTypes[normalizedTag(t)]=current==="trend"?"nontrend":"trend";
    saveTagTypes();renderTaglist();render();return;
  }
  if(e.target.closest("[data-name-sort]")){ toggleSort(stSort,"name"); render(); return; }
  const th=e.target.closest("th[data-key]");
  if(th){ if(th.dataset.key==="sharpe"||th.dataset.key==="sortino")openRatioPopup("st",th.dataset.key,th);else{toggleSort(stSort, th.dataset.key);render();} return; }
  const rb=e.target.closest(".rmBtn2");
  if(rb){
    const t=rb.dataset.tag;
    runHistoryAction(()=>{
      /* Strategy Remove remains the original picked.delete(tag) action and is
         allowed even when that strategy is currently Unselected. */
      tagUnsel.delete(t);
      stRowSel.delete(t);
      picked.delete(t);
    });
    renderTaglist(); render(); return;
  }
});
document.getElementById("stTable").addEventListener("change", e=>{
  const selCb=e.target.closest("input.rowSel");
  const unselCb=e.target.closest("input.rowUnsel");
  if(selCb){
    const n=selCb.dataset.name;
    runHistoryAction(()=>{
      if(selCb.checked){
        stRowSel.add(n);
      } else stRowSel.delete(n);
    });
    if(selCb.checked || stShowSelOnly) render();
    else updateToolbar("st", stRowSel, stShowSelOnly);
    return;
  }
  if(unselCb){
    const n=unselCb.dataset.name;
    runHistoryAction(()=>{
      if(unselCb.checked){ tagUnsel.add(n); }
      else tagUnsel.delete(n);
    });
    render();
  }
});
/* "select all" acts on the rows currently shown after ratio/search filters. */
document.querySelectorAll(".tblToolbar button").forEach(b=>b.onclick=()=>{
  const scope=b.dataset.scope, act=b.dataset.act;
  const rowSel = scope==="pf" ? pfRowSel : stRowSel;
  if(act==="toggle"){
    /* selected only is a view/calculation mode, not an Undo history action */
    if(scope==="pf") pfShowSelOnly=!pfShowSelOnly; else stShowSelOnly=!stShowSelOnly;
    render(); return;
  }
  runHistoryAction(()=>{
    if(act==="all"){
      const names=(scope==="pf" ? pfAllNames : stAllNames);
      rowSel.clear();
      names.forEach(n=>rowSel.add(n));
    } else if(act==="none"){
      rowSel.clear();
    }
  });
  render();
});

const undoBtn=document.getElementById("undoBtn"), redoBtn=document.getElementById("redoBtn");
if(undoBtn) undoBtn.onclick=undoAction;
if(redoBtn) redoBtn.onclick=redoAction;
updateHistoryButtons();

const mn=document.getElementById("dmin"), mx=document.getElementById("dmax");
const slipEl=document.getElementById("slippage"), brokerageEl=document.getElementById("brokerage"), marginEl=document.getElementById("marginAmount");
const MARGIN_DEFAULTS={NIFTY:260000,SENSEX:240000,"MCX CRUDE":650000,"NATURAL GAS":110000};
const MARGIN_STORAGE_KEY="mtquant-index-margin-defaults-v1";
let indexMargins={...MARGIN_DEFAULTS};
try{const saved=JSON.parse(localStorage.getItem(MARGIN_STORAGE_KEY)||"{}");for(const key of Object.keys(indexMargins)){const value=Number(saved[key]);if(value>0)indexMargins[key]=value}}catch{}
const marginPopover=document.getElementById("marginPopover"),marginButton=document.getElementById("marginSettingsButton");
function closeMarginPopover(){marginPopover.hidden=true;marginButton.setAttribute("aria-expanded","false")}
function openMarginPopover(){for(const el of marginPopover.querySelectorAll("[data-margin-index]"))el.value=indexMargins[el.dataset.marginIndex];marginPopover.hidden=false;marginButton.setAttribute("aria-expanded","true")}
marginButton.onclick=e=>{e.stopPropagation();marginPopover.hidden?openMarginPopover():closeMarginPopover()};
marginPopover.addEventListener("click",e=>e.stopPropagation());
marginPopover.parentElement.addEventListener("mouseleave",closeMarginPopover);
document.addEventListener("click",e=>{if(!marginPopover.parentElement.contains(e.target))closeMarginPopover()});
for(const el of marginPopover.querySelectorAll("[data-margin-index]"))el.onchange=()=>{const value=Number(el.value);if(!(value>0)){el.value=indexMargins[el.dataset.marginIndex];return}indexMargins[el.dataset.marginIndex]=value;try{localStorage.setItem(MARGIN_STORAGE_KEY,JSON.stringify(indexMargins))}catch{}if(instrumentSelect.value===el.dataset.marginIndex){marginEl.value=value;updateCosts()}};
const correlationToggle=document.getElementById("correlationToggle"), correlationSection=document.getElementById("correlationSection");
const allocationToggle=document.getElementById("allocationToggle"), allocationSection=document.getElementById("allocationSection");
correlationToggle.onclick=()=>{
  correlationSection.hidden=!correlationSection.hidden;
  correlationToggle.setAttribute("aria-expanded",String(!correlationSection.hidden));
  if(!correlationSection.hidden)render();
};
allocationToggle.onclick=()=>{
  allocationSection.hidden=!allocationSection.hidden;
  allocationToggle.setAttribute("aria-expanded",String(!allocationSection.hidden));
  if(!allocationSection.hidden)render();
};
const straddleAnalysisToggle=document.getElementById("straddleAnalysisToggle"),straddleAnalysisSection=document.getElementById("straddleAnalysisSection");
straddleAnalysisToggle.onclick=()=>{straddleAnalysisSection.hidden=!straddleAnalysisSection.hidden;straddleAnalysisToggle.setAttribute("aria-expanded",String(!straddleAnalysisSection.hidden));if(!straddleAnalysisSection.hidden)renderStraddleAnalysis()};
const STRADDLE_RANGES={
  NIFTY:{"09:16":[75,100,130,175],"10:00":[60,90,125,160],"13:30":[50,75,100,130]},
  SENSEX:{"09:16":[300,450,600,750],"10:00":[200,300,400,600],"13:30":[100,200,300,400]}
};
function straddleRangeEdges(index,time,observed){
  const saved=customStraddleRanges[index+"|"+time];
  if(Array.isArray(saved)&&saved.length===4&&saved.every((v,i)=>Number.isFinite(v)&&v>0&&(i===0||v>saved[i-1])))return saved;
  const fixed=STRADDLE_RANGES[index]?.[time];
  if(fixed)return fixed;
  if(!observed.length)return [];
  const sorted=observed.slice().sort((a,b)=>a-b),max=sorted[sorted.length-1];
  const step=Math.max(1,Math.ceil(max/5/10)*10);
  return [step,step*2,step*3,step*4];
}
const RANGE_STORAGE_KEY="mtquant-straddle-ranges-v1";
let customStraddleRanges={};try{customStraddleRanges=JSON.parse(localStorage.getItem(RANGE_STORAGE_KEY)||"{}")}catch{}
let straddleGraphZoom=1;
let straddleMatrixSort={zone:-1,direction:1};
const zoneSortDirections={};
let currentStraddleEdges=[];
function straddleZone(values,edges,price){let i=edges.findIndex(edge=>price<edge);return i<0?edges.length:i}
function straddleZoneLabel(edges,i){return i===0?`Below ${edges[0]}`:i===edges.length?`${edges.at(-1)}+`:`${edges[i-1]}–${edges[i]}`}
function straddleZoneStats(days,capital){
  const sorted=days.slice().sort((a,b)=>a.date.localeCompare(b.date));
  let equity=0,peak=0,dd=0,total=0,wins=0;
  for(const row of sorted){total+=row.pnl;equity+=row.pnl;peak=Math.max(peak,equity);dd=Math.max(dd,peak-equity);if(row.pnl>0)wins++}
  return {days:sorted.length,total,wins,dd,returnPct:capital>0?100*total/capital:null,ddPct:capital>0?100*dd/capital:null,average:sorted.length?total/sorted.length:0};
}
function renderStraddleAnalysis(){
  const indexEl=document.getElementById("analysisIndex"),timeEl=document.getElementById("analysisStraddleTime"),tagEl=document.getElementById("analysisStraddleTag"),measureEl=document.getElementById("analysisPnlMeasure");
  indexEl.replaceChildren(...[...instrumentSelect.options].map(o=>new Option(o.text,o.value)));
  indexEl.value=instrumentSelect.value;
  const allowed=[...document.getElementById("straddleTime").options].map(o=>o.value);
  timeEl.replaceChildren(...allowed.map(t=>new Option(t,t)));
  timeEl.value=allowed.includes(straddleTime)?straddleTime:allowed[0];
  const tags=sel().filter(t=>!tagUnsel.has(t)),prior=tagEl.value;
  tagEl.replaceChildren(new Option("Selected basket","__basket__"),new Option("Zone-wise tags","__zones__"),...tags.map(t=>new Option(t,t)));
  tagEl.value=prior==="__basket__"||prior==="__zones__"||tags.includes(prior)?prior:"__basket__";
  const chartType=document.getElementById("straddleChartType").value;
  document.getElementById("zoneSortLabel").hidden=tagEl.value!=="__zones__"||chartType!=="zones";
  document.getElementById("analysisPnlMeasure").parentElement.hidden=tagEl.value==="__zones__";
  document.getElementById("zoneScaleNote").hidden=tagEl.value!=="__zones__"||chartType!=="zones";
  document.getElementById("straddleChartMeaning").textContent=chartType==="zones"?"":"";
  for(const id of ["straddleZoomIn","straddleZoomOut","straddleZoomReset"])document.getElementById(id).hidden=tagEl.value==="__zones__";
  const tagRows=new Map(tags.map(t=>[t,[]])),basketDays=new Map(),observed=[];
  for(let i=dateStartIdx;i<=dateEndIdx;i++){
    if(removedDates.has(D.dates[i])||!weekdayPass(i)||!vixPass(i)||!decayPass(i))continue;
    for(const tag of tags){
      let pnl=0,prices=[];
      for(const leg of displayLegsOfTag(tag)){
        if(pfUnsel.has(leg))continue;
        const value=D.series[leg]?.[i],dte=dteOf(leg,i);
        if(value==null||dte==null||dte<dmin||dte>dmax)continue;
        const range=straddlePriceRange(i,dte);
        if(!range)continue;
        const price=(Number(range[0])+Number(range[1]))/2;
        if(!Number.isFinite(price))continue;
        prices.push(price);pnl+=Number(value);
      }
      if(!prices.length)continue;
      const price=prices.reduce((a,b)=>a+b,0)/prices.length,date=D.dates[i];
      tagRows.get(tag).push({date,price,pnl});observed.push(price);
      if(!basketDays.has(date))basketDays.set(date,{date,prices:[],pnl:0});
      const basket=basketDays.get(date);basket.prices.push(...prices);basket.pnl+=pnl;
    }
  }
  const basketRows=[...basketDays.values()].map(row=>({date:row.date,pnl:row.pnl,price:row.prices.reduce((a,b)=>a+b,0)/row.prices.length}));
  const edges=straddleRangeEdges(instrumentSelect.value,straddleTime,observed);
  currentStraddleEdges=edges;
  if(!document.getElementById("straddleRangeEditor").hidden)fillStraddleRangeEditor();
  const zonesView=tagEl.value==="__zones__";
  const chartRows=tagEl.value==="__basket__"||zonesView?basketRows:tagRows.get(tagEl.value)||[];
  const chartCapital=marginAmount*(tagEl.value==="__basket__"||zonesView?tags.reduce((sum,t)=>sum+displayLegsOfTag(t).filter(L=>!pfUnsel.has(L)).length,0):displayLegsOfTag(tagEl.value).filter(L=>!pfUnsel.has(L)).length);
  const zoneDays=Array.from({length:edges.length+1},()=>[]);
  for(const row of chartRows)zoneDays[straddleZone(null,edges,row.price)].push(row);
  const bands=zoneDays.map((days,i)=>({label:straddleZoneLabel(edges,i),...straddleZoneStats(days,chartCapital)}));
  document.getElementById("straddleAnalysisSummary").textContent=`${instrumentSelect.value} · ${straddleTime} · ${chartRows.length} matched dates · ${zonesView?"zone-wise tags":tagEl.value==="__basket__"?"selected basket":tagEl.value} · ₹${Number(marginAmount).toLocaleString("en-IN")} margin per portfolio`;
  renderStraddleMatrix(tags,tagRows,edges);
  if(chartType!=="zones")renderStraddleAlternate(chartType,bands,chartRows,tagEl.value==="__basket__"||zonesView?tags:[tagEl.value],tagRows,edges);else if(zonesView)renderStraddleZoneGraph(tags,tagRows,edges);else renderStraddleGraph(bands,measureEl.value);
}
function renderStraddleMatrix(tags,tagRows,edges){
  const table=document.getElementById("straddleMatrixTable"),metric=document.getElementById("matrixSortMetric").value;
  const fmt=x=>Math.round(x).toLocaleString("en-IN");
  const rows=tags.map(tag=>{
    const capital=marginAmount*displayLegsOfTag(tag).filter(L=>!pfUnsel.has(L)).length;
    const groups=Array.from({length:edges.length+1},()=>[]);
    for(const row of tagRows.get(tag)||[])groups[straddleZone(null,edges,row.price)].push(row);
    return {tag,stats:groups.map(days=>straddleZoneStats(days,capital))};
  });
  if(straddleMatrixSort.zone>=0){const z=straddleMatrixSort.zone,dir=straddleMatrixSort.direction;rows.sort((a,b)=>{
    const aa=a.stats[z],bb=b.stats[z];if(!aa.days&&bb.days)return 1;if(aa.days&&!bb.days)return -1;
    const av=metric==="return"?aa.returnPct:aa.total,bv=metric==="return"?bb.returnPct:bb.total;
    return dir*((av??0)-(bv??0))||a.tag.localeCompare(b.tag)
  })}else rows.sort((a,b)=>straddleMatrixSort.direction*a.tag.localeCompare(b.tag));
  const head=Array.from({length:edges.length+1},(_,i)=>`<th><button type="button" data-sort-zone="${i}" title="Sort strategies by ${straddleZoneLabel(edges,i)}">${straddleZoneLabel(edges,i)} ${straddleMatrixSort.zone===i?(straddleMatrixSort.direction<0?'↓':'↑'):'↕'}</button></th>`).join("");
  const body=rows.map(row=>{const cells=row.stats.map(stat=>{if(!stat.days)return '<td><small>—</small></td>';const cls=stat.total>=0?'positive':'negative';return `<td class="${cls}">₹${fmt(stat.total)} <small>${stat.returnPct==null?'Margin needed':stat.returnPct.toFixed(1)+'%'} · ${stat.days}d</small></td>`}).join("");return `<tr><td>${row.tag.replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}</td>${cells}</tr>`}).join("");
  table.innerHTML=`<thead><tr><th><button type="button" data-sort-zone="-1">Strategy tag ${straddleMatrixSort.zone===-1?(straddleMatrixSort.direction<0?'↓':'↑'):'↕'}</button></th>${head}</tr></thead><tbody>${body}</tbody>`;
  for(const button of table.querySelectorAll('[data-sort-zone]'))button.onclick=()=>{const zone=Number(button.dataset.sortZone);if(straddleMatrixSort.zone===zone)straddleMatrixSort.direction*=-1;else{straddleMatrixSort.zone=zone;straddleMatrixSort.direction=zone===-1?1:-1}renderStraddleMatrix(tags,tagRows,edges)};
}
const zoneCustomTags=new Set();
function zoneCustomCurve(sr,mode){
  if(!sr.length)return '<div class="source-status">No matched trading days.</div>';
  const w=780,h=170,vals=[];let sum=0;
  for(const row of sr){sum+=row[1];vals.push(mode==='equity'?sum:row[2]??row[1])}
  const lo=Math.min(0,...vals),hi=Math.max(0,...vals),span=hi-lo||1,x=i=>18+i*(w-35)/Math.max(1,vals.length-1),y=v=>145-(v-lo)/span*125;
  const path=vals.map((v,i)=>`${i?'L':'M'}${x(i)},${y(v)}`).join(' ');
  return `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="${mode==='equity'?'Equity curve':'Daily intraday low bound'}"><line x1="18" x2="${w-12}" y1="${y(0)}" y2="${y(0)}" stroke="#9eb1bc"/><path d="${path}" fill="none" stroke="${mode==='equity'?'#128775':'#ca5d53'}" stroke-width="2.5"/><text x="18" y="165" font-size="11" fill="#637b89">${sr.length} days · low ₹${Math.round(lo).toLocaleString('en-IN')} · high ₹${Math.round(hi).toLocaleString('en-IN')}</text></svg>`;
}
function zoneCustomCandles(sr,legs){
  if(!sr.length)return '<div class="source-status">No matched trading days.</div>';
  const w=Math.max(780,sr.length*12+30),h=170,highs=sr.map(([i,close,low,,cost])=>{
    let total=0;
    for(const L of legs){const v=D.series[L]?.[i],d=dteOf(L,i);if(v==null||d==null||d<dmin||d>dmax||!straddlePricePass(i,d))continue;total+=Number(D.intradayHigh?.[L]?.[i]??v)}
    return Math.max(0,close,total-(cost||0));
  });
  const lows=sr.map(r=>r[2]??Math.min(0,r[1])),lo=Math.min(0,...lows),hi=Math.max(0,...highs),span=hi-lo||1,y=v=>143-(v-lo)/span*122,slot=(w-40)/sr.length;
  const candles=sr.map(([i,close],j)=>{const x=24+(j+.5)*slot,c=close>=0?'#168e6d':'#cd6559';return `<g><title>${D.dates[i]} · close ₹${close.toFixed(2)} · low bound ₹${lows[j].toFixed(2)} · high bound ₹${highs[j].toFixed(2)}</title><line x1="${x}" x2="${x}" y1="${y(highs[j])}" y2="${y(lows[j])}" stroke="${c}"/><rect x="${x-Math.max(2,slot*.22)}" y="${Math.min(y(0),y(close))}" width="${Math.max(4,slot*.44)}" height="${Math.max(2,Math.abs(y(close)-y(0)))}" fill="${c}"/></g>`}).join('');
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Daily candles with summed intraday high and low bounds"><line x1="20" x2="${w-12}" y1="${y(0)}" y2="${y(0)}" stroke="#9eb1bc"/>${candles}<text x="20" y="165" font-size="11" fill="#637b89">${sr.length} days · open shown at ₹0</text></svg>`;
}
function updateZoneCustomPanel(){
  const panel=document.getElementById('zoneCustomPanel'),tags=[...zoneCustomTags].filter(t=>effectiveTags().includes(t));
  if(!tags.length){panel.hidden=true;return}panel.hidden=false;
  const legs=tags.flatMap(t=>effectiveLegsOfTag(t)),sr=series(legs),st=stats(sr),capital=marginAmount*legs.length,winPct=sr.length?100*sr.filter(x=>x[1]>0).length/sr.length:0;
  const fmt=x=>Number(x||0).toLocaleString('en-IN',{maximumFractionDigits:0}),p=x=>capital>0?(100*x/capital).toFixed(2)+'%':'—';
  document.getElementById('zoneCustomTags').textContent=tags.join(' · ');
  document.getElementById('zoneCustomStats').innerHTML=`<span>P&amp;L <b>₹${fmt(st.pnl)}</b> (${p(st.pnl)})</span><span>Closing DD <b>₹${fmt(Math.abs(st.dd))}</b> (${p(Math.abs(st.dd))})</span><span>DD days <b>${st.ddDays||0}</b></span><span>Win days <b>${st.win}/${st.days}</b> (${winPct.toFixed(1)}%)</span><span>Avg day <b>₹${fmt(st.days?st.pnl/st.days:0)}</b></span><span>Margin <b>₹${fmt(capital)}</b></span>`;
  document.getElementById('zoneCustomEquity').innerHTML=zoneCustomCurve(sr,'equity');
  document.getElementById('zoneCustomLow').innerHTML=zoneCustomCandles(sr,legs);
}
document.getElementById('zoneCustomClose').onclick=()=>{document.getElementById('zoneCustomPanel').hidden=true};
document.getElementById('zoneCustomBuild').onclick=()=>{const base=location.pathname.includes('/per_tag_dashboards/')||location.pathname.includes('/per_portfolio_dashboards/')?'../basket_research.html':'basket_research.html';const url=new URL(base,location.href);url.searchParams.set('index',instrumentSelect.value);url.searchParams.set('time',straddleTime);url.searchParams.set('tags',[...zoneCustomTags].join('|'));if(straddleMin!=null&&straddleMax!=null)url.searchParams.set('price',String((straddleMin+straddleMax)/2));window.open(url.href,'_blank','noopener')};
function renderStraddleZoneGraph(tags,tagRows,edges){
  const graph=document.getElementById("straddlePnlGraph"),tooltip=document.getElementById("straddleTooltip");tooltip.hidden=true;
  const mode=document.getElementById("zoneTagSort").value;
  const allZones=Array.from({length:edges.length+1},(_,i)=>{
    const items=tags.map(tag=>{const days=(tagRows.get(tag)||[]).filter(row=>straddleZone(null,edges,row.price)===i);const capital=marginAmount*displayLegsOfTag(tag).filter(L=>!pfUnsel.has(L)).length;return {tag,...straddleZoneStats(days,capital)}}).filter(x=>x.days);
    const direction=zoneSortDirections[i]||1;
    const compare=(a,b)=>mode==="name"?a.tag.localeCompare(b.tag):mode==="dd"?a.dd-b.dd:mode==="wins"?b.wins-a.wins:mode==="pnl"?b.total-a.total:(b.returnPct??-Infinity)-(a.returnPct??-Infinity);
    items.sort((a,b)=>direction*(compare(a,b)||a.tag.localeCompare(b.tag)));
    return {zoneIndex:i,label:straddleZoneLabel(edges,i),items,positive:items.filter(x=>x.total>=0),negative:items.filter(x=>x.total<0)};
  });
  const emptyZones=allZones.filter(z=>!z.items.length).map(z=>z.label);
  const zones=allZones.filter(z=>z.items.length);
  document.getElementById("zoneScaleNote").textContent=emptyZones.length?`Zero days: ${emptyZones.join(", ")}`:"";
  if(!zones.length){graph.textContent="No matching straddle prices for this selection.";return}
  const all=zones.flatMap(z=>z.items);
  if(!all.some(x=>x.returnPct!=null)){graph.textContent="Set a positive margin per portfolio to compare return percentages.";return}
  const zoneWidth=168,pad=6,barMax=zoneWidth-2*pad,rowHeight=37,barHeight=27,header=55,axisLeft=63;
  const positiveRows=Math.max(1,...zones.map(z=>z.positive.length)),negativeRows=Math.max(1,...zones.map(z=>z.negative.length));
  const zeroY=header+positiveRows*rowHeight+10,h=zeroY+negativeRows*rowHeight+37,w=axisLeft+zones.length*zoneWidth;
  const money=x=>Math.round(x).toLocaleString('en-IN');
  const maxProfit=Math.max(0,...all.map(x=>x.total)),maxLoss=Math.max(0,...all.map(x=>-x.total));
  const escapeTag=t=>String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const axis=`<line x1="${axisLeft}" x2="${w}" y1="${zeroY}" y2="${zeroY}" stroke="#54788c" stroke-width="2"/><text x="${axisLeft-8}" y="${zeroY+4}" text-anchor="end" font-size="11" fill="#34566d">₹0</text><text x="${axisLeft-8}" y="${header+9}" text-anchor="end" font-size="10" fill="#297452">+₹${money(maxProfit)}</text><text x="${axisLeft-8}" y="${h-12}" text-anchor="end" font-size="10" fill="#aa4c4a">−₹${money(maxLoss)}</text><text x="7" y="${zeroY-16}" font-size="10" fill="#597286">P&amp;L ₹</text>`;
  let index=0;const ordered=[];
  const blocks=zones.map((zone,zi)=>{
    const x0=axisLeft+zi*zoneWidth,barX=x0+pad,zoneMax=Math.max(0,...zone.items.map(x=>Math.abs(x.returnPct??0)));
    const sortArrow=(zoneSortDirections[zone.zoneIndex]||1)>0?'↓':'↑';
    let out=`<rect class="zoneBackground ${zi%2?'alt':''}" x="${x0}" y="${header-16}" width="${zoneWidth}" height="${h-header-10}"/><line class="zoneDivider" x1="${x0}" x2="${x0}" y1="${header-16}" y2="${h-10}"/><text x="${x0+zoneWidth/2-8}" y="24" text-anchor="middle" font-size="13" font-weight="700" fill="#23475f">${zone.label}</text><g data-zone-sort="${zone.zoneIndex}" role="button" tabindex="0" aria-label="Reverse sort in ${zone.label}" style="cursor:pointer"><rect x="${x0+zoneWidth-27}" y="7" width="21" height="22" rx="5" fill="#dcebf0"/><text x="${x0+zoneWidth-16}" y="23" text-anchor="middle" font-size="15" fill="#21546c">${sortArrow}</text></g>`;
    for(const [negative,items] of [[false,zone.positive],[true,zone.negative]])for(let j=0;j<items.length;j++){
      const item=items[j],rowY=negative?zeroY+8+j*rowHeight:zeroY-8-(j+1)*rowHeight;
      const ret=item.returnPct??0,ratio=zoneMax?Math.abs(ret)/zoneMax:0,barWidth=ret===0?0:Math.max(2,ratio*barMax);
      const intensity=Math.min(1,ratio),color=negative?`hsl(5 67% ${Math.round(76-intensity*34)}%)`:`hsl(151 55% ${Math.round(77-intensity*38)}%)`,track=negative?'#fbe9e7':'#e3f4e9';
      const label=escapeTag(item.tag.length>15?item.tag.slice(0,14)+'…':item.tag);
      ordered.push({zone:zone.label,item});
      out+=`<g class="pnlBar" data-zone-tag="${index++}" tabindex="0" role="button" aria-label="${zone.label}, ${label}, ${ret.toFixed(1)} percent"><rect class="zoneReturnTrack" x="${barX}" y="${rowY}" width="${barMax}" height="${barHeight}" rx="5" fill="${track}"/><rect class="zoneReturnFill" x="${barX}" y="${rowY}" width="${barWidth}" height="${barHeight}" rx="5" fill="${color}"/><circle data-pick-tag="${escapeTag(item.tag)}" cx="${barX+12}" cy="${rowY+13.5}" r="8" fill="#fff" stroke="#396c72" stroke-width="1"/><text x="${barX+12}" y="${rowY+17}" text-anchor="middle" font-size="11" fill="#176d5e" pointer-events="none">${zoneCustomTags.has(item.tag)?'✓':''}</text><text x="${barX+21}" y="${rowY+18}" font-size="10" font-weight="700" fill="#17384a">${label}</text><text x="${barX+barMax-7}" y="${rowY+18}" text-anchor="end" font-size="10" font-weight="800" fill="#17384a">${ret.toFixed(1)}%</text></g>`;
    }
    return out;
  }).join("");
  graph.innerHTML=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Strategy return strips by straddle zone; profits above zero and losses below zero">${blocks}${axis}</svg>`;
  function show(event,z){const item=z.item;tooltip.innerHTML=`<b>${z.zone} · ${escapeTag(item.tag)}</b><div class="tipgrid"><span>Return / margin</span><span>${item.returnPct==null?'—':item.returnPct.toFixed(2)+'%'}</span><span>Total P&amp;L</span><span>₹${money(item.total)}</span><span>Matched days</span><span>${item.days}</span><span>Winning days</span><span>${item.wins}</span><span>Closing DD</span><span>₹${money(item.dd)}${item.ddPct==null?'':' ('+item.ddPct.toFixed(2)+'%)'}</span></div>`;tooltip.hidden=false;tooltip.style.left=Math.max(4,Math.min((event.clientX||innerWidth/2)+16,innerWidth-300))+'px';tooltip.style.top=Math.max(4,Math.min((event.clientY||innerHeight/2)+16,innerHeight-230))+'px'}
  for(const node of graph.querySelectorAll('[data-zone-tag]')){const item=ordered[Number(node.dataset.zoneTag)];node.onpointerenter=e=>show(e,item);node.onpointermove=e=>show(e,item);node.onpointerleave=()=>tooltip.hidden=true;node.onfocus=e=>show(e,item);node.onblur=()=>tooltip.hidden=true}
  for(const box of graph.querySelectorAll('[data-pick-tag]'))box.onclick=e=>{e.stopPropagation();const t=box.dataset.pickTag;zoneCustomTags.has(t)?zoneCustomTags.delete(t):zoneCustomTags.add(t);renderStraddleAnalysis();updateZoneCustomPanel()};
  for(const button of graph.querySelectorAll('[data-zone-sort]')){const flip=()=>{const i=Number(button.dataset.zoneSort);zoneSortDirections[i]=-(zoneSortDirections[i]||1);renderStraddleAnalysis()};button.onclick=flip;button.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();flip()}}}
}
function renderStraddleAlternate(kind,bands,chartRows,tags,tagRows,edges){
  const graph=document.getElementById("straddlePnlGraph"),tip=document.getElementById("straddleTooltip");tip.hidden=true;
  const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt=x=>Math.round(x).toLocaleString('en-IN');
  const title={bar:'P&L by straddle range',waterfall:'Cumulative P&L contribution by range',histogram:'Matched daily P&L distribution',stacked:'Strategy contribution within each range',pareto:'Positive P&L contribution ranked by range'}[kind];
  const details={bar:'Each bar is total P&L for one straddle range.',waterfall:'Ranges run left to right; each step adds that range’s total P&L.',histogram:'Each bar counts matched trading days in a daily P&L interval.',stacked:'Each range stacks strategy-tag contributions. Positive and negative contributions are shown separately.',pareto:'Profitable ranges are ranked by P&L. The line shows cumulative share of positive P&L; losing ranges are excluded from the percentage.'}[kind];
  document.getElementById("straddleChartMeaning").textContent=details;
  const w=Math.max(720,Math.round((bands.length*128+105)*straddleGraphZoom)),h=370,L=82,R=28,T=42,B=77,P=h-T-B,plotW=w-L-R;
  let values=[],labels=[],extra=[];
  if(kind==='histogram'){
    const daily=chartRows.map(r=>r.pnl).filter(Number.isFinite);
    if(!daily.length){graph.textContent='No matched daily P&L to plot.';return}
    const lo=Math.min(...daily),hi=Math.max(...daily),step=Math.max(1,(hi-lo||1)/8);
    values=Array(8).fill(0);for(const v of daily)values[Math.min(7,Math.floor((v-lo)/step))]++;
    labels=values.map((_,i)=>`${fmt(lo+i*step)}–${fmt(lo+(i+1)*step)}`);
  }else if(kind==='pareto'){
    const ranked=bands.map(b=>({label:b.label,value:b.total,days:b.days})).filter(b=>b.value>0).sort((a,b)=>b.value-a.value);
    if(!ranked.length){graph.textContent='No profitable straddle ranges in this selection.';return}
    values=ranked.map(b=>b.value);labels=ranked.map(b=>b.label);const sum=values.reduce((a,b)=>a+b,0);let running=0;extra=values.map(v=>(running+=v)/sum*100);
  }else{values=bands.map(b=>b.total);labels=bands.map(b=>b.label)}
  const n=values.length,slot=plotW/n;
  const rawMin=kind==='waterfall'?Math.min(0,...values.reduce((a,v)=>(a.push((a.at(-1)||0)+v),a),[])):kind==='stacked'?Math.min(0,...bands.map((_,i)=>tags.reduce((sum,t)=>{const rows=(tagRows.get(t)||[]).filter(r=>straddleZone(null,edges,r.price)===i),v=rows.reduce((a,r)=>a+r.pnl,0);return sum+Math.min(0,v)},0))):Math.min(0,...values);
  const rawMax=kind==='waterfall'?Math.max(0,...values.reduce((a,v)=>(a.push((a.at(-1)||0)+v),a),[])):kind==='stacked'?Math.max(0,...bands.map((_,i)=>tags.reduce((sum,t)=>{const rows=(tagRows.get(t)||[]).filter(r=>straddleZone(null,edges,r.price)===i),v=rows.reduce((a,r)=>a+r.pnl,0);return sum+Math.max(0,v)},0))):Math.max(0,...values);
  const span=rawMax-rawMin||1,y=v=>T+(rawMax-v)/span*P;
  const grid=Array.from({length:5},(_,i)=>rawMin+i*span/4).map(v=>`<g><line x1="${L}" x2="${w-R}" y1="${y(v)}" y2="${y(v)}" stroke="${Math.abs(v)<1e-8?'#93a9b4':'#e4edf1'}"/><text x="${L-8}" y="${y(v)+4}" text-anchor="end" font-size="10" fill="#557184">${fmt(v)}</text></g>`).join('');
  let marks='',running=0;
  for(let i=0;i<n;i++){
    const x=L+i*slot+slot*.2,bw=slot*.6,v=values[i],positive=v>=0,shade=positive?'#33bb83':'#d36460';
    if(kind==='waterfall'){
      const start=running;running+=v;marks+=`<g class="altDatum" data-alt="${i}" tabindex="0"><rect x="${x}" y="${Math.min(y(start),y(running))}" width="${bw}" height="${Math.max(2,Math.abs(y(start)-y(running)))}" rx="4" fill="${shade}"/>${i?`<line x1="${x-slot*.2}" x2="${x}" y1="${y(start)}" y2="${y(start)}" stroke="#8aa6b4" stroke-dasharray="3 3"/>`:''}</g>`;
    }else if(kind==='stacked'){
      let pos=0,neg=0;const contributions=tags.map(t=>({tag:t,value:(tagRows.get(t)||[]).filter(r=>straddleZone(null,edges,r.price)===i).reduce((a,r)=>a+r.pnl,0)})).filter(x=>x.value);
      for(const c of contributions){const base=c.value>=0?pos:neg,next=base+c.value,color=c.value>=0?`hsl(151 55% ${Math.max(34,68-tags.indexOf(c.tag)*4)}%)`:`hsl(5 66% ${Math.max(38,68-tags.indexOf(c.tag)*4)}%)`;marks+=`<g class="altDatum" data-alt="${i}" data-tag="${esc(c.tag)}" tabindex="0"><rect x="${x}" y="${Math.min(y(base),y(next))}" width="${bw}" height="${Math.max(2,Math.abs(y(base)-y(next)))}" fill="${color}"/></g>`;if(c.value>=0)pos=next;else neg=next}
    }else marks+=`<g class="altDatum" data-alt="${i}" tabindex="0"><rect x="${x}" y="${Math.min(y(0),y(v))}" width="${bw}" height="${Math.max(2,Math.abs(y(0)-y(v)))}" rx="4" fill="${kind==='histogram'?'#438eaf':shade}"/></g>`;
    marks+=`<text x="${L+(i+.5)*slot}" y="${h-47}" text-anchor="middle" font-size="10" fill="#35556a">${esc(labels[i])}</text>`;
  }
  if(kind==='pareto'){let path='';for(let i=0;i<extra.length;i++){const x=L+(i+.5)*slot,ly=T+(100-extra[i])/100*P;path+=`${i?'L':'M'}${x},${ly}`;marks+=`<circle cx="${x}" cy="${ly}" r="3" fill="#173e64"/><text x="${x}" y="${ly-8}" text-anchor="middle" font-size="10" fill="#173e64">${extra[i].toFixed(0)}%</text>`}marks+=`<path d="${path}" fill="none" stroke="#173e64" stroke-width="2.5"/>`}
  graph.innerHTML=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(title)}"><text x="${L}" y="23" font-size="13" font-weight="700" fill="#244d63">${esc(title)}</text>${grid}${marks}<text x="${(L+w-R)/2}" y="${h-10}" text-anchor="middle" font-size="11" fill="#516d7d">${kind==='histogram'?'Daily P&L interval (₹)':'Straddle range (₹)'}</text></svg>`;
  for(const node of graph.querySelectorAll('.altDatum')){const i=Number(node.dataset.alt),label=labels[i],tag=node.dataset.tag,value=tag?(tagRows.get(tag)||[]).filter(r=>straddleZone(null,edges,r.price)===i).reduce((a,r)=>a+r.pnl,0):values[i];node.style.cursor='crosshair';const show=e=>{tip.innerHTML=`<b>${esc(label)}${tag?' · '+esc(tag):''}</b><div class="tipgrid"><span>${kind==='histogram'?'Matched days':'P&L'}</span><span>${kind==='histogram'?fmt(value):'₹'+fmt(value)}</span>${kind==='pareto'?`<span>Cumulative share</span><span>${extra[i].toFixed(1)}%</span>`:''}</div>`;tip.hidden=false;tip.style.left=Math.max(4,Math.min(e.clientX+14,innerWidth-300))+'px';tip.style.top=Math.max(4,Math.min(e.clientY+14,innerHeight-180))+'px'};node.onpointerenter=show;node.onpointermove=show;node.onpointerleave=()=>tip.hidden=true;node.onfocus=show;node.onblur=()=>tip.hidden=true}
}
function renderStraddleGraph(bands,measure){
  const graph=document.getElementById("straddlePnlGraph"),tooltip=document.getElementById("straddleTooltip");tooltip.hidden=true;
  if(!bands.some(b=>b.days)){graph.textContent="No matching straddle prices for this selection.";return}
  const metric=b=>measure==="average"?b.average:b.total;
  const vmin=Math.min(0,...bands.map(metric)),vmax=Math.max(0,...bands.map(metric)),span=vmax-vmin||1;
  const w=Math.max(730,Math.round((bands.length*150+100)*straddleGraphZoom)),h=395,left=105,right=25,top=40,bottom=95,plot=h-top-bottom;
  const y=v=>top+(vmax-v)/span*plot;
  const ticks=Array.from({length:5},(_,i)=>vmin+(vmax-vmin)*i/4).map(v=>`<g><line x1="${left}" x2="${w-right}" y1="${y(v)}" y2="${y(v)}" stroke="${Math.abs(v)<1e-8?"#879dac":"#e5edf2"}"/><text x="${left-8}" y="${y(v)+4}" text-anchor="end" font-size="11" fill="#587081">${Math.round(v).toLocaleString('en-IN')}</text></g>`).join("");
  const cell=(w-left-right)/bands.length,maxPositive=Math.max(0,...bands.map(metric)),maxNegative=Math.max(0,...bands.map(b=>-metric(b)));
  const bars=bands.map((b,i)=>{
    const v=metric(b),x=left+i*cell+cell*.2,bw=cell*.6,barY=Math.min(y(0),y(v)),bh=Math.max(b.days?3:0,Math.abs(y(v)-y(0)));
    const intensity=v>=0?(maxPositive?v/maxPositive:0):(maxNegative?-v/maxNegative:0);
    const color=!b.days?'#cad5dd':v>=0?`hsl(151 54% ${Math.round(71-intensity*34)}%)`:`hsl(5 63% ${Math.round(72-intensity*30)}%)`;
    return `<g class="pnlBar" data-zone="${i}" tabindex="0" role="button" aria-label="${b.label}, ${b.days} days"><rect x="${x}" y="${barY}" width="${bw}" height="${bh}" rx="5" fill="${color}"/><text x="${x+bw/2}" y="${Math.max(22,barY-9)}" text-anchor="middle" font-size="12" font-weight="700" fill="#24425a">${b.days?Math.round(v).toLocaleString('en-IN'):'—'}</text><text x="${x+bw/2}" y="${h-48}" text-anchor="middle" font-size="12" fill="#304c60">${b.label}</text><text x="${x+bw/2}" y="${h-27}" text-anchor="middle" font-size="11" fill="#718a9c">${b.days} days</text></g>`;
  }).join("");
  graph.innerHTML=`<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Straddle range versus ${measure} P&L"><text x="${left}" y="20" font-size="12" font-weight="700" fill="#284b62">${measure==='average'?'Average daily':'Total'} P&amp;L (₹)</text>${ticks}${bars}<text x="${(left+w-right)/2}" y="${h-5}" text-anchor="middle" font-size="12" font-weight="700" fill="#284b62">Straddle price range (₹)</text></svg>`;
  const money=x=>Math.round(x).toLocaleString('en-IN');
  function showTip(event,band){tooltip.innerHTML=`<b>${band.label}</b><div class="tipgrid"><span>Matched days</span><span>${band.days}</span><span>Winning days</span><span>${band.wins}</span><span>Total P&amp;L</span><span>₹${money(band.total)}</span><span>Average / day</span><span>₹${money(band.average)}</span><span>Return / margin</span><span>${band.returnPct==null?'—':band.returnPct.toFixed(2)+'%'}</span><span>Closing DD</span><span>₹${money(band.dd)}${band.ddPct==null?'':' ('+band.ddPct.toFixed(2)+'%)'}</span></div>`;tooltip.hidden=false;const x=event.clientX||innerWidth/2,y=event.clientY||innerHeight/2;tooltip.style.left=Math.min(x+16,innerWidth-300)+'px';tooltip.style.top=Math.min(y+16,innerHeight-230)+'px'}
  for(const node of graph.querySelectorAll('[data-zone]')){const band=bands[Number(node.dataset.zone)];node.onpointerenter=e=>showTip(e,band);node.onpointermove=e=>showTip(e,band);node.onpointerleave=()=>tooltip.hidden=true;node.onfocus=e=>showTip(e,band);node.onblur=()=>tooltip.hidden=true}
}
document.getElementById("straddleZoomIn").onclick=()=>{straddleGraphZoom=Math.min(2.5,straddleGraphZoom+.25);renderStraddleAnalysis()};
document.getElementById("straddleZoomOut").onclick=()=>{straddleGraphZoom=Math.max(.75,straddleGraphZoom-.25);renderStraddleAnalysis()};
document.getElementById("straddleZoomReset").onclick=()=>{straddleGraphZoom=1;renderStraddleAnalysis()};
document.getElementById("analysisIndex").onchange=e=>{instrumentSelect.value=e.target.value;switchInstrument(e.target.value)};
document.getElementById("analysisStraddleTime").onchange=e=>{document.getElementById("straddleTime").value=e.target.value;straddleTime=e.target.value;updateStraddleCoverage();updateSubtitle();render()};
document.getElementById("analysisStraddleTag").onchange=renderStraddleAnalysis;
document.getElementById("analysisPnlMeasure").onchange=renderStraddleAnalysis;
document.getElementById("straddleChartType").onchange=renderStraddleAnalysis;
function fillStraddleRangeEditor(){
  const index=instrumentSelect.value,time=straddleTime,edges=currentStraddleEdges;
  document.getElementById("straddleRangeCaption").textContent=`${index} · ${time} boundaries (₹)`;
  document.getElementById("straddleRangeInputs").innerHTML=edges.map((value,i)=>`<label>Boundary ${i+1}<input type="number" min="0.01" step="0.01" value="${value}" data-boundary="${i}"></label>`).join("");
  document.getElementById("straddleRangeError").textContent="";
}
document.getElementById("editStraddleRanges").onclick=()=>{const panel=document.getElementById("straddleRangeEditor");panel.hidden=!panel.hidden;document.getElementById("editStraddleRanges").setAttribute("aria-expanded",String(!panel.hidden));if(!panel.hidden)fillStraddleRangeEditor()};
document.getElementById("saveStraddleRanges").onclick=()=>{const values=[...document.querySelectorAll("#straddleRangeInputs [data-boundary]")].map(e=>Number(e.value));if(values.length!==4||values.some((v,i)=>!(v>0)||(i>0&&v<=values[i-1]))){document.getElementById("straddleRangeError").textContent="Enter four positive boundaries in ascending order.";return}customStraddleRanges[instrumentSelect.value+"|"+straddleTime]=values;try{localStorage.setItem(RANGE_STORAGE_KEY,JSON.stringify(customStraddleRanges))}catch{}renderStraddleAnalysis()};
document.getElementById("resetStraddleRanges").onclick=()=>{delete customStraddleRanges[instrumentSelect.value+"|"+straddleTime];try{localStorage.setItem(RANGE_STORAGE_KEY,JSON.stringify(customStraddleRanges))}catch{}fillStraddleRangeEditor();renderStraddleAnalysis()};
document.getElementById("zoneTagSort").onchange=renderStraddleAnalysis;
document.getElementById("matrixSortMetric").onchange=renderStraddleAnalysis;
document.getElementById("openBasketResearch").onclick=()=>{const base=location.pathname.includes("/per_tag_dashboards/")||location.pathname.includes("/per_portfolio_dashboards/")?"../basket_research.html":"basket_research.html";const url=new URL(base,location.href);url.searchParams.set("index",instrumentSelect.value);url.searchParams.set("time",straddleTime);window.open(url.href,"_blank","noopener")};
const vixBlock=document.getElementById("vixBlock"), vminEl=document.getElementById("vmin"), vmaxEl=document.getElementById("vmax");
function setDte(a,b){ dmin=a; dmax=b; mn.value=a; mx.value=b; render(); }
function setVix(a,b){
  vixMin = a==null ? null : Number(a);
  vixMax = b==null ? null : Number(b);
  vminEl.value = vixMin==null ? "" : vixMin;
  vmaxEl.value = vixMax==null ? "" : vixMax;
  updateSubtitle(); render();
}
function updateVix(){
  const a=parseFloat(vminEl.value), b=parseFloat(vmaxEl.value);
  vixMin = Number.isFinite(a) ? a : null;
  vixMax = Number.isFinite(b) ? b : null;
  if(vixMin!=null && vixMax!=null && vixMin>vixMax){ const t=vixMin; vixMin=vixMax; vixMax=t; vminEl.value=vixMin; vmaxEl.value=vixMax; }
  updateSubtitle(); render();
}
function updateCosts(){
  const sv=parseFloat(slipEl.value), bv=parseFloat(brokerageEl.value), mv=parseFloat(marginEl.value);
  slippage = Number.isFinite(sv) && sv>=0 ? sv : 0;
  brokeragePerCr = Number.isFinite(bv) && bv>=0 ? bv : 0;
  marginAmount = Number.isFinite(mv) && mv>=0 ? mv : 0;
  updateSubtitle();
  render();
}
slipEl.oninput=updateCosts;
brokerageEl.oninput=updateCosts;
marginEl.oninput=()=>{const value=Number(marginEl.value);if(value>0){indexMargins[instrumentSelect.value]=value;try{localStorage.setItem(MARGIN_STORAGE_KEY,JSON.stringify(indexMargins))}catch{}}updateCosts()};
document.getElementById("ddBasis").onchange=e=>{
  drawdownMode=e.target.value;
  updateSubtitle();render();
};
vminEl.oninput=updateVix;
vmaxEl.oninput=updateVix;
const spBlock=document.getElementById("straddlePriceBlock"), spMinEl=document.getElementById("smin"), spMaxEl=document.getElementById("smax");
function updateStraddleCoverage(){
  const price=D.straddlePriceProfile||{},decay=D.straddleDecay||{},dates=new Set(D.dates);
  const priceDates=Object.keys(price).filter(d=>dates.has(d));
  const decayDates=Object.keys(decay).filter(d=>dates.has(d));
  const timeDates=new Set(),exactTimeDates=new Set(),exact=new Set(),matched=new Set();
  for(const date of priceDates)for(const times of Object.values(price[date])){
    const observed=times[straddleTime];if(!observed)continue;
    timeDates.add(date);
    if((observed[2]||straddleTime)===straddleTime)exactTimeDates.add(date);
  }
  for(const [leg,values] of Object.entries(D.series)){
    const dtes=D.dteProf[D.legProf[leg]]||[];
    values.forEach((v,i)=>{if(v==null)return;
      if(price[D.dates[i]]?.[String(dtes[i])]?.[straddleTime])exact.add(D.dates[i]);
      if(straddlePriceRange(i,dtes[i]))matched.add(D.dates[i]);
    });
  }
  document.getElementById("straddleStatus").textContent=`${matched.size}/${D.dates.length} dates at ${straddleTime} (${exactTimeDates.size} exact time)`;
  document.getElementById("decayStatus").textContent=`${decayDates.length}/${D.dates.length} dates with decay data`;
}
function syncInstrumentPriceControls(){
  const available=!!(D.straddlePriceProfile && Object.keys(D.straddlePriceProfile).length);
  [spMinEl,spMaxEl,document.getElementById("sreset")].forEach(el=>{el.disabled=!available;el.title=available?"":"No matching straddle CSV data";});
  spMinEl.placeholder=available?"min":"No data";
  spMaxEl.placeholder=available?"max":"No data";
}
syncInstrumentPriceControls();

function updateStraddlePrice(){
  const a=parseFloat(spMinEl.value), b=parseFloat(spMaxEl.value);
  straddleMin=Number.isFinite(a) ? a : null;
  straddleMax=Number.isFinite(b) ? b : null;
  // Preserve the meaning of each input while the other field is being edited.
  updateSubtitle(); render();
}
spMinEl.oninput=updateStraddlePrice;
spMaxEl.oninput=updateStraddlePrice;
document.getElementById("straddleTime").onchange=e=>{straddleTime=e.target.value;updateStraddleCoverage();updateSubtitle();render();};
document.getElementById("sreset").onclick=()=>{
  straddleMin=null; straddleMax=null; spMinEl.value=""; spMaxEl.value=""; updateSubtitle(); render();
};
mn.oninput=()=>{ dmin=mn.value===""?D.dteMin:+mn.value; render(); };
mx.oninput=()=>{ dmax=mx.value===""?D.dteMax:+mx.value; render(); };
document.getElementById("presets").innerHTML = D.presets
  .map((p,i)=>`<button data-i="${i}">${p.label}</button>`).join("");
document.querySelectorAll("#presets button").forEach(b=>b.onclick=()=>{
  const p=D.presets[+b.dataset.i]; setDte(p.min,p.max);
});
document.getElementById("dreset").onclick=()=>setDte(D.dteMin,D.dteMax);

/* VIX presets from the currently loaded VIX/CVIX data. */
function rebuildVixControls(){
  document.getElementById("vixPresets").innerHTML = "";
  if(!(D.vix && Object.keys(D.vix).length)) return;
  vixBlock.style.display="block";
  document.getElementById("vixStatus").textContent="(loaded)";
  const vals=Object.values(D.vix).map(Number).filter(Number.isFinite);
  const rangeFor = names => {
    const a=[];
    Object.keys(D.vix).forEach(k=>{
      const r=D.vixRegime ? D.vixRegime[k] : null;
      if(names.includes(r)) a.push(Number(D.vix[k]));
    });
    return a.length ? [Math.min(...a),Math.max(...a)] : null;
  };
  const vp=[
    ["Normal", rangeFor(["Normal"])],
    ["High-VIX", rangeFor(["Elevated","High-Vol","Extreme"])],
    ["Low-VIX", rangeFor(["Below-Average","Low-Vol"])]
  ];
  document.getElementById("vixPresets").innerHTML=vp.filter(x=>x[1]).map((x,i)=>`<button data-vix-i="${i}">${x[0]}</button>`).join("");
  document.querySelectorAll("#vixPresets button").forEach(b=>b.onclick=()=>{ const r=vp[+b.dataset.vixI][1]; if(r) setVix(r[0],r[1]); });
  document.getElementById("vreset").onclick=()=>setVix(vals.length?Math.min(...vals):null, vals.length?Math.max(...vals):null);
  const allMin=vals.length?Math.min(...vals):null, allMax=vals.length?Math.max(...vals):null;
  if(vixMin==null && vixMax==null) setVix(allMin,allMax);
}
rebuildVixControls();

/* Optional browser-side VIX/CVIX + straddle loaders.
   Startup only asks for the HTML report. These controls let the user attach
   the optional data later, without rerunning the Python script. */
function normalizeDateKey(v){
  const raw=String(v||"").trim();
  const dm=raw.match(/^(\d{1,2})[-\/](\d{1,2})[-\/](\d{4})$/);
  if(dm) return `${dm[3]}-${dm[2].padStart(2,"0")}-${dm[1].padStart(2,"0")}`;
  const d=new Date(v);
  if(Number.isNaN(d.getTime())) return null;
  return d.toISOString().slice(0,10);
}
async function readVixBrowser(file){
  let rows=[];
  if(/\.csv$/i.test(file.name)){
    const text=await file.text();
    const lines=text.trim().split(/\r?\n/);
    if(!lines.length) throw new Error("empty VIX/CVIX file");
    const headers=lines[0].split(",").map(x=>x.trim().toLowerCase());
    const di=headers.indexOf("date"), vi=headers.findIndex(x=>x==="cvix"||x==="vix"), ri=headers.indexOf("regime");
    if(di<0||vi<0) throw new Error("VIX file must contain Date and CVIX (or VIX) columns");
    rows=lines.slice(1).map(line=>{
      const c=line.split(","); return {date:c[di],vix:c[vi],regime:ri>=0?c[ri]:null};
    });
  } else {
    if(typeof XLSX==="undefined") throw new Error("Excel parser could not be loaded; use CSV or allow internet access for the Excel parser.");
    const wb=XLSX.read(await file.arrayBuffer(),{type:"array"});
    const ws=wb.Sheets[wb.SheetNames[0]];
    const a=XLSX.utils.sheet_to_json(ws,{defval:null});
    const first=a[0]||{};
    const keys=Object.keys(first), lower=Object.fromEntries(keys.map(k=>[String(k).trim().toLowerCase(),k]));
    const dk=lower.date, vk=lower.cvix||lower.vix, rk=lower.regime;
    if(!dk||!vk) throw new Error("VIX file must contain Date and CVIX (or VIX) columns");
    rows=a.map(r=>({date:r[dk],vix:r[vk],regime:rk?r[rk]:null}));
  }
  const v={}, reg={};
  rows.forEach(r=>{const d=normalizeDateKey(r.date), n=Number(r.vix); if(d&&Number.isFinite(n)){v[d]=n;if(r.regime!=null)reg[d]=String(r.regime).trim();}});
  D.vix=v; D.vixRegime=Object.keys(reg).length?reg:null;
  rebuildVixControls();
  document.getElementById("vixFileName").textContent=`Loaded ${file.name} (${Object.keys(v).length} dates)`;
  updateSubtitle(); render();
}

document.getElementById("vixFile").onchange=async e=>{
  const f=e.target.files?.[0]; if(!f) return;
  try{ await readVixBrowser(f); }catch(err){ alert("VIX/CVIX load failed: "+err.message); }
};

async function readCsvRows(file){
  const text=await file.text(), lines=text.trim().split(/\r?\n/);
  if(!lines.length) return [];
  const parse=line=>line.split(",");
  const h=parse(lines[0]).map(x=>x.trim().toLowerCase());
  const idx=Object.fromEntries(h.map((x,i)=>[x,i]));
  if(idx.date==null||idx.straddle==null) return [];
  return lines.slice(1).map(line=>{const c=parse(line); return {date:c[idx.date],time:idx.time!=null?c[idx.time]:null,dte:idx.dte!=null?c[idx.dte]:null,straddle:c[idx.straddle]};});
}
async function readStraddleBrowser(files){
  const all=[]; for(const f of files){ try{ all.push(...await readCsvRows(f)); }catch(_){ } }
  const profile={}, byDate={};
  all.forEach(r=>{
    const d=normalizeDateKey(r.date), s=Number(r.straddle), dte=Number(r.dte);
    if(!d||!Number.isFinite(s)) return;
    if(Number.isFinite(dte) && r.time!=null){ const m=String(r.time).trim().match(/^(\d{1,2}):(\d{2})/);if(m){const time=m[1].padStart(2,"0")+":"+m[2];if(["09:16","10:00","13:30"].includes(time)){const k=String(Math.trunc(dte));profile[d]??={};profile[d][k]??={};profile[d][k][time]??=[Infinity,-Infinity];profile[d][k][time][0]=Math.min(profile[d][k][time][0],s);profile[d][k][time][1]=Math.max(profile[d][k][time][1],s);}} }
    if(r.time!=null){ const m=String(r.time).trim().match(/^(\d{1,2}):(\d{2})/); if(m){ const mins=+m[1]*60 + +m[2]; (byDate[d]??=[]).push({mins,s}); } }
  });
  const decay={};
  for(const [d,a] of Object.entries(byDate)){
    const o=a.filter(x=>x.mins>=551&&x.mins<=561).map(x=>x.s), c=a.filter(x=>x.mins>=925&&x.mins<=935).map(x=>x.s);
    if(o.length&&c.length){ const om=o.reduce((x,y)=>x+y,0)/o.length; if(om) decay[d]=round3((c.reduce((x,y)=>x+y,0)/c.length/om-1)*100); }
  }
  D.straddlePriceProfile=Object.keys(profile).length?profile:null;
  D.straddleDecay=Object.keys(decay).length?decay:null;
  D.instrumentData??={};
  D.instrumentData[instrumentSelect.value]={price:D.straddlePriceProfile,decay:D.straddleDecay,
    available:!!(D.straddlePriceProfile||D.straddleDecay),folder:"Browser-selected CSVs"};
  refreshDecayMenu();
  spBlock.style.display="block";
  decayBlock.style.display=Object.keys(decay).length?"block":"none";
  syncInstrumentPriceControls();
  updateStraddleCoverage();
  document.getElementById("straddleFileName").textContent=`Loaded ${files.length} CSV file${files.length===1?"":"s"} (${Object.keys(profile).length} dates)`;
  updateSubtitle(); render();
}
function round3(x){return Math.round(x*1000)/1000;}
document.getElementById("straddleFiles").onchange=async e=>{const fs=[...(e.target.files||[])]; if(!fs.length)return; await readStraddleBrowser(fs);};

/* Straddle-decay bucket dropdown: default None (no filter). Buckets are
   built server-side in DECAY_BUCKETS (5%-wide bins from -50% to +50%). */
const decayBlock=document.getElementById("decayBlock"),
      decayTrigger=document.getElementById("decayTrigger"),
      decayMenu=document.getElementById("decayMenu");
function closeDecayMenu(){decayMenu.hidden=true;decayTrigger.setAttribute("aria-expanded","false");}
let decayOptions=[{label:"None",bucket:null}];
function refreshDecayMenu(){
  const values=Object.values(D.straddleDecay||{}).map(Number).filter(Number.isFinite);
  const lo=values.length?Math.floor(Math.min(...values)/5)*5:0;
  const hi=values.length?Math.ceil(Math.max(...values)/5)*5:0;
  decayOptions=[{label:"None",bucket:null}];
  for(let center=lo;center<=hi;center+=5){
    const label=center===0?"0%":`${center>0?"+":""}${center}%`;
    decayOptions.push({label,bucket:{label,lo:center-2.5,hi:center+2.5}});
  }
  decayMenu.innerHTML=decayOptions.map((o,i)=>`<button type="button" class="decay-option${i===0?' active':''}" data-idx="${i}">${o.label}</button>`).join("");
  decayBucket=null;decayTrigger.innerHTML='None <span>▾</span>';
  decayBlock.style.display=values.length?"block":"none";
  closeDecayMenu();
}
decayTrigger.onclick=()=>{const open=decayMenu.hidden;decayMenu.hidden=!open;decayTrigger.setAttribute("aria-expanded",String(open));};
decayMenu.onclick=e=>{
  const choice=e.target.closest("button[data-idx]");if(!choice)return;
  const idx=Number(choice.dataset.idx),picked=decayOptions[idx];
  if(!picked)return;
  decayBucket=picked.bucket;
  decayTrigger.innerHTML=`${picked.label} <span>▾</span>`;
  decayMenu.querySelectorAll("button").forEach(b=>b.classList.toggle("active",Number(b.dataset.idx)===idx));
  closeDecayMenu();render();
};
document.addEventListener("click",e=>{if(!document.getElementById("decayDropdown").contains(e.target))closeDecayMenu();});
decayTrigger.addEventListener("keydown",e=>{if(e.key==="Escape")closeDecayMenu();});

const instrumentSelect=document.getElementById("instrumentSelect");
function switchInstrument(name){
  const mcx=name==="MCX CRUDE"||name==="NATURAL GAS";
  const timeSelect=document.getElementById("straddleTime");
  const times=mcx?["09:16","15:30","20:00"]:["09:16","10:00","13:30"];
  if(!times.includes(straddleTime))straddleTime="09:16";
  timeSelect.replaceChildren(...times.map(t=>new Option(t,t)));
  timeSelect.value=straddleTime;
  document.getElementById("decayLabel").textContent=`Straddle Decay (09:16→${mcx?"20:00":"15:30"})`;
  const dataset=(D.instrumentData||{})[name]||{};
  D.straddlePriceProfile=dataset.price||null;
  D.straddleDecay=dataset.decay||null;
  marginEl.value=indexMargins[name]||"";
  marginAmount=Number(marginEl.value)||0;
  straddleMin=null;straddleMax=null;decayBucket=null;
  spMinEl.value="";spMaxEl.value="";
  syncInstrumentPriceControls();
  refreshDecayMenu();updateStraddleCoverage();
  if(monthlyExpiryOnly)document.getElementById("monthlyExpiryStatus").textContent=`${D.dates.filter((_,i)=>isMonthlyExpiryDate(i)).length} monthly expiry dates for ${name}`;updateSubtitle();render();
}
instrumentSelect.onchange=()=>switchInstrument(instrumentSelect.value);
instrumentSelect.value=D.initialInstrument||"NIFTY";

/* Start Date / End Date — filters which trading days are included everywhere
   (tiles, tables, charts, monthly breakup), on top of the DTE filter above.
   The report's dates aren't all trading days (weekends/holidays are absent),
   so a picked date is snapped to the nearest trading day inside the window. */
const FIRST_DATE = D.dates[0], LAST_DATE = D.dates[D.dates.length-1];
function idxForDate(dateStr, mode){
  if(mode==="start"){
    for(let i=0;i<D.dates.length;i++) if(D.dates[i]>=dateStr) return i;
    return D.dates.length-1;
  }
  for(let i=D.dates.length-1;i>=0;i--) if(D.dates[i]<=dateStr) return i;
  return 0;
}
const dsEl=document.getElementById("dateStart"), deEl=document.getElementById("dateEnd");
dsEl.min=deEl.min=FIRST_DATE; dsEl.max=deEl.max=LAST_DATE;
function setDateRange(startIdx,endIdx){
  dateStartIdx=startIdx; dateEndIdx=endIdx;
  dsEl.value=D.dates[startIdx]; deEl.value=D.dates[endIdx];
  render();
}
document.getElementById("fullHistoryDd").onclick=()=>{
  fullHistoryDd=!fullHistoryDd;
  const b=document.getElementById("fullHistoryDd");
  b.setAttribute("aria-pressed",String(fullHistoryDd));
  b.textContent=fullHistoryDd?"Max DD uses full history":"Keep full-history Max DD";
  document.getElementById("fullHistoryDdStatus").textContent=fullHistoryDd?`Drawdown starts ${dstr(0)}; P&L remains on selected dates.`:"";
  render();
};
dsEl.onchange=()=>{
  let s=idxForDate(dsEl.value||FIRST_DATE,"start");
  if(s>dateEndIdx) s=dateEndIdx;
  setDateRange(s,dateEndIdx);
};
deEl.onchange=()=>{
  let e=idxForDate(deEl.value||LAST_DATE,"end");
  if(e<dateStartIdx) e=dateStartIdx;
  setDateRange(dateStartIdx,e);
};

/* quick date-range presets, anchored to the most recent date in the backtest
   (there's no "today" here — the latest trading day stands in for it) */
const DATE_PRESETS = [
  {label:"1 Month",     months:1},
  {label:"3 Month",     months:3},
  {label:"6 Month",     months:6},
  {label:"Current Year",type:"ytd"},
  {label:"1 Year",      months:12},
  {label:"Last Year",   type:"lastyear"},
  {label:"All",         type:"all"},
];
function computeDatePreset(p){
  if(p.type==="all") return [0, D.dates.length-1];
  const lastD=new Date(LAST_DATE+"T00:00:00");
  if(p.type==="ytd")
    return [idxForDate(lastD.getFullYear()+"-01-01","start"), D.dates.length-1];
  if(p.type==="lastyear"){
    const y=lastD.getFullYear()-1;
    return [idxForDate(y+"-01-01","start"), idxForDate(y+"-12-31","end")];
  }
  const start=new Date(lastD);
  start.setMonth(start.getMonth()-p.months);
  return [idxForDate(start.toISOString().slice(0,10),"start"), D.dates.length-1];
}
document.getElementById("datePresets").innerHTML = DATE_PRESETS
  .map((p,i)=>`<button data-i="${i}">${p.label}</button>`).join("");
document.querySelectorAll("#datePresets button").forEach(b=>b.onclick=()=>{
  const [s,e]=computeDatePreset(DATE_PRESETS[+b.dataset.i]);
  setDateRange(Math.min(s,e),Math.max(s,e));
});
dsEl.value=FIRST_DATE; deEl.value=LAST_DATE;
const weekdayButtons=[...document.querySelectorAll("#weekdayPicks .weekday-btn")];
function updateWeekdaySelection(){
  selectedWeekdays.clear();
  weekdayButtons.forEach(b=>{if(b.classList.contains("on")) selectedWeekdays.add(Number(b.dataset.day));});
  render();
}
weekdayButtons.forEach(b=>b.onclick=()=>{
  b.classList.toggle("on"); b.setAttribute("aria-pressed",String(b.classList.contains("on")));
  updateWeekdaySelection();
});
document.getElementById("weekdayAll").onclick=()=>{
  weekdayButtons.forEach(b=>{b.classList.add("on");b.setAttribute("aria-pressed","true")}); updateWeekdaySelection();
};
document.getElementById("weekdayNone").onclick=()=>{
  weekdayButtons.forEach(b=>{b.classList.remove("on");b.setAttribute("aria-pressed","false")}); updateWeekdaySelection();
};
for(const [id,key] of [["excludeCas","cas"],["excludePreBudget","prebudget"]]){
  const btn=document.getElementById(id);
  btn.onclick=()=>{
    if(key==="cas")excludeCas=!excludeCas;else excludePreBudget=!excludePreBudget;
    const active=key==="cas"?excludeCas:excludePreBudget;
    btn.setAttribute("aria-pressed",String(active));
    btn.textContent=key==="cas"?(active?"Include CAS: 1 Aug–6 Dec 2026":"Exclude CAS: 1 Aug–6 Dec 2026")
      :(active?"Include Pre-budget: 14–31 Jan (all years)":"Exclude Pre-budget: 14–31 Jan (all years)");
    updateSubtitle();render();
  };
}

document.getElementById("removeLoss3m").onclick=()=>{
  const candidates = effectiveTags().flatMap(t=>effectiveLegsOfTag(t))
    .filter(L => loss3mInfo([L]).loss);
  if(!candidates.length){alert("No active portfolios with a 3-month loss under the current filters.");return;}
  runHistoryAction(()=>{
    candidates.forEach(L=>{
      legOff.add(L);
      pfUnsel.delete(L);
      pfRowSel.delete(L);
    });
  });
  renderTaglist();render();
};
/* Multi-date exclusion picker: every change takes effect immediately. */
function toggleTopDays(kind){
  const own=topDayExclusions[kind];
  if(own.size){own.forEach(d=>removedDates.delete(d));own.clear();}
  else{
    const ranked=series(pickedLegs()).filter(([,v])=>kind==="profit"?v>0:v<0)
      .sort((a,b)=>kind==="profit"?b[1]-a[1]:a[1]-b[1]).slice(0,5);
    ranked.forEach(([i])=>{const d=D.dates[i];if(!removedDates.has(d)){removedDates.add(d);own.add(d);}});
    if(!ranked.length){alert(`No ${kind} days in the current selection.`);return;}
  }
  syncTopDayButtons();
  updateSubtitle();render();
}
function syncTopDayButtons(){
  document.getElementById("removeTopProfit").textContent=topDayExclusions.profit.size?"Restore top 5 profit days":"Exclude top 5 profit days";
  document.getElementById("removeTopLoss").textContent=topDayExclusions.loss.size?"Restore top 5 loss days":"Exclude top 5 loss days";
}
document.getElementById("removeTopProfit").onclick=()=>toggleTopDays("profit");
document.getElementById("removeTopLoss").onclick=()=>toggleTopDays("loss");
const removeDatesBtn=document.getElementById("removeDates");
const removeDatesPopup=document.createElement("div");
removeDatesPopup.id="removeDatesPopup";
removeDatesPopup.style.cssText="display:none;position:fixed;z-index:10000;width:min(480px,calc(100vw - 24px));max-height:min(520px,calc(100vh - 24px));background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:8px;box-shadow:0 10px 35px rgba(0,0,0,.2);padding:10px;";
removeDatesPopup.innerHTML=`
  <input id="removeDatesSearch" type="search" placeholder="Search dates..." aria-label="Search dates" style="width:100%;padding:7px;margin-bottom:8px;border:1px solid var(--line);border-radius:5px;background:var(--card);color:var(--ink)">
  <div style="display:flex;gap:5px;flex-wrap:wrap;margin-bottom:8px">
    <button type="button" data-date-action="all">Select all</button>
    <button type="button" data-date-action="none">Clear all</button>
    <button type="button" data-date-action="visible-all">Select visible</button>
    <button type="button" data-date-action="visible-none">Clear visible</button>
  </div>
  <div id="removeDatesList" style="overflow-y:auto;max-height:min(340px,45vh);border:1px solid var(--line);border-radius:5px"></div>
  <div id="removeDatesCount" style="font-size:11px;color:var(--muted);margin-top:7px"></div>`;
document.body.appendChild(removeDatesPopup);
const removeDatesSearch=removeDatesPopup.querySelector("#removeDatesSearch");
const removeDatesList=removeDatesPopup.querySelector("#removeDatesList");
const removeDatesCount=removeDatesPopup.querySelector("#removeDatesCount");
const dateLabel=d=>{const [y,m,day]=d.split("-");return `${day}-${new Date(Number(y),Number(m)-1,Number(day)).toLocaleString("en-GB",{month:"short"})}-${y}`;};
function matchingRemoveDates(){
  const q=removeDatesSearch.value.trim().toLowerCase();
  return D.dates.filter(d=>d.toLowerCase().includes(q)||dateLabel(d).toLowerCase().includes(q));
}
function drawRemoveDatesList(){
  const matches=matchingRemoveDates();
  removeDatesList.innerHTML=matches.map(d=>`<label style="display:flex;align-items:center;gap:9px;padding:6px 9px;border-bottom:1px solid var(--line);cursor:pointer;font-size:12px"><input type="checkbox" data-date="${d}" ${removedDates.has(d)?"":"checked"} style="accent-color:var(--accent)"><span>${dateLabel(d)}</span></label>`).join("") || '<div style="padding:12px;color:var(--muted)">No matching dates</div>';
  removeDatesCount.textContent=`${D.dates.length-removedDates.size} included · ${removedDates.size} excluded · ${matches.length} matching search`;
}
function applyRemoveDatesChange(){syncTopDayButtons();updateSubtitle();render();drawRemoveDatesList();}
removeDatesList.addEventListener("change",e=>{
  if(!e.target.matches('input[data-date]'))return;
  const d=e.target.dataset.date;
  if(e.target.checked){removedDates.delete(d);topDayExclusions.profit.delete(d);topDayExclusions.loss.delete(d);}
  else removedDates.add(d);
  applyRemoveDatesChange();
});
removeDatesSearch.addEventListener("input",drawRemoveDatesList);
removeDatesPopup.querySelectorAll("[data-date-action]").forEach(b=>b.addEventListener("click",()=>{
  const action=b.dataset.dateAction;
  const dates=action.startsWith("visible")?matchingRemoveDates():D.dates;
  const include=action==="all"||action==="visible-all";
  dates.forEach(d=>{if(include){removedDates.delete(d);topDayExclusions.profit.delete(d);topDayExclusions.loss.delete(d);}else removedDates.add(d);});
  applyRemoveDatesChange();
}));
removeDatesBtn.onclick=()=>{
  if(removeDatesPopup.style.display!=="none"){removeDatesPopup.style.display="none";return;}
  const r=removeDatesBtn.getBoundingClientRect();
  removeDatesPopup.style.display="block";
  const h=removeDatesPopup.getBoundingClientRect().height;
  removeDatesPopup.style.left=Math.max(12,Math.min(r.left,window.innerWidth-removeDatesPopup.offsetWidth-12))+"px";
  removeDatesPopup.style.top=(r.bottom+8+h<=window.innerHeight? r.bottom+8 : Math.max(12,r.top-h-8))+"px";
  drawRemoveDatesList();removeDatesSearch.focus();
};
document.addEventListener("pointerdown",e=>{
  if(!removeDatesPopup.contains(e.target)&&!removeDatesBtn.contains(e.target))removeDatesPopup.style.display="none";
});
document.addEventListener("keydown",e=>{if(e.key==="Escape")removeDatesPopup.style.display="none";});


document.getElementById("tabs").innerHTML =
  TABS.map((t,i)=>`<div class="tab${i===0?" on":""}" data-i="${i}">${t}</div>`).join("");
document.querySelectorAll(".tab").forEach(el=>el.onclick=()=>{
  document.querySelectorAll(".tab").forEach(x=>x.classList.remove("on"));
  el.classList.add("on"); tab=+el.dataset.i; drawPanel();
});
document.querySelectorAll(".sec>.bar").forEach(b=>b.onclick=()=>
  document.getElementById(b.dataset.t).classList.toggle("closed"));

function updateSubtitle(){
  const subtitle=document.getElementById("sub");
  if(!subtitle)return;
  const chips = [
    D.source,
    `${D.dates.length} trading days`,
    `${dstr(0)} &rarr; ${dstr(D.dates.length-1)}`,
    `DTE ${D.dteMin}&ndash;${D.dteMax}`,
    `${TAGS.length} strategy tags`,
    `${Object.keys(D.series).length} portfolios`,
    `Slippage ${slippage.toFixed(2)}%`,
    `Brokerage &#8377;${Number(brokeragePerCr).toLocaleString("en-IN")}/Cr`,
    marginAmount>0 ? `Margin &#8377;${Number(marginAmount).toLocaleString("en-IN")}` : `Margin not set`,
    drawdownMode==="intraday" ? "DD: conservative intraday-low bound" : "DD: daily close",
    D.vix ? (vixMin!=null || vixMax!=null ? `VIX ${vixMin!=null?vixMin.toFixed(2):""}&ndash;${vixMax!=null?vixMax.toFixed(2):""}` : `VIX/CVIX loaded`) : null,
    D.straddlePriceProfile ? (straddleMin!=null || straddleMax!=null ? `Straddle ${straddleTime} ₹${straddleMin!=null?straddleMin.toFixed(2):""}&ndash;${straddleMax!=null?straddleMax.toFixed(2):""}` : `Straddle ${straddleTime} loaded`) : null,
    removedDates.size ? `${removedDates.size} dates removed` : null,
    excludeCas ? "CAS excluded: 1 Aug–6 Dec 2026" : null,
    excludePreBudget ? "Pre-budget excluded: 14–31 Jan each year" : null,
    D.straddleDecay ? (decayBucket ? `Decay ${decayBucket.label}` : `Straddle decay loaded`) : null,
  ];
  subtitle.innerHTML = chips
    .filter(c=>c!=null)
    .map((c,i)=>`<span class="chip${i===0?" src":""}">${c}</span>`).join("");
}
updateSubtitle();
mn.value=dmin; mx.value=dmax;
const detailPinArea=document.getElementById("detailPinArea");
const pinDetails=document.getElementById("pinDetails");
pinDetails.checked=localStorage.getItem("mtquantPinDetails") === "1";
detailPinArea.classList.toggle("pinned",pinDetails.checked);
pinDetails.addEventListener("change",()=>{
  detailPinArea.classList.toggle("pinned",pinDetails.checked);
  localStorage.setItem("mtquantPinDetails",pinDetails.checked?"1":"0");
});
switchInstrument(instrumentSelect.value);
calculateMaxLoss();
calculateMaxProfit();
</script></body></html>
"""


def load_tag_sl_types() -> tuple[dict, str | None]:
    """Classify saved mtQuant tags by the highest configured percentage leg SL."""
    snapshot = Path(__file__).resolve().parent / "report_runs" / "combined_runs" / "catalog_snapshot.json"
    try:
        saved = json.loads(snapshot.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, None
    by_tag = {}
    pattern = re.compile(r"^legs\[([^]]+)\]\.sl_value\.value$")
    for config in saved.get("configs", {}).values():
        tag = str(config.get("strategy_tag") or "").strip().lower()
        if not tag:
            continue
        values = by_tag.setdefault(tag, [])
        for key, value in config.items():
            match = pattern.match(key)
            if not match or config.get(f"legs[{match.group(1)}].sl_value.is_percent") is not True:
                continue
            try:
                pct = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(pct) and pct > 0:
                values.append(pct)
    return ({tag: {"type": "trend" if max(values) <= 45 else "nontrend",
                   "maxLegSl": max(values)} for tag, values in by_tag.items() if values},
            saved.get("fetched"))


def write_dashboard(leg_daily_all: pd.DataFrame, source: str, path: Path,
                     tag_files: dict | None = None, leg_files: dict | None = None,
                     vix_df: pd.DataFrame | None = None,
                     decay_df: pd.DataFrame | None = None, straddle_profile: dict | None = None,
                     instrument_data: dict | None = None,
                     report_day_min: dict | None = None,
                     report_day_max: dict | None = None,
                     tag_sl_types: dict | None = None,
                     tag_sl_fetched: str | None = None) -> None:
    """mtQuant-style dashboard: tag multi-select + DTE min/max, all stats computed live."""
    dates = sorted(leg_daily_all["date"].unique())
    idx = {d: i for i, d in enumerate(dates)}

    tags = {}
    for tag, d in leg_daily_all.groupby("tag"):
        tags[tag] = sorted(d["leg"].unique().tolist())

    # Instruments in one report can sit on different expiry cycles (crude at 15 DTE
    # while natural gas is at 21 on the same date), so DTE is stored per leg-day.
    # Legs sharing a cycle share an identical DTE row, so rows are de-duplicated
    # into profiles and each leg just points at one.
    series, turnover, intraday_low, intraday_high, leg_prof, profiles, prof_idx = {}, {}, {}, {}, {}, [], {}
    for leg, d in leg_daily_all.groupby("leg"):
        pnl_row = [None] * len(dates)
        turnover_row = [0.0] * len(dates)
        low_row = [None] * len(dates)
        high_row = [None] * len(dates)
        dte_row = [None] * len(dates)
        for dt, pnl, trn, dte, low, high in zip(d["date"], d["pnl"], d["turnover"], d["dte"], d["intraday_min"], d["intraday_max"]):
            j = idx[dt]
            pnl_row[j] = round(float(pnl), 2)
            turnover_row[j] = round(float(trn), 2)
            low_row[j] = round(float(low), 2) if pd.notna(low) else None
            high_row[j] = round(float(high), 2) if pd.notna(high) else None
            dte_row[j] = int(dte)
        series[leg] = pnl_row
        turnover[leg] = turnover_row
        intraday_low[leg] = low_row
        intraday_high[leg] = high_row
        key = tuple(dte_row)
        if key not in prof_idx:
            prof_idx[key] = len(profiles)
            profiles.append(dte_row)
        leg_prof[leg] = prof_idx[key]

    lo = int(leg_daily_all["dte"].min())
    hi = int(leg_daily_all["dte"].max())
    presets = [{"label": f"{h}-{l} DTE", "min": l, "max": h} for _, h, l in DTE_BUCKETS
               if l <= hi and h >= lo]
    if hi > DTE_BUCKETS[0][1]:
        presets.insert(0, {"label": f"{DTE_BUCKETS[0][1] + 1}+ DTE",
                           "min": DTE_BUCKETS[0][1] + 1, "max": hi})

    payload = {
        "source": source,
        "vix": ({str(pd.Timestamp(d).date()): round(float(v), 4)
                 for d, v in zip(vix_df["date"], vix_df["vix"])} if vix_df is not None else None),
        "vixRegime": ({str(pd.Timestamp(d).date()): str(r)
                       for d, r in zip(vix_df["date"], vix_df["regime"])}
                      if vix_df is not None and "regime" in vix_df.columns else None),
        "dates": [str(pd.Timestamp(d).date()) for d in dates],
        "dteProf": profiles,
        "legProf": leg_prof,
        "dteMin": lo,
        "dteMax": hi,
        "presets": presets,
        "tags": tags,
        "tagSlTypes": tag_sl_types or {},
        "tagSlFetched": tag_sl_fetched,
        "series": series,
        "turnover": turnover,
        "intradayLow": intraday_low,
        "intradayHigh": intraday_high,
        # The source day's MNP is synchronized basket MTM. It applies only to
        # the complete unfiltered report, so only the main dashboard receives it.
        "reportDayMin": report_day_min,
        "reportDayMax": report_day_max,
        "straddlePriceProfile": straddle_profile if straddle_profile else None,
        "straddleDecay": ({str(pd.Timestamp(d).date()): v
                            for d, v in zip(decay_df["date"], decay_df["decay_pct"])}
                           if decay_df is not None and len(decay_df) else None),
        "decayBuckets": DECAY_BUCKETS,
        "instrumentData": instrument_data or {},
        "initialInstrument": report_instrument(tags, series),
    }
    if tag_files:
        # lets the "open ↗" link in Strategy Wise Breakup jump to that tag's own
        # dedicated dashboard (same page, same interactivity, just that one tag)
        payload["tagFiles"] = tag_files
    if leg_files:
        payload["legFiles"] = leg_files
    title = escape(Path(source).name)
    source_status = (f"Loaded automatically ({len(straddle_profile)} dates)" if straddle_profile else "No local straddle data loaded")
    html = (DASHBOARD_TEMPLATE
            .replace("__DATA__", json.dumps(payload))
            .replace("__TITLE__", title)
            .replace("__STRADDLE_SOURCE_STATUS__", source_status))
    path.write_text(html, encoding="utf-8")
    if path.name == "dashboard_MTquant_exact_DD.html":
        from mtquant_basket_research import write_basket_research
        write_basket_research(payload, path.with_name("basket_research.html"))


def monthly(daily: pd.DataFrame, by: str) -> pd.DataFrame:
    m = daily.copy()
    m["month"] = m["date"].dt.to_period("M").astype(str)
    return (
        m.pivot_table(index="month", columns=by, values="pnl", aggfunc="sum")
        .round(2)
        .sort_index()
    )


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Date-wise return and drawdown per strategy tag, with DTE bands."
    )
    ap.add_argument(
        "html",
        nargs="?",
        help="the report .htm/.html, or a folder to pick from; omit to pick interactively",
    )
    ap.add_argument("-o", "--outdir", type=Path, help="default: <report name>_report")
    ap.add_argument("--dir", dest="folder", help="folder to pick the report from")
    ap.add_argument("--latest", action="store_true", help="take the newest report, no prompt")
    ap.add_argument("--no-gui", action="store_true", help="use the console menu, not a dialog")
    ap.add_argument("--no-open", action="store_true", help="do not open generated HTML results in a browser")
    ap.add_argument("--vix", type=Path, help="optional VIX/CVIX Excel file to preload; otherwise select later on the dashboard")
    ap.add_argument("--straddle", type=Path,
                     help="optional folder of straddle.csv files, for the straddle-decay dropdown filter; "
                          "omit to choose interactively")
    ap.add_argument(
        "--dte",
        help="keep only these DTE bands, e.g. '7-4', '3-0,7-4', '31+' "
        f"(buckets: {', '.join(b[0] for b in DTE_BUCKETS)})",
    )
    ap.add_argument("--dte-min", type=int, help="keep only days with DTE >= this")
    ap.add_argument("--dte-max", type=int, help="keep only days with DTE <= this")
    args = ap.parse_args()

    html = pick_html(args.html, args.folder, args.latest, use_gui=not args.no_gui)
    print(f"reading {html}  ({html.stat().st_size / 1e6:.1f} MB)")
    data = load_runs(html)

    # VIX/CVIX and straddle data are optional dashboard inputs. Do not prompt at startup.
    # If explicitly supplied on the command line, keep the existing pre-load behavior.
    vix_df = load_vix(args.vix) if args.vix else None
    if vix_df is not None:
        print(f"VIX/CVIX: {args.vix}  ({len(vix_df)} dates, {vix_df.date.min().date()} -> {vix_df.date.max().date()})")
    else:
        print("VIX/CVIX: not preloaded; select it later on the dashboard if required")

    instrument_data = load_instrument_data(args.straddle)
    mcx_data = instrument_data["MCX CRUDE"]
    straddle_folder = mcx_data["folder"]
    straddle_profile = mcx_data["price"] or {}
    decay = mcx_data["decay"] or {}
    decay_df = (pd.DataFrame({"date": pd.to_datetime(list(decay)),
                              "decay_pct": list(decay.values())}) if decay else None)
    if decay_df is not None and len(decay_df):
        print(f"straddle decay: {straddle_folder}  ({len(decay_df)} dates, "
              f"{decay_df.date.min().date()} -> {decay_df.date.max().date()})")
    else:
        print("straddle data unavailable: no usable CSV data found at the configured folder; straddle controls will be disabled")
        decay_df = None

    print("instrument straddle data:", ", ".join(f"{k}: {'loaded' if v['available'] else 'missing'}" for k,v in instrument_data.items()))

    leg_daily = build_leg_daily(data)
    option_legs = build_option_legs(data)
    leg_daily_all = leg_daily            # dashboard filters DTE itself, so keep every day

    ranges = parse_dte_filter(args.dte) if args.dte else []
    if args.dte_min is not None or args.dte_max is not None:
        ranges.append((args.dte_min if args.dte_min is not None else 0,
                       args.dte_max if args.dte_max is not None else 10**6))
    if ranges:
        leg_daily = apply_dte_filter(leg_daily, ranges)
        option_legs = apply_dte_filter(option_legs, ranges)
        if leg_daily.empty:
            raise SystemExit(f"no days match DTE filter {ranges}")
        # equity curves must be rebuilt on the surviving days only
        leg_daily = add_curve(leg_daily, "leg")

    tag_daily = build_tag_daily(leg_daily)

    tag_summary = summarise(tag_daily, "tag", "intraday_dd_bound")
    leg_summary = summarise(leg_daily, "leg", "intraday_dd")
    tag_dte = dte_summary(tag_daily, "tag", "intraday_dd_bound")
    leg_dte = dte_summary(leg_daily, "leg", "intraday_dd")

    if args.outdir:
        out = args.outdir
    else:
        stem = html.name
        while re.search(r"\.html?$", stem, re.I):        # "crude.htm.html" -> "crude"
            stem = re.sub(r"\.html?$", "", stem, flags=re.I)
        suffix = "_dte_" + args.dte.replace(",", "_") if args.dte else ""
        out = html.parent / f"{stem}_report_MTquant_exact_DD{suffix}"
    out.mkdir(parents=True, exist_ok=True)
    tag_daily.to_csv(out / "daily_by_tag.csv", index=False)
    leg_daily.to_csv(out / "daily_by_leg.csv", index=False)
    option_legs.to_csv(out / "option_legs.csv", index=False)
    tag_summary.to_csv(out / "summary_by_tag.csv", index=False)
    leg_summary.to_csv(out / "summary_by_leg.csv", index=False)
    tag_dte.to_csv(out / "summary_by_tag_dte.csv", index=False)
    leg_dte.to_csv(out / "summary_by_leg_dte.csv", index=False)

    leg_counts = leg_daily.groupby("tag")["leg"].nunique()
    grid = out / "pnl_dd_by_dte.xlsx"
    write_grid_xlsx(tag_dte, leg_dte, tag_summary, leg_summary, leg_counts, grid)

    page = out / "summary_dte.html"
    write_html_report(
        tag_dte, leg_dte, tag_summary, leg_summary, leg_counts, tag_daily,
        html.name, args.dte or "", page,
    )

    dash = out / "dashboard_MTquant_exact_DD.html"
    tag_sl_types, tag_sl_fetched = load_tag_sl_types()
    tag_files = {}
    for tag in leg_daily_all["tag"].unique():
        safe = re.sub(r"[^\w.-]+", "_", tag).strip("._")[:80] or "strategy"
        digest = hashlib.sha256(tag.encode("utf-8")).hexdigest()[:10]
        tag_files[tag] = f"per_tag_dashboards/{safe}_{digest}.html"
    # Give each portfolio its own interactive dashboard. Relative paths differ
    # between the main dashboard and dashboards inside per_tag_dashboards.
    per_leg_dash_dir = out / "per_portfolio_dashboards"
    per_leg_dash_dir.mkdir(exist_ok=True)
    leg_files = {}
    for leg, d in leg_daily_all.groupby("leg"):
        safe = re.sub(r"[^\w.-]+", "_", leg).strip("._")[:80] or "portfolio"
        digest = hashlib.sha256(leg.encode("utf-8")).hexdigest()[:10]
        fname = f"{safe}_{digest}.html"
        relative_tag_files = {tag: f"../{tag_files[tag]}" for tag in d["tag"].unique()}
        write_dashboard(d, html.name, per_leg_dash_dir / fname,
                        tag_files=relative_tag_files, vix_df=vix_df,
                        decay_df=decay_df, straddle_profile=straddle_profile,
                        instrument_data=instrument_data, tag_sl_types=tag_sl_types,
                        tag_sl_fetched=tag_sl_fetched)
        leg_files[leg] = f"per_portfolio_dashboards/{fname}"
    # one dedicated dashboard per strategy tag first, so the main dashboard's
    # "open ↗" links have somewhere to point — each is the exact same
    # interactive dashboard, just scoped to that tag's own legs and DTE range
    per_tag_dash_dir = out / "per_tag_dashboards"
    per_tag_dash_dir.mkdir(exist_ok=True)
    for tag, d in leg_daily_all.groupby("tag"):
        fname = Path(tag_files[tag]).name
        relative_leg_files = {leg: f"../{leg_files[leg]}" for leg in d["leg"].unique()}
        write_dashboard(d, html.name, per_tag_dash_dir / fname,
                        tag_files={tag: fname}, leg_files=relative_leg_files, vix_df=vix_df,
                        decay_df=decay_df, straddle_profile=straddle_profile,
                        instrument_data=instrument_data, tag_sl_types=tag_sl_types,
                        tag_sl_fetched=tag_sl_fetched)
    report_day_min = {str(pd.to_datetime(day["RD"], format="%d-%b-%Y").date()): float(day["MNP"])
                      for day in data if day.get("MNP") is not None}
    report_day_max = {str(pd.to_datetime(day["RD"], format="%d-%b-%Y").date()): float(day["MP"])
                      for day in data if day.get("MP") is not None}
    write_dashboard(leg_daily_all, html.name, dash, tag_files=tag_files,
                    leg_files=leg_files, vix_df=vix_df, decay_df=decay_df,
                    straddle_profile=straddle_profile, instrument_data=instrument_data,
                    report_day_min=report_day_min, report_day_max=report_day_max,
                    tag_sl_types=tag_sl_types, tag_sl_fetched=tag_sl_fetched)
    for label, df, key in (("tag", tag_dte, "tag"), ("leg", leg_dte, "leg")):
        df.pivot(index=key, columns="dte_bucket", values="total_pnl").to_csv(
            out / f"dte_pnl_{label}_x_bucket.csv"
        )
        df.pivot(index=key, columns="dte_bucket", values="max_dd").to_csv(
            out / f"dte_maxdd_{label}_x_bucket.csv"
        )

    for level, df, key, dd in (
        ("tag", tag_daily, "tag", "intraday_dd_bound"),
        ("leg", leg_daily, "leg", "intraday_dd"),
    ):
        df.pivot(index="date", columns=key, values="pnl").round(2).to_csv(
            out / f"pivot_pnl_by_{level}.csv"
        )
        df.pivot(index="date", columns=key, values="drawdown").round(2).to_csv(
            out / f"pivot_drawdown_by_{level}.csv"
        )
        df.pivot(index="date", columns=key, values=dd).round(2).to_csv(
            out / f"pivot_intraday_dd_by_{level}.csv"
        )
        monthly(df, key).to_csv(out / f"monthly_pnl_by_{level}.csv")

    per_tag = out / "per_tag"
    per_tag.mkdir(exist_ok=True)
    for tag, d in tag_daily.groupby("tag"):
        safe = re.sub(r"[^\w.-]+", "_", tag)
        d.to_csv(per_tag / f"{safe}_daily.csv", index=False)
        leg_daily[leg_daily.tag == tag].to_csv(per_tag / f"{safe}_legs_daily.csv", index=False)

    # date-wise files per DTE band, with curves rebuilt inside the band
    by_dte = out / "by_dte"
    by_dte.mkdir(exist_ok=True)
    for bucket, sub in tag_daily.groupby("dte_bucket", observed=True):
        safe = bucket.replace("+", "plus")
        add_curve(sub.copy(), "tag").to_csv(by_dte / f"dte_{safe}_by_tag.csv", index=False)
        add_curve(leg_daily[leg_daily.dte_bucket == bucket].copy(), "leg").to_csv(
            by_dte / f"dte_{safe}_by_leg.csv", index=False
        )

    pd.set_option("display.width", 240, "display.max_columns", 40)
    filt = " | DTE " + ", ".join(f"{lo}-{hi}" for lo, hi in ranges) if ranges else ""
    print(
        f"{tag_daily.date.nunique()} of {len(data)} dates | {tag_daily.tag.nunique()} strategy tags | "
        f"{leg_daily.leg.nunique()} legs | {len(option_legs)} option-leg fills{filt}\n"
    )
    cols = ["days", "total_pnl", "avg_pnl", "win_rate_%", "max_dd", "max_dd_date",
            "max_dd_days", "return_to_dd", "worst_day"]
    dte_cols = ["days", "total_pnl", "avg_pnl", "win_rate_%", "max_dd", "max_dd_days",
                "profit_factor", "return_to_dd", "worst_day"]
    print("=== strategy tags (legs rolled up) ===")
    print(tag_summary[["tag"] + cols].to_string(index=False))
    print("\n=== legs within each tag ===")
    print(leg_summary[["tag", "leg"] + cols].to_string(index=False))
    print("\n=== strategy tag x DTE band (curve rebuilt inside each band) ===")
    print(tag_dte[["tag", "dte_bucket"] + dte_cols].to_string(index=False))
    print("\n=== total P&L: tag x DTE band ===")
    print(tag_dte.pivot(index="tag", columns="dte_bucket", values="total_pnl").to_string())
    print("\n=== max DD: tag x DTE band ===")
    print(tag_dte.pivot(index="tag", columns="dte_bucket", values="max_dd").to_string())
    print(f"\nwritten to {out.resolve()}")
    print(f"grid       {grid.name}  (sheets: By Tag, By Leg)")
    print(f"page       {page.name}  -> {page.resolve().as_uri()}")
    print(f"dashboard  {dash.name}  -> {dash.resolve().as_uri()}")
    if not args.no_open:
        for p in (page, dash):                   # open both in the browser
            webbrowser.open(p.resolve().as_uri())

if __name__ == "__main__":
    main()

