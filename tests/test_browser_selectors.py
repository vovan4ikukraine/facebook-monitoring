import unittest

from fbscan.browser import _DETAIL_JS, _is_already_closed_error


class ListingPhotoSelectorTests(unittest.TestCase):
    def test_photo_extraction_is_scoped_and_filters_recommendations(self):
        self.assertIn("const root = dialog || main", _DETAIL_JS)
        self.assertIn("node.querySelector('h1')", _DETAIL_JS)
        self.assertIn("suggested for you", _DETAIL_JS)
        self.assertIn("related items", _DETAIL_JS)
        self.assertIn("more from this seller", _DETAIL_JS)
        self.assertIn("img.closest('a[href*=\"/marketplace/item/\"]')", _DETAIL_JS)
        self.assertIn("img.naturalWidth", _DETAIL_JS)

    def test_shutdown_recognizes_already_closed_playwright_driver(self):
        self.assertTrue(
            _is_already_closed_error(
                Exception("Connection closed while reading from the driver")
            )
        )
        self.assertTrue(
            _is_already_closed_error(
                Exception("BrowserContext.close: Target page, context or browser has been closed")
            )
        )
        self.assertFalse(_is_already_closed_error(Exception("unexpected failure")))


if __name__ == "__main__":
    unittest.main()
