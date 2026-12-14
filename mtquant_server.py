"""
mtQuant Dashboard Backend
==========================
Local Flask server that wraps the mtQuant MCP server (same JSON-RPC-over-stdio
protocol used by create.py) and exposes it as a small REST API for
dashboard.html to call. This runs ON YOUR MACHINE (same one running mtQuant),
because only a local process can talk to the MCP .exe over stdin/stdout — a
browser cannot spawn it directly.

Run:
    pip install flask flask-cors
    python mtquant_server.py

Then open dashboard.html in your browser (it talks to http://127.0.0.1:8765).
"""

import json
import math
import os
import re
import subprocess
import threading
import time
import uuid
import io
import zipfile
import sys
import tempfile
from pathlib import Path
from datetime import datetime

from flask import Flask, jsonify, request, send_file, abort
from flask_cors import CORS

# ============================================================
# CONFIGURATION — machine-independent by default
# ============================================================
# mtQuant always installs its MCP server under the current Windows user's
# %APPDATA%\mtQuant\... folder, so building the path from the APPDATA
# environment variable (instead of hardcoding a username/drive) makes this
# work unmodified on any PC. If your install lives somewhere non-standard,
# create a config.json next to this file: {"mcp_exe": "D:\\path\\to\\mtQuantMCPServer.exe"}

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")

MCP_CALL_TIMEOUT = float(os.environ.get("MTQUANT_CALL_TIMEOUT", "90"))

DEFAULT_MCP_EXE = os.path.join(
    os.environ.get("APPDATA", ""),
    "mtQuant", "Settings", "MCPServer", "mtQuantMCPServer.exe",
)


def resolve_mcp_exe():
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            custom = cfg.get("mcp_exe")
            if custom:
                return custom
        except Exception:
            pass
    return DEFAULT_MCP_EXE


MCP_EXE = resolve_mcp_exe()

app = Flask(__name__)
CORS(app)  # allow dashboard.html (opened as a local file) to call this server

# Report runs are kept locally so the browser can open generated HTML files
# through this same Flask process. Each run is isolated in its own directory.
REPORT_RUNS_DIR = os.path.join(SCRIPT_DIR, "report_runs")
os.makedirs(REPORT_RUNS_DIR, exist_ok=True)



# ============================================================
# MTQUANT MCP CLIENT (ported from create.py, unchanged behavior)
# ============================================================

class MTQuant:
    def __init__(self, exe_path):
        self.exe_path = exe_path
        self.process = None
        self.request_id = 0
        self.lock = threading.RLock()
        self._tools_cache = []
        self._direct_tools = set()

    def start(self):
        self.process = subprocess.Popen(
            [self.exe_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        # Drain stderr continuously.  The old server left stderr=PIPE unread;
        # a sufficiently chatty mtQuant MCP process can fill that pipe and then
        # block, which makes the browser look like the backend has disappeared.
        self._stderr_lines = []
        def drain_stderr(proc):
            try:
                for raw in proc.stderr:
                    line = raw.rstrip()
                    if line:
                        self._stderr_lines.append(line)
                        if len(self._stderr_lines) > 200:
                            del self._stderr_lines[:-200]
            except Exception:
                pass
        threading.Thread(target=drain_stderr, args=(self.process,), daemon=True).start()
        time.sleep(1)
        if self.process.poll() is not None:
            error = "\n".join(getattr(self, "_stderr_lines", []))
            raise RuntimeError("Could not start mtQuant MCP server:\n" + error)

    def _force_close_process(self, proc=None):
        proc = proc if proc is not None else self.process
        if proc is self.process:
            self.process = None
        if not proc:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def restart(self):
        """Restart the MCP process after a hung/closed request."""
        self._force_close_process()
        self._tools_cache = []
        self.start()
        self.initialize()

    def send(self, method, params=None):
        # Capture the process and request id locally. If this request times out
        # and the MCP is restarted, the old reader thread must never read from
        # the newly-created process.
        proc = self.process
        if proc is None or proc.poll() is not None:
            raise RuntimeError("mtQuant MCP process is not running.")
        self.request_id += 1
        request_id = self.request_id
        req = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            req["params"] = params
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()

        # readline() on a subprocess pipe has no native timeout on Windows.
        # Run the blocking read in a daemon thread so one mtQuant operation
        # cannot freeze the entire dashboard forever.
        result = {}
        error = {}

        def reader():
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        error["value"] = "mtQuant MCP closed the connection."
                        return
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        response = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if response.get("id") != request_id:
                        continue
                    result["response"] = response
                    return
            except Exception as exc:
                error["value"] = str(exc)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        t.join(MCP_CALL_TIMEOUT)

        if t.is_alive():
            self._force_close_process(proc)
            raise TimeoutError(
                f"mtQuant operation '{method}' timed out after {MCP_CALL_TIMEOUT:g} seconds. "
                "The MCP process was restarted so the next action can continue."
            )

        if "response" not in result:
            raise RuntimeError(error.get("value") or "mtQuant MCP returned no response.")

        response = result["response"]
        if "error" in response:
            raise RuntimeError(json.dumps(response["error"], indent=2))
        return response

    def initialize(self):
        self._tools_cache = []
        self._direct_tools = set()
        response = self.send(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mtQuant Dashboard", "version": "1.0"},
            },
        )
        server = response["result"]["serverInfo"]
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
        )
        self.process.stdin.flush()
        return server

    def list_tools(self, refresh=False):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self.restart()
            if not refresh and self._tools_cache:
                return self._tools_cache
            self._tools_cache = []
            tools = []
            params = {}
            while True:
                result = self.send("tools/list", params).get("result", {})
                tools.extend(result.get("tools", []))
                cursor = result.get("nextCursor")
                if not cursor:
                    break
                params = {"cursor": cursor}
            self._raw_tools = list(tools)
            self._direct_tools = {t["name"] for t in tools}
            if {"list_toolsets", "describe_tool", "call_tool"} <= self._direct_tools:
                groups = self._direct_call("list_toolsets", {})
                if not isinstance(groups, dict) or not isinstance(groups.get("toolsets"), list):
                    raise RuntimeError("Invalid list_toolsets response: expected toolsets array.")
                available = {name for group in groups["toolsets"] for name in group.get("tools", [])}
                wanted = {name for aliases in REQUIRED_TOOL_GROUPS.values() for name in aliases}
                names = sorted((wanted & available) - self._direct_tools)
                if names:
                    described = self._direct_call("describe_tool", {"names": names})
                    if not isinstance(described, dict) or not isinstance(described.get("tools"), list):
                        raise RuntimeError("Invalid describe_tool response: expected tools array.")
                    for item in described["tools"]:
                        schema = item.get("input_schema", item.get("inputSchema"))
                        if item.get("name") in names and isinstance(schema, dict):
                            tools.append({"name": item["name"], "description": item.get("description", ""), "inputSchema": schema})
            self._tools_cache = tools
            return tools

    def _direct_call(self, name, arguments):
        response = self.send("tools/call", {"name": name, "arguments": arguments})
        result = self.extract(response)
        if response.get("result", {}).get("isError") or (isinstance(result, dict) and result.get("error")):
            raise RuntimeError(f"mtQuant {name} failed: {json.dumps(result, ensure_ascii=False)}")
        return result

    def tool_names(self):
        return {str(t.get("name")) for t in self.list_tools() if isinstance(t, dict)}

    def resolve_tool(self, *names):
        available = self.tool_names()
        for name in names:
            if name in available:
                return name
        raise RuntimeError(
            "None of the compatible mtQuant MCP tools are available: "
            + ", ".join(names)
            + ". Available tools: "
            + ", ".join(sorted(available))
        )

    def call(self, tool_name, arguments=None):
        with self.lock:
            # A previous timed-out/superseded action may have killed the MCP
            # process. Always establish a fresh connection before the next
            # real tool call instead of letting a dead pipe stall the job.
            if self.process is None or self.process.poll() is not None:
                self.restart()
            try:
                available = self.tool_names()
                if tool_name not in available:
                    raise RuntimeError(f"mtQuant tool is unavailable or has no verified schema: {tool_name}")
                if tool_name in self._direct_tools:
                    return self._direct_call(tool_name, arguments or {})
                return self._direct_call("call_tool", {"name": tool_name, "arguments": arguments or {}})
            except TimeoutError:
                # The timed-out operation is deliberately not retried: for a
                # create/update it may already have reached mtQuant. Restart
                # the MCP process and let the job move on to the next item.
                try:
                    self.restart()
                except Exception:
                    pass
                raise
            except (RuntimeError, BrokenPipeError, OSError) as exc:
                # Recover a dead MCP connection before the next portfolio.
                # The current operation is reported as failed rather than
                # blindly retried because create/update may be non-idempotent.
                if "closed the connection" in str(exc).lower() or isinstance(exc, (BrokenPipeError, OSError)):
                    try:
                        self.restart()
                    except Exception:
                        pass
                raise

    def extract(self, response):
        result = response.get("result", {})

        # Newer MCP servers may expose structuredContent directly.
        if isinstance(result, dict):
            structured = result.get("structuredContent")
            if structured is not None:
                return structured

        content = result.get("content", []) if isinstance(result, dict) else []
        text_parts = []

        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                text_parts.append(item.get("text", ""))

        if text_parts:
            text = "\n".join(x for x in text_parts if x is not None).strip()
            try:
                return json.loads(text)
            except Exception:
                return text

        return result

    def get_portfolio(self, portfolio_id):
        return self.call(
            self.resolve_tool("get_portfolio"),
            {"portfolioId": portfolio_id},
        )

    def get_template_details(self, source_id):
        return self.call(
            self.resolve_tool("get_template_details"),
            {"templateSource": source_id},
        )

    def create_copy(self, source_id, new_id, overrides, idempotency_key=None):
        # mtQuant's documented create_portfolio contract returns
        # {portfolio_id, requested_portfolio_id}. Keep this wrapper thin; the
        # caller performs tolerant extraction because different MCP builds can
        # wrap the payload differently (structuredContent/content/JSON text).
        return self.call(
            self.resolve_tool("create_portfolio"),
            {
                "templateSource": source_id,
                "newPortfolioId": new_id,
                "overridesJson": json.dumps(overrides, separators=(",", ":")),
                "temporary": False,
                "idempotencyKey": idempotency_key,
            },
        )

    def rename_portfolio(self, portfolio_id, new_id):
        return self.call(
            self.resolve_tool("rename_portfolio"),
            {
                "portfolioId": portfolio_id,
                "newPortfolioId": new_id,
            },
        )

    def update(self, portfolio_id, changes):
        return self.call(
            self.resolve_tool("update_portfolio"),
            {
                "portfolioId": portfolio_id,
                "changesJson": json.dumps(changes, separators=(",", ":")),
            },
        )

    def list_strategy_tags(self, include_unused=True):
        # Exact MCP contract used by the known-working standalone fetcher:
        # list_strategy_tags(includeUnused=true)
        return self.call(
            self.resolve_tool("list_strategy_tags"),
            {"includeUnused": bool(include_unused)},
        )

    def create_strategy_tag(self, tag):
        return self.call(
            self.resolve_tool("create_strategy_tag"),
            {"tag": str(tag)},
        )

    def list_portfolios(self, strategy_tag=None, fields=None, limit=2000, offset=0, include_disabled=False, include_temporary=False):
        """List saved portfolios using the current MCP list_portfolios contract."""
        args = {
            "strategyTag": strategy_tag,
            "fields": fields or ["id", "strategy_tag"],
            "limit": int(limit),
            "offset": int(offset),
            "includeDisabled": bool(include_disabled),
            "includeTemporary": bool(include_temporary),
        }
        return self.call(self.resolve_tool("list_portfolios"), args)

    def validate(self, portfolio_id, overrides=None):
        args = {"templateSource": portfolio_id}
        if overrides is not None:
            args["overridesJson"] = json.dumps(overrides, separators=(",", ":"))
        return self.call(self.resolve_tool("validate_portfolio"), args)

    def describe_config_fields(self, section, name_contains=None, limit=100, offset=0):
        args = {"section": section, "limit": limit, "offset": offset}
        if name_contains:
            args["nameContains"] = name_contains
        return self.call(self.resolve_tool("describe_config_fields"), args)

    def list_saved_portfolio_ids(self):
        """Return the authoritative saved-portfolio IDs for collision checks."""
        result = self.list_saved_portfolios("")
        return _extract_saved_template_ids(result)

    def list_saved_portfolios(self, name_contains=""):
        """
        IMPORTANT:
        Current mtQuant MCP uses list_templates as the AUTHORITATIVE full
        saved-portfolio inventory. list_recent_portfolios is only a recent
        subset and must not be used for "Load All".
        """
        tool = self.resolve_tool("list_templates", "list_portfolio_templates")

        # New server: list_templates(nameContains=...) returns built-ins +
        # saved portfolios. Filter to saved entries below.
        args = {"sourceFilter": "saved", "includeTemporary": False, "limit": 1000, "sortOrder": "name"}
        if name_contains:
            args["nameContains"] = name_contains

        result = self.call(tool, args)

        # If an older MCP is encountered, preserve compatibility.
        if tool == "list_portfolio_templates":
            return result

        return result

    def close(self):
        self._force_close_process()


# ============================================================
# ONE PERSISTENT MCP CONNECTION FOR THE WHOLE SERVER
# ============================================================

_mt = None
_mt_lock = threading.Lock()


def get_mt():
    global _mt
    with _mt_lock:
        if _mt is None:
            client = MTQuant(MCP_EXE)
            client.start()
            client.initialize()
            _mt = client
        return _mt


# ============================================================
# LEG / OVERRIDE HELPERS (ported + extended from create.py)
# ============================================================

def _decode_embedded_json(value):
    """
    Decode JSON that may be embedded as a string inside an MCP response.
    Some mtQuant MCP builds return config/details as a JSON string rather than
    as an already-decoded object.
    """
    if isinstance(value, str):
        text = value.strip()
        if text and text[0] in "[{":
            try:
                return json.loads(text)
            except Exception:
                return value
    return value


def _walk_values(value):
    """Walk dicts/lists and also descend into JSON-encoded string values."""
    value = _decode_embedded_json(value)

    yield value

    if isinstance(value, dict):
        for child in value.values():
            yield from _walk_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_values(child)


def _find_key_recursive(value, target_key):
    """Find the first matching key anywhere in the decoded MCP response."""
    for obj in _walk_values(value):
        if isinstance(obj, dict):
            for key, child in obj.items():
                if str(key).lower() == target_key.lower():
                    return _decode_embedded_json(child)
    return None


def _find_leg_list(value):
    """
    Find a real `legs` array anywhere in the complete MCP response,
    including inside JSON-encoded strings.
    """
    for obj in _walk_values(value):
        if isinstance(obj, dict):
            legs = _decode_embedded_json(obj.get("legs"))
            if isinstance(legs, list) and all(isinstance(x, dict) for x in legs):
                return legs
    return []


def extract_legs(portfolio):
    return _find_leg_list(portfolio)


def extract_portfolio_meta(portfolio):
    """
    Return the config/details dictionary that contains the legs array.
    This supports both old `details` responses and current `config` responses.
    """
    for obj in _walk_values(portfolio):
        if isinstance(obj, dict):
            legs = _decode_embedded_json(obj.get("legs"))
            if isinstance(legs, list):
                return obj

    for key in ("config", "details", "portfolio"):
        found = _find_key_recursive(portfolio, key)
        found = _decode_embedded_json(found)
        if isinstance(found, dict):
            return found

    return portfolio if isinstance(portfolio, dict) else {}

def time_to_seconds(value):
    t = datetime.strptime(value, "%H:%M:%S")
    return t.hour * 3600 + t.minute * 60 + t.second


def seconds_to_time(seconds):
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def generate_time_grid(start, end, increment_min, extra_minutes=None, fine_until=None, fine_increment_min=1):
    """
    Builds a sorted, de-duplicated list of HH:MM:SS entry times.

    - start/end: "HH:MM:SS" bounds (inclusive)
    - increment_min: step (minutes) used from `fine_until` (or start, if not given) to end
    - fine_until: if given, the window [start, fine_until) uses fine_increment_min instead
                  (used for the EQ 09:16-10:00 @ 1-min rule)
    - extra_minutes: e.g. [32, 42, 48] — also adds these minute-marks for every hour in range
    """
    start_s = time_to_seconds(start)
    end_s = time_to_seconds(end)
    if end_s < start_s:
        raise ValueError("End time must be after start time.")

    times = set()

    fine_until_s = time_to_seconds(fine_until) if fine_until else None

    # Fine-grained segment
    if fine_until_s and fine_until_s > start_s:
        cur = start_s
        step = fine_increment_min * 60
        seg_end = min(fine_until_s, end_s)
        while cur <= seg_end:
            times.add(cur)
            cur += step
        coarse_start = seg_end
    else:
        coarse_start = start_s

    # Coarse segment
    step = increment_min * 60
    cur = coarse_start
    # Align cur up to the next multiple of `increment_min` minutes past the hour,
    # so e.g. a 10:00 start with 5-min steps produces 10:00, 10:05, 10:10 ...
    while cur <= end_s:
        times.add(cur)
        cur += step

    # Extra fixed minute-marks each hour (e.g. :32, :42, :48)
    if extra_minutes:
        h = start_s // 3600
        end_h = end_s // 3600
        while h <= end_h:
            for m in extra_minutes:
                t = h * 3600 + m * 60
                if start_s <= t <= end_s:
                    times.add(t)
            h += 1

    return [seconds_to_time(t) for t in sorted(times)]


