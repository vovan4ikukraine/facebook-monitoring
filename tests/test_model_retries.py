import unittest
from types import SimpleNamespace

from fbscan.model import _retry_after_seconds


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


if __name__ == "__main__":
    unittest.main()
