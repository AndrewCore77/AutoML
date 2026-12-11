import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .data import Campaign
from .hardware import sample

STATIC = Path(__file__).with_name("static")
ASSETS = {"/": ("index.html", "text/html"), "/monitor.css": ("monitor.css", "text/css"),
          "/monitor.js": ("monitor.js", "text/javascript")}


def make_server(path, port):
    campaign = Campaign(path)
    lock = threading.Lock()
    cached = b""
    expires = 0

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            nonlocal cached, expires
            if self.path == "/api/status":
                with lock:
                    if time.monotonic() >= expires:
                        state = campaign.snapshot()
                        state["hardware"] = sample()
                        cached = json.dumps(state, allow_nan=False).encode()
                        expires = time.monotonic() + 2
                    body = cached
                mime = "application/json"
            elif self.path in ASSETS:
                file, mime = ASSETS[self.path]
                body = (STATIC / file).read_bytes()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live monitor for one Kapso campaign")
    parser.add_argument("campaign", type=Path, help="Workspace containing .kapso/")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    if not (args.campaign / ".kapso").is_dir():
        parser.error("Choose a campaign directory containing .kapso/")
    with make_server(args.campaign, args.port) as http:
        print(f"http://127.0.0.1:{http.server_port}", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
