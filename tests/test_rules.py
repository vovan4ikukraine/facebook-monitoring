import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fbscan.config import load_config  # noqa: E402
from fbscan.db import Database  # noqa: E402
from fbscan.filters import (  # noqa: E402
    StopList,
    card_reject_reason,
    detail_reject_reason,
    estimated_distance_reject_reason,
    extract_location,
    focus_listing_text,
    listing_age_minutes,
    make_card,
    price_drop_reopen,
    read_distance,
    read_price,
)
from fbscan.messages import format_alert  # noqa: E402
from fbscan.model import SYSTEM_PROMPT, VERDICT_PROMPT, ModelError, _complete_validated, _is_transient_provider_error, _load_json, decode_evaluation, decode_verdict, store_record, stored_verdict_reason  # noqa: E402
from fbscan.pricing import compute_money, draft_message, post_filter_reason, telegram_block_reason  # noqa: E402
from fbscan.schedule import in_active_hours, report_due  # noqa: E402
from fbscan.signals import PageView, interpret_page, is_home_url  # noqa: E402
from fbscan.util import LONDON  # noqa: E402


def cfg():
    return load_config(ROOT)


def stops():
    loaded = cfg()
    return StopList(loaded.stop_words, loaded.stop_phrases)


def card(item_id, price, title="Vintage brass lamp", distance="8 miles", extra=""):
    text = f"£{price}\n{title}\nCardiff\n{distance}"
    if extra:
        text += f"\n{extra}"
    return make_card(item_id, "", text)


