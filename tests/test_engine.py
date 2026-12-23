from __future__ import annotations

import unittest
from datetime import date, timedelta

from moneyhub_oss import engine

AS_OF = date(2030, 6, 15)
TAX = engine.Taxonomy.default()


def txn(d, cents, merchant, cat="dining", key=None, pending=0, account="chk", tid=None):
    return {"transaction_id": tid or f"{merchant}-{d}-{cents}", "account_id": account, "date": d.isoformat(),
            "amount_cents": cents, "merchant": merchant, "merchant_key": key or merchant.lower(), "category": cat,
            "pending": pending, "name": merchant.upper(), "merchant_name": merchant}


def monthly(merchant, cents, day, cat, months=6, end=AS_OF, jitter=0):
    out = []
    y, m = end.year, end.month
    for i in range(months):
        mm = m - i
        yy = y
        while mm <= 0:
            mm += 12
            yy -= 1
        d = date(yy, mm, day) + timedelta(days=(i % 2) * jitter)
        if d <= end:
            out.append(txn(d, cents, merchant, cat))
    return out


class MerchantCleanup(unittest.TestCase):
    def test_prefers_plaid_merchant_name(self):
        self.assertEqual(engine.clean_merchant("FRESHMART #0412 POS DEBIT", "FreshMart"), "FreshMart")

    def test_strips_noise_and_numbers(self):
        self.assertEqual(engine.clean_merchant("FUELSTOP 1182 POS DEBIT 06/12", None), "Fuelstop")
        self.assertEqual(engine.clean_merchant("RIVERBEND APTS ACH PMT", None), "Riverbend Apts")
        self.assertEqual(engine.clean_merchant("DOORDISH*PIZZA PLANET", None), "Pizza Planet")

    def test_never_empty(self):
        self.assertTrue(engine.clean_merchant("1234", None))
        self.assertTrue(engine.clean_merchant("", None) == "")

    def test_key_is_stable_and_lowercase(self):
        self.assertEqual(engine.merchant_key("FRESHMART #0412", "FreshMart"), "freshmart")
        self.assertEqual(engine.merchant_key("FRESHMART #0412", None), engine.merchant_key("FRESHMART #0999", None))


class Categories(unittest.TestCase):
    def test_plaid_mapping(self):
        self.assertEqual(engine.plaid_category("FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES"), "groceries")
        self.assertEqual(engine.plaid_category("FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT"), "dining.restaurants")
        self.assertEqual(engine.plaid_category("FOOD_AND_DRINK", "FOOD_AND_DRINK_COFFEE"), "dining.coffee")
        self.assertEqual(engine.plaid_category("RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT"), "rent")
        self.assertEqual(engine.plaid_category("RENT_AND_UTILITIES", "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY"), "utilities.electric")
        self.assertEqual(engine.plaid_category("GENERAL_SERVICES", "GENERAL_SERVICES_INSURANCE"), "insurance")
        self.assertEqual(engine.plaid_category("LOAN_PAYMENTS", "LOAN_PAYMENTS_CAR_PAYMENT"), "debt.loan")
        self.assertEqual(engine.plaid_category("LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"), "transfer.card_payment")
        self.assertEqual(engine.plaid_category("LOAN_PAYMENTS", "LOAN_PAYMENTS_EWA"), "transfer.advance")
        self.assertEqual(engine.plaid_category(None, None), "other")

    def test_overlays_precedence(self):
        raw = [{"transaction_id": "t1", "account_id": "a", "date": "2030-06-01", "amount_cents": -1000, "name": "FRESHMART #1",
                "merchant_name": "FreshMart", "pending": 0, "category_primary": "FOOD_AND_DRINK", "category_detailed": "FOOD_AND_DRINK_GROCERIES"}]
        base = engine.apply_overlays(raw, {}, {}, [])[0]
        self.assertEqual((base["category"], base["category_source"], base["merchant"]), ("groceries", "plaid", "FreshMart"))
        ruled = engine.apply_overlays(raw, {}, {}, [{"pattern": "freshmart", "field": "any", "category": "shopping", "label": None}])[0]
        self.assertEqual((ruled["category"], ruled["category_source"]), ("shopping", "rule"))
        merch = engine.apply_overlays(raw, {"freshmart": {"label": "Fresh Mart", "category": "dining"}}, {}, [{"pattern": "freshmart", "category": "shopping"}])[0]
        self.assertEqual((merch["category"], merch["category_source"], merch["merchant"]), ("dining", "merchant", "Fresh Mart"))
        over = engine.apply_overlays(raw, {"freshmart": {"category": "dining"}}, {"t1": {"category": "fun", "merchant_label": "Treats", "note": "n"}}, [])[0]
        self.assertEqual((over["category"], over["category_source"], over["merchant"], over["note"]), ("fun", "edit", "Treats", "n"))

    def test_rule_field_scope(self):
        raw = [{"transaction_id": "t1", "account_id": "a", "date": "2030-06-01", "amount_cents": -1000, "name": "ACME CORP",
                "merchant_name": "Other", "pending": 0, "category_primary": "OTHER", "category_detailed": None}]
        self.assertEqual(engine.apply_overlays(raw, {}, {}, [{"pattern": "acme", "field": "merchant", "category": "fun"}])[0]["category"], "other")
        self.assertEqual(engine.apply_overlays(raw, {}, {}, [{"pattern": "acme", "field": "name", "category": "fun"}])[0]["category"], "fun")


