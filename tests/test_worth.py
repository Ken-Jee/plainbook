"""Net worth, and the balance check in the Python twin, on small made-up banks."""
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.sources.store import DB_NAME, Store

TODAY = "2030-06-15"


class Bank(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = root / DB_NAME
        Store(root).close()
        env = mock.patch.dict(os.environ, {"MONEYHUB_TODAY": TODAY})
        env.start()
        self.addCleanup(env.stop)
        self.hub = Hub(Config(bank_db=self.db, data_dir=root / "hub", no_auth=True, bind="127.0.0.1", port=0))
        self.addCleanup(self.hub.close)
        self.n = 0

    def sql(self, query, args=()):
        db = sqlite3.connect(self.db)
        with db:
            db.execute(query, args)
        db.close()

    def item(self, item, env="simplefin", ok=1, at=TODAY + "T12:00:00Z"):
        self.sql("INSERT INTO items(item_id,env,token_item,institution_name,last_sync_at,last_sync_ok) VALUES(?,?,'x',?,?,?)", (item, env, item, at, ok))

    def account(self, account, kind, subtype, *cents, item="bank"):
        """Balances from oldest to newest, five days apart; the last one is today's."""
        self.sql("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) VALUES(?,?,?,?,?,'x')", (account, item, account, kind, subtype))
        for i, c in enumerate(reversed(cents)):
            self.sql("INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,currency) VALUES(?,?,?,?,'USD')",
                     (account, f"2030-06-{15 - 5 * i:02}T12:00:00Z", c, c))

    def charge(self, account, day, cents, name):
        self.n += 1
        self.sql("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,updated_at) "
                 "SELECT ?,account_id,item_id,?,?,'USD',?,?,0,? FROM accounts WHERE account_id=?", (f"t{self.n}", day, cents, name, name, day + "T12:00:00Z", account))


class OwedMoney(Bank):
    def test_a_card_and_loan_the_bank_sends_as_negative_lower_net_worth(self):
        for env in ("simplefin", "file"):
            for sign in (1, -1):
                with self.subTest(env=env, sign=sign):
                    for table in ("balances", "transactions", "accounts", "items"):
                        self.sql(f"DELETE FROM {table}")
                    self.item("bank", env)
                    self.account("checking", "depository", "checking", 300000)
                    self.account("savings", "depository", "savings", 500000)
                    self.account("card", "credit", "credit card", -120000 * sign)
                    self.account("loan", "loan", "auto", -900000 * sign)
                    self.charge("loan", "2030-06-10", -30000, "Payment received")
                    page = self.hub.accounts()
                    self.assertEqual(page["net_worth"]["total_cents"], -220000)
                    self.assertEqual((page["net_worth_history"][-1]["cents"], page["net_worth_history"][0]["cents"]), (-220000, -250000))
                    rows = {a["account_id"]: a for a in page["accounts"]}
                    self.assertEqual((rows["card"]["current_cents"], rows["loan"]["current_cents"]), (120000, 900000))
                    self.assertEqual(rows["loan"]["history"][0]["cents"], 930000)

    def test_plaid_keeps_its_own_sign(self):
        self.item("bank", "production")
        self.account("checking", "depository", "checking", 300000)
        self.account("card", "credit", "credit card", -2000)
        self.assertEqual(self.hub.accounts()["net_worth"]["total_cents"], 302000)

    def test_an_owed_balance_the_bank_sent_with_a_sign_still_matches_its_history(self):
        self.item("bank")
        self.account("card", "credit", "credit card", -100000, -120000)
        self.charge("card", "2030-06-12", 20000, "Grocer")
        self.assertTrue(self.check()["ok"])
        self.sql("UPDATE balances SET current_cents=-90000 WHERE fetched_at < '2030-06-15'")
        self.assertFalse(self.check()["ok"], "a real difference still shows")
        self.sql("UPDATE balances SET current_cents=4000 WHERE fetched_at < '2030-06-15'")
        self.assertTrue(self.check()["ok"], "one side of zero was credit, but nobody says which")

    def test_values_that_move_without_a_transaction_set_off_no_mismatch(self):
        for env in ("simplefin", "production"):
            with self.subTest(env=env):
                self.item(env, env)
                self.account(env + "-brokerage", "investment", "brokerage", 5000000, 5100000, 5050000, item=env)
                self.account(env + "-mortgage", "loan", "mortgage", 930000, 900000, item=env)
                self.charge(env + "-mortgage", "2030-06-12", -45000, "Payment")
        self.assertTrue(self.check()["ok"])
        self.assertIn("0 past snapshots compared", self.check()["detail"])
        self.account("checking", "depository", "checking", 100000, 150000, item="production")
        self.assertFalse(self.check()["ok"], "cash still has to add up")

    def test_a_failing_bank_behind_a_later_one_is_named(self):
        self.item("Bank One")
        self.item("Bank Two", ok=0, at="2030-05-10T12:00:00Z")
        meta = self.hub.meta()
        self.assertEqual((meta["sync_ok"], meta["failing_banks"]), (True, ["Bank Two"]))

    def test_the_suggested_emergency_fund_is_the_largest_savings_account(self):
        self.item("bank")
        self.account("a closed one", "depository", "savings", 0)
        self.account("b no balance", "depository", "savings")
        self.account("rainy day", "depository", "savings", 500000)
        fund = self.hub.goals()[0]
        self.assertEqual((fund["account_id"], fund["current_cents"]), ("rainy day", 500000))

    def check(self):
        self.hub._cache = None
        return next(c for c in self.hub.data()["reconcile"]["checks"] if c["id"] == "balances")


if __name__ == "__main__":
    unittest.main()
