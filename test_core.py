from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from wallet import Wallet, WalletError, money_cents


class WalletTests(unittest.TestCase):
    def setUp(self):
        store = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(store.cleanup)
        self.wallet = Wallet(Path(store.name) / "wallet.sqlite3", lambda: True)
        self.payer = self.user(1)
        self.payee = self.user(2, "merchant")
        self.wallet.deposit(self.payer, "10")

    def user(self, i, kind="common"):
        return self.wallet.create_user({
            "name": f"Synthetic {i}", "document": f"{i:011d}",
            "email": f"user{i}@example.test", "password": "not-a-real-password", "kind": kind,
        })["id"]

    def test_decimal_precision(self):
        self.assertEqual(money_cents(Decimal("100.10")), 10010)
        for value in (True, "-1", "0", "0.001", "NaN", "1e200", None, 0.1):
            with self.subTest(value=value), self.assertRaises(WalletError):
                money_cents(value)

    def test_unique_identity_and_salted_password(self):
        with self.assertRaisesRegex(WalletError, "user_exists"):
            self.user(1)
        with self.assertRaisesRegex(WalletError, "user_exists"):
            self.wallet.create_user({
                "name": "Other", "document": "00000000003", "email": "USER1@example.test",
                "password": "not-a-real-password", "kind": "common",
            })
        with closing(self.wallet.connect()) as db:
            hashes = [r[0] for r in db.execute("SELECT password_hash FROM users")]
        self.assertEqual(len(set(hashes)), 2)
        self.assertTrue(all(h.startswith("scrypt:") and "not-a-real-password" not in h for h in hashes))

    def test_success_replay_and_conflict(self):
        result, replay = self.wallet.transfer(self.payer, self.payee, "4.25", "test")
        self.assertFalse(replay)
        self.assertEqual(self.wallet.transfer(self.payer, self.payee, "4.25", "test"), (result, True))
        with self.assertRaisesRegex(WalletError, "idempotency_conflict"):
            self.wallet.transfer(self.payer, self.payee, 3, "test")
        self.assertEqual(self.wallet.balance(self.payer)["balance"], "5.75")
        self.assertEqual(self.wallet.balance(self.payee)["balance"], "4.25")

    def test_merchant_and_denied_authorization_cannot_debit(self):
        self.wallet.deposit(self.payee, 2)
        with self.assertRaisesRegex(WalletError, "merchant_cannot_send"):
            self.wallet.transfer(self.payee, self.payer, 1)
        self.wallet.authorizer = lambda: False
        with self.assertRaisesRegex(WalletError, "authorization_denied"):
            self.wallet.transfer(self.payer, self.payee, 1)
        self.assertEqual(self.wallet.balance(self.payer)["balance"], "10.00")
        self.assertEqual(self.wallet.balance(self.payee)["balance"], "2.00")

    def test_rollback_on_failure_after_balance_updates(self):
        with closing(self.wallet.connect()) as db:
            db.execute("""CREATE TRIGGER break_outbox BEFORE INSERT ON outbox
                        BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.wallet.transfer(self.payer, self.payee, 4)
        self.assertEqual(self.wallet.balance(self.payer)["balance"], "10.00")
        self.assertEqual(self.wallet.balance(self.payee)["balance"], "0.00")
        with closing(self.wallet.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transfers").fetchone()[0], 0)

    def test_concurrent_transfers_cannot_overdraw(self):
        def attempt(_):
            try:
                self.wallet.transfer(self.payer, self.payee, 2)
                return "ok"
            except WalletError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=12) as pool:
            result = list(pool.map(attempt, range(12)))
        self.assertEqual(result.count("ok"), 5)
        self.assertEqual(result.count("insufficient_funds"), 7)
        self.assertEqual(self.wallet.balance(self.payer)["balance"], "0.00")
        self.assertEqual(self.wallet.balance(self.payee)["balance"], "10.00")


if __name__ == "__main__":
    unittest.main()
