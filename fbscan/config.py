from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

RETIRED_MODELS = {"gemini-2.5-flash"}
COLLECTION_PHRASE = "collection only"


@dataclass(frozen=True)
class Config:
    root: Path
    max_opens_per_cycle: int
    max_links_per_cycle: int
    max_scrolls_per_surface: int
    empty_scrolls_stop: int
    newest_topup_threshold: int
    price_min: float
    price_max: float
    max_distance_miles: float
    collection_only_max_miles: float
    min_title_chars: int
    min_net_profit: float
    min_confidence: float
    implausible_multiple: float
    reeval_drop_pct: float
    reeval_drop_gbp: float
    pause_between_cycles_min: float
    pause_between_cycles_max: float
    pause_between_opens_min: float
    pause_between_opens_max: float
    pause_between_scrolls_min: float
    pause_between_scrolls_max: float
    session_pause_minutes: float
    model_error_limit: int
    model_fail_cooldown_minutes: float
    photos_per_listing: int
    photo_max_edge: int
    photo_retention_days: int
    active_hours_enabled: bool
    active_hours_start: str
    active_hours_end: str
    timezone: str
    daily_report_time: str
    queue_warn_minutes: float
    ebay_fee_rate: float
    ebay_fee_fixed: float
    fuel_per_mile: float
    offer_no_haggle_ratio: float
    offer_hide_ratio: float
    offer_round_to: int
    primary_model: str
    fallback_model: str
    marketplace_home: str
    newest_url: str
    location_label: str
    chrome_profile_dir: Path
    db_path: Path
    photos_dir: Path
    stop_words: tuple[str, ...]
    stop_phrases: tuple[str, ...]
    telegram_token: str
    telegram_chat_id: str
    gemini_api_key: str
    soldcomps_api_key: str
    ebay_client_id: str
    ebay_client_secret: str
    market_cache_days: int
    market_sold_limit: int
    market_min_sold_comps: int
    market_required: bool

    def with_newest_url(self, url: str) -> Config:
        return Config(**{**self.__dict__, "newest_url": url})


def _req(raw: dict, key: str):
    if key not in raw:
        raise SystemExit(f"В config.yaml нет поля {key}")
    return raw[key]