class FilterTests(unittest.TestCase):
    def test_price_bounds_and_shapes(self):
        self.assertEqual(read_price("£70").value, 70)
        self.assertEqual(read_price("£400").value, 400)
        self.assertEqual(read_price("£1,250").value, 1250)
        self.assertEqual(read_price("£1250").value, 1250)
        self.assertEqual(read_price("£150\n£150").value, 150)
        self.assertEqual(read_price("£450\n2019 Honda").value, 450)
        self.assertEqual(read_price("£1 250").value, 1250)
        self.assertEqual(read_price("£100 - £200").reason, "price_range")
        self.assertEqual(read_price("£100–150").reason, "price_range")
        self.assertEqual(read_price("£100–£150").reason, "price_range")
        self.assertEqual(read_price("£100 to 150").reason, "price_range")
        self.assertEqual(read_price("Free sofa").reason, "price_free")
        self.assertEqual(read_price("Price on request").reason, "price_poa")
        self.assertEqual(read_price("POA").reason, "price_poa")
        self.assertEqual(read_price("nice bike").reason, "price_unparsed")

    def test_distance_units(self):
        self.assertAlmostEqual(read_distance("8 miles"), 8)
        self.assertAlmostEqual(read_distance("22 miles"), 22)
        self.assertAlmostEqual(read_distance("10 km"), 10 * 0.621371)
        self.assertAlmostEqual(read_distance("less than 1 mile"), 0.9)

    def test_extract_facebook_location(self):
        self.assertEqual(extract_location("Listed here: Pontypridd, Mid Glamorgan"), "Pontypridd, Mid Glamorgan")
        self.assertEqual(extract_location("Размещено здесь: Pontypridd, Mid Glamorgan"), "Pontypridd, Mid Glamorgan")
        self.assertEqual(extract_location("Listed 6 weeks ago here: Caerphilly, Mid Glamorgan"), "Caerphilly, Mid Glamorgan")
        self.assertEqual(extract_location("Размещено 6 нед. назад здесь: Caerphilly, Mid Glamorgan"), "Caerphilly, Mid Glamorgan")
        self.assertIsNone(extract_location("Good condition\nCollection only"))

    def test_listing_age_requires_a_verified_age_and_enforces_24_hours(self):
        self.assertEqual(listing_age_minutes("Just listed"), 0)
        self.assertEqual(listing_age_minutes("Listed today"), 0)
        self.assertEqual(listing_age_minutes("Listed 23 hours ago"), 23 * 60)
        self.assertGreater(listing_age_minutes("Listed 1 day ago"), 24 * 60)
        self.assertEqual(listing_age_minutes("Listed 6 weeks ago"), 6 * 7 * 24 * 60)
        self.assertEqual(listing_age_minutes("Размещено 6 нед. назад"), 6 * 7 * 24 * 60)
        self.assertEqual(listing_age_minutes("Размещено 2 ч. назад"), 120)
        self.assertEqual(listing_age_minutes("Размещено сегодня"), 0)
        self.assertEqual(listing_age_minutes("Listed 2 months ago"), 2 * 30 * 24 * 60)
        self.assertIsNone(listing_age_minutes("Good condition\nCollection only"))

    def test_unlocked_is_not_locked(self):
        words = stops()
        self.assertIsNone(words.hit("Factory unlocked phone"))
        self.assertIsNotNone(words.hit("iPhone locked"))
        self.assertIsNotNone(words.hit("for parts"))
        self.assertIsNotNone(words.hit("Spares or repair"))
        self.assertIsNone(words.hit("isolation valve"))
        self.assertIsNone(words.hit("collection only"))

    def test_card_filter(self):
        loaded = cfg()
        checker = stops()
        self.assertIsNone(card_reject_reason(card("1", 70), loaded, checker))
        self.assertIsNone(card_reject_reason(card("1", 400), loaded, checker))
        self.assertEqual(card_reject_reason(card("1", 69), loaded, checker), "price_range")
        self.assertEqual(card_reject_reason(card("1", 401), loaded, checker), "price_range")
        self.assertEqual(
            card_reject_reason(card("1", 100, distance="23 miles"), loaded, checker),
            "distance",
        )
        self.assertIsNone(
            card_reject_reason(card("1", 100, distance="20 miles"), loaded, checker)
        )
        self.assertEqual(
            card_reject_reason(card("1", 100, distance="21 miles"), loaded, checker),
            "distance",
        )
        self.assertEqual(
            card_reject_reason(card("1", 100, distance="40 km"), loaded, checker),
            "distance",
        )
        self.assertEqual(
            card_reject_reason(card("1", 100, title="Lamp"), loaded, checker),
            "title_short",
        )
        self.assertEqual(
            card_reject_reason(card("1", 100, title="Locked iPhone 13"), loaded, checker),
            "stop_word",
        )
        self.assertIsNone(
            card_reject_reason(card("1", 100, title="Unlocked iPhone 13"), loaded, checker)
        )
        sold = make_card("1", "", "£100\nVintage brass lamp\nSold")
        self.assertEqual(card_reject_reason(sold, loaded, checker), "pending_or_sold")
        near = card("1", 100, distance="10 miles", extra="Collection only")
        self.assertIsNone(card_reject_reason(near, loaded, checker))
        far = card("1", 100, distance="16 miles", extra="Collection only")
        self.assertEqual(card_reject_reason(far, loaded, checker), "collection_only")
        unknown = card("1", 100, distance="", extra="Collection only")
        # The card is only queued for detail inspection; unknown distance is not accepted.
        self.assertIsNone(card_reject_reason(unknown, loaded, checker))

    def test_detail_filter_requires_distance_and_photo(self):
        loaded = cfg()
        checker = stops()
        price = read_price("£120")
        self.assertIsNone(
            detail_reject_reason("Vintage brass lamp", "Good condition", 10, 1, price, loaded, checker)
        )
        self.assertEqual(
            detail_reject_reason("Vintage brass lamp", "Good condition", None, 1, price, loaded, checker),
            "distance_unknown",
        )
        self.assertIsNone(
            detail_reject_reason(
                "Vintage brass lamp", "Good condition", None, 1, price, loaded, checker,
                allow_unknown_distance=True,
            )
        )
        self.assertEqual(
            detail_reject_reason(
                "Vintage brass lamp", "Collection only", None, 1, price, loaded, checker,
                allow_unknown_distance=True,
            ),
            None,
        )
        self.assertEqual(loaded.max_distance_miles, 20)
        self.assertEqual(loaded.max_listing_age_hours, 24)
        self.assertEqual(loaded.collection_only_max_miles, 20)
        self.assertEqual(
            detail_reject_reason("Vintage brass lamp", "Good condition", 23, 1, price, loaded, checker),
            "distance",
        )
        self.assertEqual(
            detail_reject_reason("Vintage brass lamp", "for parts", 8, 1, price, loaded, checker),
            "stop_word",
        )
        self.assertEqual(
            detail_reject_reason("Vintage brass lamp", "Collection only", 16, 1, price, loaded, checker),
            "collection_only",
        )
        self.assertIsNone(
            detail_reject_reason("Vintage brass lamp", "Collection only", 15, 1, price, loaded, checker)
        )
        self.assertEqual(
            detail_reject_reason("Vintage brass lamp", "Good", 8, 0, price, loaded, checker),
            "no_photo",
        )

    def test_related_listings_do_not_create_a_price_range(self):
        text = "£150\nVintage brass lamp\nSuggested for you\n£20 junk"
        focused = focus_listing_text(text)
        self.assertEqual(read_price(focused).value, 150)

    def test_price_drop_threshold(self):
        self.assertTrue(price_drop_reopen(100, 85, 0.10, 15))
        self.assertFalse(price_drop_reopen(100, 86, 0.10, 15))
        self.assertTrue(price_drop_reopen(200, 180, 0.10, 15))
        self.assertFalse(price_drop_reopen(200, 181, 0.10, 15))
        self.assertFalse(price_drop_reopen(100, 100, 0.10, 15))
        self.assertFalse(price_drop_reopen(100, 110, 0.10, 15))


