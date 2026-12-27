from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from fbscan.browser import Browser, is_offline_error
from fbscan.config import Config
from fbscan.db import Database, OpenPlan
from fbscan.filters import (
    StopList,
    card_reject_reason,
    detail_reject_reason,
    estimated_distance_reject_reason,
    extract_location,
    extract_title,
    has_collection_only,
    focus_listing_text,
    make_card,
    price_drop_reopen,
    read_distance,
    read_price,
)
from fbscan.ledger import ledger_for_model
from fbscan.market import MarketSnapshot, fetch_market_snapshot, market_cache_key
from fbscan.messages import STOP_TEXT, alert_from_eval
from fbscan.model import (
    Evaluation,
    ModelError,
    decode_evaluation,
    decide,
    evaluate,
    store_record,
    stored_verdict_reason,
)
from fbscan.photos import cleanup_photos, load_listing_photos, save_listing_photos, shrink_jpeg
from fbscan.pricing import compute_money, implausible, post_filter_reason
from fbscan.signals import interpret_page
from fbscan.telegram import Telegram
from fbscan.util import parse_iso, rand_seconds, utcnow

log = logging.getLogger("fbscan")


class ScanStop(Exception):
    def __init__(
        self,
        kind: str,
        *,
        pause_minutes: float | None,
        needs_setup: bool,
        detail: str = "",
    ):
        super().__init__(kind)
        self.kind = kind
        self.pause_minutes = pause_minutes
        self.needs_setup = needs_setup
        self.detail = detail


@dataclass
class CycleStats:
    seen: int = 0
    filtered: int = 0
    opened: int = 0
    sent: int = 0
    new_ids: int = 0
    model_errors: int = 0


def stop_for(kind: str, cfg: Config, detail: str = "") -> ScanStop:
    needs_setup = kind in {"login", "location", "checkpoint", "captcha"}
    pause = None
    if kind in {"checkpoint", "captcha", "rate_limit", "left"}:
        pause = cfg.session_pause_minutes
    return ScanStop(kind, pause_minutes=pause, needs_setup=needs_setup, detail=detail)


def run_cycle(browser: Browser, db: Database, tg: Telegram, cfg: Config) -> CycleStats:
    started = utcnow()
    stats = CycleStats()
    note = ""
    try:
        _cycle_body(browser, db, tg, cfg, stats)
    except ScanStop as exc:
        note = exc.kind
        raise
    else:
        db.set_state("parse_alerted", "0")
    finally:
        finished = utcnow()
        try:
            cleanup_photos(
                cfg.photos_dir,
                lambda item_id: (listing.status if (listing := db.get_listing(item_id)) else None),
                cfg.photo_retention_days,
                time.time(),
            )
        except Exception:
            log.exception("photo cleanup")
        try:
            depth, _age = db.queue_stats(finished)
            db.add_cycle(
                started,
                finished,
                seen=stats.seen,
                filtered=stats.filtered,
                opened=stats.opened,
                sent=stats.sent,
                new_ids=stats.new_ids,
                queue_depth=depth,
                note=note,
            )
        except Exception:
            log.exception("cycle stats")
        log.info(
            "cycle seen=%s new=%s filtered=%s opened=%s sent=%s errors=%s note=%s",
            stats.seen,
            stats.new_ids,
            stats.filtered,
            stats.opened,
            stats.sent,
            stats.model_errors,
            note or "ok",
        )
    return stats


def flush_pending(db: Database, tg: Telegram, cfg: Config, now: datetime) -> int:
    sent = 0
    for listing in db.pending_sends(now):
        if price_drop_reopen(
            listing.last_opened_price,
            listing.last_seen_price,
            cfg.reeval_drop_pct,
            cfg.reeval_drop_gbp,
        ):
            continue
        if _resend(db, tg, cfg, listing):
            sent += 1
    if sent:
        db.add_cycle(
            now,
            utcnow(),
            seen=0,
            filtered=0,
            opened=0,
            sent=sent,
            new_ids=0,
            queue_depth=db.queue_stats(utcnow())[0],
            note="flush",
        )
    return sent


