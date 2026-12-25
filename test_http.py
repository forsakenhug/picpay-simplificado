import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import LocalGateways, OutboxWorker, handler_for
from mock_gateway import MockGateway
from wallet import Wallet

ROOT = Path(__file__).resolve().parent


def request(base, path, body=None, key=None):
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if key:
        headers["Idempotency-Key"] = key
    encoded = None if body is None else json.dumps(body).encode()
    try:
        response = urlopen(Request(base + path, data=encoded, headers=headers), timeout=12)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class HttpTests(unittest.TestCase):
    def temp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_cli_demo_starts_and_accepts_real_requests(self):
        database = self.temp() / "cli.sqlite3"
        with subprocess.Popen([
            sys.executable, "-B", "app.py", "--demo", "--port", "0", "--gateway-port", "0",
            "--db", str(database),
        ], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as app:
            try:
                start = app.stdout.readline().strip()
                self.assertRegex(start, r"^Demo Wallet: http://127\.0\.0\.1:\d+$")
                root = start.split(" ", 2)[-1]
                self.assertEqual(request(root, "/health"), (200, {"status": "ok"}))
                self.assertEqual(request(root, "/missing"), (404, {"error": "not_found"}))
                self.assertTrue(database.exists())
            finally:
                app.terminate()
                app.wait(timeout=8)

    def test_http_transfer_rules_outbox_retry_and_race(self):
        mock = MockGateway()
        self.addCleanup(mock.close)
        gateway_root = f"http://127.0.0.1:{mock.server.server_port}"
        gateways = LocalGateways(gateway_root + "/api/v2/authorize", gateway_root + "/api/v1/notify")
        wallet = Wallet(self.temp() / "e2e.sqlite3", gateways.authorize)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(wallet))
        runner = Thread(target=server.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(server.server_close)
        self.addCleanup(runner.join, 2)
        self.addCleanup(server.shutdown)
        root = f"http://127.0.0.1:{server.server_port}"

        def register(i, kind):
            status, payload = request(root, "/users", {
                "name": f"Synthetic {i}", "document": f"{i:011d}", "kind": kind,
                "email": f"user{i}@example.test", "password": "fixture-password",
            })
            self.assertEqual(status, 201, payload)
            self.assertNotIn("password", payload)
            return payload["id"]

        payer, merchant = register(1, "common"), register(2, "merchant")
        self.assertEqual(request(root, f"/users/{payer}/deposit", {"value": 10})[0], 200)
        transfer = {"payer": payer, "payee": merchant, "value": 4.25}

        mock.authorized = False
        self.assertEqual(request(root, "/transfer", transfer), (403, {"error": "authorization_denied"}))
        mock.authorized, mock.authorize_status = True, 503
        self.assertEqual(request(root, "/transfer", transfer), (503, {"error": "authorizer_unavailable"}))
        self.assertEqual(request(root, f"/users/{payer}")[1]["balance"], "10.00")
        mock.authorize_status, mock.notify_status = 200, 503

        status, first = request(root, "/transfer", transfer, key="same")
        self.assertEqual(status, 201, first)
        self.assertEqual(request(root, "/transfer", transfer, key="same"), (200, first))
        self.assertEqual(request(root, "/transfer", {**transfer, "value": 2}, key="same")[0], 409)
        self.assertEqual(request(root, "/transfer",
                                 {"payer": merchant, "payee": payer, "value": 1})[0], 403)

        # No worker was alive when the transfer committed. Reopening the same
        # database still sees the event and delivers it after the mock recovers.
        reopened = Wallet(wallet.path, gateways.authorize)
        worker = OutboxWorker(reopened, gateways.notify, retry_base=0.1, interval=0.05)
        worker.thread.start()
        self.addCleanup(worker.thread.join, 3)
        self.addCleanup(worker.stop.set)

        self.assertTrue(wait_for(lambda: bool(mock.notifications)))
        self.assertEqual(mock.notifications[0][2], 503)
        self.assertEqual(request(root, f"/users/{payer}")[1]["balance"], "5.75")
        mock.notify_status = 204
        self.assertTrue(wait_for(lambda: any(n[2] == 204 for n in mock.notifications)))
        self.assertEqual(mock.notifications[-1][:2],
                         (first["id"], {"transfer_id": first["id"], "payee": merchant}))

        race = {"payer": payer, "payee": merchant, "value": 2}
        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: request(root, "/transfer", race)[0], range(6)))
        self.assertEqual(sorted(outcomes), [201, 201, 409, 409, 409, 409])
        self.assertEqual(request(root, f"/users/{payer}")[1]["balance"], "1.75")
        self.assertEqual(request(root, f"/users/{merchant}")[1]["balance"], "8.25")
        self.assertTrue(wait_for(lambda: sum(n[2] == 204 for n in mock.notifications) == 3))
        with closing(reopened.connect()) as db:
            seen = db.execute("SELECT count(*) FROM transfers").fetchone()[0]
        self.assertEqual(seen, 3)

    def test_refuses_non_loopback_dependency(self):
        with self.assertRaises(ValueError):
            LocalGateways("https://example.test:443/api/v2/authorize",
                          "http://127.0.0.1:1234/api/v1/notify")


if __name__ == "__main__":
    unittest.main()
