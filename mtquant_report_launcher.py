"""Local launcher for MTquant_Report_v2.py.

Invoked by the Windows mtquant-report:// protocol. It opens a native HTML
file picker, runs the report locally, and serves the generated dashboard over
loopback so manual tag classifications can be persisted outside the browser.
"""
from __future__ import annotations

import subprocess
import sys
import webbrowser
import socket
import time
from urllib.error import URLError
from urllib.request import urlopen
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox

BASE = Path(__file__).resolve().parent
REPORT = BASE / "MTquant_Report_v2.py"
REPORT_SERVER = BASE / "mtquant_report_server.py"
TAG_TYPES_STORE = BASE / "report_runs" / "tag_type_overrides.json"
TAG_SETTINGS_STORE = BASE / "report_runs" / "tag_settings.csv"


def open_dashboard(dashboard: Path, out_dir: Path) -> bool:
    """Open through a loopback origin so T/NT edits can be saved to disk."""
    if not REPORT_SERVER.is_file():
        return False

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    command = [
        sys.executable,
        str(REPORT_SERVER),
        "--root", str(out_dir),
        "--store", str(TAG_TYPES_STORE),
        "--settings-store", str(TAG_SETTINGS_STORE),
        "--port", str(port),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(command, cwd=str(BASE), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=creationflags, close_fds=True)
    except Exception:
        return False

    health_url = f"http://127.0.0.1:{port}/api/tag-settings"
    for _ in range(50):
        try:
            with urlopen(health_url, timeout=0.3) as response:
                if response.status == 200:
                    relative = dashboard.resolve().relative_to(out_dir.resolve()).as_posix()
                    webbrowser.open(f"http://127.0.0.1:{port}/{relative}", new=2)
                    return True
        except (OSError, URLError, ValueError):
            time.sleep(0.1)
    return False


def main() -> int:
    if not REPORT.is_file():
        messagebox.showerror("MTQuant Report", f"Missing report script:\n{REPORT}")
        return 1

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askopenfilename(
            parent=root,
            title="Select mtQuant backtest HTML report",
            filetypes=[("HTML report", "*.htm *.html"), ("All files", "*.*")],
        )
    finally:
        root.destroy()

    if not selected:
        return 0

    html = Path(selected)
    if html.suffix.lower() not in {".htm", ".html"}:
        messagebox.showerror("MTQuant Report", "Please select an .htm or .html backtest report.")
        return 1

    try:
        proc = subprocess.run(
            [sys.executable, str(REPORT), str(html), "--no-open"],
            cwd=str(BASE),
            capture_output=True,
            text=True,
            timeout=15 * 60,
        )
    except subprocess.TimeoutExpired:
        messagebox.showerror("MTQuant Report", "Report generation timed out after 15 minutes.")
        return 1
    except Exception as exc:
        messagebox.showerror("MTQuant Report", f"Could not run report:\n{exc}")
        return 1

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "Unknown error").strip()
        messagebox.showerror("MTQuant Report", f"Report generation failed:\n\n{detail[-8000:]}")
        return proc.returncode or 1

    # MTquant_Report_v2 writes <input-stem>_report_MTquant_exact_DD beside the input.
    out_dir = html.parent / f"{html.stem}_report_MTquant_exact_DD"
    dashboard = out_dir / "dashboard_MTquant_exact_DD.html"
    if not dashboard.is_file():
        # Be tolerant if the report script changes its output naming in a future version.
        candidates = sorted(out_dir.glob("*.html")) if out_dir.is_dir() else []
        if candidates:
            dashboard = next((p for p in candidates if "dashboard" in p.name.lower()), candidates[0])

    if not dashboard.is_file():
        messagebox.showerror(
            "MTQuant Report",
            "Report completed, but the generated dashboard HTML could not be found.\n\n"
            + (proc.stdout or ""),
        )
        return 1

    if not open_dashboard(dashboard, out_dir):
        # Retain the original standalone-file fallback if the local helper
        # cannot start. The page will show that edits are browser-local only.
        webbrowser.open(dashboard.as_uri(), new=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