def frange(start, end, increment):
    if increment <= 0:
        raise ValueError("Increment must be greater than zero.")
    if end < start:
        raise ValueError("End must be >= start.")
    values = []
    cur = start
    while cur <= end + 1e-7:
        values.append(round(cur, 8))
        cur += increment
    return values


def width_enabled(value):
    if value is None:
        return False
    number = _unwrap_config_value(value)
    if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
        raise ValueError("Could not read the current Straddle Width multiplier. Refresh the portfolio before continuing.")
    return number != 0


def strike_preflight(portfolio_ids, cfg):
    """Read-only plan. Approval is scoped to the portfolios shown in the prompt."""
    variants = build_variant_list(cfg)
    relative = [v for v in variants if v.get("strike_selection_change", {}).get("selection", {}).get("method") == "relative"]
    if not relative:
        return {"affected_portfolios": [], "requires_confirmation": False}
    if any(width_enabled(v.get("straddle_width_multiplier")) for v in relative):
        raise ValueError("ATM offset cannot be combined with a nonzero Straddle Width. Unselect Straddle Width before continuing.")
    if not portfolio_ids:
        raise ValueError("Select a portfolio before changing strike selection.")
    affected = []
    mt = get_mt()
    for pid in dict.fromkeys(portfolio_ids):
        source = mt.get_portfolio(pid)
        legs = extract_legs(source)
        if not any(strike_leg_selected(leg, relative[0]["strike_selection_change"]) for leg in legs):
            raise ValueError(f"{pid}: no matching CE/PE legs found.")
        width = extract_portfolio_meta(source).get("straddle_width_multiplier")
        if width_enabled(width):
            affected.append({"portfolio_id": pid.upper(), "multiplier": width})
    approved = set(relative[0].get("disable_straddle_width_for", []))
    return {"affected_portfolios": affected,
            "requires_confirmation": any(row["portfolio_id"] not in approved for row in affected)}


def require_strike_confirmation(portfolio_ids, cfg):
    try:
        plan = strike_preflight(portfolio_ids, cfg)
        if plan["requires_confirmation"]:
            return jsonify(error="Confirm disabling Straddle Width before continuing with ATM offset.",
                           code="straddle_width_confirmation_required", **plan), 409
    except Exception as exc:
        return jsonify(error=str(exc)), 400
    return None


@app.route("/api/strike_preflight", methods=["POST"])
def api_strike_preflight():
    body = request.json or {}
    try:
        ids = [pid.strip().upper() for pid in body.get("portfolio_ids", []) if isinstance(pid, str) and pid.strip()]
        return jsonify(strike_preflight(ids, body.get("config") or {}))
    except Exception as exc:
        return jsonify(error=str(exc)), 400


def strike_selection_config(cfg):
    """Build a complete active-method block using the installed MCP field contract."""
    mode = cfg.get("mode")
    scope = cfg.get("option_type", "both")
    if mode not in ("relative", "premium") or scope not in ("both", "ce", "pe"):
        raise ValueError("Choose ATM / offset or Premium, and CE, PE or both.")
    value = cfg.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("Strike selection value must be a finite number.")
    if mode == "relative":
        if value != int(value):
            raise ValueError("ATM offset must be a whole number of strikes; 0 means ATM.")
        selection = {"method": "relative", "atm_offset": int(value), "atm_offset_unit": "strikes"}
    else:
        if value <= 0:
            raise ValueError("Premium must be greater than zero.")
        match = cfg.get("match_condition", "any")
        side = cfg.get("depth_side", "both")
        if match not in ("any", "above_equal", "below_equal") or side not in ("both", "itm", "otm"):
            raise ValueError("Invalid premium matching condition or search side.")
        selection = {"method": "value_based", "value_type": "nearest_premium",
                     "value_target": value, "match_condition": match, "depth_side": side,
                     "atm_offset_unit": "strikes"}
    return {"selection": selection, "option_type": scope}


def strike_leg_selected(leg, cfg):
    kind = str(leg.get("instrument_type", "")).lower()
    return kind in ("ce", "pe") and cfg["option_type"] in ("both", kind)


def trail_leg_config(cfg):
    if not isinstance(cfg, dict):
        raise ValueError("Trail Leg SL must include both trailing values.")
    block = {}
    for key, label in (("trail_every", "For Every Increase in Profit By"), ("trail_by", "Trail SL By")):
        item = cfg.get(key)
        if not isinstance(item, dict):
            raise ValueError(f"Trail Leg SL: {label} is required.")
        value = item.get("value")
        percent = item.get("is_percent", False)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Trail Leg SL: {label} must be greater than zero.")
        if not isinstance(percent, bool):
            raise ValueError("Trail Leg SL units must be points or percent.")
        block[key] = {"value": value, "is_percent": percent}
    numbers = cfg.get("leg_numbers")
    if numbers is not None:
        if not isinstance(numbers, list) or not numbers or any(type(n) is not int or n <= 0 for n in numbers):
            raise ValueError("Enter positive whole-number leg serials, separated by commas.")
        numbers = sorted(set(numbers))
    return {"sl_trail": block, "leg_numbers": numbers}


def trail_leg_selected(leg, cfg):
    return cfg["leg_numbers"] is None or leg.get("leg_sno") in cfg["leg_numbers"]


def _finite_positive(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"Trail Leg SL: {label} must be greater than zero.")
    return float(value)


def _inclusive_numeric_range(start, end, step, limit=1000):
    start = _finite_positive(start, "Profit Increase Base")
    end = _finite_positive(end, "Profit Increase Max")
    step = _finite_positive(step, "Profit Increase Step")
    if end < start:
        raise ValueError("Trail Leg SL: Profit Increase Max must be at or above Base.")
    values = []
    current = start
    eps = max(1.0, abs(end)) * 1e-10
    while current <= end + eps:
        values.append(round(current, 10))
        if len(values) > limit:
            raise ValueError(f"Trail Leg SL: Profit Increase range may contain at most {limit} values.")
        current = start + len(values) * step
    return values


def trail_leg_variants(cfg):
    """Return validated Trail Leg SL configs for Same or Change mode.

    Change mode generates dependent Trail SL values for each Profit Increase:
      min = ceil((profit * base_pct/100) / trail_step) * trail_step
      max = floor((profit * max_pct/100) / trail_step) * trail_step
    and includes every exact trail_step multiple between those bounds.
    """
    if not isinstance(cfg, dict):
        raise ValueError("Trail Leg SL configuration is required.")
    mode = cfg.get("mode", "same")
    if mode in (None, "same"):
        return [trail_leg_config(cfg)]
    if mode != "change":
        raise ValueError("Trail Leg SL mode must be Same or Change.")

    is_percent = cfg.get("is_percent", True)
    if not isinstance(is_percent, bool):
        raise ValueError("Trail Leg SL unit must be points or percent.")
    base_pct = _finite_positive(cfg.get("trail_base_pct"), "Trail Base %")
    max_pct = _finite_positive(cfg.get("trail_max_pct"), "Trail Max %")
    trail_step = _finite_positive(cfg.get("trail_step"), "Trail Step")
    if max_pct < base_pct:
        raise ValueError("Trail Leg SL: Trail Max % must be at or above Trail Base %.")

    numbers = cfg.get("leg_numbers")
    if numbers is not None:
        if not isinstance(numbers, list) or not numbers or any(type(n) is not int or n <= 0 for n in numbers):
            raise ValueError("Enter positive whole-number leg serials, separated by commas.")
        numbers = sorted(set(numbers))

    profits = _inclusive_numeric_range(cfg.get("profit_start"), cfg.get("profit_end"), cfg.get("profit_step"))
    variants = []
    for profit in profits:
        raw_min = profit * base_pct / 100.0
        raw_max = profit * max_pct / 100.0
        # Snap inward to exact Trail Step multiples: minimum upward, maximum downward.
        min_mult = math.ceil((raw_min - 1e-12) / trail_step)
        max_mult = math.floor((raw_max + 1e-12) / trail_step)
        if max_mult < min_mult:
            continue
        for mult in range(min_mult, max_mult + 1):
            trail_by = round(mult * trail_step, 10)
            item = {
                "trail_every": {"value": round(profit, 10), "is_percent": is_percent},
                "trail_by": {"value": trail_by, "is_percent": is_percent},
                "leg_numbers": numbers,
            }
            variants.append(trail_leg_config(item))
            if len(variants) > 10000:
                raise ValueError("Trail Leg SL: generated basket is too large (maximum 10000 combinations).")
    if not variants:
        raise ValueError("Trail Leg SL: the selected ranges generate no valid combinations. Adjust Base/Max/Step.")
    return variants


def trail_matches(saved, expected):
    if not isinstance(saved, dict):
        return False
    for key, wanted in expected.items():
        current = saved.get(key)
        if not isinstance(current, dict) or not _same_number(current.get("value"), wanted["value"]):
            return False
        if bool(current.get("is_percent", False)) != wanted["is_percent"]:
            return False
    return True


def verify_trail_leg_sl(mt, portfolio_id, overrides):
    expected = overrides.get("legs", [])
    if not any("sl_trail" in leg for leg in expected):
        return
    actual = extract_legs(mt.get_portfolio(portfolio_id))
    if len(actual) != len(expected):
        raise RuntimeError("Trail Leg SL verification failed: saved leg count changed.")
    for index, (leg, change) in enumerate(zip(actual, expected), 1):
        if "sl_trail" in change and (not leg.get("sl_trail") if change["sl_trail"] is None else not trail_matches(leg.get("sl_trail"), change["sl_trail"])):
            raise RuntimeError(f"Trail Leg SL was sent but not verified on leg {leg.get('leg_sno', index)}. Refresh the portfolio before retrying.")


def verify_strike_selection(mt, portfolio_id, overrides):
    if "combined_sl_trail" in overrides:
        saved = extract_portfolio_meta(mt.get_portfolio(portfolio_id))
        if not trail_matches(saved.get("combined_sl_trail"), overrides["combined_sl_trail"]):
            raise RuntimeError("Combined SL Trail was sent but not verified. Refresh the portfolio before retrying.")
    verify_trail_leg_sl(mt, portfolio_id, overrides)
    expected_actions = overrides.get("legs", [])
    if any("on_sl" in item or "on_target" in item for item in expected_actions):
        actual_actions = extract_legs(mt.get_portfolio(portfolio_id))
        if len(actual_actions) != len(expected_actions):
            raise RuntimeError("Action verification failed: saved leg count changed.")
        def canonical(items):
            return [{**item, "scope": str(item.get("scope", "")).lower()} for item in (items or []) if isinstance(item, dict)]
        for index, (saved, wanted) in enumerate(zip(actual_actions, expected_actions), 1):
            for field in ("on_sl", "on_target"):
                if field in wanted and canonical(saved.get(field)) != canonical(wanted[field]):
                    raise RuntimeError(f"{field} was sent but not verified on leg {saved.get('leg_sno', index)}. Refresh the portfolio before retrying.")
    expected = overrides.get("legs", [])
    if not any("strike_selection" in leg for leg in expected):
        return
    saved_portfolio = mt.get_portfolio(portfolio_id)
    actual = extract_legs(saved_portfolio)
    if "straddle_width_multiplier" in overrides and any(
            leg.get("strike_selection", {}).get("method") == "relative" for leg in expected):
        meta = extract_portfolio_meta(saved_portfolio)
        if "straddle_width_multiplier" not in meta:
            raise RuntimeError("Cannot verify Straddle Width: saved portfolio omitted the field. Refresh before retrying.")
        if width_enabled(meta["straddle_width_multiplier"]):
            raise RuntimeError("ATM selection was saved, but Straddle Width is still enabled. Do not use this configuration until corrected.")
    if len(actual) != len(expected):
        raise RuntimeError("Strike selection verification failed: saved leg count changed.")
    for index, (leg, change) in enumerate(zip(actual, expected), 1):
        wanted = change.get("strike_selection")
        if not wanted:
            continue
        saved = leg.get("strike_selection") or {}
        for key, value in wanted.items():
            # Units are only active for relative selection.
            if key == "atm_offset_unit" and wanted["method"] != "relative":
                continue
            if saved.get(key) != value:
                raise RuntimeError(f"Strike selection was sent but not verified on leg {index}: {key} expected {value!r}, saved {saved.get(key)!r}. Refresh the portfolio before retrying.")


def validate_strike_overrides(mt, portfolio_id, overrides):
    if any(any(key in leg for key in ("strike_selection", "sl_trail", "on_sl", "on_target")) for leg in overrides.get("legs", [])):
        # MTQuant's validator runs saved Custom index portfolios under its
        # generic "Other Symbol" context. That rejects NIFTY/SENSEX strike
        # legs even when the saved portfolio has the correct exchange symbol.
        # Validate these edits through schema checks and saved-field readback.
        if symbol_bound_custom_portfolio(mt.get_portfolio(portfolio_id)):
            return
        result = mt.validate(portfolio_id, overrides)
        if not result.get("valid", False):
            raise ValueError("mtQuant rejected the proposed leg settings before saving: " + json.dumps(result, ensure_ascii=False))


def symbol_bound_custom_portfolio(source):
    meta = extract_portfolio_meta(source)
    strategy_id = str(_find_key_recursive(source, "strategy_id") or "").lower()
    symbol = str(meta.get("exchange_symbol") or "").upper()
    return strategy_id == "custom" and symbol in {"NIFTY", "SENSEX"} and any(
        isinstance(leg.get("strike_selection"), dict) for leg in extract_legs(source)
    )


def verify_symbol_unchanged(source, saved):
    before = str(extract_portfolio_meta(source).get("exchange_symbol") or "").upper()
    after = str(extract_portfolio_meta(saved).get("exchange_symbol") or "").upper()
    if before and before != after:
        raise RuntimeError(f"Saved underlying changed from {before} to {after or 'unknown'}. Review this portfolio in MTQuant.")


def validate_after_save(mt, portfolio_id, source=None):
    saved = mt.get_portfolio(portfolio_id)
    if source is not None:
        verify_symbol_unchanged(source, saved)
    if symbol_bound_custom_portfolio(saved):
        return None, {"saved_readback": True, "platform_validation_skipped": True}
    result = mt.validate(portfolio_id)
    return bool(result.get("valid", False)), result


ACTION_OPTIONS = {
    "leg": {"sq_off", "execute", "duplicate_and_execute", "re_execute", "re_entry", "keep_running", "sqoff_linked", "pyramiding", "re_execute_at_opposite_ltp", "re_execute_after_fill_sq_off"},
    "current_portfolio": {"sq_off", "re_execute", "re_execute_on_complete", "re_execute_at_entry_price"},
    "other_portfolio": {"sq_off", "execute", "re_execute", "execute_on_complete", "start"},
}
COUNT_ACTIONS = {"re_entry", "re_execute", "re_execute_after_fill_sq_off", "pyramiding", "re_execute_at_opposite_ltp"}


def validate_action_editor(editor):
    if not isinstance(editor, dict) or type(editor.get("enabled")) is not bool:
        raise ValueError("On SL / On TGT requires enabled true or false.")
    if editor.get("clear_sl_trail", False) not in (True, False):
        raise ValueError("clear_sl_trail must be boolean.")
    if editor.get("clear_sl_trail") and editor["enabled"] and "counts" not in editor:
        raise ValueError("Trail Leg SL can only be cleared when On SL is disabled.")
    counts = editor.get("counts")
    if counts is not None:
        if not isinstance(counts, dict) or set(counts) != {"start", "end", "step"}:
            raise ValueError("Action Count requires Base, Max, and Increment.")
        start, end, step = counts["start"], counts["end"], counts["step"]
        if any(type(v) is not int for v in (start, end, step)) or start < 0 or end < start or step < 1:
            raise ValueError("Action Count requires integers: Base >= 0, Max >= Base, Increment >= 1.")
        if (end-start)//step + 1 > 200:
            raise ValueError("Action Count range is too large.")
    actions = editor.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("Actions must be a list.")
    seen = set()
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("Each action must be an object.")
        scope, name = action.get("scope"), action.get("action")
        if scope not in ACTION_OPTIONS or name not in ACTION_OPTIONS[scope]:
            raise ValueError(f"Unsupported action {scope}/{name}.")
        allowed = {"scope", "action", "max_count", "leg_id", "other_portfolio_id", "delay_seconds", "quantity", "opposite_position", "risk_on"}
        if set(action) - allowed:
            raise ValueError("Unsupported action fields: " + ", ".join(sorted(set(action)-allowed)))
        if scope == "leg" and name in {"sq_off", "execute", "duplicate_and_execute"}:
            if type(action.get("leg_id")) is not int or not 1 <= action["leg_id"] <= 24:
                raise ValueError("This leg action requires leg_id 1–24.")
        elif "leg_id" in action:
            raise ValueError("leg_id is only for actions targeting another leg.")
        if scope == "other_portfolio":
            if not isinstance(action.get("other_portfolio_id"), str) or not action["other_portfolio_id"].strip():
                raise ValueError("Other portfolio actions require other_portfolio_id.")
        elif "other_portfolio_id" in action:
            raise ValueError("other_portfolio_id is only for other_portfolio actions.")
        if "max_count" in action:
            if name not in COUNT_ACTIONS or type(action["max_count"]) is not int or action["max_count"] < 1:
                raise ValueError("Count must be a positive integer on a repeat action.")
        if "delay_seconds" in action and (type(action["delay_seconds"]) is not int or action["delay_seconds"] < 0):
            raise ValueError("Action delay must be a non-negative whole number of seconds.")
        if "quantity" in action:
            q = action["quantity"]
            if scope != "leg" or name not in {"re_entry", "re_execute", "re_execute_after_fill_sq_off", "pyramiding", "re_execute_at_opposite_ltp"}:
                raise ValueError("Quantity is only available for repeating actions on this leg.")
            if not isinstance(q, dict) or set(q) != {"value", "is_percent"} or type(q["is_percent"]) is not bool or type(q["value"]) not in {int, float} or not math.isfinite(q["value"]) or q["value"] <= 0:
                raise ValueError("Action quantity needs a positive value and a percent flag.")
        if "opposite_position" in action and (scope != "leg" or name not in {"re_entry", "re_execute", "re_execute_after_fill_sq_off"} or type(action["opposite_position"]) is not bool):
            raise ValueError("Opposite position is only available for leg Re-entry or Re-execute actions.")
        if "risk_on" in action and (scope != "leg" or name not in {"re_execute", "re_execute_after_fill_sq_off"} or type(action["risk_on"]) is not int):
            raise ValueError("Strike adjustment requires a leg Re-execute action and whole strike steps.")
        key = (scope, name, action.get("leg_id"), action.get("other_portfolio_id"))
        if key in seen:
            raise ValueError("Duplicate actions in one editor are not supported.")
        seen.add(key)


