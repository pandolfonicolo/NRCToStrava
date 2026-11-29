"""Loopback-only server for the NRCToStrava interface."""

import argparse
import json
import re
import secrets
import shutil
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZIP_DEFLATED, ZipFile

from .pipeline import PipelineError, convert_inputs, fetch_nike
from .strava import StravaUploadError, upload_tcx


ASSETS = Path(__file__).resolve().parent
PROJECT = ASSETS.parent
MAX_BYTES = 168 * 1024 * 1024
MAX_FILES = 2000


class RequestError(ValueError):
    """An error safe to display in the browser."""


class Migration:
    def __init__(self, folder, ledger):
        self.folder = folder
        self.ledger = ledger
        self.files = folder / "inputs"
        self.files.mkdir()
        self.lock = threading.Lock()
        self.active = False
        self.operation = None
        self.message = ""
        self.error = ""
        self.runs = None
        self.result = None
        self.upload = None
        self.refresh_token = None
        self.thread = None
        self.size = 0
        self.count = 0

    def prepare(self):
        with self.lock:
            self.require_idle()
            shutil.rmtree(self.files)
            self.files.mkdir()
            self.size = self.count = 0

    def require_idle(self):
        if self.active:
            raise RequestError("Wait for the current operation to finish.")

    def add_file(self, name, stream, size):
        if (
            not name or name in {".", ".."} or len(name) > 180
            or re.search(r"[/\\\x00-\x1f\x7f]", name)
            or Path(name).suffix.lower() not in {".json", ".zip", ".tcx"}
        ):
            raise RequestError("Choose JSON, ZIP, or TCX files with valid filenames.")
        if size <= 0:
            raise RequestError("One of the selected files is empty.")
        with self.lock:
            self.require_idle()
            if self.count >= MAX_FILES or self.size + size > MAX_BYTES:
                raise RequestError("Choose up to 2,000 files or 168 MiB of data per import.")
            directory = self.files / str(self.count)
            directory.mkdir(exist_ok=True)
            dest = directory / name
            try:
                with dest.open("wb") as file:
                    remaining = size
                    while remaining:
                        chunk = stream.read(min(remaining, 64 * 1024))
                        if not chunk:
                            raise RequestError("The file transfer ended early. Select the files again.")
                        file.write(chunk)
                        remaining -= len(chunk)
            except Exception:
                dest.unlink(missing_ok=True)
                raise
            self.count += 1
            self.size += size

    def progress(self, message):
        with self.lock:
            self.message = message

    def snapshot(self):
        with self.lock:
            return {
                "busy": self.active, "operation": self.operation,
                "message": self.message, "error": self.error, "result": self.result,
                "upload": self.upload, "hasUpdatedToken": self.refresh_token is not None,
            }

    def start(self, name, payload):
        with self.lock:
            self.require_idle()
            if name == "convert" and not self.count:
                raise RequestError("Choose at least one file.")
            if name == "strava" and not (self.result and self.result["converted"]):
                raise RequestError("Prepare your runs before uploading.")
            self.active = True
            self.operation = name
            self.error = ""
            self.message = "Starting…"
            self.thread = threading.Thread(target=self.run, args=(name, payload), daemon=True)
            self.thread.start()

    def run(self, name, payload):
        try:
            if name == "strava":
                upload = self.upload_runs(payload)
                with self.lock:
                    self.upload = upload
                    self.message = upload.get("message") or "Strava upload finished."
            else:
                self.prepare_runs(name, payload)
        except (PipelineError, StravaUploadError) as error:
            with self.lock:
                self.error = str(error)
        except Exception:
            with self.lock:
                self.error = "The operation could not finish. Check the selected files or connection and try again."
        finally:
            payload.clear()
            with self.lock:
                self.active = False

    def prepare_runs(self, name, payload):
        with tempfile.TemporaryDirectory(dir=self.folder) as build:
            root = Path(build)
            if name == "nike":
                raw = root / "nike"
                raw.mkdir()
                fetch_nike(payload.pop("token"), raw, self.progress)
                inputs = sorted(raw.glob("*.json"))
            else:
                inputs = sorted(self.files.glob("*/*"))
            converted = root / "runs"
            converted.mkdir()
            conversion = (
                convert_inputs(inputs, converted, self.progress)
                if inputs else {"skipped": 0, "warnings": []}
            )
            filenames = sorted(file.name for file in converted.glob("*.tcx"))
            result = {
                "converted": len(filenames), "skipped": conversion["skipped"],
                "filenames": filenames, "warnings": conversion["warnings"],
            }
            if filenames:
                with ZipFile(converted / "Nike-runs.zip", "w", ZIP_DEFLATED) as archive:
                    for filename in filenames:
                        archive.write(converted / filename, filename)
            dest = self.folder / ("runs-" + secrets.token_hex(6))
            converted.rename(dest)
            with self.lock:
                old = self.runs
                self.runs = dest
                self.result = result
                self.upload = None
                self.message = "Your runs are ready." if filenames else "No usable activities were found."
            if old:
                shutil.rmtree(old, ignore_errors=True)

    def upload_runs(self, payload):
        current_token = payload.pop("refresh_token")

        def remember(refreshed):
            if refreshed != current_token:
                with self.lock:
                    self.refresh_token = refreshed

        with self.lock:
            self.refresh_token = None
            self.upload = None
        self.ledger.parent.mkdir(mode=0o700, exist_ok=True)
        paths = [self.runs / name for name in self.result["filenames"]]
        return upload_tcx(
            paths, payload["client_id"], payload.pop("client_secret"),
            current_token, self.ledger, self.progress, on_refresh=remember,
        )

    def download(self, name):
        with self.lock:
            if not self.runs or not self.result or not self.result["converted"]:
                raise RequestError("Prepare your runs before downloading.")
            if name != "Nike-runs.zip" and name not in self.result["filenames"]:
                raise RequestError("This file is unavailable.")
            return (self.runs / name).open("rb")