class MoneyTests(unittest.TestCase):
    def test_local_and_ebay_formula(self):
        loaded = cfg()
        local = compute_money(210, 145, 8, "local", loaded)
        self.assertAlmostEqual(local.fuel, 4.8)
        self.assertAlmostEqual(local.net, 60.2)
        self.assertIsNone(local.offer)
        self.assertEqual(local.max_buy, 170)

        ebay = compute_money(210, 145, 8, "ebay", loaded)
        self.assertAlmostEqual(ebay.net, 33.02, places=2)
        self.assertEqual(ebay.offer, 140)
        self.assertEqual(ebay.max_buy, 140)
        self.assertEqual(
            draft_message(145, ebay.offer, loaded),
            "Hi, is this still available? Would you take £140 if I can collect today?",
        )
        either = compute_money(210, 145, 8, "either", loaded)
        self.assertAlmostEqual(either.net, local.net)
        self.assertEqual(either.fee_rate, 0)
        unknown_distance = compute_money(210, 145, None, "local", loaded)
        self.assertAlmostEqual(unknown_distance.fuel, 12.0)

    def test_offer_draft_bands(self):
        loaded = cfg()
        base = "Hi, is this still available? I can collect today."
        self.assertEqual(draft_message(145, None, loaded), base)
        self.assertEqual(draft_message(100, 97, loaded), base)
        self.assertEqual(draft_message(200, 100, loaded), base)
        self.assertIn("£120", draft_message(145, 120, loaded))

    def test_post_filter(self):
        loaded = cfg()
        ok = dict(worth_flip=True, sell=210, asking=145, net=60, confidence=0.65, liquidity="medium")
        self.assertIsNone(post_filter_reason(**ok, cfg=loaded))
        self.assertEqual(post_filter_reason(**{**ok, "worth_flip": False}, cfg=loaded), "not_worth_flip")
        self.assertEqual(post_filter_reason(**{**ok, "net": 34.99}, cfg=loaded), "low_profit")
        self.assertEqual(post_filter_reason(**{**ok, "confidence": 0.649}, cfg=loaded), "low_confidence")
        self.assertEqual(post_filter_reason(**{**ok, "liquidity": "low"}, cfg=loaded), "low_liquidity")
        self.assertEqual(post_filter_reason(**{**ok, "sell": 436}, cfg=loaded), "implausible_sell_price")
        self.assertIsNone(post_filter_reason(**{**ok, "sell": 435}, cfg=loaded))

    def test_telegram_follows_gemini_verdict(self):
        loaded = cfg()
        self.assertIsNone(telegram_block_reason(sell=210, asking=145, take=True, cfg=loaded))
        self.assertEqual(
            telegram_block_reason(sell=160, asking=145, take=False, cfg=loaded),
            "verdict_no",
        )
        self.assertEqual(
            telegram_block_reason(sell=500, asking=145, take=True, cfg=loaded),
            "implausible_sell_price",
        )

    def test_alert_shows_a_price_drop_on_the_first_line(self):
        text = format_alert(
            title="Vintage brass lamp",
            asking=145,
            sell=210,
            net=48,
            confidence=0.78,
            liquidity="medium",
            distance=None,
            location="Cardiff",
            risks=["battery health unknown"],
            red_flags=[],
            offer=120,
            url="https://www.facebook.com/marketplace/item/1/",
            draft="Hi, is this still available? Would you take £120 if I can collect today?",
            old_price=180,
        )
        self.assertTrue(text.startswith("🟢 КАНДИДАТ НА ПЕРЕПРОДАЖУ · £180 → £145"))
        self.assertIn("Предложение продавцу: до £120", text)
        self.assertIn("Местоположение продавца не удалось определить", text)
        self.assertIn("Would you take £120", text)
        self.assertIn("продал 140", text)