def _cycle_body(
    browser: Browser,
    db: Database,
    tg: Telegram,
    cfg: Config,
    stats: CycleStats,
) -> None:
    stops = StopList(cfg.stop_words, cfg.stop_phrases)
    seen_ids: set[str] = set()
    remaining = cfg.max_links_per_cycle
    home = _collect_surface(browser, cfg.marketplace_home, remaining, cfg)
    home_open = _ingest(db, cfg, stops, home, stats, seen_ids)
    remaining = cfg.max_links_per_cycle - stats.seen
    if home_open < cfg.newest_topup_threshold:
        newest = (db.get_state("newest_url") or cfg.newest_url or "").strip()
        if newest and remaining > 0:
            extra = _collect_surface(browser, newest, remaining, cfg)
            _ingest(db, cfg, stops, extra, stats, seen_ids)
        elif not newest and db.get_state("newest_missing_notified") != "1":
            tg.send_text(STOP_TEXT["newest_missing"])
            db.set_state("newest_missing_notified", "1")
    plans = db.open_plans(utcnow(), cfg, cfg.max_opens_per_cycle)
    log.info("open plan %s (drops first)", len(plans))
    for index, plan in enumerate(plans):
        if index:
            time.sleep(rand_seconds(cfg.pause_between_opens_min, cfg.pause_between_opens_max))
        _open_one(browser, db, tg, cfg, stops, plan, stats)


def _collect_surface(browser: Browser, url: str, limit: int, cfg: Config) -> list:
    if limit <= 0:
        return []
    try:
        status = browser.goto(url)
    except Exception as exc:
        raise stop_for("network", cfg, detail=str(exc)) from exc
    view = browser.view(status)
    kind = interpret_page(
        view,
        require_items=False,
        require_location=cfg.location_label,
    )
    if kind:
        raise stop_for(kind, cfg, detail=_view_detail(view))
    found = []
    seen: set[str] = set()

    def pull() -> int:
        added = 0
        for raw in browser.cards():
            item_id = str(raw.get("id") or "")
            if not item_id.isdigit() or item_id in seen:
                continue
            seen.add(item_id)
            found.append(make_card(item_id, raw.get("href") or "", raw.get("text") or ""))
            added += 1
            if len(found) >= limit:
                break
        return added

    pull()
    if not found:
        raise stop_for("parse", cfg, detail=_view_detail(view))
    stagnant = 0
    scrolls = 0
    while len(found) < limit and scrolls < cfg.max_scrolls_per_surface:
        browser.scroll()
        time.sleep(rand_seconds(cfg.pause_between_scrolls_min, cfg.pause_between_scrolls_max))
        scrolls += 1
        added = pull()
        if added == 0:
            stagnant += 1
            if stagnant >= cfg.empty_scrolls_stop:
                break
        else:
            stagnant = 0
    return found


def _ingest(
    db: Database,
    cfg: Config,
    stops: StopList,
    cards,
    stats: CycleStats,
    seen_ids: set[str],
) -> int:
    """Return how many of these cards are actually waiting to be opened."""
    eligible = 0
    for card in cards:
        if card.item_id in seen_ids:
            continue
        seen_ids.add(card.item_id)
        stats.seen += 1
        if not db.has_listing(card.item_id):
            stats.new_ids += 1
        reason = card_reject_reason(card, cfg, stops)
        if reason:
            stats.filtered += 1
        db.upsert_sighting(card, reason, utcnow())
        listing = db.get_listing(card.item_id)
        if listing is not None and _subject_to_open(listing, cfg):
            eligible += 1
    return eligible


def _subject_to_open(listing, cfg: Config) -> bool:
    cooling = parse_iso(listing.cooldown_until)
    if cooling is not None and cooling > utcnow():
        return False
    if listing.status == "queued":
        return True
    return listing.status in {"sent", "ai_rejected", "ai_passed"} and price_drop_reopen(
        listing.last_opened_price,
        listing.last_seen_price,
        cfg.reeval_drop_pct,
        cfg.reeval_drop_gbp,
    )