class Recurring(unittest.TestCase):
    def test_monthly_subscription_detected(self):
        tx = monthly("Streamflix", -1599, 9, "fun")
        rec = engine.detect_recurring(tx, AS_OF)
        self.assertEqual(len(rec), 1)
        r = rec[0]
        self.assertEqual((r["kind"], r["cadence"], r["typical_cents"], r["active"]), ("subscription", "monthly", 1599, True))
        self.assertEqual(r["next_expected"], "2030-07-09")
        self.assertEqual(r["yearly_cents"], 1599 * 12)

    def test_biweekly_income(self):
        tx = [txn(AS_OF - timedelta(days=14 * i + 2), 210000, "Payroll", "income") for i in range(6)]
        rec = engine.detect_recurring(tx, AS_OF)
        self.assertEqual(rec[0]["kind"], "income")
        self.assertEqual(rec[0]["cadence"], "biweekly")
        self.assertEqual(rec[0]["next_expected"], (AS_OF - timedelta(days=2) + timedelta(days=14)).isoformat())

    def test_variable_bill_is_kept_and_flagged(self):
        tx = [txn(date(2030, m, 12), -(9000 + m * 900), "Power Co", "utilities") for m in range(1, 7)]
        rec = engine.detect_recurring(tx, AS_OF)
        self.assertEqual(rec[0]["kind"], "bill")
        self.assertTrue(rec[0]["variable"])

    def test_noisy_merchant_is_not_recurring(self):
        rng = [-820, -4500, -1200, -9900, -300, -6100, -2200]
        tx = [txn(AS_OF - timedelta(days=i * 7), rng[i], "FreshMart", "groceries") for i in range(7)]
        self.assertEqual(engine.detect_recurring(tx, AS_OF), [])

    def test_inactive_series_has_no_next(self):
        tx = monthly("OldGym", -2999, 1, "personal", months=5, end=date(2029, 12, 1))
        rec = engine.detect_recurring(tx, AS_OF)
        self.assertEqual(len(rec), 1)
        self.assertFalse(rec[0]["active"])
        self.assertIsNone(rec[0]["next_expected"])

    def test_transfers_fees_and_pending_ignored(self):
        tx = monthly("Transfer", -10000, 2, "transfer") + monthly("Interest", -4000, 28, "fees")
        tx += [dict(t, pending=1) for t in monthly("Pend", -500, 3, "fun")]
        self.assertEqual(engine.detect_recurring(tx, AS_OF), [])

    def test_needs_three_occurrences(self):
        self.assertEqual(engine.detect_recurring(monthly("Two", -999, 5, "fun", months=2), AS_OF), [])
        self.assertEqual(len(engine.detect_recurring(monthly("Three", -999, 5, "fun", months=3), AS_OF)), 1)

    def test_same_day_duplicates_collapse(self):
        tx = monthly("Dup", -999, 5, "fun", months=4)
        tx += [dict(t, transaction_id=t["transaction_id"] + "b") for t in tx]
        rec = engine.detect_recurring(tx, AS_OF)
        self.assertEqual(rec[0]["occurrences"], 4)


