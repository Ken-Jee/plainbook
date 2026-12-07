import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from moneyhub_oss import cli, hubdb


class TrialSenderConnection(unittest.TestCase):
    def test_the_notifier_can_use_its_store_until_delivery_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            connection = hubdb.open_hub(data / 'hub.sqlite')
            connection.execute("INSERT INTO bills(label,due_day,amount_cents,variable,source,created_at,updated_at,kind,cadence,"
                               "next_date,state,confirmed_at,trial_state,trial_ends_on) VALUES"
                               "('Synthetic trial',21,999,0,'manual','x','x','subscription','monthly','2030-06-21',"
                               "'confirmed','x','confirmed','2030-06-21')")
            connection.close()
            delivered = []

            def configured(cfg, *, conn):
                class Sender:
                    name = 'webpush'

                    def send(_sender, title, body, url=None, **options):
                        self.assertEqual(conn.execute('SELECT 1').fetchone()[0], 1)
                        delivered.append(title)
                        return True
                return Sender()

            output = io.StringIO()
            with patch.dict(os.environ, MONEYHUB_DATA_DIR=str(data), MONEYHUB_NOTIFIER='webpush'), \
                    patch('moneyhub_oss.notifier.from_config', side_effect=configured), contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(['trial-push', '--now', '2030-06-15T09:30']), 0)
            result = json.loads(output.getvalue().split(' ', 1)[1])
            self.assertEqual((result['sent'], result['failed'], len(delivered)), (1, 0, 1))


if __name__ == '__main__':
    unittest.main()