class SignalTests(unittest.TestCase):
    def test_session_signals(self):
        home = "https://www.facebook.com/marketplace/"
        ok = PageView(home, "Marketplace", 200, "Cardiff · 40 mi", 3)
        self.assertIsNone(interpret_page(ok, require_items=True, require_location="Cardiff"))
        self.assertEqual(
            interpret_page(
                PageView("https://www.facebook.com/login.php", "Log in", 200, "", 0),
                require_items=False,
                require_location=None,
            ),
            "login",
        )
        self.assertEqual(
            interpret_page(
                PageView("https://www.facebook.com/checkpoint/block/", "Facebook", 200, "", 0),
                require_items=False,
                require_location=None,
            ),
            "checkpoint",
        )
        self.assertEqual(
            interpret_page(
                PageView(home, "Security check", 200, "Cardiff", 2),
                require_items=False,
                require_location="Cardiff",
            ),
            "captcha",
        )
        self.assertEqual(
            interpret_page(
                PageView(home, "Marketplace", 429, "Cardiff", 2),
                require_items=False,
                require_location="Cardiff",
            ),
            "rate_limit",
        )
        self.assertEqual(
            interpret_page(
                PageView("https://www.facebook.com/", "Facebook", 200, "Cardiff", 0),
                require_items=False,
                require_location=None,
            ),
            "left",
        )
        self.assertEqual(
            interpret_page(
                PageView(home, "Marketplace", 200, "London", 4),
                require_items=False,
                require_location="Cardiff",
            ),
            "location",
        )
        self.assertEqual(
            interpret_page(
                PageView(home, "Marketplace", 200, "Cardiff", 0),
                require_items=True,
                require_location="Cardiff",
            ),
            "parse",
        )

    def test_home_url_ignores_tracking_but_keeps_a_real_feed(self):
        home = "https://www.facebook.com/marketplace/"
        self.assertTrue(is_home_url(home, home))
        self.assertTrue(is_home_url(home + "?ref=bookmark", home))
        self.assertFalse(
            is_home_url("https://www.facebook.com/marketplace/?sortBy=creation_time", home)
        )
        self.assertFalse(is_home_url("https://www.facebook.com/marketplace/cardiff/", home))


class ScheduleTests(unittest.TestCase):
    def test_window_and_report(self):
        morning = datetime(2026, 12, 6, 7, 30, tzinfo=LONDON)
        late = datetime(2026, 12, 6, 22, 30, tzinfo=LONDON)
        after = datetime(2026, 12, 6, 22, 31, tzinfo=LONDON)
        self.assertTrue(in_active_hours(False, "07:30", "22:30", after))
        self.assertTrue(in_active_hours(True, "07:30", "22:30", morning))
        self.assertTrue(in_active_hours(True, "07:30", "22:30", late))
        self.assertFalse(in_active_hours(True, "07:30", "22:30", after))
        evening = datetime(2026, 12, 6, 21, 0, tzinfo=LONDON)
        before = datetime(2026, 12, 6, 20, 59, tzinfo=LONDON)
        self.assertTrue(report_due(evening, "21:00", None))
        self.assertFalse(report_due(before, "21:00", None))
        self.assertFalse(report_due(evening, "21:00", "2026-12-06"))


