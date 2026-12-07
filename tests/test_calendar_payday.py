import unittest
from datetime import date

from moneyhub_oss import planner


class CalendarPayday(unittest.TestCase):
    def test_a_future_calendar_has_no_previous_payday_or_known_amount(self):
        result = planner.pay_series([], [], [],
                                    {"anchor": "2030-07-05", "cadence": "weekly"}, date(2030, 6, 15))
        self.assertTrue(result["needs_pay"])
        self.assertEqual(len(result["active"]), 1)
        payday = result["active"][0]
        self.assertEqual(payday["next"], "2030-06-21")
        self.assertIsNone(payday["last"])
        self.assertIsNone(payday["amount_cents"])
        self.assertTrue(payday["approx"])