class CalendarStepping(unittest.TestCase):
    def test_monthly_steps_by_calendar_month(self):
        self.assertEqual(engine.step(date(2030, 8, 1), "monthly"), date(2030, 9, 1))
        self.assertEqual(engine.step(date(2030, 1, 31), "monthly"), date(2030, 2, 28))
        self.assertEqual(engine.step(date(2030, 12, 15), "monthly"), date(2031, 1, 15))
        self.assertEqual(engine.step(date(2030, 11, 30), "quarterly"), date(2031, 2, 28))
        self.assertEqual(engine.step(date(2029, 6, 15), "yearly"), date(2030, 6, 15))
        self.assertEqual(engine.step(date(2030, 6, 1), "biweekly"), date(2030, 6, 15))

    def test_bill_due_on_the_first_stays_on_the_first_in_31_day_months(self):
        tx = [txn(date(2030, m, 1), -120000, "Rent", "rent") for m in (5, 6, 7, 8)]
        rec = engine.detect_recurring(tx, date(2030, 8, 20))
        self.assertEqual(rec[0]["next_expected"], "2030-09-01")
        self.assertFalse(rec[0]["late"])


class LateBills(unittest.TestCase):

    def rent(self):
        return [txn(date(2030, m, 1), -120000, "Rent", "rent") for m in (6, 7, 8, 9)]

    def test_late_bill_is_kept_marked_and_counted(self):
        rec = engine.detect_recurring(self.rent(), date(2030, 10, 2))
        r = rec[0]
        self.assertEqual((r["next_expected"], r["late"], r["active"]), ("2030-10-01", True, True))
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 100000}]
        s = engine.safe_to_spend(accounts, rec, date(2030, 10, 2))
        self.assertEqual(s["safe_cents"], -20000)
        self.assertEqual(s["bills"][0]["late"], True)

    def test_on_the_due_day_it_is_due_not_late(self):
        rec = engine.detect_recurring(self.rent(), date(2030, 10, 1))
        self.assertEqual((rec[0]["next_expected"], rec[0]["late"]), ("2030-10-01", False))
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 100000}]
        self.assertEqual(engine.safe_to_spend(accounts, rec, date(2030, 10, 1))["safe_cents"], -20000)

    def test_past_tolerance_moves_to_next_cycle(self):
        rec = engine.detect_recurring(self.rent(), date(2030, 10, 9))
        self.assertEqual((rec[0]["next_expected"], rec[0]["late"]), ("2030-11-01", False))

    def test_posted_bill_is_not_late(self):
        tx = self.rent() + [txn(date(2030, 10, 1), -120000, "Rent", "rent")]
        rec = engine.detect_recurring(tx, date(2030, 10, 2))
        self.assertEqual((rec[0]["next_expected"], rec[0]["late"]), ("2030-11-01", False))

    def test_pending_bill_is_paid_not_late(self):
        tx = self.rent() + [txn(date(2030, 10, 1), -120000, "Rent", "rent", pending=1)]
        rec = engine.detect_recurring(tx, date(2030, 10, 2))
        self.assertEqual((rec[0]["next_expected"], rec[0]["late"]), ("2030-11-01", False))
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": -20000}]
        s = engine.safe_to_spend(accounts, rec, date(2030, 10, 2))
        self.assertEqual((s["bills_cents"], s["safe_cents"]), (0, -20000))

    def test_pending_from_an_older_cycle_does_not_pay_this_one(self):
        tx = self.rent() + [txn(date(2030, 9, 3), -120000, "Rent", "rent", pending=1, tid="old-pending")]
        rec = engine.detect_recurring(tx, date(2030, 10, 2))
        self.assertEqual((rec[0]["next_expected"], rec[0]["late"]), ("2030-10-01", True))

    def test_late_paycheck_is_not_counted_as_a_bill_horizon(self):
        tx = [txn(date(2030, 6, 1) + timedelta(days=14 * i), 200000, "Pay", "income") for i in range(6)]
        last = date(2030, 6, 1) + timedelta(days=70)
        rec = engine.detect_recurring(tx, last + timedelta(days=15))
        self.assertEqual(rec[0]["late"], False)
        self.assertEqual(rec[0]["next_expected"], "2030-09-07")

    def test_seasonal_utility_is_kept_and_flagged(self):
        for lo, hi in ((8000, 16000), (6000, 18000)):
            tx = [txn(date(2030, m, 12), -(lo if m % 2 else hi), "Power Co", "utilities") for m in range(1, 7)]
            rec = engine.detect_recurring(tx, AS_OF)
            self.assertEqual(len(rec), 1, (lo, hi))
            self.assertEqual((rec[0]["kind"], rec[0]["variable"]), ("bill", True))
        noisy = [txn(date(2030, m, 12), -(1000 if m % 2 else 9000), "Snack Shop", "dining") for m in range(1, 7)]
        self.assertEqual(engine.detect_recurring(noisy, AS_OF), [], "noise outside BILL_CATS is still dropped")