def merge_action_editor(existing, editor):
    current = [dict(a) for a in (existing or []) if isinstance(a, dict)]
    if not editor["enabled"]:
        remove = {(a["scope"], a["action"], a.get("leg_id"), a.get("other_portfolio_id")) for a in editor["actions"]}
        return [a for a in current if (str(a.get("scope", "")).lower(), a.get("action"), a.get("leg_id"), a.get("other_portfolio_id")) not in remove]
    for selected in editor["actions"]:
        key = (selected["scope"], selected["action"], selected.get("leg_id"), selected.get("other_portfolio_id"))
        current = [a for a in current if (str(a.get("scope", "")).lower(), a.get("action"), a.get("leg_id"), a.get("other_portfolio_id")) != key]
        current.append(dict(selected))
    return current


def build_leg_changes(original_legs, leg_cfg):
    """
    leg_cfg keys (all optional):
      sl_type, sl_value
      target_type, target_value
      wait_and_trade_value, wait_and_trade_is_percent
      reentry (bool), on_sl_action, on_target_action
    Applied identically to every leg, same approach as create.py.
    """
    if "trail_leg_sl_change" in leg_cfg:
        trail = leg_cfg["trail_leg_sl_change"]
        if not original_legs:
            raise ValueError("No legs found for Trail Leg SL.")
        if trail["leg_numbers"] is not None:
            missing = set(trail["leg_numbers"]) - {leg.get("leg_sno") for leg in original_legs}
            if missing:
                raise ValueError("Trail Leg SL: these leg serials do not exist in this portfolio: " + ", ".join(map(str, sorted(missing))))
    changes = []
    for leg in original_legs:
        change = {}

        if "sl_type" in leg_cfg:
            change["sl_type"] = leg_cfg["sl_type"]
            change["sl_value"] = leg_cfg["sl_value"]

        if "target_type" in leg_cfg:
            change["target_type"] = leg_cfg["target_type"]
            change["target_value"] = leg_cfg["target_value"]

        if "wait_and_trade_value" in leg_cfg:
            change["wait_and_trade"] = {
                "value": leg_cfg["wait_and_trade_value"],
                "is_percent": leg_cfg.get("wait_and_trade_is_percent", False),
            }

        if "reentry" in leg_cfg:
            existing_on_sl = leg.get("on_sl") or []
            on_sl = [a.copy() for a in existing_on_sl if isinstance(a, dict)]
            on_sl = [a for a in on_sl if a.get("action") != "re_entry"]
            if leg_cfg["reentry"]:
                on_sl.append({"scope": "Leg", "action": "re_entry"})
            change["on_sl"] = on_sl

        for field, editor_key in (("on_sl", "on_sl_action"), ("on_target", "on_target_action")):
            if editor_key in leg_cfg:
                editor = leg_cfg[editor_key]
                validate_action_editor(editor)
                if field != "on_sl" and editor.get("clear_sl_trail"):
                    raise ValueError("Only On SL may clear Trail Leg SL.")
                for action in editor["actions"]:
                    if action.get("leg_id") is not None and action["leg_id"] not in {item.get("leg_sno") for item in original_legs}:
                        raise ValueError("Action leg_id does not exist in this portfolio.")
                change[field] = merge_action_editor(leg.get(field), editor)
                if field == "on_sl" and editor.get("clear_sl_trail"):
                    change["sl_trail"] = None

        if "strike_selection_change" in leg_cfg:
            sc = leg_cfg["strike_selection_change"]
            if strike_leg_selected(leg, sc):
                change["strike_selection"] = dict(sc["selection"])

        if "trail_leg_sl_change" in leg_cfg and trail_leg_selected(leg, leg_cfg["trail_leg_sl_change"]):
            change["sl_trail"] = {key: dict(value) for key, value in leg_cfg["trail_leg_sl_change"]["sl_trail"].items()}

        changes.append(change)
    return changes


def _unwrap_config_value(value):
    """Return the numeric value from mtQuant's scalar or {value,is_percent} forms."""
    if isinstance(value, dict) and "value" in value:
        return value.get("value")
    return value


def _same_number(a, b):
    a = _unwrap_config_value(a)
    b = _unwrap_config_value(b)
    try:
        return abs(float(a) - float(b)) <= 1e-9
    except (TypeError, ValueError):
        return a == b


def _sl_matches(legs, variant):
    """Verify that every leg has the requested SL type/value."""
    if not isinstance(legs, list) or not legs:
        return False
    wanted_type = str(variant.get("sl_type", "")).strip().lower()
    wanted_value = _unwrap_config_value(variant.get("sl_value"))
    for leg in legs:
        if not isinstance(leg, dict):
            return False
        if str(leg.get("sl_type", "")).strip().lower() != wanted_type:
            return False
        if not _same_number(leg.get("sl_value"), wanted_value):
            return False
    return True


def _sl_update_candidates(overrides):
    """Return safe SL wire-format candidates for MCP versions with differing schemas."""
    legs = overrides.get("legs")
    if not isinstance(legs, list) or not legs:
        return []
    candidates = [overrides]
    # Some mtQuant builds expose normal per-leg sl_value as a scalar, while
    # others accept {value,is_percent}.  Try the documented object form first,
    # then the scalar form only if the resulting portfolio proves unchanged.
    scalar_legs = []
    changed = False
    for leg in legs:
        if not isinstance(leg, dict):
            scalar_legs.append(leg)
            continue
        x = dict(leg)
        value = x.get("sl_value")
        if isinstance(value, dict) and "value" in value:
            x["sl_value"] = value.get("value")
            changed = True
        scalar_legs.append(x)
    if changed:
        alt = dict(overrides)
        alt["legs"] = scalar_legs
        candidates.append(alt)
    return candidates


def apply_sl_with_verification(mt, portfolio_id, overrides, variant, *, create_mode=False):
    """Apply SL and verify the live portfolio; retry one compatible wire shape if needed."""
    last_error = None
    candidates = _sl_update_candidates(overrides)
    if not candidates:
        return False, None
    for attempt, candidate in enumerate(candidates, 1):
        try:
            if create_mode:
                # create_mode is handled by create_portfolio; this helper is used
                # only for the post-create corrective update below.
                mt.update(portfolio_id, candidate)
            else:
                mt.update(portfolio_id, candidate)
            check = mt.get_template_details(portfolio_id)
            live_legs = extract_legs(check)
            if _sl_matches(live_legs, variant):
                return True, {"attempt": attempt, "wire_format": "object" if attempt == 1 else "scalar"}
        except Exception as exc:
            last_error = exc
    return False, last_error


def build_overrides(original_legs, variant, meta=None, portfolio_id=None):
    """variant is one combination drawn from the cartesian product of enabled dimensions."""
    overrides = {}

    if "entry_time" in variant:
        overrides["start_time"] = variant["entry_time"]

    if "sqoff_time" in variant:
        overrides["sqoff_time"] = variant["sqoff_time"]

    if "end_time" in variant:
        overrides["end_time"] = variant["end_time"]

    # For timing iterations on positional portfolios, retain the original
    # expiry-relative entry/square-off days.  Clock times alone cannot
    # establish the ordering of entry and exit across different dates.
    if any(key in variant for key in ("entry_time", "end_time", "sqoff_time")) and isinstance(meta, dict):
        if meta.get("is_positional") is True:
            overrides["is_positional"] = True
            positional_settings = meta.get("positional_settings")
            if isinstance(positional_settings, dict):
                overrides["positional_settings"] = dict(positional_settings)

    if "straddle_width_multiplier" in variant:
        overrides["straddle_width_multiplier"] = variant["straddle_width_multiplier"]

    if "combined_sl_trail" in variant:
        overrides["combined_sl_trail"] = variant["combined_sl_trail"]

    # Portfolio-wide combined SL / target
    if "combined_sl_type" in variant:
        overrides["combined_sl_type"] = variant["combined_sl_type"]
        overrides["combined_sl_value"] = variant["combined_sl_value"]

    if "combined_target_type" in variant:
        overrides["combined_target_type"] = variant["combined_target_type"]
        overrides["combined_target_value"] = variant["combined_target_value"]

    # Portfolio-wide combined Wait & Trade
    if "combined_wait_and_trade_value" in variant:
        overrides["combined_wait_and_trade"] = {
            "value": variant["combined_wait_and_trade_value"],
            "is_percent": variant.get("combined_wait_and_trade_is_percent", False),
        }

    if "strike_selection_change" in variant:
        sc = variant["strike_selection_change"]
        if not any(strike_leg_selected(leg, sc) for leg in original_legs):
            raise ValueError("No matching CE/PE legs found for Strike Selection. Futures are not changed.")
        if sc["selection"]["method"] == "relative":
            if width_enabled(variant.get("straddle_width_multiplier")):
                raise ValueError("ATM offset cannot be combined with a nonzero Straddle Width. Unselect Straddle Width before continuing.")
            if width_enabled((meta or {}).get("straddle_width_multiplier")):
                approved = variant.get("disable_straddle_width_for", [])
                if not portfolio_id or portfolio_id.upper() not in approved:
                    raise ValueError("Straddle Width is enabled. Confirm disabling it before continuing with ATM offset.")
                overrides["straddle_width_multiplier"] = {"value": 0, "is_percent": False}

    leg_keys = {
        "sl_type", "target_type", "wait_and_trade_value", "reentry", "on_sl_action", "on_target_action", "strike_selection_change", "trail_leg_sl_change",
    }
    if leg_keys & set(variant.keys()):
        leg_cfg = {k: v for k, v in variant.items() if k in (
            "sl_type", "sl_value", "target_type", "target_value",
            "wait_and_trade_value", "wait_and_trade_is_percent", "reentry", "on_sl_action", "on_target_action", "strike_selection_change", "trail_leg_sl_change",
        )}
        overrides["legs"] = build_leg_changes(original_legs, leg_cfg)

    return overrides


def _values_differ(current, new):
    """True only if both sides are present and provably different. Fails
    'closed' the other way — if we can't read the current value at all, we
    say 'not different' so a field we can't verify never gets counted as a
    real change either. Combined with overrides_is_noop's `checked_any`
    flag, this means: we only ever block a submission when we positively
    confirmed every comparable field is unchanged."""
    if current is None or new is None:
        return False
    try:
        if isinstance(current, (int, float)) and isinstance(new, (int, float)):
            return abs(float(current) - float(new)) > 1e-9
    except Exception:
        pass
    return current != new


def overrides_is_noop(legs, meta, overrides):
    """
    Checks a proposed set of overrides against a portfolio's CURRENT values.
    Returns True only when we could compare at least one field and every
    comparable field came back identical — i.e. this update would not
    actually change anything on this portfolio. If nothing was comparable
    (missing data), we return False so we never block a legitimate update.
    """
    checked_any = False
    all_same = True

    def note(differs):
        nonlocal checked_any, all_same
        checked_any = True
        if differs:
            all_same = False

    if "start_time" in overrides:
        cur = meta.get("start_time")
        if cur is not None:
            note(_values_differ(cur, overrides["start_time"]))

    if "sqoff_time" in overrides:
        cur = meta.get("sqoff_time")
        if cur is not None:
            note(_values_differ(cur, overrides["sqoff_time"]))

    if "straddle_width_multiplier" in overrides:
        cur = meta.get("straddle_width_multiplier")
        if cur is not None:
            note(_values_differ(cur, overrides["straddle_width_multiplier"]))

    if "combined_sl_trail" in overrides:
        note(not trail_matches(meta.get("combined_sl_trail"), overrides["combined_sl_trail"]))

    if "combined_sl_value" in overrides:
        cur_v, cur_t = meta.get("combined_sl_value"), meta.get("combined_sl_type")
        if cur_v is not None or cur_t is not None:
            note(_values_differ(cur_v, overrides.get("combined_sl_value")) or
                 _values_differ(cur_t, overrides.get("combined_sl_type")))

    if "combined_target_value" in overrides:
        cur_v, cur_t = meta.get("combined_target_value"), meta.get("combined_target_type")
        if cur_v is not None or cur_t is not None:
            note(_values_differ(cur_v, overrides.get("combined_target_value")) or
                 _values_differ(cur_t, overrides.get("combined_target_type")))

    if "legs" in overrides:
        for leg, change in zip(legs, overrides["legs"]):
            if not isinstance(leg, dict) or not isinstance(change, dict):
                continue
            if "sl_trail" in change:
                note(bool(leg.get("sl_trail")) if change["sl_trail"] is None else not trail_matches(leg.get("sl_trail"), change["sl_trail"]))
            if "strike_selection" in change:
                current = leg.get("strike_selection") or {}
                note(any(current.get(k) != v for k, v in change["strike_selection"].items()))
            if "sl_value" in change:
                note(_values_differ(leg.get("sl_value"), change.get("sl_value")) or
                     _values_differ(leg.get("sl_type"), change.get("sl_type")))
            if "target_value" in change:
                note(_values_differ(leg.get("target_value"), change.get("target_value")) or
                     _values_differ(leg.get("target_type"), change.get("target_type")))
            if "wait_and_trade" in change:
                existing_wt = leg.get("wait_and_trade") or {}
                new_wt = change.get("wait_and_trade") or {}
                if existing_wt.get("value") is not None:
                    note(_values_differ(existing_wt.get("value"), new_wt.get("value")))
            for action_field in ("on_sl", "on_target"):
                if action_field in change and "reentry" not in overrides:
                    note(leg.get(action_field) != change[action_field])
            if "on_sl" in change and "reentry" in overrides:
                existing_reentry = any(
                    isinstance(a, dict) and a.get("action") == "re_entry"
                    for a in (leg.get("on_sl") or [])
                )
                new_reentry = any(
                    isinstance(a, dict) and a.get("action") == "re_entry"
                    for a in (change.get("on_sl") or [])
                )
                checked_any = True
                if existing_reentry != new_reentry:
                    all_same = False

    return checked_any and all_same


def format_variant(variant):
    parts = []
    if "combined_sl_trail" in variant:
        t = variant["combined_sl_trail"]
        parts.append(f"Combined SL Trail: every Rs {t['trail_every']['value']}, by Rs {t['trail_by']['value']}")
    if "trail_leg_sl_change" in variant:
        trail = variant["trail_leg_sl_change"]
        every, by = trail["sl_trail"]["trail_every"], trail["sl_trail"]["trail_by"]
        scope = "all legs" if trail["leg_numbers"] is None else "legs " + ",".join(map(str, trail["leg_numbers"]))
        parts.append(f"Trail Leg SL ({scope}): every {every['value']}{'%' if every['is_percent'] else ' points'}, trail by {by['value']}{'%' if by['is_percent'] else ' points'}")
    if "strike_selection_change" in variant:
        sc = variant["strike_selection_change"]
        ss = sc["selection"]
        label = (f"Premium={ss['value_target']} ({ss['match_condition']}, {ss['depth_side']})"
                 if ss["method"] == "value_based" else f"ATM offset={ss['atm_offset']:+d}")
        parts.append(f"Strike [{sc['option_type']}]: {label}")
    if "entry_time" in variant:
        parts.append(f"Entry={variant['entry_time']}")
    if "sqoff_time" in variant:
        parts.append(f"SqOff={variant['sqoff_time']}")
    if "straddle_width_multiplier" in variant:
        parts.append(f"StraddleWidth={variant['straddle_width_multiplier']}")
    if "sl_type" in variant:
        parts.append(f"SL={variant['sl_type']}:{variant['sl_value']}")
    if "target_type" in variant:
        parts.append(f"TGT={variant['target_type']}:{variant['target_value']}")
    if "wait_and_trade_value" in variant:
        unit = "%" if variant.get("wait_and_trade_is_percent") else "pts"
        parts.append(f"W&T={variant['wait_and_trade_value']}{unit}")
    if "combined_wait_and_trade_value" in variant:
        unit = "%" if variant.get("combined_wait_and_trade_is_percent") else "pts"
        parts.append(f"CombW&T={variant['combined_wait_and_trade_value']}{unit}")
    if "combined_sl_type" in variant:
        parts.append(f"CombSL={variant['combined_sl_type']}:{variant['combined_sl_value']}")
    if "combined_target_type" in variant:
        parts.append(f"CombTGT={variant['combined_target_type']}:{variant['combined_target_value']}")
    if "reentry" in variant:
        parts.append("ReEntry=" + ("ON" if variant["reentry"] else "OFF"))
    for key, label in (("on_sl_action", "On SL"), ("on_target_action", "On TGT")):
        if key in variant:
            editor = variant[key]
            parts.append(label + "=" + (",".join(a["action"] + "#" + str(a.get("max_count", "∞")) for a in editor["actions"]) if editor["enabled"] else "OFF"))
    return " | ".join(parts)


