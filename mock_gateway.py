"""Synthetic loopback replacements for both challenge gateway endpoints."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Lock, Thread


class MockGateway:
    def __init__(self, port=0):
        self.authorize_status = 200
        self.authorized = True
        self.notify_status = 204
        self.authorization_count = 0
        self.notifications = []
        self.lock = Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path != "/api/v2/authorize":
                    self.send_error(404)
                    return
                with parent.lock:
                    parent.authorization_count += 1
                    status = parent.authorize_status
                    body = json.dumps({"data": {"authorization": parent.authorized}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/api/v1/notify":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    self.send_error(400)
                    return
                data = json.loads(self.rfile.read(length))
                with parent.lock:
                    status = parent.notify_status
                    parent.notifications.append((self.headers.get("Idempotency-Key"), data, status))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