class BudgetMaths(unittest.TestCase):
    def budgets(self):
        return [{"category": "dining", "month_from": "2030-01", "amount_cents": 30000, "rollover": 1},
                {"category": "rent", "month_from": "2030-01", "amount_cents": 150000, "rollover": 0}]

    def test_spent_excludes_income_and_transfers_counts_debt_nets_refunds(self):
        tx = [txn(date(2030, 6, 2), -5000, "A", "dining"), txn(date(2030, 6, 3), 200000, "Pay", "income"),
              txn(date(2030, 6, 4), -10000, "T", "transfer"), txn(date(2030, 6, 5), -15000, "Card", "transfer.card_payment"),
              txn(date(2030, 6, 6), -12000, "Loan", "debt.loan"), txn(date(2030, 6, 7), 1500, "A refund", "dining"),
              txn(date(2030, 5, 30), -7000, "B", "dining")]
        self.assertEqual(engine.spent_by_category(tx, "2030-06"), {"dining": 3500, "debt.loan": 12000})

    def test_nested_budgets_count_each_split_and_refund_once(self):
        budgets = [{"category": c, "month_from": "2030-06", "amount_cents": 10000}
                   for c in ("dining", "dining.coffee")]
        coffee = txn(AS_OF, -425, "Coffee", "dining.coffee")
        plan = engine.plan_month([coffee], budgets, "2030-06")
        self.assertEqual((plan["spent_all_cents"], plan["spent_cents"], plan["left_cents"]), (425, 425, 19575))
        self.assertEqual(plan["overlaps"], [{"parent": "dining", "child": "dining.coffee"}])
        split = [dict(coffee, role="superseded"), dict(coffee, amount_cents=-300),
                 txn(AS_OF, -125, "Food"), txn(AS_OF, 50, "Refund", "dining.coffee")]
        tax = engine.Taxonomy.default()
        tax.nodes["dining.coffee"]["parent_id"] = None
        self.assertEqual(engine.plan_month(split, budgets, "2030-06", tax)["overlaps"], [])
        tax.nodes["dining.coffee"]["parent_id"] = "dining"
        plan = engine.plan_month(split, budgets, "2030-06", tax)
        self.assertEqual([(r["category"], r["spent_cents"]) for r in plan["rows"]],
                         [("dining", 125), ("dining.coffee", 250)])
        self.assertEqual(plan["spent_cents"], plan["spent_all_cents"])
        self.assertEqual(plan["unplanned"], [])

    def test_rollover_uses_the_prior_limit_after_a_gap(self):
        budgets = [{"category": "dining", "month_from": "2030-01", "amount_cents": 10000},
                   {"category": "dining", "month_from": "2030-04", "amount_cents": 20000}]
        tx = [txn(date(2030, 1, 1), -15000, "Food")]
        self.assertEqual(engine.plan_month(tx, budgets, "2030-04")["carried_cents"], 10000)
        self.assertEqual(engine.plan_month(tx, budgets[1:], "2030-01")["spent_all_cents"], 15000)

    def test_rollover_tracks_the_previous_close_for_two_years_and_corrections(self):
        budgets = [{"category": "dining", "month_from": "2030-01", "amount_cents": 10000}]
        tx = [txn(date(2030 + i // 12, 1 + i % 12, 2), -9900, "Food") for i in range(25)]
        for i, t in enumerate(tx):
            plan = engine.plan_month(tx, budgets, t["date"][:7])
            self.assertEqual((plan["carried_cents"], plan["left_cents"]), (100 * i, 100 * (i + 1)))
        tx[0]["amount_cents"] = -9950
        self.assertEqual(engine.plan_month(tx, budgets, "2032-01")["carried_cents"], 2350)
        budgets += [dict(budgets[0], month_from="2031-10", rollover=0),
                    dict(budgets[0], month_from="2031-11")]
        self.assertEqual(engine.plan_month(tx, budgets, "2032-01")["carried_cents"], 200)

    def test_rollover_carries_unspent_capped_at_plan(self):
        tx = [txn(date(2030, 4, 10), -10000, "A", "dining"), txn(date(2030, 5, 10), -5000, "B", "dining")]
        p = engine.plan_month(tx, self.budgets(), "2030-06")
        dining = next(r for r in p["rows"] if r["category"] == "dining")
        self.assertEqual(dining["carried_cents"], 30000)
        self.assertEqual(dining["left_cents"], 60000)

    def test_overspend_does_not_carry_as_debt(self):
        tx = [txn(date(2030, 5, 10), -90000, "Big", "dining")]
        p = engine.plan_month(tx, self.budgets(), "2030-06")
        dining = next(r for r in p["rows"] if r["category"] == "dining")
        self.assertEqual(dining["carried_cents"], 0)
        may = engine.plan_month(tx, self.budgets(), "2030-05")
        self.assertLess(next(r for r in may["rows"] if r["category"] == "dining")["left_cents"], 0)

    def test_fixed_without_rollover(self):
        p = engine.plan_month([], self.budgets(), "2030-06")
        rent = next(r for r in p["rows"] if r["category"] == "rent")
        self.assertEqual((rent["carried_cents"], rent["left_cents"], rent["rollover"]), (0, 150000, False))

    def test_budget_effective_from(self):
        b = self.budgets() + [{"category": "dining", "month_from": "2030-06", "amount_cents": 40000, "rollover": 1}]
        self.assertEqual(engine.budget_for(b, "dining", "2030-05")["amount_cents"], 30000)
        self.assertEqual(engine.budget_for(b, "dining", "2030-06")["amount_cents"], 40000)
        self.assertIsNone(engine.budget_for(b, "dining", "2029-12"))

    def test_unplanned_listed(self):
        tx = [txn(date(2030, 6, 2), -5000, "Gas", "transport")]
        p = engine.plan_month(tx, self.budgets(), "2030-06")
        self.assertEqual(p["unplanned"], [{"category": "transport", "label": "Transport", "spent_cents": 5000}])
        self.assertEqual(p["spent_all_cents"], 5000)

    def test_suggest_rounds_up_to_5(self):
        tx = [txn(date(2030, m, 5), -12345, "A", "dining") for m in (3, 4, 5)]
        s = {x["category"]: x for x in engine.suggest_budgets(tx, AS_OF)}
        self.assertEqual(s["dining"]["amount_cents"], 12500)
        self.assertEqual(s["dining"]["rollover"], 1)

    def test_month_helpers(self):
        self.assertEqual(engine.prev_month("2030-01"), "2029-12")
        self.assertEqual(engine.next_month("2030-12"), "2031-01")

    def test_month_list_keeps_the_newest_ten_years(self):
        listed = engine.month_range([txn(date(2010, 1, 5), -500, "Old", "dining"), txn(date(2030, 6, 2), -700, "New", "dining")], AS_OF)
        self.assertEqual((len(listed), listed[0], listed[-1]), (120, "2020-07", "2030-06"))
        self.assertEqual(listed, sorted(set(listed)))
        exact = engine.month_range([txn(date(2020, 7, 1), -500, "Old", "dining")], AS_OF)
        self.assertEqual((len(exact), exact[0], exact[-1]), (120, "2020-07", "2030-06"))
        self.assertEqual(engine.month_range([], AS_OF), ["2030-06"])
        self.assertEqual(engine.month_range([txn(date(2031, 2, 1), -500, "Later", "dining")], AS_OF), ["2030-06"])

    def test_history_older_than_ten_years(self):
        recent = monthly("Cafe", -2000, 5, "dining.coffee")
        old = [txn(date(2005, 3, 2), -1500, "Old Cafe", "dining.coffee"), txn(date(2005, 3, 3), 90000, "Old Pay", "income.salary"),
               txn(date(2005, 3, 4), -4000, "Old Move", "transfer")]
        plain, ts = engine.true_spend(recent, TAX, AS_OF), engine.true_spend(old + recent, TAX, AS_OF)
        self.assertEqual((ts["current"], ts["months"][-1], len(ts["months"])), ("2030-06", "2030-06", 120))
        coffee, before = ts["nodes"]["dining.coffee"], plain["nodes"]["dining.coffee"]
        self.assertEqual(coffee["all_time_cents"], before["all_time_cents"] + 1500, "all time counts the old charge, not the old pay or transfer")
        self.assertEqual({k: v for k, v in coffee.items() if k != "all_time_cents"}, {k: v for k, v in before.items() if k != "all_time_cents"})
        self.assertEqual(ts["nodes"]["dining"]["all_time_cents"], coffee["all_time_cents"])


class CashAndSafe(unittest.TestCase):
    def test_daily_balances_walk_back(self):
        tx = [txn(AS_OF, -1000, "A"), txn(AS_OF - timedelta(days=1), 5000, "Pay", "income"), txn(AS_OF, -999, "P", pending=1)]
        hist = engine.daily_balances(10000, tx, AS_OF, days=3)
        self.assertEqual(hist, [((AS_OF - timedelta(days=2)).isoformat(), 6000), ((AS_OF - timedelta(days=1)).isoformat(), 11000), (AS_OF.isoformat(), 10000)])

    def test_daily_balances_credit_mirrored(self):
        tx = [txn(AS_OF, -2000, "Buy")]
        hist = engine.daily_balances(50000, tx, AS_OF, days=2, credit=True)
        self.assertEqual(hist[0][1], 48000)

    def test_missing_balance_is_distinct_from_an_excluded_currency(self):
        accounts = [{"account_id": "missing", "type": "depository", "currency": None, "current_cents": None},
                    {"account_id": "unknown", "type": "depository", "currency": None, "current_cents": 1000},
                    {"account_id": "euro", "type": "depository", "currency": "EUR", "current_cents": None,
                     "currency_excluded": True}]
        net = engine.net_worth(accounts)
        self.assertEqual(net["total_cents"], 0)
        self.assertEqual([e["reasons"] for e in net["exclusions"]],
                         [["balance_unavailable"], ["unsupported_currency"], ["unsupported_currency"]])

    def test_only_dollar_accounts_contribute_to_checking_and_net_worth(self):
        accounts = [{"account_id": str(code), "type": "depository", "subtype": "checking",
                     "current_cents": 10000, "available_cents": 9000, "currency": code}
                    for code in ("USD", "EUR", None, "ZZZ")]
        self.assertEqual(engine.net_worth(accounts)["total_cents"], 10000)
        self.assertEqual(engine.checking_balance(accounts, [])["posted_cents"], 10000)
        self.assertEqual(engine.safe_to_spend(accounts, [], AS_OF)["available_cents"], 9000)

    def test_incomplete_checking_keeps_only_known_dollar_contributors(self):
        def checking(key, code, cents):
            return {"account_id": key, "type": "depository", "subtype": "checking",
                    "currency": code, "current_cents": cents}

        accounts = [checking("known", "USD", 3000), checking("missing", "USD", None),
                    checking("euro", "EUR", 2000)]
        balance = engine.checking_balance(accounts, [])
        self.assertEqual(balance["excluded_account_ids"], ["missing", "euro"])
        self.assertEqual(balance["available_cents"], 3000)
        for projection in (None, {"occurrences": []}):
            safe = engine.safe_to_spend(accounts, [], AS_OF, projection=projection)
            self.assertEqual(safe["account_ids"], ["known"])
            self.assertEqual(safe["excluded_account_ids"], ["missing", "euro"])
            self.assertEqual(safe["known_safe_cents"], 3000)
            self.assertIsNone(safe["safe_cents"])
            self.assertFalse(safe["complete"])

    def test_safe_to_spend_uses_available_and_bills_before_payday(self):
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": 90000},
                    {"account_id": "s", "type": "depository", "subtype": "savings", "current_cents": 500000, "available_cents": 500000}]
        rec = [{"kind": "income", "active": True, "next_expected": (AS_OF + timedelta(days=5)).isoformat(), "typical_cents": 200000, "merchant": "Pay"},
               {"kind": "bill", "active": True, "next_expected": (AS_OF + timedelta(days=2)).isoformat(), "typical_cents": 10000, "merchant": "Power"},
               {"kind": "subscription", "active": True, "next_expected": (AS_OF + timedelta(days=9)).isoformat(), "typical_cents": 1599, "merchant": "Later"},
               {"kind": "bill", "active": False, "next_expected": None, "typical_cents": 99999, "merchant": "Old"}]
        s = engine.safe_to_spend(accounts, rec, AS_OF)
        self.assertEqual((s["safe_cents"], s["available_cents"], s["bills_cents"], s["bills_count"], s["payday_known"]), (80000, 90000, 10000, 1, True))

    def test_safe_to_spend_without_payday_uses_14_days(self):
        accounts = [{"account_id": "c", "type": "depository", "subtype": "checking", "current_cents": 100000, "available_cents": None}]
        s = engine.safe_to_spend(accounts, [], AS_OF)
        self.assertEqual((s["safe_cents"], s["payday_known"], s["until"]), (100000, False, (AS_OF + timedelta(days=14)).isoformat()))

    def test_net_worth_and_utilization(self):
        accounts = [{"account_id": "c", "name": "Chk", "type": "depository", "subtype": "checking", "current_cents": 100000},
                    {"account_id": "v", "name": "Visa", "type": "credit", "subtype": "credit card", "current_cents": 150000, "limit_cents": 500000}]
        nw = engine.net_worth(accounts)
        self.assertEqual((nw["cash_cents"], nw["cards_cents"], nw["bank_cents"], nw["total_cents"]), (100000, 150000, -50000, -50000))
        accounts += [{"account_id": "i", "type": "investment", "current_cents": 70000}, {"account_id": "l", "type": "loan", "current_cents": 20000}]
        nw = engine.net_worth(accounts)
        self.assertEqual((nw["assets_cents"], nw["liabilities_cents"], nw["total_cents"]), (170000, 170000, 0), "same fields as the Rust app")
        u = engine.utilization(accounts)
        self.assertEqual((u["pct"], u["cards"][0]["pct"]), (30.0, 30.0))


class Insights(unittest.TestCase):
    def test_subs_and_fees_each_link_to_evidence_with_a_basis(self):
        accounts = [{"account_id": "c", "type": "depository", "current_cents": 100000}]
        tx = [txn(AS_OF - timedelta(days=3), -2000, "Fee", "fees"), txn(AS_OF - timedelta(days=10), -30000, "Food", "groceries")]
        rec = [{"kind": "subscription", "active": True, "yearly_cents": 12000, "merchant": "S", "first_seen": "2029-01-01"}]
        out = engine.insights(tx, rec, accounts, AS_OF)
        kinds = [i["kind"] for i in out]
        self.assertEqual(kinds, ["subs", "fees"])
        self.assertIn("$10.00 a month", out[0]["text"])
        self.assertIn("$20.00", out[1]["text"])
        for i in out:
            self.assertTrue(i["link"].startswith("#/") and i["basis"])

    def test_pace_is_an_estimate_and_movers_scale_typical_to_the_day(self):
        tx = []
        for m in (1, 2, 3, 4, 5):
            tx.append(txn(date(2030, m, 5), -10000, "Food", "groceries"))
            tx.append(txn(date(2030, m, 25), -50000, "Food", "groceries"))
        tx += [txn(date(2030, 6, d), -10000, "Food", "groceries") for d in range(1, 7)]
        out = engine.insights(tx, [], [{"account_id": "c", "type": "depository", "current_cents": 1}], AS_OF)
        pace = next(i for i in out if i["kind"] == "pace")
        self.assertTrue(pace["estimate"])
        self.assertIn("$1,200", pace["text"])
        mover = next(i for i in out if i["kind"] == "mover")
        self.assertIn("Groceries is $500", mover["text"])
        self.assertIn("a typical month had $100 by this day", mover["text"])
        self.assertIn("category?id=groceries", mover["link"])


class InsightsStaySane(unittest.TestCase):
    """The headline of each insight is short and its numbers stay believable when the data is odd."""
    ACCT = [{"account_id": "c", "type": "depository", "current_cents": 1}]

    def history(self, income_cents=300000):
        tx = []
        for m in (1, 2, 3, 4, 5):
            tx += [txn(date(2030, m, d), -3000, "Shop", "groceries") for d in (2, 9, 16, 23)]
            tx.append(txn(date(2030, m, 1), -80000, "Rent Co", "rent"))
            tx.append(txn(date(2030, m, 6), income_cents, "Payroll", "income.pay"))
        return tx

    def test_one_large_charge_counts_once_instead_of_blowing_up_the_pace(self):
        tx = self.history()
        tx += [txn(date(2030, 6, d), -3000, "Shop", "groceries") for d in (2, 9)]
        tx.append(txn(date(2030, 6, 3), -200000, "Big Store", "shopping"))
        ts = engine.true_spend(tx, TAX, AS_OF)
        # rent at its typical month + regular groceries stretched to 30 days + the one-off once
        self.assertEqual(ts["totals"]["projection_cents"], 80000 + int(6000 * 30 / 15) + 200000)
        self.assertIn("1 charge of $200 or more ($2,000) counted once", ts["basis"]["projection"])
        pace = next(i for i in engine.insights(tx, [], self.ACCT, AS_OF, TAX, ts) if i["kind"] == "pace")
        self.assertEqual(pace["title"], "On pace for $2,920")
        self.assertEqual(pace["figures"], {"so_far_cents": 206000, "projection_cents": 292000, "typical_cents": 92000})

    def test_without_a_one_off_the_basis_names_the_line(self):
        tx = self.history() + [txn(date(2030, 6, 2), -3000, "Shop", "groceries")]
        self.assertIn("any single charge of $200 or more counts once", engine.true_spend(tx, TAX, AS_OF)["basis"]["projection"])

    def test_bills_share_of_income_hides_when_income_is_not_real(self):
        for income, shown in ((3, False), (5000, False), (60000, True), (300000, True)):
            out = engine.insights(self.history(income), [], self.ACCT, AS_OF, TAX)
            load = [i for i in out if i["kind"] == "load"]
            self.assertEqual(bool(load), shown, income)
            for i in load:
                self.assertEqual(i["figures"], {"bills_cents": 80000, "income_cents": income})
                self.assertRegex(i["title"], r"^Bills take \d+% of income$")

    def test_movers_wait_for_three_months_and_day_five(self):
        tx = [t for t in self.history() if t["date"] >= "2030-04"] + [txn(date(2030, 6, 2), -40000, "Shop", "groceries")]
        self.assertFalse([i for i in engine.insights(tx, [], self.ACCT, AS_OF, TAX) if i["kind"] == "mover"], "two months is too few")
        tx = self.history() + [txn(date(2030, 6, 2), -40000, "Shop", "groceries")]
        self.assertFalse([i for i in engine.insights(tx, [], self.ACCT, date(2030, 6, 4), TAX) if i["kind"] == "mover"], "day 4 is too early")
        mover = next(i for i in engine.insights(tx, [], self.ACCT, AS_OF, TAX) if i["kind"] == "mover")
        self.assertEqual(mover["title"], "Groceries: $340 more than usual")
        self.assertEqual(mover["figures"], {"category": "groceries", "so_far_cents": 40000, "usual_cents": 6000, "day": 15})

    def test_every_insight_has_a_short_title(self):
        tx = self.history() + [txn(date(2030, 6, 2), -40000, "Shop", "groceries"), txn(date(2030, 6, 3), -250, "Bank", "fees")]
        rec = [{"kind": "subscription", "active": True, "yearly_cents": 12000, "merchant": "S", "first_seen": "2029-01-01"}]
        out = engine.insights(tx, rec, self.ACCT, AS_OF, TAX)
        self.assertTrue({"pace", "mover", "load", "subs", "fees"} <= {i["kind"] for i in out})
        for i in out:
            self.assertLessEqual(len(i["title"].split()), 6, i["title"])
            self.assertTrue(i["text"] and i["basis"] and i["figures"])
        fees = next(i for i in out if i["kind"] == "fees")
        self.assertIn("(1 charge)", fees["text"])
        self.assertTrue(next(i for i in out if i["kind"] == "subs")["text"].startswith("1 subscription adds up"))


if __name__ == "__main__":
    unittest.main()


class CheckingBalance(unittest.TestCase):
    def test_safe_and_balance_use_only_checking(self):
        savings = {"account_id": "s", "type": "depository", "subtype": "savings", "current_cents": 200000}
        checking = dict(savings, account_id="c", subtype="checking", current_cents=3000)
        for accounts, expected in [([savings], None), ([], None), ([savings, checking], 3000)]:
            for projection in (None, {"occurrences": []}):
                safe = engine.safe_to_spend(accounts, [], AS_OF, projection=projection)
                self.assertEqual(safe["safe_cents"], expected)
                self.assertEqual(safe["complete"], expected is not None)
                self.assertEqual(safe["account_ids"], [] if expected is None else ["c"])
                self.assertIn("checking", safe["basis"])
                balance = engine.checking_balance(accounts, [])
                self.assertEqual(balance["available_cents"], safe["available_cents"])
                self.assertEqual([a["account_id"] for a in balance["accounts"]], safe["account_ids"])
                self.assertEqual(balance["complete"], safe["complete"])

    def test_available_posted_pending(self):
        accts = [{"account_id": "c1", "type": "depository", "subtype": "checking", "name": "A", "current_cents": 10000, "available_cents": 9000},
                 {"account_id": "c2", "type": "depository", "subtype": "checking", "name": "B", "current_cents": 500, "available_cents": None},
                 {"account_id": "s1", "type": "depository", "subtype": "savings", "current_cents": 99999, "available_cents": 99999}]
        txns = [{"account_id": "c1", "pending": 1, "amount_cents": -1200}, {"account_id": "c1", "pending": 1, "amount_cents": 200},
                {"account_id": "c1", "pending": 0, "amount_cents": -5000}, {"account_id": "s1", "pending": 1, "amount_cents": -7}]
        b = engine.checking_balance(accts, txns)
        self.assertEqual((b["available_cents"], b["posted_cents"], b["pending_cents"], b["pending_count"]), (9500, 10500, -1000, 2))
        self.assertEqual([a["account_id"] for a in b["accounts"]], ["c1", "c2"])
        self.assertEqual(b["accounts"][1]["available_cents"], 500)