class ModelParseTests(unittest.TestCase):
    def test_prompt_has_no_json_sample(self):
        self.assertNotIn("{", SYSTEM_PROMPT)
        self.assertNotIn("{", VERDICT_PROMPT)
        self.assertNotIn("gemini-2.5-flash", SYSTEM_PROMPT)
        self.assertIn("operator ledger", SYSTEM_PROMPT)
        self.assertIn("operator ledger", VERDICT_PROMPT)
        self.assertIn("русском языке", SYSTEM_PROMPT)
        self.assertIn("русском языке", VERDICT_PROMPT)

    def test_decode(self):
        raw = """
        {"worth_flip": true, "estimated_sell_price_gbp": 210, "confidence": 0.8,
         "liquidity": "Medium", "exit_channel": "local", "category_guess": "lamp",
         "reason": "clean", "risks": ["no box"], "red_flags": [], "seller_questions": ["Is battery health shown?"],
         "estimated_distance_miles": 12.5, "distance_confidence": 0.9}
        """
        parsed = decode_evaluation(raw, "gemini-3.8-flash")
        self.assertTrue(parsed.worth_flip)
        self.assertEqual(parsed.liquidity, "medium")
        self.assertEqual(parsed.risks, ["no box"])
        self.assertEqual(parsed.seller_questions, ["Is battery health shown?"])
        self.assertEqual(parsed.estimated_distance_miles, 12.5)
        self.assertEqual(parsed.distance_confidence, 0.9)
        with self.assertRaises(ModelError):
            decode_evaluation("not json", "gemini-3.8-flash")

    def test_json_parser_accepts_fences_and_surrounding_text(self):
        payload = _load_json('\ufeff```json\n{"take": true, "reason": "ok"}\n```', "gemini")
        self.assertEqual(payload, {"take": True, "reason": "ok"})
        payload = _load_json('Result: {"take": false, "reason": "no"} End.', "gemini")
        self.assertEqual(payload, {"take": False, "reason": "no"})

    def test_invalid_or_schema_mismatched_response_uses_gemini_fallback(self):
        primary_response = ('{"take": "yes", "reason": "bad type"}', "gemini-3.8-flash")
        fallback_response = ('{"take": true, "reason": "valid"}', "gemini-3.5-flash-lite")
        image = b"test-image-bytes"

        with (
            patch("fbscan.model._complete", return_value=primary_response) as complete,
            patch("fbscan.model._primary", return_value=fallback_response) as fallback,
        ):
            verdict = _complete_validated(
                cfg(), "input", [image], system="prompt",
                gemini_schema=lambda _types: None,
                max_tokens=100, decoder=decode_verdict,
            )

        self.assertTrue(verdict.take)
        complete.assert_called_once()
        fallback.assert_called_once()
        args, kwargs = fallback.call_args
        self.assertEqual(args[1], "input")
        self.assertEqual(args[2], [image])
        self.assertIn("prompt", kwargs["system"])
        self.assertIn("FORMAT CORRECTION", kwargs["system"])
        self.assertEqual(kwargs["model"], "gemini-3.5-flash-lite")
        self.assertEqual(kwargs["max_tokens"], 100)

    def test_retryable_provider_errors(self):
        self.assertTrue(_is_transient_provider_error(RuntimeError("503 UNAVAILABLE high demand")))
        self.assertTrue(_is_transient_provider_error(RuntimeError("429 RESOURCE_EXHAUSTED")))
        self.assertFalse(_is_transient_provider_error(RuntimeError("401 UNAUTHENTICATED")))

    def test_verdict_roundtrip(self):
        verdict = decode_verdict(
            '{"take": false, "reason": "margin does not cover the risks"}',
            "gemini-3.8-flash",
        )
        self.assertFalse(verdict.take)
        assessment = (
            '{"worth_flip": true, "estimated_sell_price_gbp": 210, "confidence": 0.8,'
            ' "liquidity": "medium", "exit_channel": "local", "category_guess": "lamp",'
            ' "reason": "clean", "risks": [], "red_flags": []}'
        )
        stored = store_record(assessment, verdict)
        restored = decode_evaluation(stored, "gemini-3.8-flash")
        self.assertTrue(restored.worth_flip)
        self.assertEqual(stored_verdict_reason(stored), "margin does not cover the risks")