def _name_num(value):
    """Compact numeric text for generated portfolio names."""
    try:
        f = float(value)
        if abs(f - round(f)) < 1e-10:
            return str(int(round(f)))
        return f"{f:.8f}".rstrip("0").rstrip(".")
    except Exception:
        return str(value)


def _name_time(value):
    """Return exactly HHMM for any time-based portfolio name.

    This is deliberately strict: seconds are NEVER part of a generated ID.
    Accepted inputs include HH:MM:SS, HH:MM and compact HHMMSS/HHMM.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = re.search(r"(\d{1,2})\s*:\s*(\d{2})", raw)
    if m:
        return f"{int(m.group(1)):02d}{int(m.group(2)):02d}"
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 6:
        # Compact HHMMSS -> HHMM.
        return digits[:4]
    if len(digits) == 5:
        # Be conservative with malformed/short compact values.
        return digits[:4]
    if len(digits) >= 4:
        return digits[:4]
    return digits.zfill(4)


def _extract_created_portfolio_id(result, requested_id=None):
    """Extract the created portfolio ID from any current mtQuant MCP wrapper shape.

    The documented create_portfolio result is {portfolio_id, requested_portfolio_id},
    but MCP wrappers may place that object under structuredContent, result/data,
    or return JSON-encoded text. Prefer portfolio_id, then portfolioId/id.
    """
    value = _decode_embedded_json(result)
    preferred = ("portfolio_id", "portfolioId", "requested_portfolio_id",
                 "requestedPortfolioId")

    def walk(v, depth=0):
        if depth > 12:
            return None
        v = _decode_embedded_json(v)
        if isinstance(v, dict):
            for key in preferred:
                found = _casefold_get(v, key)
                if found is not None and not isinstance(found, (dict, list)):
                    text = str(found).strip()
                    if text:
                        return text
            # Some builds wrap the object under result/data/content/value/item.
            for key in ("result", "data", "structuredContent", "content", "value", "item", "portfolio"):
                child = _casefold_get(v, key)
                if child is not None:
                    found = walk(child, depth + 1)
                    if found:
                        return found
        elif isinstance(v, list):
            for child in v:
                found = walk(child, depth + 1)
                if found:
                    return found
        return None

    found = walk(value)
    if found:
        return found

    # Last safe response-text fallback: only accept the exact requested ID if
    # it is explicitly present in the returned text/JSON. Never invent a new ID.
    if requested_id:
        text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
        if str(requested_id).upper() in text.upper():
            return str(requested_id)
    return None


def _resolve_created_portfolio_id(mt, result, requested_id):
    """Resolve create_portfolio ID, including builds that acknowledge creation
    but omit portfolio_id from the decoded tool result.

    First trust the MCP response. If it omits the ID, verify the exact requested
    ID in mtQuant's authoritative saved inventory before accepting it. This avoids
    turning a missing response field into a false success while still handling the
    real-world MCP response shape shown by the current dashboard build.
    """
    actual_id = _extract_created_portfolio_id(result, requested_id)
    if actual_id:
        return actual_id

    inventory = set(mt.list_saved_portfolio_ids())
    requested_upper = str(requested_id).strip().upper()
    if requested_upper in inventory:
        return requested_id

    # Do not guess an alternate ID from the inventory. If mtQuant intentionally
    # generated a different ID, that ID must be present in the actual MCP
    # response so we can distinguish it from an unrelated existing portfolio.
    return None


def _canonical_time_id(portfolio_id):
    """Normalize a trailing compact HHMMSS time suffix to HHMM.

    Used as a last-resort guard after create_portfolio, because mtQuant may
    generate an alternate ID such as SOURCE_161500 when SOURCE_1615 is taken.
    """
    raw = str(portfolio_id or "")
    m = re.match(r"^(.*_)(\d{6})$", raw)
    if not m:
        return raw
    digits = m.group(2)
    hh, mm, ss = int(digits[:2]), int(digits[2:4]), int(digits[4:6])
    if hh <= 23 and mm <= 59 and ss <= 59:
        return m.group(1) + digits[:4]
    return raw


def build_copy_name(source_id, variant, copy_index=None):
    """
    Generate readable IDs from the parameters actually changed in a copy.

    Naming rules requested for the dashboard:
      - any time change      -> SOURCE_TIME
      - SL                   -> SOURCE_S(value)
      - Target               -> SOURCE_T(value)
      - multiple dimensions  -> concatenate in parameter order, e.g.
                                 SOURCE_TIME_S(30)T(40)

    Additional enabled dimensions get compact, unambiguous suffixes too.
    The source name is never changed. This is only for newly-created copies.
    """
    suffix = []
    if "combined_sl_trail" in variant:
        t = variant["combined_sl_trail"]
        suffix.append(f"CST({_name_num(t['trail_every']['value'])}-{_name_num(t['trail_by']['value'])})")
    if "trail_leg_sl_change" in variant:
        trail = variant["trail_leg_sl_change"]
        every, by = trail["sl_trail"]["trail_every"], trail["sl_trail"]["trail_by"]
        scope = "ALL" if trail["leg_numbers"] is None else "L" + "-".join(map(str, trail["leg_numbers"]))
        suffix.append(f"TLS_{scope}({_name_num(every['value'])}{'%' if every['is_percent'] else 'P'}-{_name_num(by['value'])}{'%' if by['is_percent'] else 'P'})")
    if "strike_selection_change" in variant:
        sc = variant["strike_selection_change"]
        ss = sc["selection"]
        code = (f"{_name_num(ss['value_target'])}p"
                if ss["method"] == "value_based" else f"atm({_name_num(ss['atm_offset'])})")
        suffix.append(code)

    # Time copies use the ACTUAL time value in the portfolio name, not a
    # generic TIME_1/TIME_2 counter. For example 15:40:00 -> _1540 and
    # 15:45:00 -> _1545. Entry time is preferred when both are present;
    # square-off time is used when that is the only time being changed.
    if "entry_time" in variant:
        suffix.append(f"_{_name_time(variant['entry_time'])}")
    elif "sqoff_time" in variant:
        suffix.append(f"_{_name_time(variant['sqoff_time'])}")

    if "straddle_width_multiplier" in variant:
        value = variant["straddle_width_multiplier"]
        if isinstance(value, dict):
            value = value.get("value")
        suffix.append(f"SW({_name_num(value)})")

    if "sl_type" in variant:
        sl_value = variant.get("sl_value")
        if isinstance(sl_value, dict):
            sl_value = sl_value.get("value")
        suffix.append(f"S({_name_num(sl_value)})")

    if "target_type" in variant:
        target_value = variant.get("target_value")
        if isinstance(target_value, dict):
            target_value = target_value.get("value")
        suffix.append(f"T({_name_num(target_value)})")

    if "wait_and_trade_value" in variant:
        value = _name_num(variant["wait_and_trade_value"])
        unit = "%" if variant.get("wait_and_trade_is_percent") else "P"
        suffix.append(f"WT({value}{unit})")

    if "combined_wait_and_trade_value" in variant:
        value = _name_num(variant["combined_wait_and_trade_value"])
        unit = "%" if variant.get("combined_wait_and_trade_is_percent") else "P"
        suffix.append(f"CWT({value}{unit})")

    if "combined_sl_type" in variant:
        value = variant.get("combined_sl_value")
        if isinstance(value, dict):
            value = value.get("value")
        suffix.append(f"CS({_name_num(value)})")

    if "combined_target_type" in variant:
        value = variant.get("combined_target_value")
        if isinstance(value, dict):
            value = value.get("value")
        suffix.append(f"CT({_name_num(value)})")

    if "reentry" in variant:
        suffix.append("RE(ON)" if variant["reentry"] else "RE(OFF)")
    for key, label in (("on_sl_action", "OS"), ("on_target_action", "OT")):
        if key in variant:
            editor = variant[key]
            suffix.append(label + "(" + ("+".join(a["action"] + str(a.get("max_count", "U")) for a in editor["actions"]) if editor["enabled"] else "OFF") + ")")

    if not suffix:
        suffix.append(f"COPY{copy_index or 1}")

    # mtQuant portfolio IDs are plain identifier strings; avoid whitespace and
    # punctuation that can be problematic in downstream tooling.
    raw = f"{source_id}_" + "".join(suffix).lstrip("_")
    safe = re.sub(r"[^A-Za-z0-9_().%+-]", "_", raw)
    return safe[:120]


def build_variant_list(cfg):
    """
    Returns the cartesian product across every enabled dimension.
    Dimension order mirrors the dashboard parameter order:
    Time, Strike Selection, Straddle Width, Stop Loss, Target, Trail Leg SL,
    Wait & Trade, Re-entry, Combined SL, Combined Target, SQOFF.
    """
    dims = []  # list of lists of partial-variant dicts

    if cfg.get("entry_times"):
        dims.append([{"entry_time": t} for t in cfg["entry_times"]])

    if cfg.get("strike_selection"):
        sc = cfg["strike_selection"]
        values = sc.get("values")
        if not isinstance(values, list) or not values or len(values) > 1000:
            raise ValueError("Strike Selection needs 1 to 1000 values.")
        approved = cfg.get("disable_straddle_width_for", [])
        if not isinstance(approved, list) or any(not isinstance(pid, str) for pid in approved):
            raise ValueError("Straddle Width approval must list the confirmed portfolio IDs.")
        approved = [pid.strip().upper() for pid in approved]
        dims.append([{"strike_selection_change": strike_selection_config(dict(sc, value=v)),
                      "disable_straddle_width_for": approved} for v in values])

    if cfg.get("straddle_width"):
        sw = cfg["straddle_width"]
        dims.append([
            {"straddle_width_multiplier": {"value": v, "is_percent": bool(sw.get("is_percent", False))}}
            for v in sw["values"]
        ])

    if cfg.get("sl"):
        sl = cfg["sl"]
        dims.append([{"sl_type": sl["type"], "sl_value": {"value": v, "is_percent": bool(sl.get("is_percent", False))}} for v in sl["values"]])

    if cfg.get("target"):
        tgt = cfg["target"]
        dims.append([{"target_type": tgt["type"], "target_value": {"value": v, "is_percent": bool(tgt.get("is_percent", False))}} for v in tgt["values"]])

    if "trail_leg_sl" in cfg:
        dims.append([{"trail_leg_sl_change": trail} for trail in trail_leg_variants(cfg["trail_leg_sl"])])

    if cfg.get("wait_and_trade"):
        wt = cfg["wait_and_trade"]
        dims.append([
            {"wait_and_trade_value": v, "wait_and_trade_is_percent": wt.get("is_percent", False)}
            for v in wt["values"]
        ])

    if cfg.get("combined_wait_and_trade"):
        cwt = cfg["combined_wait_and_trade"]
        values = cwt.get("values")
        if not isinstance(values, list) or not values or any(
            not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v)
            or (cwt.get("is_percent", False) and v < -100) for v in values
        ):
            raise ValueError("Combined Wait & Trade requires valid values (percent >= -100).")
        dims.append([
            {"combined_wait_and_trade_value": v, "combined_wait_and_trade_is_percent": bool(cwt.get("is_percent", False))}
            for v in values
        ])

    if cfg.get("reentry"):
        dims.append([{"reentry": v} for v in cfg["reentry"]])
    for field in ("on_sl_action", "on_target_action"):
        if field in cfg:
            editor = cfg[field]
            validate_action_editor(editor)
            if field == "on_target_action" and editor.get("clear_sl_trail"):
                raise ValueError("Only On SL may clear Trail Leg SL.")
            if "counts" in editor:
                count_range = editor["counts"]
                if len(editor["actions"]) != 1 or editor["actions"][0].get("scope") != "leg" or editor["actions"][0].get("action") not in {"re_entry", "re_execute"}:
                    raise ValueError("Action Count range requires one leg Re-entry or Re-execute action.")
                choices = []
                for count in range(count_range["start"], count_range["end"]+1, count_range["step"]):
                    action = dict(editor["actions"][0])
                    action.pop("max_count", None)
                    if count > 0:
                        action["max_count"] = count
                    choices.append({"enabled": count > 0, "actions": [action], "clear_sl_trail": bool(editor.get("clear_sl_trail") and count == 0)})
            else:
                choices = [editor]
            dims.append([{field: choice} for choice in choices])

    if cfg.get("combined_sl"):
        csl = cfg["combined_sl"]
        dims.append([{"combined_sl_type": csl["type"], "combined_sl_value": {"value": v, "is_percent": bool(csl.get("is_percent", False))}} for v in csl["values"]])

    if cfg.get("combined_target"):
        ctgt = cfg["combined_target"]
        dims.append([{"combined_target_type": ctgt["type"], "combined_target_value": {"value": v, "is_percent": bool(ctgt.get("is_percent", False))}} for v in ctgt["values"]])

    if cfg.get("sqoff_variants"):
        dims.append([
            {"sqoff_time": item["sqoff_time"], "end_time": item["end_time"]}
            for item in cfg["sqoff_variants"]
        ])
    elif cfg.get("sqoff_times"):
        dims.append([{"sqoff_time": t} for t in cfg["sqoff_times"]])

    if cfg.get("combined_sl_trail"):
        dims.append([{"combined_sl_trail": v} for v in combined_trail_variants(cfg["combined_sl_trail"])])

    if not dims:
        return []

    combos = [{}]
    for dim in dims:
        combos = [dict(c, **d) for c in combos for d in dim]
    return combos


# ============================================================
# JOB TRACKING (background creation runs)
# ============================================================

_jobs = {}
_jobs_lock = threading.Lock()
_active_jobs = {}
_active_mutation_job = None  # only one real mtQuant mutation job may run at a time


def supersede_active_job():
    """Stop the current mutation before a new action performs any MCP work."""
    global _active_mutation_job
    previous_id = None
    with _jobs_lock:
        previous_id = _active_mutation_job
        if previous_id:
            previous = _jobs.get(previous_id)
            if previous and previous.get("status") == "running":
                previous["cancel"] = True
                previous["status"] = "cancelled"
                previous["superseded_by"] = "pending-new-action"
            _active_mutation_job = None
    if previous_id:
        try:
            mt = _mt
            if mt:
                mt._force_close_process()
        except Exception:
            pass


def start_job(job_id, job_data):
    """Register a job and supersede any older real action immediately."""
    global _active_mutation_job
    kind = job_data.get("kind", "default")
    with _jobs_lock:
        previous_id = _active_mutation_job
        if previous_id and previous_id != job_id:
            previous = _jobs.get(previous_id)
            if previous and previous.get("status") == "running":
                previous["cancel"] = True
                previous["status"] = "cancelled"
                previous["superseded_by"] = job_id
                # Break a currently-blocked MCP operation so the old worker
                # cannot hold the shared connection hostage.
                try:
                    mt = _mt
                    if mt:
                        mt._force_close_process()
                except Exception:
                    pass
        _jobs[job_id] = job_data
        _active_jobs[kind] = job_id
        _active_mutation_job = job_id


def job_should_stop(job_id):
    """True when a job was cancelled or replaced by a newer run of the same action."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return True
        if job.get("cancel"):
            return True
        return _active_mutation_job != job_id


def finish_job(job_id, status):
    global _active_mutation_job
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        # A superseded job must remain cancelled even if its worker wakes up later.
        if _active_mutation_job != job_id:
            job["status"] = "cancelled"
        else:
            job["status"] = status
            if status != "running":
                _active_mutation_job = None


