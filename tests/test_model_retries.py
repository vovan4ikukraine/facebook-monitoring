import unittest
from types import SimpleNamespace

import fbscan.model as model
from fbscan.model import _primary_circuit_remaining, _retry_after_seconds, _trip_primary_circuit


class RetryAfterTests(unittest.TestCase):
    def test_reads_numeric_retry_after_header(self):
        exc = SimpleNamespace(
            response=SimpleNamespace(headers={"Retry-After": "12"})
        )
        self.assertEqual(_retry_after_seconds(exc), 12.0)

    def test_returns_none_when_header_is_missing(self):
        exc = SimpleNamespace(response=SimpleNamespace(headers={}))
        self.assertIsNone(_retry_after_seconds(exc))

    def test_returns_none_for_non_numeric_header(self):
        exc = SimpleNamespace(
            response=SimpleNamespace(headers={"Retry-After": "tomorrow"})
        )
        self.assertIsNone(_retry_after_seconds(exc))

    def test_returns_none_when_response_is_not_exposed(self):
        self.assertIsNone(_retry_after_seconds(RuntimeError("503 unavailable")))

    def test_primary_circuit_opens_and_reports_remaining_time(self):
        old_until = model._PRIMARY_COOLDOWN_UNTIL
        old_reason = model._PRIMARY_COOLDOWN_REASON
        try:
            model._PRIMARY_COOLDOWN_UNTIL = 0.0
            remaining = _trip_primary_circuit(600, "HTTP 429")
            self.assertGreater(remaining, 590)
            self.assertLessEqual(remaining, 600)
            self.assertEqual(model._PRIMARY_COOLDOWN_REASON, "HTTP 429")
        finally:
            model._PRIMARY_COOLDOWN_UNTIL = old_until
            model._PRIMARY_COOLDOWN_REASON = old_reason


if __name__ == "__main__":
    unittest.main()
