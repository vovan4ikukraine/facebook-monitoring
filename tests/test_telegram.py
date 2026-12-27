import tempfile
import unittest
from pathlib import Path

from fbscan.db import Database
from fbscan.telegram import Telegram


class TelegramPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "scanner.db"
        self.db = Database(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_update_is_processed_once_across_restart(self):
        handled = []
        first = Telegram("token", "123", lambda *_: True, lambda: "", db=self.db)
        first._handle = lambda update: handled.append(update["update_id"])
        update = {"update_id": 7001, "message": {"text": "/status"}}
        first._process_update(update)

        self.assertEqual(handled, [7001])
        self.assertEqual(self.db.get_state("telegram_update_offset"), "7002")

        # Reopen the same SQLite file to simulate a real process restart.
        self.db.close()
        self.db = Database(self.db_path)
        restarted = Telegram("token", "123", lambda *_: True, lambda: "", db=self.db)
        restarted._handle = lambda item: handled.append(item["update_id"])
        restarted._process_update(update)

        self.assertEqual(handled, [7001])
        self.assertEqual(restarted._offset, 7002)

    def test_distinct_updates_are_not_dropped(self):
        handled = []
        tg = Telegram("token", "123", lambda *_: True, lambda: "", db=self.db)
        tg._handle = lambda update: handled.append(update["update_id"])
        tg._process_update({"update_id": 10})
        tg._process_update({"update_id": 11})
        self.assertEqual(handled, [10, 11])
        self.assertEqual(self.db.get_state("telegram_update_offset"), "12")


if __name__ == "__main__":
    unittest.main()