def run_job(job_id, source_ids, variants, legs_by_source):
    job = _jobs[job_id]
    mt = get_mt()
    i = 0
    try:
        for source_id in source_ids:
            original_legs = legs_by_source[source_id]
            for variant in variants:
                if job_should_stop(job_id):
                    finish_job(job_id, "cancelled")
                    return

                i += 1
                new_id = build_copy_name(source_id, variant, i)
                overrides = build_overrides(original_legs, variant, extract_portfolio_meta(mt.get_portfolio(source_id)) if ("strike_selection_change" in variant or any(k in variant for k in ("entry_time", "end_time", "sqoff_time"))) else None, source_id)

                entry = {
                    "copy_number": i,
                    "source_id": source_id,
                    "requested_id": new_id,
                    "label": format_variant(variant),
                    "status": "creating",
                }
                job["results"].append(entry)
                job["progress"] = i

                try:
                    # Never let mtQuant silently turn a requested HHMM name into
                    # an alternate HHMMSS collision ID. Check the authoritative
                    # inventory before create.
                    existing_ids = set(mt.list_saved_portfolio_ids())
                    if new_id.upper() in existing_ids:
                        raise RuntimeError(
                            f"Portfolio name '{new_id}' already exists. "
                            "No copy was created with an alternate name."
                        )
                    validate_strike_overrides(mt, source_id, overrides)
                    result = mt.create_copy(
                        source_id, new_id, overrides,
                        idempotency_key=f"{job_id}:{i}:{new_id}"
                    )
                    if job_should_stop(job_id):
                        entry["status"] = "cancelled"
                        finish_job(job_id, "cancelled")
                        return
                    actual_id = _resolve_created_portfolio_id(mt, result, new_id)
                    if not actual_id:
                        raise RuntimeError(
                            "mtQuant did not return portfolio_id and the requested portfolio was not found in mtQuant's saved inventory. "
                            f"Requested ID: {new_id}. Raw decoded create response: {json.dumps(result, ensure_ascii=False, default=str)[:4000]}"
                        )

                    # create_portfolio may silently alter the requested ID (for
                    # example by appending HHMMSS).  Our naming is authoritative:
                    # normalize the created portfolio back to the exact requested
                    # ID.  This is especially important for time names, where
                    # 23:10:00 must be 2310, never 231000.
                    if actual_id.upper() != new_id.upper():
                        # A mismatch is never accepted. Re-check the inventory so
                        # we can distinguish a genuine collision from an mtQuant
                        # naming quirk. If the requested ID is free, rename the
                        # newly-created portfolio immediately; otherwise fail
                        # rather than leaving an HHMMSS name behind.
                        try:
                            existing_after = set(mt.list_saved_portfolio_ids())
                            if new_id.upper() in existing_after:
                                raise RuntimeError(
                                    f"Requested portfolio name '{new_id}' is already in use; "
                                    f"mtQuant returned '{actual_id}'."
                                )
                            renamed = mt.rename_portfolio(actual_id, new_id)
                            actual_id = renamed.get("portfolio_id") or new_id
                            entry["renamed_from"] = _extract_created_portfolio_id(result, new_id) or actual_id
                        except Exception as rename_error:
                            canonical_actual = _canonical_time_id(actual_id)
                            # If the only difference is a 6-digit time suffix,
                            # surface the exact reason instead of pretending the
                            # requested HHMM name was created.
                            if canonical_actual.upper() == new_id.upper():
                                raise RuntimeError(
                                    f"mtQuant generated '{actual_id}' instead of '{new_id}'. "
                                    f"The exact HHMM name is likely already in use, or rename was rejected: {rename_error}"
                                )
                            raise RuntimeError(
                                f"Could not enforce requested portfolio name '{new_id}'; mtQuant returned '{actual_id}'. "
                                f"Rename failed: {rename_error}"
                            )
                    entry["actual_id"] = actual_id
                    entry["collision"] = False

                    # mtQuant can acknowledge create_portfolio while silently
                    # retaining the source leg SL on some MCP builds.  Never
                    # report success until the created portfolio actually has
                    # the requested SL.  If not, correct it through
                    # update_portfolio and verify again.
                    if "sl_type" in variant:
                        created_check = mt.get_template_details(actual_id)
                        created_legs = extract_legs(created_check)
                        if not _sl_matches(created_legs, variant):
                            ok_sl, sl_info = apply_sl_with_verification(
                                mt, actual_id, overrides, variant, create_mode=True
                            )
                            if not ok_sl:
                                raise RuntimeError(
                                    "Portfolio was created, but Stop Loss could not be applied or verified. "
                                    + (f"Last MCP error: {sl_info}" if sl_info else "")
                                )
                            entry["sl_corrected"] = sl_info

                    verify_strike_selection(mt, actual_id, overrides)
                    entry["valid"], entry["validation"] = validate_after_save(
                        mt, actual_id, mt.get_portfolio(source_id)
                    )
                    entry["saved_unvalidated"] = entry["valid"] is None
                    entry["status"] = "done"
                except Exception as e:
                    entry["status"] = "error"
                    entry["error"] = str(e)

        finish_job(job_id, "complete")
    except Exception as e:
        if not job_should_stop(job_id):
            job["status"] = "error"
            job["error"] = str(e)


def run_loop_create_job(job_id, portfolio_ids, variants, change_tags=False, loop_tags=None):
    """Create variants from original sources. In Change-Tags mode the variant
    (parameter combination) is the outer loop, and one fresh tag is used for
    every selected portfolio inside that loop."""
    job = _jobs[job_id]
    mt = get_mt()
    total = len(portfolio_ids) * len(variants)
    i = 0
    loop_tags = list(loop_tags or [])
    try:
        # Normal mode intentionally retains the previous source-first behavior.
        if not change_tags:
            outer = [(source_id, variant, None) for source_id in portfolio_ids for variant in variants]
        else:
            outer = [(source_id, variant, loop_tags[v_idx])
                     for v_idx, variant in enumerate(variants)
                     for source_id in portfolio_ids]

        for source_index, (source_id, variant, loop_tag) in enumerate(outer, 1):
            if job_should_stop(job_id):
                finish_job(job_id, "cancelled")
                return
            source = mt.get_template_details(source_id)
            original_legs = extract_legs(source)
            if not original_legs:
                raise RuntimeError(f"Could not find legs for portfolio {source_id}")

            i += 1
            new_id = build_copy_name(source_id, variant, i)
            overrides = build_overrides(original_legs, variant, extract_portfolio_meta(mt.get_portfolio(source_id)) if ("strike_selection_change" in variant or any(k in variant for k in ("entry_time", "end_time", "sqoff_time"))) else None, source_id)
            entry = {
                "copy_number": i, "source_id": source_id, "requested_id": new_id,
                "label": format_variant(variant), "status": "creating",
            }
            if change_tags:
                entry["strategy_tag"] = loop_tag
                entry["loop_number"] = next((idx+1 for idx,t in enumerate(loop_tags) if t == loop_tag), None)
            job["results"].append(entry)
            job["progress"] = i
            job["current_source"] = source_id
            job["current_variant"] = i

            try:
                existing_ids = set(mt.list_saved_portfolio_ids())
                if new_id.upper() in existing_ids:
                    raise RuntimeError(f"Portfolio name '{new_id}' already exists. No copy was created with an alternate name.")
                validate_strike_overrides(mt, source_id, overrides)
                result = mt.create_copy(source_id, new_id, overrides, idempotency_key=f"{job_id}:{i}:{new_id}")
                if job_should_stop(job_id):
                    entry["status"] = "cancelled"; finish_job(job_id, "cancelled"); return
                actual_id = _resolve_created_portfolio_id(mt, result, new_id)
                if not actual_id:
                    raise RuntimeError(
                        "mtQuant did not return portfolio_id and the requested portfolio was not found in mtQuant's saved inventory. "
                        f"Requested ID: {new_id}. Raw decoded create response: {json.dumps(result, ensure_ascii=False, default=str)[:4000]}"
                    )
                if actual_id.upper() != new_id.upper():
                    existing_after = set(mt.list_saved_portfolio_ids())
                    if new_id.upper() in existing_after:
                        raise RuntimeError(f"Requested portfolio name '{new_id}' is already in use; mtQuant returned '{actual_id}'.")
                    renamed = mt.rename_portfolio(actual_id, new_id)
                    actual_id = renamed.get("portfolio_id") or new_id
                entry["actual_id"] = actual_id
                entry["collision"] = False

                if "sl_type" in variant:
                    created_check = mt.get_template_details(actual_id)
                    created_legs = extract_legs(created_check)
                    if not _sl_matches(created_legs, variant):
                        ok_sl, sl_info = apply_sl_with_verification(mt, actual_id, overrides, variant, create_mode=True)
                        if not ok_sl:
                            raise RuntimeError("Portfolio was created, but Stop Loss could not be applied or verified. " + (f"Last MCP error: {sl_info}" if sl_info else ""))
                        entry["sl_corrected"] = sl_info

                if change_tags:
                    if not loop_tag:
                        raise RuntimeError("Change Tags was enabled but no Strategy Tag was assigned to this loop.")
                    mt.update(actual_id, {"strategy_tag": loop_tag})
                    check = mt.get_portfolio(actual_id)
                    actual_tag = _find_key_recursive(check, "strategy_tag")
                    if str(actual_tag or "").strip().upper() != str(loop_tag).strip().upper():
                        raise RuntimeError(f"Strategy Tag verification failed: requested '{loop_tag}', mtQuant returned '{actual_tag}'.")
                    entry["new_strategy_tag"] = loop_tag

                verify_strike_selection(mt, actual_id, overrides)
                entry["valid"], entry["validation"] = validate_after_save(mt, actual_id, source)
                entry["saved_unvalidated"] = entry["valid"] is None
                entry["status"] = "done"
            except Exception as e:
                entry["status"] = "error"; entry["error"] = str(e)

        finish_job(job_id, "complete")
    except Exception as e:
        if not job_should_stop(job_id):
            job["status"] = "error"; job["error"] = str(e)



# ============================================================
# MCP SCHEMA / TOOL HEALTH
# ============================================================

# Tools that this dashboard backend actually resolves/calls.  This is the
# CODE contract.  The live MCP may expose additional tools; those are tracked
# separately as NEW FEATURES and do not make the Tools indicator red.
REQUIRED_TOOL_GROUPS = {
    "get_portfolio": ("get_portfolio",),
    "get_template_details": ("get_template_details",),
    "create_portfolio": ("create_portfolio",),
    "rename_portfolio": ("rename_portfolio",),
    "update_portfolio": ("update_portfolio",),
    "list_strategy_tags": ("list_strategy_tags",),
    "create_strategy_tag": ("create_strategy_tag",),
    "validate_portfolio": ("validate_portfolio",),
    "describe_config_fields": ("describe_config_fields",),
    "list_templates": ("list_templates", "list_portfolio_templates"),
    "list_portfolios": ("list_portfolios",),
}

SCHEMA_DIR = os.path.join(SCRIPT_DIR, "mcp_diagnostics")
SCHEMA_REPORT_DIR = os.path.join(SCHEMA_DIR, "reports")
SCHEMA_BASELINE_PATH = os.path.join(SCHEMA_DIR, "baseline_schema.json")
SCHEMA_CLEANUP_MARKER = os.path.join(SCHEMA_DIR, ".last_cleanup")
SCHEMA_CLEANUP_DAYS = 3
os.makedirs(SCHEMA_DIR, exist_ok=True)
os.makedirs(SCHEMA_REPORT_DIR, exist_ok=True)


def _schema_tool_projection(tool):
    """Keep the complete MCP tool contract for reliable comparisons."""
    if not isinstance(tool, dict) or not tool.get("name"):
        return {}
    return {
        "name": str(tool.get("name")),
        "description": tool.get("description", ""),
        "inputSchema": tool.get("inputSchema", {}),
    }


def _schema_snapshot(tools):
    """Build a complete live MCP snapshot plus the dashboard code contract."""
    by_name = {}
    for tool in tools or []:
        projected = _schema_tool_projection(tool)
        if projected.get("name"):
            by_name[projected["name"]] = projected

    selected = {}
    missing = []
    code_to_live_name = {}
    for logical_name, aliases in REQUIRED_TOOL_GROUPS.items():
        found = next((alias for alias in aliases if alias in by_name), None)
        if found is None:
            missing.append({"logical_name": logical_name, "accepted_names": list(aliases)})
        else:
            selected[logical_name] = by_name[found]
            code_to_live_name[logical_name] = found

    return {
        "all_tools": dict(sorted(by_name.items(), key=lambda x: x[0].lower())),
        "required_tools": selected,
        "missing_tools": missing,
        "code_tool_groups": {k: list(v) for k, v in REQUIRED_TOOL_GROUPS.items()},
        "code_tool_count": len(REQUIRED_TOOL_GROUPS),
        "live_tool_count": len(by_name),
        "code_to_live_name": code_to_live_name,
    }


def _load_schema_baseline():
    if not os.path.isfile(SCHEMA_BASELINE_PATH):
        return None
    try:
        with open(SCHEMA_BASELINE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_schema_baseline(live):
    payload = {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "mcp_exe": MCP_EXE,
        "contract": live,
    }
    tmp = SCHEMA_BASELINE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, SCHEMA_BASELINE_PATH)
    return payload


def _cleanup_mcp_diagnostics():
    """Delete old diagnostic REPORTS every three days; keep the baseline."""
    try:
        now = time.time()
        last = 0.0
        if os.path.isfile(SCHEMA_CLEANUP_MARKER):
            try:
                last = os.path.getmtime(SCHEMA_CLEANUP_MARKER)
            except OSError:
                pass
        if last and (now - last) < SCHEMA_CLEANUP_DAYS * 86400:
            return

        if os.path.isdir(SCHEMA_REPORT_DIR):
            for name in os.listdir(SCHEMA_REPORT_DIR):
                path = os.path.join(SCHEMA_REPORT_DIR, name)
                try:
                    if os.path.isdir(path):
                        import shutil
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.remove(path)
                except OSError:
                    pass
        os.makedirs(SCHEMA_REPORT_DIR, exist_ok=True)
        with open(SCHEMA_CLEANUP_MARKER, "w", encoding="utf-8") as f:
            f.write(datetime.utcnow().isoformat() + "Z")
    except Exception:
        pass


def _diff_schema(baseline_contract, live):
    """Compare complete baseline MCP schema with the current live schema."""
    base_all = baseline_contract.get("all_tools") or {}
    live_all = live.get("all_tools") or {}

    # Backward-compatible migration: the old baseline stored only required
    # tools.  Seed all_tools from the current MCP once rather than incorrectly
    # reporting every pre-existing MCP tool as a NEW FEATURE.
    baseline_was_partial = not bool(base_all)
    if baseline_was_partial:
        base_all = dict(baseline_contract.get("required_tools") or {})

    base_names = set(base_all)
    live_names = set(live_all)
    new_tools = sorted(live_names - base_names, key=str.lower)
    removed_tools = sorted(base_names - live_names, key=str.lower)

    changed_tools = []
    for name in sorted(base_names & live_names, key=str.lower):
        if base_all.get(name) != live_all.get(name):
            changed_tools.append({
                "tool": name,
                "baseline": base_all.get(name),
                "live": live_all.get(name),
            })

    # Explicitly compare the tools this CODE knows about.  This catches schema
    # drift even when a tool remains present.
    code_schema_changes = []
    base_required = baseline_contract.get("required_tools") or {}
    live_required = live.get("required_tools") or {}
    for logical_name in REQUIRED_TOOL_GROUPS:
        old = base_required.get(logical_name)
        new = live_required.get(logical_name)
        if old != new:
            code_schema_changes.append({
                "logical_name": logical_name,
                "baseline": old,
                "live": new,
            })

    return {
        "new_tools": new_tools,
        "removed_tools": removed_tools,
        "changed_tools": changed_tools,
        "code_schema_changes": code_schema_changes,
        "baseline_was_partial": baseline_was_partial,
    }


def _new_features_payload(live, differences):
    names = differences.get("new_tools", [])
    return {
        "title": "NEW FEATURES",
        "detected_at": datetime.utcnow().isoformat() + "Z",
        "count": len(names),
        "new_tools": [live.get("all_tools", {}).get(name, {"name": name}) for name in names],
    }


def _build_schema_error_export(schema, client_body=None):
    """Create schema evidence ONLY when the user explicitly exports an error report."""
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
        # Keep the existing health/error evidence separate from NEW FEATURES.
        z.writestr("WE ARE STRONG TOOLS/TOOL_HEALTH.json", json.dumps({
            "generated_at": datetime.utcnow().isoformat() + "Z",
            "schema_check": schema,
            "client": client_body or {},
        }, indent=2, ensure_ascii=False))

        live = schema.get("live_schema") or {}
        baseline = schema.get("baseline_schema") or {}
        z.writestr("WE ARE STRONG TOOLS/LIVE_MCP_SCHEMA.json", json.dumps(live, indent=2, ensure_ascii=False))
        z.writestr("WE ARE STRONG TOOLS/BASELINE_MCP_SCHEMA.json", json.dumps(baseline, indent=2, ensure_ascii=False))

        # Preserve the current mutation job, including individual create errors
        # and decoded create_portfolio responses, when the user explicitly
        # exports an Error Report. This is critical for diagnosing response-shape
        # problems such as a missing portfolio_id without losing the evidence.
        try:
            current_job_id = (client_body or {}).get("current_job")
            current_job = _jobs.get(current_job_id) if current_job_id else None
            z.writestr("RUNTIME/JOB_CONTEXT.json", json.dumps({
                "job_id": current_job_id,
                "job": current_job,
            }, indent=2, ensure_ascii=False, default=str))
        except Exception as exc:
            z.writestr("RUNTIME/JOB_CONTEXT_ERROR.txt", str(exc))

        # Only create/populate this folder in an explicit export, and only when
        # actual NEW TOOLS were detected.
        new_tools = schema.get("new_features", {}).get("new_tools", [])
        if new_tools:
            z.writestr("NEW FEATURES/NEW_FEATURES.json", json.dumps(
                schema.get("new_features"), indent=2, ensure_ascii=False
            ))
            z.writestr("NEW FEATURES/NEW_TOOLS_FULL_SCHEMA.json", json.dumps(
                {t["name"]: t for t in new_tools if isinstance(t, dict) and t.get("name")},
                indent=2, ensure_ascii=False,
            ))

        z.writestr("SCHEMA_CHANGES/SCHEMA_COMPARISON.json", json.dumps({
            "differences": schema.get("differences", {}),
            "note": "Existing-tool schema changes are informational; NEW FEATURES means new tool names only.",
        }, indent=2, ensure_ascii=False))

        # Preserve the exact tool inventory and MCP stderr in the explicit
        # export so a red tool/runtime failure can be diagnosed from one ZIP.
        try:
            z.writestr("SCHEMA_CHANGES/LIVE_MCP_TOOLS_RAW.json", json.dumps(
                getattr(get_mt(), "_raw_tools", []), indent=2, ensure_ascii=False
            ))
        except Exception as exc:
            z.writestr("SCHEMA_CHANGES/LIVE_MCP_TOOLS_ERROR.txt", str(exc))
        try:
            z.writestr("SCHEMA_CHANGES/MCP_STDERR.txt", "\n".join(
                getattr(get_mt(), "_stderr_lines", [])[-500:]
            ))
        except Exception:
            pass

        # Strategy Tag diagnostics are always included in a MANUAL Error Report.
        # Capture both the exact MCP response and the normalized list so a
        # response-shape change cannot be hidden behind a misleading zero.
        try:
            tag_normalized, tag_raw, tag_diag = _fetch_strategy_tags_with_fallback(include_unused=True)
            z.writestr("STRATEGY TAGS/STRATEGY_TAGS_RAW.json", json.dumps(
                tag_raw, indent=2, ensure_ascii=False, default=str
            ))
            z.writestr("STRATEGY TAGS/STRATEGY_TAGS_NORMALIZED.json", json.dumps({
                "count": len(tag_normalized),
                "tags": tag_normalized,
            }, indent=2, ensure_ascii=False))
            z.writestr("STRATEGY TAGS/STRATEGY_TAGS_FETCH_DIAGNOSTIC.json", json.dumps(
                tag_diag, indent=2, ensure_ascii=False
            ))
        except Exception as exc:
            z.writestr("STRATEGY TAGS/STRATEGY_TAGS_ERROR.txt", str(exc))

        z.writestr("SCHEMA_CHANGES/CODE_TOOL_CONTRACT.json", json.dumps({
            "required_tool_groups": {k: list(v) for k, v in REQUIRED_TOOL_GROUPS.items()},
            "note": "This is the set of MCP tools the dashboard code expects/resolves.",
        }, indent=2, ensure_ascii=False))
    mem.seek(0)
    return mem


