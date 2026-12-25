import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fbscan.db import Database  # noqa: E402
from fbscan.filters import make_card  # noqa: E402
from fbscan.ledger import (  # noqa: E402
    book_report_line,
    book_status_line,
    handle_message,
    handle_taken,
    ledger_for_model,
    parse_operator_text,
)
from fbscan.model import attach_ledger, listing_text  # noqa: E402
from fbscan.util import iso  # noqa: E402


def card(item_id, price, title):
    return make_card(item_id, "", f"£{price}\n{title}\nCardiff\n8 miles")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "scanner.db"
        self.db = Database(self.path)
        self.t0 = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_buy_sell_and_backfill_feed_the_model(self):
        self.assertEqual(book_status_line(self.db), "")
        self.assertIsNone(handle_message(self.db, "привет", None, self.t0))
        self.assertIsNone(parse_operator_text("просто текст"))

        first = handle_message(self.db, "купил 85 Dyson V8", None, self.t0)
        self.assertIn("£85", first)
        self.assertIn("модель", first)
        second = handle_message(self.db, "купил лампа за 85,50", None, self.t0)
        self.assertNotIn("модель учитывает", second)
        self.assertIn("£85.50", second)

        holding = ledger_for_model(self.db, title="Dyson V8 Absolute", now=self.t0)
        self.assertIn("Still holding: 2", holding)
        self.assertIn("not sold yet", holding)
        self.assertNotIn("лампа", holding.split("Closest to this listing:")[1].split("Still holding:")[0])

        sold = handle_message(self.db, "продал Dyson за 70", None, self.t0 + timedelta(days=3))
        self.assertIn("−£15", sold)
        book = ledger_for_model(self.db, title="Dyson V8 Absolute", now=self.t0 + timedelta(days=3))
        closest = book.split("Closest to this listing:", 1)[1].split("Still holding:", 1)[0]
        self.assertIn("Dyson V8", closest)
        self.assertIn("held 3 days", closest)
        self.assertNotIn("лампа", closest)
        self.assertIn("cash −£15", book)

        closed = handle_message(self.db, "сделка 90 130 iPad 9", None, self.t0)
        self.assertIn("+£40", closed)
        self.assertIn("+£25", book_status_line(self.db))
        report = book_report_line(
            self.db,
            iso(self.t0 - timedelta(days=1)),
            iso(self.t0 + timedelta(days=10)),
        )
        self.assertIn("Сегодня закрыто 2", report)

        listed = handle_message(self.db, "/сделки", None, self.t0)
        self.assertIn("iPad 9", listed)
        self.assertIn("лампа", listed)

        other = Database(self.path)
        try:
            self.assertEqual(len(other.recent_closed(10)), 2)
        finally:
            other.close()

    def test_several_open_deals_need_a_number(self):
        handle_message(self.db, "/купил@scanner_bot 80 Dyson V8", None, self.t0)
        handle_message(self.db, "купил 1,250 диван", None, self.t0)
        self.assertEqual(self.db.open_trades()[1].buy_price, 1250)

        vague = handle_message(self.db, "продал 140", None, self.t0)
        self.assertIn("продал 1 140", vague)
        self.assertEqual(len(self.db.open_trades()), 2)

        handle_message(self.db, "продал 2 1400", None, self.t0)
        self.assertEqual(len(self.db.open_trades()), 1)
        self.assertEqual(self.db.recent_closed(5)[0].title, "диван")
        removed = handle_message(self.db, "отмена 1", None, self.t0)
        self.assertIn("Dyson", removed)
        self.assertEqual(self.db.open_trades(), [])
        self.assertIn("отмена 1", handle_message(self.db, "отмена", None, self.t0))

    def test_alert_reply_and_taken_button(self):
        self.db.upsert_sighting(card("9", 100, "Dyson V8"), None, self.t0)
        self.db.mark_sent("9", 77, self.t0)
        self.db.add_evaluation(
            "9",
            "gemini-3.8-flash",
            json.dumps({"assessment": {"category_guess": "vacuum"}}),
            40,
            True,
            None,
            self.t0,
        )

        asked = handle_taken(self.db, "9", self.t0)
        self.assertIn("85", asked)
        self.assertEqual(ledger_for_model(self.db, title="Dyson V8", now=self.t0), "")

        filled = handle_message(self.db, "85", 77, self.t0)
        self.assertIn("Dyson V8", filled)
        self.assertEqual(self.db.get_listing("9").user_label, "taken")
        trade = self.db.find_open_by_item("9")
        self.assertEqual(trade.buy_price, 85)
        seen = ledger_for_model(self.db, title="Another Dyson", now=self.t0)
        self.assertIn("(vacuum)", seen)
        self.assertIn("not sold yet", seen)

        again = handle_taken(self.db, "9", self.t0)
        self.assertIn("Уже записано", again)
        handle_message(self.db, "продал 150", 77, self.t0 + timedelta(days=1))
        closed = self.db.recent_closed(1)[0]
        self.assertEqual(closed.sell_price, 150)
        self.assertEqual(closed.item_id, "9")
        self.assertIsNone(self.db.find_open_by_item("9"))

    def test_stray_price_and_rejected_amounts(self):
        self.assertIsNone(handle_message(self.db, "85", None, self.t0))
        self.assertIn("100000", handle_message(self.db, "купил 200000 лампа", None, self.t0))
        self.assertEqual(self.db.open_trades(), [])
        self.assertIn("что купил", handle_message(self.db, "купил 85", None, self.t0))

    def test_listing_text_keeps_the_ledger_beside_the_facts(self):
        plain = listing_text("Lamp", 100, 8, "brass")
        self.assertNotIn("Operator ledger", plain)
        self.assertEqual(attach_ledger("Price", "  "), "Price")
        booked = listing_text("Lamp", 100, 8, "brass", "Operator ledger\n- lamp: paid £80")
        self.assertTrue(booked.endswith("Operator ledger\n- lamp: paid £80"))
        self.assertIn("Asking price GBP: 100", booked)


if __name__ == "__main__":
    unittest.main()
