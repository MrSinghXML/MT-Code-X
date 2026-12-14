"""Serve a generated MTQuant report dashboard and persist its T/NT overrides.

The launcher binds this helper to loopback only. The dashboard is served from
the selected report output directory; manual tag classifications are saved in a
single JSON file beside the report generator so they survive report rebuilds,
browser restarts, and changing reports.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import threading
import re
from io import BytesIO, StringIO
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import basket_index_store as basket_store


def clean_types(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object of tag classifications")
    if len(value) > 10000:
        raise ValueError("Too many tag classifications")
    cleaned: dict[str, str] = {}
    for raw_tag, raw_type in value.items():
        tag = str(raw_tag).strip().lower()
        kind = str(raw_type).strip().lower()
        if tag and kind in {"trend", "nontrend"}:
            cleaned[tag] = kind
    return cleaned


def clean_settings(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected tag settings object")
    types = {}
    counts = {}
    for tag, kind in value.get("types", {}).items():
        key = str(tag).strip().lower()
        label = str(kind).strip().upper()
        if key and label in {"T", "NT", "NA"}:
            types[key] = label
    for tag, raw_count in value.get("portfolioCounts", {}).items():
        key = str(tag).strip().lower()
        if isinstance(raw_count, int) and not isinstance(raw_count, bool) and 0 <= raw_count <= 100000 and key:
            counts[key] = raw_count
    if len(types) > 10000 or len(counts) > 10000:
        raise ValueError("Too many tag settings")
    numeric = {}
    for field in ("lastReturn", "lastDd", "originalDd"):
        numeric[field] = {}
        for tag, raw in value.get(field, {}).items():
            key = str(tag).strip().lower()
            try:
                number = float(raw)
            except (TypeError, ValueError):
                continue
            if key and number == number and abs(number) < 1e15 and (field == "lastReturn" or number >= 0):
                numeric[field][key] = round(number, 2)
    return {"types": types, "portfolioCounts": counts, **numeric}


CSV_FIELDS = ("Tag", "Trend", "Legs", "Last Return", "Last DD", "Original DD")


def read_settings(path: Path) -> dict:
    if not path.exists():
        legacy = path.with_suffix(".json")
        if legacy.exists():
            return clean_settings(json.loads(legacy.read_text(encoding="utf-8")))
        return clean_settings({})
    data = {"types": {}, "portfolioCounts": {}, "lastReturn": {}, "lastDd": {}, "originalDd": {}}
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            tag = (row.get("Tag") or "").strip().lower()
            if not tag:
                continue
            if row.get("Trend"):
                data["types"][tag] = row["Trend"]
            if row.get("Legs") not in (None, ""):
                try:
                    data["portfolioCounts"][tag] = int(row["Legs"])
                except ValueError:
                    pass
            for column, field in (("Last Return", "lastReturn"), ("Last DD", "lastDd"), ("Original DD", "originalDd")):
                if row.get(column) not in (None, ""):
                    data[field][tag] = row[column]
    return clean_settings(data)


def write_settings(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = sorted(set().union(*(set(values) for values in data.values())))
    buffer = StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    for tag in tags:
        writer.writerow({"Tag": tag, "Trend": data["types"].get(tag, ""),
                         "Legs": data["portfolioCounts"].get(tag, ""),
                         "Last Return": data["lastReturn"].get(tag, ""),
                         "Last DD": data["lastDd"].get(tag, ""),
                         "Original DD": data["originalDd"].get(tag, "")})
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(buffer.getvalue(), encoding="utf-8")
    os.replace(temp, path)


def handler_for(root: Path, store: Path, settings_store: Path | None = None):
    settings_store = settings_store or store.with_name("tag_settings.csv")
    settings_lock = threading.Lock()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def _json(self, status: int, payload: object) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            compressed = len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower()
            if compressed:
                body = gzip.compress(body, mtime=0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self, limit: int = 220_000_000) -> object:
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > 100_000_000:
                raise ValueError("Invalid request size")
            body = self.rfile.read(size)
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
                    body = stream.read(limit + 1)
            if len(body) > limit:
                raise ValueError("Expanded request exceeds the local import limit")
            return json.loads(body.decode("utf-8"))

        def do_GET(self):
            if urlsplit(self.path).path == "/api/basket-indexes":
                self._json(200, basket_store.navigation())
                return
            match = re.fullmatch(r"/api/basket-live/([^/]+)", urlsplit(self.path).path)
            if match:
                try:
                    from urllib.parse import unquote
                    self._json(200, basket_store.live_rows(unquote(match[1])))
                except (ValueError, OSError, KeyError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            match = re.fullmatch(r"/api/basket-days/([^/]+)", urlsplit(self.path).path)
            if match:
                try:
                    self._json(200, basket_store.read_days(__import__('urllib.parse', fromlist=['unquote']).unquote(match[1])))
                except (ValueError, OSError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            match = re.fullmatch(r"/api/basket-snapshot/([^/]+)/([0-9]{4}-[0-9]{2}-[0-9]{2})", urlsplit(self.path).path)
            if match:
                try:
                    from urllib.parse import unquote
                    self._json(200, basket_store.read_snapshot(unquote(match[1]), match[2]))
                except FileNotFoundError as exc:
                    self._json(404, {"error": str(exc)})
                except (ValueError, OSError, json.JSONDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                return
            if urlsplit(self.path).path == "/api/tag-settings":
                try:
                    self._json(200, read_settings(settings_store))
                except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
                    self._json(500, {"error": "Could not read saved tag settings"})
                return
            if urlsplit(self.path).path == "/api/tag-types":
                try:
                    saved = json.loads(store.read_text(encoding="utf-8"))
                    self._json(200, clean_types(saved))
                except FileNotFoundError:
                    self._json(200, {})
                except (OSError, ValueError, json.JSONDecodeError):
                    self._json(500, {"error": "Could not read saved Trend/Non-trend assignments"})
                return
            return super().do_GET()

        def do_POST(self):
            path = urlsplit(self.path).path
            if path not in {"/api/basket-import", "/api/basket-tag", "/api/basket-snapshot"}:
                self._json(404, {"error": "Not found"})
                return
            try:
                payload = self._read_json_body()
                if path == "/api/basket-import":
                    result = basket_store.import_days(payload["index"], payload["days"], payload.get("source", "Imported HTM"))
                elif path == "/api/basket-snapshot":
                    result = basket_store.save_snapshot(
                        payload["index"], payload.get("date", ""),
                        days=payload.get("days"), source=payload.get("source", ""),
                        state=payload.get("state"),
                    )
                else:
                    basket_store.add_tag(payload["index"], payload["date"], payload["tag"], payload["portfolios"], payload.get("source", "V2 report"))
                    result = {"saved": True}
                self._json(200, result)
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

        def do_DELETE(self):
            parsed = urlsplit(self.path)
            if parsed.path not in {"/api/basket-date", "/api/basket-snapshot"}:
                self._json(404, {"error": "Not found"})
                return
            try:
                from urllib.parse import parse_qs
                query = parse_qs(urlsplit(self.path).query)
                if parsed.path == "/api/basket-snapshot":
                    basket_store.remove_snapshot(query["index"][0], query["date"][0])
                else:
                    basket_store.remove_day(query["index"][0], query["date"][0])
                self._json(200, {"removed": True})
            except (OSError, ValueError, KeyError, IndexError) as exc:
                self._json(400, {"error": str(exc)})

        def do_PATCH(self):
            if urlsplit(self.path).path != "/api/tag-settings":
                self._json(404, {"error": "Not found"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > 100000:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(size).decode("utf-8"))
                changes = clean_settings(payload)
                # Older open dashboards may replay browser-cached counts alongside
                # type synchronization. Only an explicit count edit may save counts.
                if "types" in payload:
                    changes["portfolioCounts"] = {}
                with settings_lock:
                    current = read_settings(settings_store)
                    for field in ("types", "portfolioCounts"):
                        current[field].update(changes[field])
                    if "reportStats" in payload:
                        stats = clean_settings(payload["reportStats"])
                        for tag, value in stats["lastReturn"].items():
                            current["lastReturn"][tag] = value
                        for tag, value in stats["lastDd"].items():
                            current["lastDd"][tag] = value
                            current["originalDd"][tag] = max(value, current["originalDd"].get(tag, value))
                    current["originalDd"].update(changes["originalDd"])
                    write_settings(settings_store, current)
                self._json(200, current)
            except (OSError, UnicodeError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

        def do_PUT(self):
            if urlsplit(self.path).path != "/api/tag-types":
                self._json(404, {"error": "Not found"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if size <= 0 or size > 1_000_000:
                    raise ValueError("Invalid request size")
                saved = clean_types(json.loads(self.rfile.read(size).decode("utf-8")))
                store.parent.mkdir(parents=True, exist_ok=True)
                temp = store.with_suffix(store.suffix + ".tmp")
                temp.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(temp, store)
                self._json(200, {"saved": True, "count": len(saved)})
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

        def log_message(self, fmt, *args):
            # Keep the hidden report helper quiet; the UI displays save status.
            return

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--store", required=True, type=Path)
    parser.add_argument("--settings-store", type=Path)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if not root.is_dir():
        raise SystemExit("Dashboard root must be a directory")
    store = args.store.resolve()
    settings_store = args.settings_store.resolve() if args.settings_store else store.with_name("tag_settings.csv")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(root, store, settings_store))
    server.daemon_threads = True
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
