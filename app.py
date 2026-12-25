"""Local HTTP API and transactional outbox worker for the wallet exercise."""
import argparse
from http.client import HTTPException
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sqlite3
from threading import Event, Thread
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)
from uuid import uuid4

from wallet import Wallet, WalletError

MAX_BODY = 16_384


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class LocalGateways:
    def __init__(self, authorize_url, notify_url, timeout=1):
        for url in (authorize_url, notify_url):
            parts = urlsplit(url)
            if (parts.scheme != "http" or parts.hostname != "127.0.0.1"
                    or parts.port is None or parts.username or parts.password):
                raise ValueError("Gateway URLs must point to 127.0.0.1 on an explicit port")
        self.authorize_url, self.notify_url = authorize_url, notify_url
        self.timeout = timeout
        self.client = build_opener(ProxyHandler({}), NoRedirect())

    def authorize(self):
        try:
            with self.client.open(Request(self.authorize_url), timeout=self.timeout) as response:
                payload = json.loads(response.read(MAX_BODY))
            return payload["data"]["authorization"] is True
        except HTTPError as error:
            code = error.code
            error.close()
            if code in (401, 403):
                return False
            raise WalletError(503, "authorizer_unavailable") from None
        except (OSError, HTTPException, KeyError, ValueError, TypeError):
            raise WalletError(503, "authorizer_unavailable") from None

    def notify(self, transfer_id, payee):
        data = json.dumps({"transfer_id": transfer_id, "payee": payee}).encode()
        request = Request(self.notify_url, data=data, headers={
            "Content-Type": "application/json",
            "Idempotency-Key": transfer_id,
        })
        try:
            with self.client.open(request, timeout=self.timeout) as response:
                return 200 <= response.status < 300
        except HTTPError as error:
            error.close()
            return False
        except (OSError, HTTPException):
            return False


class OutboxWorker:
    def __init__(self, wallet, notify, interval=0.25, retry_base=1):
        self.wallet, self.notify = wallet, notify
        self.interval, self.retry_base = interval, retry_base
        self.stop = Event()
        self.thread = Thread(target=self.run, name="notification-outbox", daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                if self.send_one():
                    continue
            except sqlite3.OperationalError:
                # The next polling cycle retries transient DB contention.
                pass
            self.stop.wait(self.interval)

    def send_one(self):
        now, token = time.time(), uuid4().hex
        with self.wallet.write() as db:
            row = db.execute("""
              SELECT o.transfer_id,o.attempts,t.payee FROM outbox o
              JOIN transfers t ON t.id=o.transfer_id
              WHERE o.delivered_at IS NULL AND o.next_attempt<=? AND o.lease_until<=?
              ORDER BY o.next_attempt,o.transfer_id LIMIT 1
            """, (now, now)).fetchone()
            if row is None:
                return False
            db.execute("UPDATE outbox SET lease_until=?,lease_token=? WHERE transfer_id=?",
                       (now + 10, token, row["transfer_id"]))
        delivered = self.notify(row["transfer_id"], row["payee"])
        now = time.time()
        with self.wallet.write() as db:
            db.execute("""
              UPDATE outbox SET attempts=attempts+1,next_attempt=?,lease_until=0,
                lease_token=NULL,delivered_at=? WHERE transfer_id=? AND lease_token=?
            """, (now + min(60, self.retry_base * 2 ** min(row["attempts"], 6)),
                  now if delivered else None, row["transfer_id"], token))
        return True


def handler_for(wallet):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def send_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self):
            if self.headers.get_content_type() != "application/json":
                raise WalletError(415, "expected_json")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise WalletError(400, "invalid_content_length") from None
            if not 0 < length <= MAX_BODY:
                raise WalletError(413 if length > MAX_BODY else 400, "invalid_body_size")
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"), parse_float=Decimal)
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise WalletError(400, "invalid_json") from None
            if not isinstance(data, dict):
                raise WalletError(400, "expected_object")
            return data

        def dispatch(self, verb):
            path = urlsplit(self.path).path
            if verb == "GET" and path == "/health":
                return 200, {"status": "ok"}
            if verb == "POST" and path == "/users":
                return 201, wallet.create_user(self.body())
            match = re.fullmatch(r"/users/([0-9]{1,19})(/deposit)?", path)
            if match is not None:
                owner = int(match[1])
                if verb == "GET" and not match[2]:
                    return 200, wallet.balance(owner)
                if verb == "POST" and match[2]:
                    return 200, wallet.deposit(owner, self.body().get("value"))
            if verb == "POST" and path == "/transfer":
                data = self.body()
                result, replay = wallet.transfer(data.get("payer"), data.get("payee"),
                                                 data.get("value"), self.headers.get("Idempotency-Key"))
                return (200 if replay else 201), result
            raise WalletError(404, "not_found")

        def handle_api(self):
            try:
                status, body = self.dispatch(self.command)
            except WalletError as error:
                status, body = error.status, {"error": error.code}
            except sqlite3.OperationalError:
                status, body = 503, {"error": "storage_unavailable"}
            except (sqlite3.DatabaseError, ValueError, UnicodeError):
                status, body = 500, {"error": "request_failed"}
            self.send_json(status, body)

        do_GET = handle_api
        do_POST = handle_api

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="demo.sqlite3")
    parser.add_argument("--port", type=int, default=18580)
    parser.add_argument("--gateway-port", type=int, default=18581)
    parser.add_argument("--demo", action="store_true", help="start a loopback-only mock gateway as well")
    args = parser.parse_args()
    from mock_gateway import MockGateway

    mock = MockGateway(port=args.gateway_port) if args.demo else None
    try:
        port = mock.server.server_port if mock else args.gateway_port
        root = f"http://127.0.0.1:{port}"
        gateways = LocalGateways(root + "/api/v2/authorize", root + "/api/v1/notify")
        wallet = Wallet(args.db, gateways.authorize)
        worker = OutboxWorker(wallet, gateways.notify)
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(wallet)) as server:
            worker.thread.start()
            print(f"Demo Wallet: http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                worker.stop.set()
                worker.thread.join()
    finally:
        if mock:
            mock.close()


if __name__ == "__main__":
    main()