class LocalServer(ThreadingHTTPServer):
    def __init__(self, address, app):
        super().__init__(address, Handler)
        self.app = app
        self.host = f"{self.server_address[0]}:{self.server_address[1]}"
        self.origin = f"http://{self.host}"
        self.key = secrets.token_urlsafe(32)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(40)

    def log_message(self, *args):
        pass

    def respond(self, status, media, data, extra=None):
        self.headers_for(status, media, len(data), extra)
        self.wfile.write(data)

    def headers_for(self, status, media, size, extra):
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def reply(self, status, payload):
        self.respond(status, "application/json; charset=utf-8", json.dumps(payload).encode())

    def authorized(self):
        if self.headers.get("Host") != self.server.host:
            self.reply(403, {"error": "Open the local URL printed in your terminal."})
            return False
        if self.path.startswith("/api/"):
            key = self.headers.get("X-NRC-Session", "")
            origin = self.headers.get("Origin")
            if not key.isascii() or not secrets.compare_digest(key, self.server.key) or (
                origin and origin != self.server.origin
            ):
                self.reply(403, {"error": "Reload the local page and try again."})
                return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        if self.path == "/":
            html = (ASSETS / "index.html").read_text().replace("__NRC_SESSION__", self.server.key)
            self.respond(200, "text/html; charset=utf-8", html.encode())
        elif self.path == "/style.css":
            self.respond(200, "text/css; charset=utf-8", (ASSETS / "style.css").read_bytes())
        elif self.path == "/app.js":
            self.respond(200, "text/javascript; charset=utf-8", (ASSETS / "app.js").read_bytes())
        elif self.path == "/favicon.ico":
            self.respond(200, "image/vnd.microsoft.icon", (ASSETS / "favicon.ico").read_bytes())
        elif self.path == "/api/state":
            self.reply(200, self.server.app.snapshot())
        elif self.path == "/api/updated-token":
            with self.server.app.lock:
                token = self.server.app.refresh_token
            self.reply(200, {"token": token})
        elif self.path.startswith("/api/download/"):
            self.download(unquote(self.path.removeprefix("/api/download/")))
        else:
            self.reply(404, {"error": "This page is unavailable."})

    def download(self, name):
        try:
            file = self.server.app.download(name)
        except (FileNotFoundError, RequestError):
            self.reply(404, {"error": "The requested export is unavailable."})
            return
        with file:
            size = file.seek(0, 2)
            file.seek(0)
            media = "application/zip" if name.endswith(".zip") else "application/octet-stream"
            self.headers_for(200, media, size, {"Content-Disposition": "attachment"})
            shutil.copyfileobj(file, self.wfile)

    def content_length(self, limit):
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError("The request size was invalid.") from None
        if not 0 <= size <= limit or self.headers.get("Transfer-Encoding"):
            raise RequestError("The request is too large or uses an unsupported transfer format.")
        return size

    def fields(self, *names):
        size = self.content_length(24_000)
        try:
            data = json.loads(self.rfile.read(size))
        except (UnicodeError, ValueError):
            raise RequestError("The connection settings could not be read.") from None
        if not isinstance(data, dict):
            raise RequestError("Enter the requested connection settings.")
        result = {}
        for name in names:
            value = data.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > 12_000:
                raise RequestError("Enter the requested connection settings.")
            result[name] = value.strip()
        return result

    def do_POST(self):
        if not self.authorized():
            return
        app = self.server.app
        try:
            if self.path == "/api/prepare":
                app.prepare()
            elif self.path == "/api/files":
                name = unquote(self.headers.get("X-NRC-Filename", ""))
                app.add_file(name, self.rfile, self.content_length(MAX_BYTES))
            elif self.path == "/api/convert":
                app.start("convert", {})
            elif self.path == "/api/nike":
                app.start("nike", self.fields("token"))
            elif self.path == "/api/strava":
                app.start("strava", self.fields("client_id", "client_secret", "refresh_token"))
            else:
                self.reply(404, {"error": "This action is unavailable."})
                return
            self.reply(200, {"ok": True})
        except RequestError as error:
            self.reply(400, {"error": str(error)})
        except (OSError, TimeoutError):
            self.reply(400, {"error": "The local transfer failed. Try again with the selected files."})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="Print the local URL without opening it.")
    parser.add_argument("--port", type=int, default=0, help="Local port to use. By default the OS picks a free port.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="nrc-to-strava-") as folder:
        ledger = PROJECT / ".nrc-data" / "strava-uploads.sqlite3"
        app = Migration(Path(folder), ledger)
        with LocalServer(("127.0.0.1", args.port), app) as server:
            print(f"NRCToStrava is running at {server.origin}  (Ctrl+C to stop)", flush=True)
            if not args.no_browser:
                webbrowser.open(server.origin)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nNRCToStrava stopped.")
