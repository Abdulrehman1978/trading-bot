import json
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .ledger import ledgerIdentity
from .market import MAX_INT, PROBE_LAMPORTS
from .paper_controls import PaperControls
from .training import MAX_CSV_BYTES, Training

RECENT_EVENTS = 240
ASSETS = Path(__file__).with_name("dashboard_ui")
ROUTES = {
    "/": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "text/javascript"),
}


def atomicUnits(value):
    if type(value) is not int or not 0 <= value <= MAX_INT:
        raise ValueError("invalid ledger amount")
    return str(value)


def timestamp(value):
    if type(value) is not int or not 0 <= value <= 8_640_000_000_000_000:
        raise ValueError("invalid ledger timestamp")
    return value


def dashboardEvent(encoded, mode):
    event = json.loads(encoded)
    if event["mode"] != mode or event["status"] not in ("hold", "simulated_fill", "rejected"):
        raise ValueError("unexpected ledger event")
    evaluatedMs = timestamp(event["evaluatedMs"])
    state = event["state"]
    intent = event["intent"]
    fill = event["fill"]
    mark = event["mark"] if event["usableMark"] else None
    observedMs = timestamp(mark["observedMs"]) if mark else None
    return {
        "tickMs": timestamp(event["tickMs"]),
        "evaluatedMs": evaluatedMs,
        "status": event["status"],
        "reason": event["reason"],
        "side": intent["side"] if intent else None,
        "cashUsdc": atomicUnits(state["cashUsdc"]),
        "solLamports": atomicUnits(state["solLamports"]),
        "equityUsdc": atomicUnits(state["equityUsdc"]),
        "turnoverUsdc": atomicUnits(state["turnoverUsdc"]),
        "dailyLossUsdc": atomicUnits(max(0, state["openingEquityUsdc"] - state["equityUsdc"])),
        "markUsdc": str(int(atomicUnits(mark["outAmount"])) * 1_000_000_000 // PROBE_LAMPORTS)
        if mark else None,
        "markAgeMs": evaluatedMs - observedMs if observedMs is not None else None,
        "fill": {
            "inputUnits": atomicUnits(fill["inputUnits"]),
            "outputUnits": atomicUnits(fill["outputUnits"]),
            "feeUsdc": atomicUnits(fill["feeAllowanceUsdc"]),
        } if fill else None,
    }


def readDashboard(dbPath):
    if not dbPath.exists():
        return {"mode": None, "events": [], "truncated": False, "paused": False}
    uri = dbPath.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("BEGIN")
        mode = ledgerIdentity(db).partition(":")[0]
        if mode not in ("paper", "replay"):
            raise ValueError("expected a paper or replay ledger")
        rows = db.execute("SELECT event FROM decisions ORDER BY tickMs DESC LIMIT ?",
                          (RECENT_EVENTS + 1,)).fetchall()
    return {
        "mode": mode,
        "events": [dashboardEvent(row[0], mode) for row in reversed(rows[:RECENT_EVENTS])],
        "truncated": len(rows) > RECENT_EVENTS,
        "paused": mode == "paper" and (dbPath.parent / "PAUSE").exists(),
    }


def serveDashboard(dbPath, port, configPath, examplePath, runPaper):
    controls = PaperControls(dbPath, configPath, examplePath, runPaper)
    training = Training(examplePath.parent / "models")
    hosts = (f"127.0.0.1:{port}", f"localhost:{port}")

    class DashboardHandler(BaseHTTPRequestHandler):
        def respond(self, status, contentType, data):
            self.send_response(status)
            self.send_header("Content-Type", contentType + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def sendJson(self, status, payload):
            self.respond(status, "application/json", json.dumps(payload).encode())

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                self.respond(400, "text/plain", b"Use the local dashboard address.")
                return
            if self.path == "/api/dashboard":
                try:
                    with controls.lock:
                        snapshot = readDashboard(controls.dbPath)
                        snapshot["control"] = controls.status(snapshot["mode"])
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                    self.respond(503, "application/json", b'{"error":"Ledger unavailable."}')
                    return
                self.sendJson(200, snapshot)
            elif self.path == "/api/settings":
                try:
                    with controls.lock:
                        payload = controls.settings()
                except ValueError as error:
                    self.sendJson(400, {"error": str(error)})
                    return
                except OSError:
                    self.sendJson(503, {"error": "Settings unavailable."})
                    return
                self.sendJson(200, payload)
            elif self.path == "/api/training":
                self.sendJson(200, training.result)
            elif self.path in ROUTES:
                filename, contentType = ROUTES[self.path]
                self.respond(200, contentType, (ASSETS / filename).read_bytes())
            else:
                self.respond(404, "text/plain", b"Not found.")

        def do_POST(self):
            host = self.headers.get("Host")
            if host not in hosts or self.headers.get("Origin") != f"http://{host}":
                self.sendJson(403, {"error": "Use the local dashboard to make changes."})
                return
            if self.path == "/api/training":
                self.train()
                return
            if self.path not in ("/api/settings", "/api/control"):
                self.respond(404, "text/plain", b"Not found.")
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if self.headers.get_content_type() != "application/json" or not 0 < size <= 8192:
                    raise ValueError("Expected a small JSON request.")
                data = json.loads(self.rfile.read(size))
                with controls.lock:
                    if self.path == "/api/settings":
                        result = controls.save(data)
                    else:
                        if not isinstance(data, dict) or set(data) != {"action"}:
                            raise ValueError("Expected one paper action.")
                        result = controls.act(data["action"])
            except ValueError as error:
                self.sendJson(400, {"error": str(error)})
                return
            except (OSError, sqlite3.Error):
                self.sendJson(503, {"error": "Could not access the local ledger or settings."})
                return
            self.sendJson(200, result)

        def train(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                contentType = self.headers.get_content_type()
                limit = MAX_CSV_BYTES if contentType == "text/csv" else 128
                if contentType not in ("text/csv", "application/json") or not 0 < size <= limit:
                    raise ValueError("Choose a CSV no larger than 2 MiB or run the synthetic demo.")
                self.connection.settimeout(10)
                data = self.rfile.read(size)
                if len(data) != size:
                    raise ValueError("The training request was incomplete.")
                if contentType == "application/json":
                    request = json.loads(data)
                    if not isinstance(request, dict) or set(request) != {"demo"} or request["demo"] is not True:
                        raise ValueError("Choose a CSV or run the synthetic demo.")
                    data = None
                result = training.run(data)
            except ValueError as error:
                self.sendJson(400, {"error": str(error)})
                return
            except TimeoutError:
                self.sendJson(408, {"error": "The dataset transfer timed out."})
                return
            except OSError:
                self.sendJson(503, {"error": "Could not read the dataset or save the local training candidate."})
                return
            self.sendJson(200, result)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler) as server:
        print(f"Jupiter Paper dashboard at http://127.0.0.1:{port}/", flush=True)
        try:
            server.serve_forever()
        finally:
            controls.close()
