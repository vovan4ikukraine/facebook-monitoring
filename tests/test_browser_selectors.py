import unittest

from fbscan.browser import _DETAIL_JS


class ListingPhotoSelectorTests(unittest.TestCase):
    def test_photo_extraction_is_scoped_and_filters_recommendations(self):
        self.assertIn("const root = dialog || main", _DETAIL_JS)
        self.assertIn("node.querySelector('h1')", _DETAIL_JS)
        self.assertIn("suggested for you", _DETAIL_JS)
        self.assertIn("related items", _DETAIL_JS)
        self.assertIn("more from this seller", _DETAIL_JS)
        self.assertIn("node.closest('a[href*=\"/marketplace/item/\"]')", _DETAIL_JS)
        self.assertIn("img.naturalWidth", _DETAIL_JS)


if __name__ == "__main__":
    unittest.main()