def _path(root: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return path


def load_config(root: Path) -> Config:
    load_dotenv(root / ".env")
    path = root / "config.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    words = tuple(str(w).strip() for w in raw.get("stop_words", []) if str(w).strip())
    phrases = tuple(str(w).strip() for w in raw.get("stop_phrases", []) if str(w).strip())
    primary = str(_req(raw, "primary_model")).strip()
    if primary in RETIRED_MODELS:
        raise SystemExit(
            f"{primary} снят. Укажите другую основную модель в config.yaml "
            "(спека: gemini-3.8-flash)."
        )
    return Config(
        root=root,
        max_opens_per_cycle=int(_req(raw, "max_opens_per_cycle")),
        max_links_per_cycle=int(_req(raw, "max_links_per_cycle")),
        max_scrolls_per_surface=int(_req(raw, "max_scrolls_per_surface")),
        empty_scrolls_stop=int(_req(raw, "empty_scrolls_stop")),
        newest_topup_threshold=int(_req(raw, "newest_topup_threshold")),
        price_min=float(_req(raw, "price_min")),
        price_max=float(_req(raw, "price_max")),
        max_distance_miles=float(_req(raw, "max_distance_miles")),
        collection_only_max_miles=float(_req(raw, "collection_only_max_miles")),
        min_title_chars=int(_req(raw, "min_title_chars")),
        min_net_profit=float(_req(raw, "min_net_profit")),
        min_confidence=float(_req(raw, "min_confidence")),
        implausible_multiple=float(_req(raw, "implausible_multiple")),
        reeval_drop_pct=float(_req(raw, "reeval_drop_pct")),
        reeval_drop_gbp=float(_req(raw, "reeval_drop_gbp")),
        pause_between_cycles_min=float(_req(raw, "pause_between_cycles_min")),
        pause_between_cycles_max=float(_req(raw, "pause_between_cycles_max")),
        pause_between_opens_min=float(_req(raw, "pause_between_opens_min")),
        pause_between_opens_max=float(_req(raw, "pause_between_opens_max")),
        pause_between_scrolls_min=float(_req(raw, "pause_between_scrolls_min")),
        pause_between_scrolls_max=float(_req(raw, "pause_between_scrolls_max")),
        session_pause_minutes=float(_req(raw, "session_pause_minutes")),
        model_error_limit=int(_req(raw, "model_error_limit")),
        model_fail_cooldown_minutes=float(_req(raw, "model_fail_cooldown_minutes")),
        photos_per_listing=int(_req(raw, "photos_per_listing")),
        photo_max_edge=int(_req(raw, "photo_max_edge")),
        photo_retention_days=int(_req(raw, "photo_retention_days")),
        active_hours_enabled=bool(_req(raw, "active_hours_enabled")),
        active_hours_start=str(_req(raw, "active_hours_start")),
        active_hours_end=str(_req(raw, "active_hours_end")),
        timezone=str(_req(raw, "timezone")),
        daily_report_time=str(_req(raw, "daily_report_time")),
        queue_warn_minutes=float(_req(raw, "queue_warn_minutes")),
        ebay_fee_rate=float(_req(raw, "ebay_fee_rate")),
        ebay_fee_fixed=float(_req(raw, "ebay_fee_fixed")),
        fuel_per_mile=float(_req(raw, "fuel_per_mile")),
        offer_no_haggle_ratio=float(_req(raw, "offer_no_haggle_ratio")),
        offer_hide_ratio=float(_req(raw, "offer_hide_ratio")),
        offer_round_to=int(_req(raw, "offer_round_to")),
        primary_model=primary,
        fallback_model=str(_req(raw, "fallback_model")).strip(),
        marketplace_home=str(_req(raw, "marketplace_home")).strip(),
        newest_url=str(raw.get("newest_url") or "").strip(),
        location_label=str(_req(raw, "location_label")).strip(),
        chrome_profile_dir=_path(root, str(_req(raw, "chrome_profile_dir"))),
        db_path=_path(root, str(_req(raw, "db_path"))),
        photos_dir=_path(root, str(_req(raw, "photos_dir"))),
        stop_words=words,
        stop_phrases=phrases,
        telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        soldcomps_api_key=os.environ.get("SOLDCOMPS_API_KEY", "").strip(),
        ebay_client_id=os.environ.get("EBAY_CLIENT_ID", "").strip(),
        ebay_client_secret=os.environ.get("EBAY_CLIENT_SECRET", "").strip(),
        market_cache_days=int(_req(raw, "market_cache_days")),
        market_sold_limit=int(_req(raw, "market_sold_limit")),
        market_min_sold_comps=int(_req(raw, "market_min_sold_comps")),
        market_required=bool(_req(raw, "market_required")),
    )


def require_secrets(cfg: Config) -> None:
    missing = []
    if not cfg.telegram_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not cfg.telegram_chat_id:
        missing.append("TELEGRAM_CHAT_ID")
    if not cfg.gemini_api_key:
        missing.append("GEMINI_API_KEY")
    if cfg.market_required and not cfg.soldcomps_api_key:
        missing.append("SOLDCOMPS_API_KEY (required when market_required is true)")
    if cfg.market_required and not (cfg.ebay_client_id and cfg.ebay_client_secret):
        missing.append("EBAY_CLIENT_ID and EBAY_CLIENT_SECRET (required for current eBay prices)")
    if missing:
        raise SystemExit("В .env не хватает: " + ", ".join(missing))


def write_newest_url(root: Path, url: str) -> None:
    path = root / "config.yaml"
    text = path.read_text(encoding="utf-8")
    line = "newest_url: " + json.dumps(url, ensure_ascii=False)
    if re.search(r"(?m)^newest_url:", text):
        text = re.sub(r"(?m)^newest_url:.*$", line, text, count=1)
    else:
        if not text.endswith("\n"):
            text += "\n"
        text += line + "\n"
    path.write_text(text, encoding="utf-8")