def run_schema_check():
    """Fetch complete live MCP schema, compare with baseline, and update baseline.

    IMPORTANT: this function NEVER creates an on-disk report.  It only returns
    comparison data.  A report is assembled when the user explicitly clicks
    Error Report.
    """
    _cleanup_mcp_diagnostics()
    try:
        mt = get_mt()
        tools = mt.list_tools(refresh=True)
        live = _schema_snapshot(tools)
        baseline = _load_schema_baseline()

        if baseline is None:
            saved = _save_schema_baseline(live)
            return {
                "ok": not bool(live["missing_tools"]),
                "changed": False,
                "baseline_created": True,
                "missing_tools": live["missing_tools"],
                "differences": {},
                "new_features": {"title": "NEW FEATURES", "count": 0, "new_tools": []},
                "live_schema": live,
                "baseline_schema": saved.get("contract", {}),
            }

        baseline_contract = baseline.get("contract", baseline)
        differences = _diff_schema(baseline_contract, live)

        # If this is an old partial baseline, migrate it once to the complete
        # current MCP inventory. After that, the baseline is deliberately kept
        # stable. The live snapshot changes on every check, while the baseline
        # remains the reference used to identify NEW MCP TOOLS and schema drift.
        if differences["baseline_was_partial"]:
            _save_schema_baseline(live)
            baseline_contract = live
            differences = _diff_schema(baseline_contract, live)

        new_features = _new_features_payload(live, differences)
        # Tools indicator reflects actual required-tool presence, not schema
        # drift or the presence of unrelated/new MCP tools.
        ok = not bool(live.get("missing_tools"))
        return {
            "ok": ok,
            "changed": bool(differences["changed_tools"] or differences["code_schema_changes"] or differences["removed_tools"] or differences["new_tools"]),
            "baseline_created": False,
            "missing_tools": live.get("missing_tools", []),
            "differences": differences,
            "new_features": new_features,
            "live_schema": live,
            "baseline_schema": baseline_contract,
        }
    except Exception as exc:
        return {
            "ok": False,
            "changed": True,
            "baseline_created": False,
            "error": str(exc),
            "missing_tools": [],
            "differences": {"schema_check_error": str(exc)},
            "new_features": {"title": "NEW FEATURES", "count": 0, "new_tools": []},
            "live_schema": {},
            "baseline_schema": _load_schema_baseline() or {},
        }

# ============================================================
# ROUTES
# ============================================================

@app.route("/api/tools_health")
def tools_health():
    result = run_schema_check()
    result["connection"] = bool(result.get("ok") or not result.get("error"))

    # Tools status is strictly a CODE-vs-MCP availability check.  Strategy
    # Tag data is diagnosed separately and is included in the manual Error
    # Report; an empty/malformed tag response must not turn the MCP Tools
    # indicator red when the required tool itself is present.
    return jsonify(result)


@app.route("/api/mcp_startup_check")
def mcp_startup_check():
    return jsonify(run_schema_check())


@app.route("/api/error_report", methods=["POST"])
def error_report():
    body = request.get_json(silent=True) or {}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        # User explicitly requested export: fetch a fresh schema snapshot and
        # include all schema evidence + NEW FEATURES in this ZIP.
        schema = run_schema_check()
        mem = _build_schema_error_export(schema, body)
        return send_file(
            mem,
            mimetype="application/zip",
            as_attachment=True,
            download_name=f"mtquant_error_report_{stamp}.zip",
        )
    except Exception as e:
        mem = io.BytesIO()
        with zipfile.ZipFile(mem, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("ERROR_REPORT.json", json.dumps({
                "generated_at": datetime.utcnow().isoformat()+"Z",
                "client": body,
                "server_error": str(e),
            }, indent=2, ensure_ascii=False))
        mem.seek(0)
        return send_file(mem, mimetype="application/zip", as_attachment=True,
                         download_name=f"mtquant_error_report_{stamp}.zip")




@app.route("/api/run_mtquant_report", methods=["POST"])
def run_mtquant_report():
    """Upload one backtest HTML file, run MTquant_Report_v2.py, and return result URLs."""
    upload = request.files.get("report")
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "No HTML report selected."}), 400

    original = os.path.basename(upload.filename)
    if not original.lower().endswith((".htm", ".html")):
        return jsonify({"ok": False, "error": "Please select an .htm or .html backtest report."}), 400

    run_id = uuid.uuid4().hex
    run_dir = os.path.join(REPORT_RUNS_DIR, run_id)
    os.makedirs(run_dir, exist_ok=True)
    input_path = os.path.join(run_dir, original)
    upload.save(input_path)

    report_script = os.path.join(SCRIPT_DIR, "MTquant_Report_v2.py")
    if not os.path.isfile(report_script):
        return jsonify({"ok": False, "error": "MTquant_Report_v2.py is missing from the A1-V3 folder."}), 500

    try:
        proc = subprocess.run(
            [sys.executable, report_script, input_path, "--no-open"],
            cwd=SCRIPT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "Report generation timed out after 15 minutes."}), 504
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500

    if proc.returncode != 0:
        return jsonify({
            "ok": False,
            "error": (proc.stderr or proc.stdout or "MTquant report failed").strip()[-12000:],
            "stdout": proc.stdout[-12000:],
        }), 500

    # The report chooses <input-stem>_report_MTquant_exact_DD under the input folder.
    stem = original
    while re.search(r"\.html?$", stem, re.I):
        stem = re.sub(r"\.html?$", "", stem, flags=re.I)
    out_dir = os.path.join(run_dir, f"{stem}_report_MTquant_exact_DD")
    dash = os.path.join(out_dir, "dashboard_MTquant_exact_DD.html")
    page = os.path.join(out_dir, "summary_dte.html")
    if not os.path.isfile(dash):
        return jsonify({
            "ok": False,
            "error": "Report completed but the expected dashboard HTML was not created.",
            "stdout": proc.stdout[-12000:],
        }), 500

    return jsonify({
        "ok": True,
        "run_id": run_id,
        "input": original,
        "dashboard_url": f"/report-output/{run_id}/{os.path.basename(out_dir)}/dashboard_MTquant_exact_DD.html",
        "summary_url": f"/report-output/{run_id}/{os.path.basename(out_dir)}/summary_dte.html",
        "stdout": proc.stdout[-12000:],
    })


@app.route("/report-output/<run_id>/<path:filename>")
def report_output(run_id, filename):
    """Serve generated report files only from the isolated report run directory."""
    run_dir = os.path.join(REPORT_RUNS_DIR, os.path.basename(run_id))
    if not os.path.isdir(run_dir):
        abort(404)
    full = os.path.abspath(os.path.join(run_dir, filename))
    if not full.startswith(os.path.abspath(run_dir) + os.sep) or not os.path.isfile(full):
        abort(404)
    return send_file(full)


@app.route("/api/status")
def status():
    try:
        mt = get_mt()
        return jsonify({
            "connected": True,
            "mcp_exe": MCP_EXE,
            "tools": sorted(mt.tool_names()),
        })
    except Exception as e:
        return jsonify({
            "connected": False,
            "error": str(e),
            "mcp_exe": MCP_EXE,
            "mcp_exe_exists": os.path.isfile(MCP_EXE),
        }), 500


def _extract_saved_template_ids(result):
    """
    Parse the CURRENT mtQuant list_templates response.

    New MCP contract:
      list_templates -> built-in strategies + saved portfolios
      saved entries contain {type, id, strategy_id, temporary}
      built-ins carry only {type, id}

    Therefore strategy_id is the reliable discriminator for saved portfolios.
    """
    ids = []

    def walk(value):
        if isinstance(value, list):
            for item in value:
                walk(item)
            return

        if not isinstance(value, dict):
            return

        # A list_templates entry representing a saved portfolio.
        pid = value.get("id")
        strategy_id = value.get("strategy_id")
        if isinstance(pid, str) and pid.strip() and strategy_id is not None:
            ids.append(pid.strip().upper())

        # Handle common wrapper shapes without treating arbitrary "id" fields
        # as portfolios.
        for key in ("portfolios", "saved", "templates", "items", "results", "data"):
            child = value.get(key)
            if isinstance(child, (list, dict)):
                walk(child)

    walk(result)

    # Preserve order and remove duplicates.
    return list(dict.fromkeys(ids))


def _call_portfolio_list(mt, q):
    """
    Return the AUTHORITATIVE saved-portfolio inventory from the installed
    mtQuant MCP.

    The previous version searched generic portfolio-looking tools and then
    fell back to list_portfolio_templates. The current mtQuant MCP renamed
    that authoritative tool to list_templates. That tool deliberately returns
    built-in strategies AND saved portfolios, so we filter out built-ins by
    requiring strategy_id.

    This prevents the dashboard from confusing strategy templates with the
    user's saved portfolios.
    """
    result = mt.list_saved_portfolios(q)
    ids = _extract_saved_template_ids(result)

    if ids:
        return ids

    # Return empty inventory rather than inventing IDs from unrelated MCP data.
    return []


@app.route("/api/search_portfolios")
def search_portfolios():
    q = (request.args.get("q") or "").strip()
    try:
        mt = get_mt()
        ids = _call_portfolio_list(mt, q)
        return jsonify({"ids": ids})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/source_portfolios")
def source_portfolios():
    """Saved portfolio IDs and their current Strategy Tags for source selection."""
    try:
        mt = get_mt()
        ids = _call_portfolio_list(mt, "")
        tags_by_id = {}
        if ids:
            for row in all_portfolio_rows(mt):
                pid = _casefold_get(row, "id", "portfolioId", "portfolio_id")
                if pid is None:
                    continue
                tag = _casefold_get(row, "strategy_tag", "strategyTag", "tag")
                tags_by_id[str(pid).strip().upper()] = str(tag or "").strip()
        return jsonify({"ids": ids, "tags_by_id": tags_by_id})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/mcp_tools")