def _open_one(
    browser: Browser,
    db: Database,
    tg: Telegram,
    cfg: Config,
    stops: StopList,
    plan: OpenPlan,
    stats: CycleStats,
) -> None:
    listing = plan.listing
    try:
        status = browser.goto(listing.url)
    except Exception as exc:
        if is_offline_error(exc):
            raise stop_for("network", cfg, detail=str(exc)) from exc
        log.info("skip %s: %s", listing.item_id, exc)
        _cooldown(db, cfg, listing.item_id, listing.status == "queued")
        return
    view = browser.view(status)
    kind = interpret_page(view, require_items=False, require_location=None)
    if kind:
        raise stop_for(kind, cfg, detail=_view_detail(view))
    try:
        detail = browser.detail()
    except Exception as exc:
        if is_offline_error(exc):
            raise stop_for("network", cfg, detail=str(exc)) from exc
        log.info("detail failed %s: %s", listing.item_id, exc)
        _cooldown(db, cfg, listing.item_id, listing.status == "queued")
        return

    stats.opened += 1
    focused = focus_listing_text(detail.get("text") or "")
    title = (detail.get("title") or "").strip()
    if len(title) < cfg.min_title_chars:
        title = extract_title(focused) or listing.title
    price = read_price(focused[:800])
    if not price.ok:
        price = read_price(focused[:400])
    distance = read_distance(focused[:1500])
    if distance is None:
        distance = listing.distance_miles
    seller_location = extract_location(focused)
    if distance is None and seller_location:
        distance = db.get_location_distance(seller_location)
    may_estimate_distance = distance is None and bool(seller_location)
    blobs = _photos(browser, cfg, detail.get("images") or [])
    reason = detail_reject_reason(
        title,
        focused,
        distance,
        len(blobs),
        price,
        cfg,
        stops,
        allow_unknown_distance=may_estimate_distance,
    )
    asking = price.value if price.ok else listing.last_seen_price
    if reason or asking is None or (distance is None and not may_estimate_distance):
        db.mark_rejected_detail(
            listing.item_id,
            reason or "location_unknown",
            asking,
            distance,
            utcnow(),
        )
        stats.filtered += 1
        log.info("detail reject %s %s", listing.item_id, reason)
        return
    if plan.is_price_drop and not price_drop_reopen(
        listing.last_opened_price,
        asking,
        cfg.reeval_drop_pct,
        cfg.reeval_drop_gbp,
    ):
        db.mark_ai(
            listing.item_id,
            listing.status,
            asking,
            distance,
            utcnow(),
            reject_reason=listing.reject_reason,
        )
        log.info("page price did not confirm the drop %s", listing.item_id)
        return

    book = ledger_for_model(db, title=title, now=utcnow())
    try:
        result = evaluate(
            cfg,
            title=title,
            asking=asking,
            distance=distance,
            description=focused,
            images=blobs,
            ledger=book,
            location=seller_location or "",
        )
    except ModelError as exc:
        _model_failed(db, cfg, listing.item_id, listing.status, exc, stats)
        return

    stats.model_errors = 0
    market: MarketSnapshot | None = None
    if result.worth_flip and result.confidence >= cfg.min_confidence and result.estimated_sell_price_gbp > asking:
        market = _cached_market_snapshot(db, cfg, title)
        if market.sold_count < cfg.market_min_sold_comps or market.sold_median is None:
            if cfg.market_required:
                now = utcnow()
                db.add_evaluation(listing.item_id, result.model, result.raw_json, None, False, "market_data_unavailable", now)
                db.mark_ai(listing.item_id, "ai_rejected", asking, distance, now, reject_reason="market_data_unavailable")
                log.info("market research reject %s sold_count=%s errors=%s", listing.item_id, market.sold_count, market.source_errors)
                return
        else:
            try:
                result = evaluate(cfg, title=title, asking=asking, distance=distance, description=focused, images=blobs, ledger=book, location=seller_location or "", market_context=market.context())
            except ModelError as exc:
                _model_failed(db, cfg, listing.item_id, listing.status, exc, stats)
                return

    if distance is None:
        estimate = result.estimated_distance_miles
        # Model confidence is only a gate, not proof: malformed/out-of-range
        # estimates are rejected by the parser and unknown locations never pass.
        if estimate is None or result.distance_confidence < 0.80:
            db.mark_rejected_detail(listing.item_id, "location_unknown", asking, None, utcnow())
            stats.filtered += 1
            log.info("location estimate unavailable/uncertain %s (%s)", listing.item_id, seller_location)
            return
        distance = estimate
        db.cache_location_distance(seller_location, distance, utcnow())
    distance_reason = estimated_distance_reject_reason(
        distance,
        has_collection_only(focused),
        cfg,
    )
    if distance_reason:
        db.mark_rejected_detail(listing.item_id, distance_reason, asking, distance, utcnow())
        stats.filtered += 1
        return
    try:
        _finish_evaluation(
            db,
            tg,
            cfg,
            stats,
            item_id=listing.item_id,
            title=title,
            asking=asking,
            distance=distance,
            result=result,
            blobs=blobs,
            old_price=listing.last_opened_price if plan.is_price_drop else None,
            url=listing.url,
            ledger=book,
            market=market,
        )
    except ModelError as exc:
        _model_failed(db, cfg, listing.item_id, listing.status, exc, stats)


