from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from moneyhub_oss import connections


class SyncAgeText(unittest.TestCase):
    def test_sync_age_reads_plainly(self):
        now = datetime(2030, 1, 10, 12, tzinfo=timezone.utc)
        cases = [
            (None, "Not synced yet"),
            ("not a time", "Sync time unknown"),
            ("2030-01-10T11:30:00Z", "Just now"),
            ("2030-01-10T11:00:00+00:00", "1 hour ago"),
            ("2030-01-10T09:00:00+00:00", "3 hours ago"),
            ("2030-01-07T12:00:00+00:00", "3 days ago"),
        ]
        with patch.object(connections, "_now", return_value=now):
            for iso, want in cases:
                with self.subTest(iso=iso):
                    self.assertEqual(connections._age_text(iso), want)


if __name__ == "__main__":
    unittest.main()
