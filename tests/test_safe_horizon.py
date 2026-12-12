import unittest
from datetime import date, timedelta

from moneyhub_oss import engine, planner


class SafeHorizon(unittest.TestCase):
    day = date(2030, 6, 15)
    accounts = [{'account_id': 'synthetic-checking', 'type': 'depository', 'subtype': 'checking',
                 'available_cents': 10000, 'current_cents': 10000}]

    def occurrence(self, offset, amount):
        stamp = (self.day + timedelta(days=offset)).isoformat()
        return {'key': 'bill:' + str(offset), 'bill_id': offset, 'label': 'Synthetic bill', 'kind': 'bill',
                'date': stamp, 'orig_date': stamp, 'amount_cents': amount, 'column': 'current',
                'checking': True, 'source': 'listed'}

    def compute(self, future=None, next_payday=None):
        later = self.occurrence(30, 2000)
        later.update(future or {})
        return engine.safe_to_spend(self.accounts, [], self.day,
                                    projection={'occurrences': [self.occurrence(1, 1000), later]},
                                    next_payday=next_payday)

    def test_no_future_payday_limits_unassigned_bills_to_the_stated_window(self):
        result = self.compute()
        self.assertEqual((result['safe_cents'], result['bills_cents'], result['bills_count']), (9000, 1000, 1))
        self.assertEqual(result['until'], '2030-06-29')
        self.assertFalse(result['payday_known'])

    def test_current_paycheck_assignments_remain_authoritative_when_paydays_exist(self):
        result = self.compute(next_payday=self.day + timedelta(days=5))
        self.assertEqual((result['safe_cents'], result['bills_cents']), (7000, 3000))

    def test_late_bills_and_explicit_moves_stay_reserved_without_a_future_payday(self):
        for move in ({'late': True}, {'paycheck': 'paid'}, {'paycheck': '2030-06-20'}):
            with self.subTest(move=move):
                self.assertEqual(self.compute(move)['safe_cents'], 7000)

    def test_numeric_offsets_do_not_extend_a_window_without_payday_columns(self):
        for move in ('0', '+1', '-1'):
            with self.subTest(move=move):
                self.assertEqual(self.compute({'paycheck': move})['safe_cents'], 9000)

    def test_missing_checking_makes_carry_unavailable(self):
        projection = {"occurrences": []}
        safe = engine.safe_to_spend([], [], self.day, projection=projection)
        days = [{"date": "2030-06-20", "pay_cents": 8000, "pay_known": True, "approx": False, "series": [], "rules": []}]
        plan = planner.forecast(projection, days, safe, 1, True)
        self.assertIsNone(plan["current"]["safe_cents"])
        self.assertEqual(plan["current"]["state"], "incomplete")
        self.assertIsNone(plan["columns"][0]["left_cents"])
        self.assertFalse(plan["columns"][0]["carry_complete"])
        self.assertEqual(planner.forecast(projection, days, safe, 1, False)["columns"][0]["left_cents"], 8000)

    def test_current_planner_rows_match_safe_bills_without_a_future_payday(self):
        occurrences = [self.occurrence(1, 1000), self.occurrence(30, 2000)]
        for row in occurrences:
            row.update(estimate=False, uncertain=False, rules=[], series_key=None)
        projection = {'occurrences': occurrences}
        safe = engine.safe_to_spend(self.accounts, [], self.day, projection=projection)
        current = planner.forecast(projection, [], safe, 0, False)['current']
        self.assertEqual(len(current['bills']), 1)
        self.assertEqual(current['bills'][0]['amount_cents'], safe['bills_cents'])
        self.assertEqual(current['safe_cents'], safe['safe_cents'])