def _cached_market_snapshot(db: Database, cfg: Config, title: str) -> MarketSnapshot:
    import json
    import time

    key = market_cache_key(title)
    cached = db.get_state(key)
    if cached:
        try:
            snapshot = MarketSnapshot.from_dict(json.loads(cached))
            if time.time() - snapshot.fetched_at < cfg.market_cache_days * 86400:
                log.info("market cache hit query=%s sold=%s", snapshot.query, snapshot.sold_count)
                return snapshot
        except (TypeError, ValueError, KeyError):
            log.warning("invalid market cache entry key=%s", key)
    snapshot = fetch_market_snapshot(cfg, title)
    db.set_state(key, json.dumps(snapshot.to_dict(), ensure_ascii=False))
    log.info("market lookup query=%s sold=%s median=%s active=%s backmarket=%s", snapshot.query, snapshot.sold_count, snapshot.sold_median, snapshot.ebay_active_count, snapshot.backmarket_refurbished_min)
    return snapshot

def _finish_evaluation(
    db: Database,
    tg: Telegram,
    cfg: Config,
    stats: CycleStats,
    *,
    item_id: str,
    title: str,
    asking: float,
    distance: float,
    result: Evaluation,
    blobs: list[bytes],
    old_price: float | None,
    url: str,
    ledger: str,
    market: MarketSnapshot | None = None,
) -> None:
    money = compute_money(
        result.estimated_sell_price_gbp,
        asking,
        distance,
        result.exit_channel,
        cfg,
    )
    filter_reason = post_filter_reason(
        worth_flip=result.worth_flip, sell=result.estimated_sell_price_gbp, asking=asking,
        net=money.net, confidence=result.confidence, liquidity=result.liquidity, cfg=cfg,
    )
    if filter_reason:
        now = utcnow()
        db.add_evaluation(item_id, result.model, result.raw_json, money.net, False, filter_reason, now)
        db.mark_ai(item_id, "ai_rejected", asking, distance, now, reject_reason=filter_reason)
        log.info("post-filter reject %s reason=%s net=%.2f", item_id, filter_reason, money.net)
        return
    if implausible(result.estimated_sell_price_gbp, asking, cfg.implausible_multiple):
        now = utcnow()
        db.add_evaluation(
            item_id,
            result.model,
            result.raw_json,
            money.net,
            False,
            "implausible_sell_price",
            now,
        )
        db.mark_ai(
            item_id,
            "ai_rejected",
            asking,
            distance,
            now,
            reject_reason="implausible_sell_price",
        )
        log.info("implausible sell %s net=%.0f", item_id, money.net)
        return
    verdict = decide(
        cfg,
        title=title,
        asking=asking,
        sell=result.estimated_sell_price_gbp,
        net=money.net,
        confidence=result.confidence,
        liquidity=result.liquidity,
        channel=result.exit_channel,
        distance=distance,
        offer=money.offer,
        worth_flip=result.worth_flip,
        assessment=result.reason + (("\\n\\n" + market.context()) if market is not None else ""),
        risks=result.risks,
        red_flags=result.red_flags,
        ledger=ledger,
    )
    now = utcnow()
    db.add_evaluation(
        item_id,
        verdict.model,
        store_record(result.raw_json, verdict),
        money.net,
        verdict.take,
        None if verdict.take else "verdict_no",
        now,
    )
    if not verdict.take:
        db.mark_ai(
            item_id,
            "ai_rejected",
            asking,
            distance,
            now,
            reject_reason="verdict_no",
        )
        log.info("verdict no %s: %s", item_id, verdict.reason)
        return
    save_listing_photos(cfg.photos_dir, item_id, blobs)
    db.mark_ai(item_id, "ai_passed", asking, distance, now, reject_reason=None)
    text = alert_from_eval(
        title=title,
        asking=asking,
        sell=result.estimated_sell_price_gbp,
        confidence=result.confidence,
        liquidity=result.liquidity,
        channel=result.exit_channel,
        distance=distance,
        location=cfg.location_label,
        risks=result.risks,
        red_flags=result.red_flags,
        url=url,
        cfg=cfg,
        old_price=old_price,
        net=money.net,
        offer=money.offer,
        verdict=verdict.reason,
        market_lines=market.alert_lines() if market is not None else None,
    )
    message_id = tg.send_alert(text, blobs, item_id)
    if message_id is None:
        log.info("telegram failed, keep ai_passed %s", item_id)
        return
    db.mark_sent(item_id, message_id, utcnow())
    stats.sent += 1
    log.info("sent %s net=%.0f", item_id, money.net)


