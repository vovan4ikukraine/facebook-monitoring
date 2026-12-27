import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fbscan.market import (  # noqa: E402
    MarketItem,
    MarketSnapshot,
    _jsonld_products,
    _is_comparable_sold_item,
    _positive_number,
    build_market_query,
    market_cache_key,
    sold_market_query,
)
from fbscan.messages import format_alert


class MarketResearchTests(unittest.TestCase):
    def test_market_query_removes_listing_fluff_but_keeps_model_details(self):
        query = build_market_query("Apple iPhone 15 Plus 128GB - Excellent condition - must go!")
        self.assertIn("iPhone 15 Plus 128GB", query)
        self.assertNotIn("excellent condition", query.casefold())
        self.assertNotIn("must go", query.casefold())

    def test_sold_query_normalizes_storage_number_for_matching(self):
        self.assertEqual(sold_market_query("iPhone 15 Plus 128GB"), "iPhone 15 Plus 128")

    def test_cache_key_is_stable_and_nonempty(self):
        self.assertEqual(
            market_cache_key("iPhone 15 Plus 128GB"),
            market_cache_key(" iPhone   15 Plus 128GB "),
        )
        self.assertTrue(market_cache_key("iPhone 15 Plus"))

    def test_jsonld_extracts_product_and_offer(self):
        html = '''
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "Product",
          "name": "Apple iPhone 15 Plus 128GB",
          "offers": {
            "@type": "Offer",
            "price": "389.00",
            "priceCurrency": "GBP",
            "itemCondition": "https://schema.org/RefurbishedCondition",
            "url": "https://www.backmarket.co.uk/en-gb/p/example"
          }
        }
        </script>
        '''
        products = _jsonld_products(html)
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["name"], "Apple iPhone 15 Plus 128GB")
        self.assertEqual(products[0]["offers"]["price"], "389.00")

    def test_snapshot_context_distinguishes_sold_from_active_prices(self):
        snapshot = MarketSnapshot(
            query="iPhone 15 Plus 128GB",
            fetched_at=1_800_000_000,
            sold_count=12,
            sold_median=310,
            sold_p25=285,
            sold_p75=335,
            sold_items=[MarketItem("iPhone 15 Plus 128GB", 305, "Pre-Owned", "2026-12-20", "https://ebay.co.uk/item/1")],
            ebay_active_count=5,
            ebay_active_min=330,
            ebay_active_median=360,
            backmarket_refurbished_min=389,
            backmarket_new_reference=799,
            backmarket_items=[MarketItem("iPhone 15 Plus 128GB refurbished", 389, "refurbished", "", "https://backmarket.co.uk/item/1")],
        )
        context = snapshot.context()
        self.assertIn("SOLD £305.00", context)
        self.assertIn("eBay UK active", context)
        self.assertIn("asking prices, not completed sales", context)
        self.assertIn("Back Market displayed new-price reference", context)
        self.assertIn("BACK MARKET £389.00", context)
        self.assertTrue(snapshot.has_sold_evidence)
        restored = MarketSnapshot.from_dict(snapshot.to_dict())
        self.assertEqual(restored.sold_items[0].price_gbp, 305)

    def test_sold_samples_exclude_flagged_and_hidden_best_offer_prices(self):
        self.assertTrue(_is_comparable_sold_item({"flags": [], "best_offer_accepted": True, "best_offer_price_known": True}))
        self.assertFalse(_is_comparable_sold_item({"flags": ["for_parts"]}))
        self.assertFalse(_is_comparable_sold_item({"flags": [], "best_offer_accepted": True, "best_offer_price_known": False}))
        self.assertTrue(_is_comparable_sold_item({"flags": []}))
    def test_alert_includes_cost_breakdown_and_seller_questions(self):
        message = format_alert(
            title="iPhone 15 Plus 128GB", asking=100, sell=180, net=50,
            confidence=0.9, liquidity="high", distance=5, location="Cardiff",
            risks=[], red_flags=[], offer=95, url="https://example.com", draft="Is it available?",
            fee_rate=0.128, fee_fixed=0.30, fuel=3.0, max_buy=120,
            seller_questions=["What is the battery health?", "Any faults?"]
        )
        self.assertIn("Net profit", message)
        self.assertIn("Fees", message)
        self.assertIn("Fuel", message)
        self.assertIn("Max buy price", message)
        self.assertIn("What is the battery health?", message)
        self.assertIn("Any faults?", message)
    def test_invalid_or_non_positive_prices_are_ignored(self):
        self.assertEqual(_positive_number("12.50"), 12.5)
        self.assertIsNone(_positive_number("not a price"))
        self.assertIsNone(_positive_number(0))
        self.assertIsNone(_positive_number(-1))


if __name__ == "__main__":
    unittest.main()