class EstimatedDistanceTests(unittest.TestCase):
    def test_final_distance_limits_are_hard_and_unknown_is_rejected(self):
        loaded = cfg()
        self.assertIsNone(estimated_distance_reject_reason(20, False, loaded))
        self.assertEqual(estimated_distance_reject_reason(20.01, False, loaded), "distance")
        self.assertIsNone(estimated_distance_reject_reason(20, True, loaded))
        self.assertEqual(estimated_distance_reject_reason(20.01, True, loaded), "collection_only")
        self.assertEqual(estimated_distance_reject_reason(None, False, loaded), "location_unknown")
        self.assertEqual(estimated_distance_reject_reason(None, True, loaded), "location_unknown")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "scanner.db")
        self.cfg = cfg()
        self.t0 = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_location_distance_cache(self):
        self.assertEqual(self.db.get_state("missing", "fallback"), "fallback")
        self.db.set_state("kept", "value")
        self.assertEqual(self.db.get_state("kept"), "value")
        self.assertIsNone(self.db.get_location_distance("Pontypridd, Mid Glamorgan"))
        self.db.cache_location_distance("Pontypridd, Mid Glamorgan", 17.4, self.t0)
        self.assertAlmostEqual(self.db.get_location_distance("  PONTYPRIDD,   MID GLAMORGAN "), 17.4)

    def test_queue_order_price_drop_and_labels(self):
        self.assertTrue(self.db.needs_setup())
        self.db.upsert_sighting(card("1", 100), None, self.t0)
        self.db.upsert_sighting(card("2", 120), None, self.t0 + timedelta(minutes=1))
        self.db.upsert_sighting(card("3", 150), None, self.t0 + timedelta(minutes=2))
        plans = self.db.open_plans(self.t0 + timedelta(hours=1), self.cfg, 20)
        self.assertEqual([plan.listing.item_id for plan in plans], ["1", "2", "3"])

        self.db.mark_ai("1", "ai_passed", 100, 8, self.t0, reject_reason=None)
        self.db.mark_sent("1", 55, self.t0)
        self.db.upsert_sighting(card("1", 80), None, self.t0 + timedelta(hours=2))
        plans = self.db.open_plans(self.t0 + timedelta(hours=3), self.cfg, 20)
        self.assertEqual(plans[0].listing.item_id, "1")
        self.assertTrue(plans[0].is_price_drop)
        self.assertEqual([plan.listing.item_id for plan in plans[1:]], ["2", "3"])

        self.db.mark_ai("2", "ai_rejected", 120, 8, self.t0, reject_reason="low_profit")
        later = self.db.open_plans(self.t0 + timedelta(hours=3), self.cfg, 20)
        self.assertNotIn("2", [plan.listing.item_id for plan in later])

        self.assertTrue(self.db.set_user_label("3", "taken"))
        kept = self.db.get_listing("3")
        self.assertEqual(kept.status, "queued")
        self.assertEqual(kept.user_label, "taken")

        self.db.mark_model_failure("3", self.t0 + timedelta(hours=5), requeue=True)
        cooled = self.db.open_plans(self.t0 + timedelta(hours=4), self.cfg, 20)
        self.assertNotIn("3", [plan.listing.item_id for plan in cooled])
        ready = self.db.open_plans(self.t0 + timedelta(hours=6), self.cfg, 20)
        self.assertIn("3", [plan.listing.item_id for plan in ready])

    def test_price_history_and_sold_badge(self):
        self.db.upsert_sighting(card("4", 200), None, self.t0)
        self.db.upsert_sighting(card("4", 150), None, self.t0 + timedelta(minutes=5))
        row = self.db.get_listing("4")
        self.assertEqual(row.first_price, 200)
        self.assertEqual(row.last_price, 200)
        self.assertEqual(row.last_seen_price, 150)

        sold = make_card("4", "", "£150\nVintage brass lamp\nSold")
        self.db.upsert_sighting(sold, "pending_or_sold", self.t0 + timedelta(minutes=6))
        self.assertEqual(self.db.get_listing("4").status, "rejected_card")
        plans = self.db.open_plans(self.t0 + timedelta(hours=1), self.cfg, 20)
        self.assertNotIn("4", [plan.listing.item_id for plan in plans])

    def test_same_price_detail_reject_does_not_requeue(self):
        self.db.upsert_sighting(card("5", 180), None, self.t0)
        self.db.mark_rejected_detail("5", "price_range", 180, 8, self.t0)
        self.db.upsert_sighting(card("5", 180), None, self.t0 + timedelta(minutes=10))
        self.assertEqual(self.db.get_listing("5").status, "rejected_detail")
        self.db.upsert_sighting(card("5", 120), None, self.t0 + timedelta(minutes=20))
        self.assertEqual(self.db.get_listing("5").status, "queued")


if __name__ == "__main__":
    unittest.main()