def _model_failed(
    db: Database,
    cfg: Config,
    item_id: str,
    status: str,
    exc: ModelError,
    stats: CycleStats,
) -> None:
    stats.model_errors += 1
    db.add_evaluation(
        item_id,
        exc.model,
        exc.raw,
        None,
        False,
        "model_error",
        utcnow(),
    )
    _cooldown(db, cfg, item_id, status == "queued")
    log.info("model error %s (%s/%s): %s", item_id, stats.model_errors, cfg.model_error_limit, exc)
    if stats.model_errors >= cfg.model_error_limit:
        raise stop_for("model", cfg, detail=str(exc))


def _cooldown(db: Database, cfg: Config, item_id: str, requeue: bool) -> None:
    until = utcnow() + timedelta(minutes=cfg.model_fail_cooldown_minutes)
    db.mark_model_failure(item_id, until, requeue=requeue)


def _photos(browser: Browser, cfg: Config, urls: list) -> list[bytes]:
    blobs: list[bytes] = []
    for url in urls:
        if len(blobs) >= cfg.photos_per_listing:
            break
        raw = browser.download(str(url))
        if not raw:
            continue
        try:
            blobs.append(shrink_jpeg(raw, cfg.photo_max_edge))
        except Exception:
            log.info("skip unreadable image")
    return blobs


def _resend(db: Database, tg: Telegram, cfg: Config, listing) -> bool:
    row = db.last_evaluation(listing.item_id)
    if row is None or not row.passed_post_filter:
        return False
    try:
        result = decode_evaluation(row.raw_json, row.model)
    except ModelError:
        log.exception("stored evaluation %s", listing.item_id)
        return False
    asking = listing.last_opened_price or listing.last_seen_price
    if asking is None or listing.distance_miles is None:
        return False
    money = compute_money(
        result.estimated_sell_price_gbp,
        asking,
        listing.distance_miles,
        result.exit_channel,
        cfg,
    )
    text = alert_from_eval(
        title=listing.title,
        asking=asking,
        sell=result.estimated_sell_price_gbp,
        confidence=result.confidence,
        liquidity=result.liquidity,
        channel=result.exit_channel,
        distance=listing.distance_miles,
        location=cfg.location_label,
        risks=result.risks,
        red_flags=result.red_flags,
        url=listing.url,
        cfg=cfg,
        net=money.net,
        offer=money.offer,
        verdict=stored_verdict_reason(row.raw_json),
    )
    photos = load_listing_photos(cfg.photos_dir, listing.item_id)
    message_id = tg.send_alert(text, photos, listing.item_id)
    if message_id is None:
        return False
    db.mark_sent(listing.item_id, message_id, utcnow())
    return True


def _view_detail(view) -> str:
    header = " ".join((view.header_text or "").split())[:180]
    return f"url={view.url} status={view.nav_status} items={view.item_link_count} header={header}"