def mcp_tools():
    """Small diagnostics endpoint: shows the tools exposed by the installed MCP build."""
    try:
        tools = get_mt().list_tools()
        return jsonify({"tools": [
            {"name": t.get("name"), "description": t.get("description", "")}
            for t in tools if isinstance(t, dict)
        ]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _casefold_get(mapping, *wanted):
    """Case-insensitive dict lookup for MCP response compatibility."""
    if not isinstance(mapping, dict):
        return None
    wanted_cf = {str(k).casefold() for k in wanted}
    for key, value in mapping.items():
        if str(key).casefold() in wanted_cf:
            return value
    return None


_strategy_tag_fetch_diagnostic = {
    "method": None,
    "primary_error": None,
    "primary_count": 0,
    "fallback_used": False,
    "fallback_pages": 0,
    "fallback_total": None,
    "fallback_count": 0,
}
_strategy_tag_diag_lock = threading.Lock()


def _save_strategy_tag_diag(diag):
    with _strategy_tag_diag_lock:
        _strategy_tag_fetch_diagnostic.clear()
        _strategy_tag_fetch_diagnostic.update(diag)


def _extract_portfolio_rows(result):
    """Extract list_portfolios rows from current/older MCP wrappers."""
    result = _decode_embedded_json(result)
    rows = []

    def walk(value, depth=0):
        if depth > 10:
            return
        value = _decode_embedded_json(value)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    pid = _casefold_get(item, "id", "portfolioId", "portfolio_id")
                    tag = _casefold_get(item, "strategy_tag", "strategyTag", "tag")
                    if pid is not None or tag is not None:
                        rows.append(item)
                    else:
                        walk(item, depth + 1)
                else:
                    walk(item, depth + 1)
        elif isinstance(value, dict):
            pid = _casefold_get(value, "id", "portfolioId", "portfolio_id")
            tag = _casefold_get(value, "strategy_tag", "strategyTag", "tag")
            if pid is not None or tag is not None:
                rows.append(value)
            for key in ("items", "portfolios", "results", "data", "value", "result"):
                child = _casefold_get(value, key)
                if child is not None:
                    walk(child, depth + 1)

    walk(result)
    return rows


def _fetch_strategy_tags_with_fallback(include_unused=True):
    """Fetch authoritative Strategy Tags using a fresh MCP stdio connection.

    list_strategy_tags and list_portfolios are separate resources. This function
    NEVER substitutes portfolio data for Strategy Tags. The fresh connection is
    intentional: the standalone fetcher supplied by the user successfully calls
    list_strategy_tags on a newly initialized MCP process, while the dashboard's
    previous persistent connection produced HTTP 400 for the same tool.
    """
    diag = {
        "tool": "list_strategy_tags",
        "transport": "fresh_stdio_connection",
        "includeUnused": bool(include_unused),
        "attempts": [],
        "fallback_used": False,
        "fallback_tool": None,
    }
    tag_client = None
    raw = None
    try:
        tag_client = MTQuant(MCP_EXE)
        tag_client.start()
        server = tag_client.initialize()
        diag["server"] = server
        raw = tag_client.list_strategy_tags(include_unused=include_unused)
        tags = _extract_strategy_tags(raw)
        diag["attempts"].append({"arguments": {"includeUnused": bool(include_unused)}, "status": "success", "count": len(tags)})
        diag["primary_count"] = len(tags)
        if not tags:
            raise RuntimeError("list_strategy_tags returned no usable tags")
        _save_strategy_tag_diag(diag)
        return tags, raw, diag
    except Exception as exc:
        diag["attempts"].append({
            "arguments": {"includeUnused": bool(include_unused)},
            "status": "error",
            "error": str(exc),
        })
        diag["primary_error"] = str(exc)
        if raw is None:
            raw = {"error": str(exc), "tool": "list_strategy_tags"}
        _save_strategy_tag_diag(diag)
        raise RuntimeError(
            "Strategy Tag fetch failed using MCP list_strategy_tags. "
            + str(exc)
            + ". The dashboard uses the same fresh-connection MCP transport as the standalone Strategy Tag Fetcher; list_portfolios is not used as a substitute."
        )
    finally:
        if tag_client is not None:
            try:
                tag_client.close()
            except Exception:
                pass


def _extract_strategy_tags(result):
    """Normalize list_strategy_tags responses from current/older MCP builds."""
    result = _decode_embedded_json(result)

    def walk(value, depth=0):
        if depth > 10:
            return []
        value = _decode_embedded_json(value)
        if isinstance(value, list):
            out = []
            for item in value:
                # A list item is a tag record if it has a tag-like field.
                if isinstance(item, dict):
                    raw = _casefold_get(item, "tag", "strategy_tag", "strategyTag", "tagName", "name")
                    if raw is not None and not isinstance(raw, (dict, list)):
                        out.append(item)
                        continue
                if isinstance(item, str):
                    if item.strip():
                        out.append(item)
                    continue
                found = walk(item, depth + 1)
                if found:
                    out.extend(found)
            return out
        if isinstance(value, dict):
            raw = _casefold_get(value, "tag", "strategy_tag", "strategyTag", "tagName")
            if raw is not None and not isinstance(raw, (dict, list)):
                return [value]
            for key in ("tags", "strategy_tags", "strategyTags", "items", "results", "data", "value", "result", "structuredContent", "content"):
                child = _casefold_get(value, key)
                if child is not None:
                    found = walk(child, depth + 1)
                    if found:
                        return found
        return []

    candidates = walk(result)
    out = []
    seen = set()
    for item in candidates:
        if isinstance(item, str):
            tag = item.strip()
            pc = iu = None
        elif isinstance(item, dict):
            raw = _casefold_get(item, "tag", "strategy_tag", "strategyTag", "tagName", "name")
            tag = str(raw).strip() if raw is not None else ""
            pc = _casefold_get(item, "portfolio_count", "portfolioCount")
            iu = _casefold_get(item, "in_use", "inUse")
        else:
            continue
        if not tag:
            continue
        key = tag.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append({"tag": key, "portfolio_count": pc, "in_use": iu})
    return out


@app.route("/api/strategy_tags")
def strategy_tags():
    try:
        result, raw, diag = _fetch_strategy_tags_with_fallback(include_unused=True)
        shape = {"type": type(raw).__name__}
        if isinstance(raw, dict):
            shape["keys"] = sorted(str(k) for k in raw.keys())
        elif isinstance(raw, list):
            shape["length"] = len(raw)
        return jsonify({"tags": result, "count": len(result), "response_shape": shape, "diagnostic": diag})
    except Exception as e:
        return jsonify({"error": str(e), "diagnostic": _strategy_tag_fetch_diagnostic}), 500


@app.route("/api/config_fields")
def config_fields():
    try:
        section = (request.args.get("section") or "leg").strip()
        name_contains = (request.args.get("nameContains") or "").strip() or None
        limit = int(request.args.get("limit") or 100)
        offset = int(request.args.get("offset") or 0)
        if section not in ("portfolio", "leg", "strike_selection", "sl_trail"):
            return jsonify({"error": "section must be portfolio, leg, strike_selection or sl_trail"}), 400
        result = get_mt().describe_config_fields(section, name_contains, limit, offset)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/portfolio_raw/<portfolio_id>")
def portfolio_raw(portfolio_id):
    """Diagnostic endpoint: return the exact decoded MCP get_portfolio result."""
    try:
        mt = get_mt()
        source = mt.get_portfolio(portfolio_id.upper())
        return jsonify({
            "portfolio_id": portfolio_id.upper(),
            "python_type": type(source).__name__,
            "response": source,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/portfolio/<portfolio_id>")
def portfolio(portfolio_id):
    try:
        mt = get_mt()
        source = mt.get_portfolio(portfolio_id.upper())
        legs = extract_legs(source)
        meta = extract_portfolio_meta(source)
        if not legs:
            return jsonify({
                "error": "No legs found for that portfolio id.",
                "portfolio_id": portfolio_id.upper(),
                "response_type": type(source).__name__,
                "response_keys": list(source.keys()) if isinstance(source, dict) else [],
                "hint": "The MCP returned the portfolio, but no 'legs' array was found anywhere in its response."
            }), 404
        return jsonify({
            "portfolio_id": portfolio_id.upper(),
            "leg_count": len(legs),
            # Portfolio-wide fields — used so the UI can show what "unchanged"
            # currently means, and so Apply Changes can detect no-op edits.
            "start_time": meta.get("start_time"),
            "end_time": meta.get("end_time"),
            "sqoff_time": meta.get("sqoff_time"),
            "combined_sl_type": meta.get("combined_sl_type"),
            "combined_sl_value": meta.get("combined_sl_value"),
            "combined_target_type": meta.get("combined_target_type"),
            "combined_target_value": meta.get("combined_target_value"),
            "legs_summary": [
                {
                    "leg": leg.get("leg_sno", idx + 1),
                    "instrument_type": leg.get("instrument_type"),
                    "strike_selection": leg.get("strike_selection"),
                    "sl_trail": leg.get("sl_trail"),
                    "sl_type": leg.get("sl_type"),
                    "sl_value": leg.get("sl_value"),
                    "target_type": leg.get("target_type"),
                    "target_value": leg.get("target_value"),
                    "wait_and_trade": leg.get("wait_and_trade"),
                    "on_sl": leg.get("on_sl") or [],
                    "on_target": leg.get("on_target") or [],
                    "reentry": any(
                        isinstance(a, dict) and a.get("action") == "re_entry"
                        for a in (leg.get("on_sl") or [])
                    ),
                }
                for idx, leg in enumerate(legs)
            ],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/preview", methods=["POST"])
def preview():
    cfg = request.json or {}
    try:
        variants = build_variant_list(cfg)
        return jsonify({
            "count": len(variants),
            "sample": [format_variant(v) for v in variants[:50]],
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


def run_apply_job(job_id, portfolio_ids, overrides_template):
    """Apply the SAME overrides directly, in place, one portfolio at a time in the supplied order."""
    job = _jobs[job_id]
    mt = get_mt()
    i = 0
    try:
        for portfolio_id in portfolio_ids:
            if job_should_stop(job_id):
                finish_job(job_id, "cancelled")
                return

            i += 1
            entry = {
                "copy_number": i,
                "source_id": portfolio_id,
                "requested_id": portfolio_id,
                "actual_id": portfolio_id,
                "label": "",
                "status": "updating",
            }
            job["results"].append(entry)
            job["progress"] = i

            try:
                source = mt.get_template_details(portfolio_id)
                legs = extract_legs(source)
                if not legs:
                    raise RuntimeError(f"Could not find legs for portfolio {portfolio_id}")

                overrides = build_overrides(legs, overrides_template, extract_portfolio_meta(source), portfolio_id)
                prefix = f"Loop {i}/{len(portfolio_ids)} → " if job.get("kind") == "loop_apply" else ""
                entry["label"] = prefix + format_variant(overrides_template)

                validate_strike_overrides(mt, portfolio_id, overrides)
                mt.update(portfolio_id, overrides)

                # Verify per-leg SL updates against the live portfolio.  If the
                # installed MCP accepts the request but ignores the object form
                # for normal SL values, retry once with scalar sl_value.
                if "sl_type" in overrides_template:
                    check = mt.get_template_details(portfolio_id)
                    live_legs = extract_legs(check)
                    if not _sl_matches(live_legs, overrides_template):
                        ok_sl, sl_info = apply_sl_with_verification(
                            mt, portfolio_id, overrides, overrides_template
                        )
                        if not ok_sl:
                            raise RuntimeError(
                                "Stop Loss update was acknowledged but could not be verified on the portfolio. "
                                + (f"Last MCP error: {sl_info}" if sl_info else "")
                            )
                        entry["sl_corrected"] = sl_info

                if job_should_stop(job_id):
                    entry["status"] = "cancelled"
                    finish_job(job_id, "cancelled")
                    return

                verify_strike_selection(mt, portfolio_id, overrides)
                entry["valid"], entry["validation"] = validate_after_save(mt, portfolio_id, source)
                entry["saved_unvalidated"] = entry["valid"] is None
                entry["status"] = "done"
            except Exception as e:
                entry["status"] = "error"
                entry["error"] = str(e)

        finish_job(job_id, "complete")
    except Exception as e:
        if not job_should_stop(job_id):
            job["status"] = "error"
            job["error"] = str(e)


def run_strategy_tag_job(job_id, portfolio_ids, assignments):
    """Assign one validated mtQuant strategy tag to each portfolio."""
    job = _jobs[job_id]
    mt = get_mt()
    try:
        for i, portfolio_id in enumerate(portfolio_ids, 1):
            if job_should_stop(job_id):
                finish_job(job_id, "cancelled")
                return
            tag = assignments[i - 1]["tag"]
            entry = {
                "copy_number": i,
                "source_id": portfolio_id,
                "requested_id": portfolio_id,
                "actual_id": portfolio_id,
                "label": f"Strategy Tag → {tag}",
                "old_tag": assignments[i - 1].get("old_tag"),
                "new_tag": tag,
                "status": "updating",
            }
            job["results"].append(entry)
            job["progress"] = i
            try:
                mt.update(portfolio_id, {"strategy_tag": tag})
                if job_should_stop(job_id):
                    entry["status"] = "cancelled"
                    finish_job(job_id, "cancelled")
                    return
                entry["status"] = "done"
            except Exception as e:
                entry["status"] = "error"
                entry["error"] = str(e)
        finish_job(job_id, "complete")
    except Exception as e:
        if not job_should_stop(job_id):
            job["status"] = "error"
            job["error"] = str(e)


def _portfolio_strategy_tag_rows(mt, portfolio_ids):
    """Return the exact selected portfolio IDs with their current Strategy Tags.

    We deliberately read the selected portfolios themselves rather than deriving
    ownership from the Strategy Tag resource. This keeps Strategy Tags and
    Portfolios as separate MCP resources and makes the preview authoritative for
    exactly the portfolios the user selected.
    """
    rows = []
    for pid in portfolio_ids:
        source = mt.get_portfolio(pid)
        old = _find_key_recursive(source, "strategy_tag")
        rows.append({"portfolio_id": pid, "old_tag": str(old or "").strip().upper()})
    return rows


def _unused_strategy_tags(available):
    """Normalize only tags that mtQuant reports as unused."""
    out=[]; seen=set()
    for item in available:
        tag=str(item.get("tag") or "").strip().upper()
        if not tag or tag in seen:
            continue
        count=item.get("portfolio_count")
        in_use=item.get("in_use")
        # Prefer explicit ownership metadata. A tag with count > 0 is not a safe
        # target because another portfolio may already own it.
        if in_use is True:
            continue
        if count is not None:
            try:
                if int(count) > 0:
                    continue
            except Exception:
                pass
        seen.add(tag); out.append(tag)
    return out


@app.route("/api/strategy_tag_plan", methods=["POST"])
def strategy_tag_plan():
    """Build the scrollable preview used by Change Tag.

    Every selected portfolio receives a different NEW tag. Existing/used tags are
    excluded from the target pool. If there are not enough unused tags, no plan is
    considered applicable and the exact shortage is returned to the UI.
    """
    body=request.json or {}
    portfolio_ids=[]; seen_ids=set()
    for raw in (body.get("portfolio_ids") or []):
        pid=str(raw).strip().upper()
        if pid and pid not in seen_ids:
            seen_ids.add(pid); portfolio_ids.append(pid)
    if not portfolio_ids:
        return jsonify({"error":"Select at least one portfolio."}),400
    try:
        mt=get_mt()
        rows=_portfolio_strategy_tag_rows(mt, portfolio_ids)
        available, raw, diag=_fetch_strategy_tags_with_fallback(include_unused=True)
        unused=_unused_strategy_tags(available)
        # Deterministic order makes the preview reproducible and easy to audit.
        assignments=[]
        for i,row in enumerate(rows):
            new_tag=unused[i] if i < len(unused) else None
            assignments.append({"portfolio_id":row["portfolio_id"],"old_tag":row["old_tag"],"new_tag":new_tag})
        required=len(rows); available_count=len(unused); shortage=max(0,required-available_count)
        return jsonify({
            "portfolios":rows,
            "assignments":assignments,
            "required_tags":required,
            "available_unique_unused_tags":available_count,
            "shortage":shortage,
            "available_tags":unused,
            "strategy_tag_diagnostic":diag,
        })
    except Exception as e:
        return jsonify({"error":str(e)}),500


@app.route("/api/apply_strategy_tags", methods=["POST"])
def apply_strategy_tags():
    body=request.json or {}
    portfolio_ids=[]; seen_ids=set()
    for raw in (body.get("portfolio_ids") or []):
        pid=str(raw).strip().upper()
        if pid and pid not in seen_ids:
            seen_ids.add(pid); portfolio_ids.append(pid)
    supplied=body.get("assignments") or []
    if not portfolio_ids:
        return jsonify({"error":"Select at least one portfolio."}),400
    if len(supplied)!=len(portfolio_ids):
        return jsonify({"error":"The Strategy Tag preview is incomplete. Close it, refresh, and try again."}),400

    supersede_active_job()
    try:
        mt=get_mt()
        available, _raw, diag=_fetch_strategy_tags_with_fallback(include_unused=True)
        unused=_unused_strategy_tags(available)
        unused_set=set(unused)
        assignments=[]
        seen_new=set()
        by_pid={str(x.get("portfolio_id") or "").strip().upper():x for x in supplied if isinstance(x,dict)}
        if set(by_pid)!=set(portfolio_ids) or len(by_pid)!=len(portfolio_ids):
            return jsonify({"error":"Portfolio/tag preview does not match the selected portfolios. Please reopen Change Tag and try again."}),400
        for pid in portfolio_ids:
            requested=by_pid[pid]
            tag=str(requested.get("new_tag") or "").strip().upper()
            old=str(requested.get("old_tag") or "").strip().upper()
            if not tag or tag not in unused_set:
                return jsonify({"error":f"Strategy Tag '{tag or '—'}' is no longer unused/available for {pid}. Refresh the Change Tag preview and try again.","strategy_tag_diagnostic":diag}),409
            if tag in seen_new:
                return jsonify({"error":"Safety check failed: two portfolios were assigned the same Strategy Tag."}),400
            if tag==old:
                return jsonify({"error":f"{pid} must receive a different Strategy Tag from its current tag '{old}'."}),400
            # Re-read the live portfolio immediately before starting the job so a
            # stale preview cannot silently overwrite a changed portfolio.
            live=mt.get_portfolio(pid)
            live_old=str(_find_key_recursive(live,"strategy_tag") or "").strip().upper()
            if live_old!=old:
                return jsonify({"error":f"{pid} changed since the preview was built (current tag: '{live_old or '—'}'). Refresh Change Tag and try again."}),409
            seen_new.add(tag)
            assignments.append({"portfolio_id":pid,"tag":tag,"old_tag":old})

        job_id=uuid.uuid4().hex
        start_job(job_id,{"status":"running","cancel":False,"progress":0,"total":len(portfolio_ids),"results":[],"kind":"strategy_tag"})
        thread=threading.Thread(target=run_strategy_tag_job,args=(job_id,portfolio_ids,assignments),daemon=True)
        thread.start()
        return jsonify({"job_id":job_id,"total":len(portfolio_ids),"assignments":assignments})
    except Exception as e:
        return jsonify({"error":str(e)}),500


@app.route("/api/apply_same_strategy_tag", methods=["POST"])
def apply_same_strategy_tag():
    body = request.json or {}
    portfolio_ids=[]; seen_ids=set()
    for raw in (body.get("portfolio_ids") or []):
        pid=str(raw).strip().upper()
        if pid and pid not in seen_ids:
            seen_ids.add(pid); portfolio_ids.append(pid)
    if not portfolio_ids:
        return jsonify({"error":"Select at least one portfolio."}),400

    requested=str(body.get("tag") or "").strip()
    if not requested:
        return jsonify({"error":"Enter or choose a Strategy Tag."}),400
    mode=str(body.get("mode") or "existing").strip().lower()
    allow_existing=bool(body.get("allow_existing", False))

    supersede_active_job()
    try:
        mt=get_mt()
        available, _raw, diag=_fetch_strategy_tags_with_fallback(include_unused=True)
        existing={str(x.get("tag") or "").strip().upper():str(x.get("tag") or "").strip().upper() for x in available if str(x.get("tag") or "").strip()}
        key=requested.upper()

        if mode == "new":
            if key in existing and not allow_existing:
                return jsonify({"error":f"Strategy Tag '{existing[key]}' already exists.","exists":True,"tag":existing[key]}),409
            created_result=mt.create_strategy_tag(requested)
            normalized=str(_find_key_recursive(created_result,"tag") or requested).strip().upper()
            created=_find_key_recursive(created_result,"created")
            if created is False and not allow_existing:
                return jsonify({"error":f"Strategy Tag '{normalized}' already exists.","exists":True,"tag":normalized}),409
            tag=normalized
        else:
            if key not in existing:
                return jsonify({"error":f"Strategy Tag '{requested}' is not in the current Strategy Tag list. Refresh and choose an existing tag or add it as new.","strategy_tag_diagnostic":diag}),409
            tag=existing[key]

        rows=_portfolio_strategy_tag_rows(mt, portfolio_ids)
        assignments=[{"portfolio_id":row["portfolio_id"],"tag":tag,"old_tag":row["old_tag"]} for row in rows]
        job_id=uuid.uuid4().hex
        start_job(job_id,{"status":"running","cancel":False,"progress":0,"total":len(portfolio_ids),"results":[],"kind":"strategy_tag"})
        thread=threading.Thread(target=run_strategy_tag_job,args=(job_id,portfolio_ids,assignments),daemon=True)
        thread.start()
        return jsonify({"job_id":job_id,"total":len(portfolio_ids),"tag":tag,"assignments":assignments})
    except Exception as e:
        return jsonify({"error":str(e)}),500


@app.route("/api/loop_create", methods=["POST"])
def loop_create():
    """Loop through selected portfolios and CREATE variants from each original source."""
    body = request.json or {}
    portfolio_ids = [s.strip().upper() for s in (body.get("portfolio_ids") or []) if s and s.strip()]
    cfg = body.get("config") or {}

    if not portfolio_ids:
        return jsonify({"error": "Select at least one portfolio in Load All & Select mode."}), 400

    blocked = require_strike_confirmation(portfolio_ids, cfg)
    if blocked is not None:
        return blocked

    supersede_active_job()

    try:
        variants = build_variant_list(cfg)
        if not variants:
            return jsonify({"error": "No parameter combinations generated. Enable at least one dimension."}), 400

        change_tags = bool(body.get("change_tags", False))
        loop_tags = []
        if change_tags:
            # One fresh tag is required per parameter combination, not per portfolio.
            available, tag_fetch_raw, tag_fetch_diag = _fetch_strategy_tags_with_fallback(include_unused=True)
            originals = set()
            for pid in portfolio_ids:
                try:
                    originals.add(str(_find_key_recursive(get_mt().get_portfolio(pid), "strategy_tag") or "").strip().upper())
                except Exception:
                    pass
            usable = []
            seen = set()
            for item in available:
                tag = str(item.get("tag") or "").strip()
                key = tag.upper()
                if not tag or key in originals or key in seen:
                    continue
                seen.add(key); usable.append(tag)
            needed = len(variants)
            if len(usable) < needed:
                shape = type(tag_fetch_raw).__name__
                if isinstance(tag_fetch_raw, dict):
                    shape += " keys=" + ",".join(str(k) for k in list(tag_fetch_raw.keys())[:20])
                return jsonify({
                    "error": f"Change Tags needs {needed} different new Strategy Tags, but only {len(usable)} are available after excluding the original tags. Please refresh Strategy Tags and try again.",
                    "strategy_tag_diagnostic": {
                        "requested": needed,
                        "normalized_tag_count": len(available),
                        "excluded_original_count": len(originals),
                        "usable_new_tag_count": len(usable),
                        "raw_response_shape": shape,
                        "fetch_diagnostic": tag_fetch_diag,
                    },
                }), 400
            loop_tags = usable[:needed]

        total = len(portfolio_ids) * len(variants)
        job_id = str(uuid.uuid4())
        start_job(job_id, {
            "status": "running",
            "progress": 0,
            "total": total,
            "results": [],
            "cancel": False,
            "portfolio_ids": portfolio_ids,
            "source_count": len(portfolio_ids),
            "variants_per_source": len(variants),
            "kind": "create",
            "mode": "loop_create",
            "change_tags": change_tags,
            "loop_count": len(variants),
            "loop_tags": loop_tags,
        })

        thread = threading.Thread(
            target=run_loop_create_job,
            args=(job_id, portfolio_ids, variants, change_tags, loop_tags),
            daemon=True,
        )
        thread.start()
        return jsonify({
            "job_id": job_id,
            "total": total,
            "source_count": len(portfolio_ids),
            "variants_per_source": len(variants),
            "loop_count": len(variants),
            "change_tags": change_tags,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/apply_changes", methods=["POST"])
def apply_changes():
    body = request.json or {}
    portfolio_ids = [s.strip().upper() for s in (body.get("portfolio_ids") or []) if s and s.strip()]
    cfg = body.get("config") or {}
    loop_mode = bool(body.get("loop", False))

    if not portfolio_ids:
        return jsonify({"error": "Select at least one portfolio to apply changes to."}), 400

    blocked = require_strike_confirmation(portfolio_ids, cfg)
    if blocked is not None:
        return blocked

    supersede_active_job()

    try:
        variants = build_variant_list(cfg)
        if not variants:
            return jsonify({"error": "No parameters enabled. Enable at least one dimension."}), 400
        if len(variants) > 1:
            return jsonify({
                "error": (
                    f"Apply Changes edits the selected portfolios in place, so it needs exactly one value "
                    f"per parameter — currently your settings generate {len(variants)} combinations. "
                    f"Switch every enabled parameter to 'Same', or use Create Copy instead if you want a "
                    f"range of new portfolios."
                )
            }), 400

        overrides_template = variants[0]

        # When editing several portfolios at once, make sure this update would
        # actually change at least one of them — silently no-op'ing a bulk
        # apply is worse than telling the user up front.
        if len(portfolio_ids) > 1:
            mt = get_mt()
            all_noop = True
            for pid in portfolio_ids:
                try:
                    source = mt.get_portfolio(pid)
                    legs = extract_legs(source)
                    meta = extract_portfolio_meta(source)
                    overrides = build_overrides(legs, overrides_template, extract_portfolio_meta(source), pid)
                    if not overrides_is_noop(legs, meta, overrides):
                        all_noop = False
                        break
                except Exception:
                    all_noop = False  # can't verify this one -> don't block the batch
                    break
            if all_noop:
                return jsonify({
                    "error": (
                        "Every selected parameter already matches the current value on all "
                        f"{len(portfolio_ids)} selected portfolios, so Apply Changes would not change "
                        "anything. Change at least one parameter's value before applying."
                    )
                }), 400

        job_id = str(uuid.uuid4())
        start_job(job_id, {
            "status": "running",
            "progress": 0,
            "total": len(portfolio_ids),
            "results": [],
            "cancel": False,
            "portfolio_ids": portfolio_ids,
            "kind": "loop_apply" if loop_mode else "apply_changes",
        })

        thread = threading.Thread(target=run_apply_job, args=(job_id, portfolio_ids, variants[0]), daemon=True)
        thread.start()

        return jsonify({"job_id": job_id, "total": len(portfolio_ids)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/create", methods=["POST"])
def create():
    body = request.json or {}
    source_ids = body.get("source_ids")
    if not source_ids:
        single = (body.get("source_id") or "").strip().upper()
        source_ids = [single] if single else []
    source_ids = [s.strip().upper() for s in source_ids if s and s.strip()]
    cfg = body.get("config") or {}

    if not source_ids:
        return jsonify({"error": "At least one source_id is required"}), 400
    if len(source_ids) > 1:
        return jsonify({"error": "Please select only one portfolio to make copy. Select multiple only for Apply Changes."}), 400

    blocked = require_strike_confirmation(source_ids, cfg)
    if blocked is not None:
        return blocked

    supersede_active_job()

    try:
        variants = build_variant_list(cfg)
        if not variants:
            return jsonify({"error": "No parameter combinations generated. Enable at least one dimension."}), 400

        total = len(variants) * len(source_ids)
        job_id = str(uuid.uuid4())
        start_job(job_id, {
            "status": "running",
            "progress": 0,
            "total": total,
            "results": [],
            "cancel": False,
            "source_ids": source_ids,
            "kind": "create",
        })

        try:
            mt = get_mt()
            legs_by_source = {}
            for source_id in source_ids:
                if job_should_stop(job_id):
                    finish_job(job_id, "cancelled")
                    return jsonify({"job_id": job_id, "total": total})
                source = mt.get_template_details(source_id)
                legs = extract_legs(source)
                if not legs:
                    finish_job(job_id, "error")
                    _jobs[job_id]["error"] = f"Could not find legs for portfolio {source_id}"
                    return jsonify({"error": f"Could not find legs for portfolio {source_id}"}), 404
                legs_by_source[source_id] = legs

            if job_should_stop(job_id):
                finish_job(job_id, "cancelled")
                return jsonify({"job_id": job_id, "total": total})

            thread = threading.Thread(target=run_job, args=(job_id, source_ids, variants, legs_by_source), daemon=True)
            thread.start()
            return jsonify({"job_id": job_id, "total": total})
        except Exception as e:
            _jobs[job_id]["status"] = "error"
            _jobs[job_id]["error"] = str(e)
            return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/job/<job_id>")
def job_status(job_id):
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "unknown job_id"}), 404
    return jsonify(job)


@app.route("/api/job/<job_id>/cancel", methods=["POST"])
def job_cancel(job_id):
    global _active_mutation_job
    job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "unknown job_id"}), 404
    with _jobs_lock:
        job["cancel"] = True
        if job.get("status") == "running":
            job["status"] = "cancelled"
        kind = job.get("kind", "default")
        if _active_jobs.get(kind) == job_id:
            _active_jobs.pop(kind, None)
        if _active_mutation_job == job_id:
            _active_mutation_job = None
    # Do not leave a blocked mtQuant call running after Cancel.
    try:
        mt = _mt
        if mt:
            mt._force_close_process()
    except Exception:
        pass
    return jsonify({"ok": True})



# Combined trail uses the existing leg-trail combination generator, in rupees.
def combined_trail_variants(cfg):
    cfg = dict(cfg)
    cfg['is_percent'] = False
    cfg['leg_numbers'] = None
    if cfg.get('mode', 'same') == 'same':
        for key in ('trail_every', 'trail_by'):
            item = cfg.get(key, {})
            if item.get('is_percent', False):
                raise ValueError('Combined SL Trail accepts whole rupees only.')
    else:
        for key in ('profit_start', 'profit_end', 'profit_step', 'trail_step'):
            v = cfg.get(key)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v != int(v) or v <= 0:
                raise ValueError('Combined SL Trail ranges must use positive whole rupees.')
    values = [v['sl_trail'] for v in trail_leg_variants(cfg)]
    for block in values:
        for item in block.values():
            if item['is_percent'] or item['value'] != int(item['value']):
                raise ValueError('Combined SL Trail accepts whole rupees only.')
            item['value'] = int(item['value'])
    return values

def all_portfolio_rows(mt):
    rows = []; offset = 0
    while True:
        result = mt.list_portfolios(fields=['id', 'strategy_tag'], limit=2000, offset=offset,
                                    include_disabled=True, include_temporary=True)
        page = _extract_portfolio_rows(result)
        rows.extend(page)
        count = _find_key_recursive(result, 'returned')
        count = len(page) if count is None else int(count)
        total = _find_key_recursive(result, 'total')
        offset += count
        if count == 0 or (total is not None and offset >= int(total)) or (total is None and count < 2000):
            break
    return rows

def missing_tag_plan(mt):
    rows = all_portfolio_rows(mt)
    # Use only the authoritative tag list; an empty list is valid here.
    existing = {str(x['tag']).strip().upper() for x in _extract_strategy_tags(mt.list_strategy_tags(True))}
    used = {str(_casefold_get(x, 'strategy_tag', 'strategyTag') or '').strip().upper() for x in rows}
    used.discard('')
    return {'portfolios': len(rows), 'missing': sorted(used-existing), 'existing': sorted(used & existing)}

@app.route('/api/missing_tags', methods=['POST'])
def missing_tags():
    try:
        mt=get_mt(); plan=missing_tag_plan(mt)
        plan['created']=[]; plan['failed']=[]
        if (request.json or {}).get('create') is True:
            for tag in plan['missing']:
                try:
                    result=mt.create_strategy_tag(tag)
                    if _find_key_recursive(result, 'created') is False:
                        plan['existing'].append(tag)
                    else:
                        plan['created'].append(tag)
                except Exception as exc:
                    plan['failed'].append({'tag':tag, 'error':str(exc)})
        return jsonify(plan)
    except Exception as exc:
        return jsonify({'error':str(exc)}),400

def symbol_rows(result):
    return [x for x in _walk_values(result) if isinstance(x,dict) and
            all(k in x for k in ('exchange_symbol','exchange','lot_size'))]

@app.route('/api/clone_symbols')
def clone_symbols():
    try:
        mt=get_mt()
        rows=symbol_rows(mt.call(mt.resolve_tool('list_symbols'), {}))
        if not rows: raise ValueError('MCP returned no symbol details.')
        return jsonify({'symbols':rows})
    except Exception as exc:
        return jsonify({'error':str(exc)}),400

def clone_overrides(meta, destination, source_symbol, operation='none', factor=1):
    if operation not in ('none','multiply','divide'):
        raise ValueError('Choose Multiply or Divide.')
    if isinstance(factor,bool) or not isinstance(factor,(int,float)) or not math.isfinite(factor) or factor <= 0:
        raise ValueError('Factor must be a positive number.')
    if str(meta.get('exchange_symbol','')).upper() == destination['exchange_symbol'].upper():
        raise ValueError('Choose a different destination underlying.')
    overrides={'exchange_symbol':destination['exchange_symbol'], 'exchange':destination['exchange']}
    legs=[]
    for original in meta.get('legs',[]):
        leg=dict(original)
        quantity=leg.pop('quantity',None)
        lots=leg.get('lots')
        if lots is None:
            size=int(source_symbol['lot_size'])
            if not quantity or quantity % size:
                raise ValueError('Cannot determine an exact source lot count.')
            lots=quantity//size
        if isinstance(lots,bool) or int(lots)!=lots or lots <= 0:
            raise ValueError('Invalid source lot count.')
        leg['lots']=int(lots)
        legs.append(leg)
    if not legs: raise ValueError('Source portfolio has no legs.')
    overrides['legs']=legs
    if operation != 'none':
        def scale(item, whole=False):
            if not isinstance(item,dict) or not isinstance(item.get('value'),(int,float)):
                raise ValueError('Cannot scale this combined value format.')
            out=dict(item)
            value=item['value']*factor if operation=='multiply' else item['value']/factor
            if not math.isfinite(value): raise ValueError('Scaled value is too large.')
            if whole and (value <= 0 or abs(value-round(value)) > 1e-8):
                raise ValueError('Scaled Combined SL Trail must be positive whole rupees. Adjust the factor.')
            out['value']=int(round(value)) if whole else round(value,10)
            return out
        for kind in ('sl','target'):
            key=f'combined_{kind}_value'; typ=f'combined_{kind}_type'
            if meta.get(typ) not in (None,'none') and meta.get(key) is not None:
                overrides[typ]=meta[typ]; overrides[key]=scale(meta[key])
        if meta.get('combined_sl_trail'):
            overrides['combined_sl_trail']={k:scale(meta['combined_sl_trail'][k],True) for k in ('trail_every','trail_by')}
    return overrides

_clone_plans={}

@app.route('/api/clone_plan', methods=['POST'])
def clone_plan():
    try:
        body=request.json or {}; mt=get_mt()
        ids=list(dict.fromkeys(str(x).strip().upper() for x in body.get('portfolio_ids',[]) if str(x).strip()))
        if not ids or len(ids)>200: raise ValueError('Select between 1 and 200 portfolios.')
        symbols={x['exchange_symbol'].upper():x for x in symbol_rows(mt.call(mt.resolve_tool('list_symbols'),{}))}
        destination=symbols.get(str(body.get('destination','')).upper())
        if not destination: raise ValueError('Choose a valid destination underlying.')
        suffix=str(body.get('suffix','')).strip().upper()
        if not suffix: raise ValueError('Enter a suffix for the new portfolio names.')
        existing={str(_casefold_get(x,'id','portfolio_id')).upper() for x in all_portfolio_rows(mt)}
        items=[]; sources={}; token=uuid.uuid4().hex
        for pid in ids:
            meta=extract_portfolio_meta(mt.get_portfolio(pid)); sources[pid]=meta
            source_symbol=symbols.get(str(meta.get('exchange_symbol','')).upper())
            if not source_symbol: raise ValueError(f'Cannot identify source symbol for {pid}.')
            overrides=clone_overrides(meta,destination,source_symbol,body.get('operation','none'),body.get('factor',1))
            new_id=f'{pid}_{suffix}'
            if new_id in existing: raise ValueError(f'{new_id} already exists. Choose another suffix.')
            check=mt.validate(pid,overrides)
            if not check.get('valid',False): raise ValueError(f'{pid}: destination validation failed: {check}')
            items.append({'template_source':pid,'new_portfolio_id':new_id,'idempotency_key':f'{token}:{pid}','overrides':overrides})
        now=time.time()
        for key in list(_clone_plans):
            if now-_clone_plans[key]['time']>3600: del _clone_plans[key]
        _clone_plans[token]={'time':now,'items':items,'sources':sources,'lot_size':int(destination['lot_size'])}
        return jsonify({'token':token,'items':items,'destination':destination})
    except Exception as exc:
        return jsonify({'error':str(exc)}),400

def run_clone_job(job_id, plan):
    job=_jobs[job_id]; mt=get_mt()
    try:
        # Do not create from a source changed since the reviewed preview.
        for pid,meta in plan['sources'].items():
            if extract_portfolio_meta(mt.get_portfolio(pid)) != meta:
                raise ValueError(f'{pid} changed. Rebuild the Clone preview.')
        for start in range(0,len(plan['items']),20):
            if job_should_stop(job_id): return
            chunk=plan['items'][start:start+20]
            result=mt.call(mt.resolve_tool('create_portfolios_bulk'),{'itemsJson':chunk,'returnFields':['exchange_symbol','exchange','legs','combined_sl_value','combined_target_value','combined_sl_trail']})
            rows=_find_key_recursive(result,'items')
            if not isinstance(rows,list) or len(rows)!=len(chunk):
                raise RuntimeError('Clone response incomplete. Check MTQuant before retrying.')
            for wanted,row in zip(chunk,rows):
                status=row.get('status'); actual=row.get('portfolio_id')
                entry={'copy_number':len(job['results'])+1,'source_id':wanted['template_source'],
                       'requested_id':wanted['new_portfolio_id'],'actual_id':actual,
                       'label':'Clone → '+wanted['overrides']['exchange_symbol'],'status':'error','error':str(row)}
                if status in ('created','reused') and actual:
                    saved=extract_portfolio_meta(mt.get_portfolio(actual))
                    expected=wanted['overrides']
                    if all(saved.get(k)==v for k,v in expected.items() if k!='legs'):
                        legs=saved.get('legs',[])
                        if len(legs)==len(expected['legs']) and all(
                            all(got.get(k)==v for k,v in want.items() if k not in ('quantity','lots','leg_sno')) and
                            (got.get('lots')==want['lots'] or got.get('quantity')==want['lots']*plan['lot_size'])
                            for got,want in zip(legs,expected['legs'])):
                            entry.update(status='done',valid=True); entry.pop('error',None)
                job['results'].append(entry); job['progress']=len(job['results'])
        finish_job(job_id,'complete')
    except Exception as exc:
        job['status']='error'; job['error']=str(exc)

@app.route('/api/clone_create', methods=['POST'])
def clone_create():
    token=(request.json or {}).get('token'); plan=_clone_plans.get(token)
    if not plan or time.time()-plan['time']>3600:
        return jsonify({'error':'Clone preview expired. Preview again.'}),400
    if plan.get('job_id'): return jsonify({'job_id':plan['job_id'],'total':len(plan['items'])})
    supersede_active_job(); job_id=uuid.uuid4().hex
    plan['job_id']=job_id
    start_job(job_id,{'status':'running','cancel':False,'progress':0,'total':len(plan['items']),'results':[],'kind':'clone'})
    threading.Thread(target=run_clone_job,args=(job_id,plan),daemon=True).start()
    return jsonify({'job_id':job_id,'total':len(plan['items'])})


if __name__ == "__main__":
    print("mtQuant Dashboard backend starting on http://127.0.0.1:8765")
    print("Open dashboard.html in your browser to use it.")
    app.run(host="127.0.0.1", port=8765, debug=False, threaded=True, use_reloader=False)
