from __future__ import annotations

import base64
import json
import logging
import re
import statistics
import time
from dataclasses import asdict, dataclass, field
from html import unescape
from urllib.error import HTTPError, URLError
from urllib.parse import quote_plus, urlencode
from urllib.request import Request, urlopen

from fbscan.config import Config

log = logging.getLogger("fbscan.market")

USER_AGENT = "Mozilla/5.0 (compatible; FacebookMonitoringBot/1.0; +https://github.com/vovan4ikukraine/facebook-monitoring)"
SOLDCOMPS_URL = "https://www.soldcomps.io/v1/sold"
EBAY_TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
BACKMARKET_SEARCH_URL = "https://www.backmarket.co.uk/en-gb/search"


@dataclass(frozen=True)
class MarketItem:
    title: str
    price_gbp: float
    condition: str = ""
    sold_at: str = ""
    url: str = ""


@dataclass
class MarketSnapshot:
    query: str
    fetched_at: float
    sold_count: int = 0
    sold_median: float | None = None
    sold_p25: float | None = None
    sold_p75: float | None = None
    sold_items: list[MarketItem] = field(default_factory=list)
    ebay_active_count: int = 0
    ebay_active_min: float | None = None
    ebay_active_median: float | None = None
    ebay_active_items: list[MarketItem] = field(default_factory=list)
    backmarket_refurbished_min: float | None = None
    backmarket_new_reference: float | None = None
    backmarket_items: list[MarketItem] = field(default_factory=list)
    source_errors: list[str] = field(default_factory=list)

    @property
    def has_sold_evidence(self) -> bool:
        return self.sold_count >= 3 and self.sold_median is not None and self.sold_median > 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "MarketSnapshot":
        data = dict(value)
        for key in ("sold_items", "ebay_active_items", "backmarket_items"):
            data[key] = [MarketItem(**item) for item in data.get(key, []) if isinstance(item, dict)]
        return cls(**data)

    def context(self) -> str:
        lines = [
            "LIVE UK MARKET RESEARCH (GBP; evidence gathered from external sources):",
            f"Search query: {self.query}",
            "IMPORTANT: sold prices are transaction evidence; active listings are asking prices, not completed sales.",
        ]
        if self.has_sold_evidence:
            p25 = self.sold_p25 if self.sold_p25 is not None else self.sold_median
            p75 = self.sold_p75 if self.sold_p75 is not None else self.sold_median
            lines.append(
                f"eBay UK sold: {self.sold_count} matching sales; median £{self.sold_median:.2f}; "
                f"middle range £{p25:.2f}–£{p75:.2f}."
            )
            for item in self.sold_items[:5]:
                lines.append(
                    f"- SOLD £{item.price_gbp:.2f} | {item.title[:130]} | "
                    f"{item.sold_at or 'date n/a'} | {item.condition or 'condition n/a'} | {item.url}"
                )
        else:
            lines.append("eBay UK sold: no verified sold-price sample available.")
        if self.ebay_active_count:
            lines.append(
                f"eBay UK active: {self.ebay_active_count} current listings; "
                f"lowest £{self.ebay_active_min:.2f}; median £{self.ebay_active_median:.2f}."
            )
            for item in self.ebay_active_items[:4]:
                lines.append(f"- ACTIVE £{item.price_gbp:.2f} | {item.title[:130]} | {item.url}")
        else:
            lines.append("eBay UK active: current asking-price sample unavailable.")
        if self.backmarket_refurbished_min is not None:
            lines.append(
                f"Back Market refurbished starting price: £{self.backmarket_refurbished_min:.2f}."
            )
        else:
            lines.append("Back Market refurbished: price unavailable.")
        if self.backmarket_new_reference is not None:
            lines.append(
                f"Back Market displayed new-price reference: £{self.backmarket_new_reference:.2f} "
                "(reference price, not guaranteed current retailer offer)."
            )
        else:
            lines.append("Back Market new-price reference: unavailable.")
        for item in self.backmarket_items[:3]:
            lines.append(f"- BACK MARKET £{item.price_gbp:.2f} | {item.title[:130]} | {item.url}")
        if self.source_errors:
            lines.append("Source notes: " + "; ".join(self.source_errors[:5]))
        lines.extend([
            "Use sold median and comparable sold examples to estimate a realistic resale price.",
            "Do not treat active asking prices or Back Market starting prices as achieved sale prices.",
            "Adjust for exact storage, model, condition, battery health, accessories and warranty. "
            "If comparables do not match, lower confidence and do not invent a price.",
        ])
        return "\n".join(lines)

    def alert_lines(self) -> list[str]:
        lines = ["📊 Рынок (UK):"]
        if self.has_sold_evidence:
            p25 = self.sold_p25 if self.sold_p25 is not None else self.sold_median
            p75 = self.sold_p75 if self.sold_p75 is not None else self.sold_median
            lines.append(
                f"eBay продано: {self.sold_count} · медиана £{self.sold_median:.0f} "
                f"(£{p25:.0f}–£{p75:.0f})"
            )
            if self.sold_items and self.sold_items[0].url:
                lines.append("Пример продажи: " + self.sold_items[0].url)
        else:
            lines.append("eBay продано: нет подтверждённой выборки")
        if self.ebay_active_count:
            lines.append(
                f"eBay сейчас (выборка до 10): от £{self.ebay_active_min:.0f} · медиана выборки £{self.ebay_active_median:.0f}"
            )
            if self.ebay_active_items and self.ebay_active_items[0].url:
                lines.append("Пример объявления: " + self.ebay_active_items[0].url)
        else:
            lines.append("eBay сейчас: нет данных")
        if self.backmarket_refurbished_min is not None:
            text = f"Back Market refurbished: от £{self.backmarket_refurbished_min:.0f}"
            if self.backmarket_new_reference is not None:
                text += f" · new ref £{self.backmarket_new_reference:.0f}"
            lines.append(text)
            if self.backmarket_items and self.backmarket_items[0].url:
                lines.append("Back Market: " + self.backmarket_items[0].url)
        else:
            lines.append("Back Market: нет данных")
        lines.append("Sold data by SoldComps.io: https://www.soldcomps.io")
        return lines


def market_cache_key(title: str) -> str:
    query = build_market_query(title)
    return "market_cache:" + re.sub(r"[^a-z0-9]+", "_", query.casefold()).strip("_")[:100]


def build_market_query(title: str) -> str:
    text = unescape(title or "").strip()
    text = re.sub(r"\b(brand new|excellent condition|good condition|used|for sale|must go|bargain|urgent sale)\b", " ", text, flags=re.I)
    text = re.sub(r"[^\w\s+.-]", " ", text)
    words = " ".join(text.split())
    return words[:90]


def fetch_market_snapshot(cfg: Config, title: str) -> MarketSnapshot:
    query = build_market_query(title)
    snapshot = MarketSnapshot(query=query, fetched_at=time.time())
    if not query:
        snapshot.source_errors.append("empty product query")
        return snapshot

    if cfg.soldcomps_api_key:
        try:
            _fetch_sold(snapshot, cfg.soldcomps_api_key, cfg.market_sold_limit)
        except Exception as exc:
            log.warning("SoldComps lookup failed: %s", type(exc).__name__)
            snapshot.source_errors.append(f"eBay sold lookup failed ({type(exc).__name__})")
    else:
        snapshot.source_errors.append("SOLDCOMPS_API_KEY not configured")

    if cfg.ebay_client_id and cfg.ebay_client_secret:
        try:
            _fetch_ebay_active(snapshot, cfg.ebay_client_id, cfg.ebay_client_secret)
        except Exception as exc:
            log.warning("eBay active lookup failed: %s", type(exc).__name__)
            snapshot.source_errors.append(f"eBay active lookup failed ({type(exc).__name__})")
    else:
        snapshot.source_errors.append("EBAY_CLIENT_ID/EBAY_CLIENT_SECRET not configured")

    try:
        _fetch_backmarket(snapshot)
    except Exception as exc:
        log.warning("Back Market lookup failed: %s", type(exc).__name__)
        snapshot.source_errors.append(f"Back Market lookup failed ({type(exc).__name__})")
    return snapshot


def _request_json(url: str, *, headers: dict | None = None, data: bytes | None = None, timeout: int = 12) -> dict:
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    request = Request(url, data=data, headers=request_headers)
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(2_000_000)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("API response is not a JSON object")
    return payload


def sold_market_query(query: str) -> str:
    """Avoid storage suffixes on numeric tokens; SoldComps matches numbers as whole tokens."""
    return re.sub(r"\b(\d+)\s*GB\b", r"\1", query, flags=re.I)


def _fetch_sold(snapshot: MarketSnapshot, api_key: str, limit: int) -> None:
    params = urlencode({
        "q": sold_market_query(snapshot.query),
        "site": "EBAY_GB",
        "condition": "used",
        "days": 90,
        "limit": max(1, min(20, int(limit))),
    })
    payload = _request_json(
        f"{SOLDCOMPS_URL}?{params}",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    stats = payload.get("stats") or {}
    total_count = int(payload.get("count") or 0)
    excluded = int(stats.get("excluded") or 0)
    snapshot.sold_count = max(0, total_count - excluded)
    if stats.get("currency") == "GBP":
        snapshot.sold_median = _positive_number(stats.get("median"))
        snapshot.sold_p25 = _positive_number(stats.get("p25"))
        snapshot.sold_p75 = _positive_number(stats.get("p75"))
    else:
        snapshot.source_errors.append("eBay sold API did not return GBP statistics")
    for raw in payload.get("items") or []:
        if not isinstance(raw, dict) or not _is_comparable_sold_item(raw):
            continue
        price = _positive_number((raw.get("sold_price") or {}).get("value"))
        currency = (raw.get("sold_price") or {}).get("currency")
        if price is None or currency != "GBP":
            continue
        snapshot.sold_items.append(MarketItem(
            title=str(raw.get("title") or ""),
            price_gbp=price,
            condition=str(raw.get("condition") or ""),
            sold_at=str(raw.get("sold_at") or ""),
            url=str(raw.get("url") or ""),
        ))


def _is_comparable_sold_item(item: dict) -> bool:
    if item.get("flags"):
        return False
    if item.get("best_offer_accepted") and not item.get("best_offer_price_known"):
        return False
    return True

def _ebay_access_token(client_id: str, client_secret: str) -> str:
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urlencode({
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }).encode()
    payload = _request_json(
        EBAY_TOKEN_URL,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=body,
    )
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("eBay OAuth token missing")
    return token


def _fetch_ebay_active(snapshot: MarketSnapshot, client_id: str, client_secret: str) -> None:
    token = _ebay_access_token(client_id, client_secret)
    params = urlencode({
        "q": snapshot.query,
        "limit": 10,
        "filter": "buyingOptions:{FIXED_PRICE},itemLocationCountry:GB",
        "sort": "price",
    })
    payload = _request_json(
        f"{EBAY_SEARCH_URL}?{params}",
        headers={"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_GB"},
    )
    prices: list[float] = []
    for raw in payload.get("itemSummaries") or []:
        if not isinstance(raw, dict):
            continue
        price = _positive_number((raw.get("price") or {}).get("value"))
        currency = (raw.get("price") or {}).get("currency")
        if price is None or currency != "GBP":
            continue
        prices.append(price)
        snapshot.ebay_active_items.append(MarketItem(
            title=str(raw.get("title") or ""),
            price_gbp=price,
            condition=str(raw.get("condition") or ""),
            url=str(raw.get("itemWebUrl") or ""),
        ))
    if prices:
        snapshot.ebay_active_count = len(prices)
        snapshot.ebay_active_min = min(prices)
        snapshot.ebay_active_median = float(statistics.median(prices))


def _fetch_backmarket(snapshot: MarketSnapshot) -> None:
    url = f"{BACKMARKET_SEARCH_URL}?{urlencode({'q': snapshot.query})}"
    request = Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-GB,en;q=0.9",
    })
    with urlopen(request, timeout=12) as response:
        html = response.read(3_000_000).decode("utf-8", errors="replace")
    products = _jsonld_products(html)
    visible_text = re.sub(r"<(script|style)\\b[^>]*>.*?</\\1>", " ", html, flags=re.I | re.S)
    visible_text = " ".join(unescape(re.sub(r"<[^>]+>", " ", visible_text)).split())
    query_terms = {word.casefold() for word in snapshot.query.split() if len(word) > 1}
    refurbished: list[float] = []
    new_refs: list[float] = []
    for product in products:
        name = str(product.get("name") or "")
        if not name:
            continue
        normalized = name.casefold()
        overlap = sum(1 for word in query_terms if word in normalized)
        if query_terms and overlap < max(1, min(2, len(query_terms))):
            continue
        offers = product.get("offers") or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if not isinstance(offers, dict):
            continue
        price = _positive_number(offers.get("price") or offers.get("lowPrice"))
        if price is None:
            continue
        condition = str(offers.get("itemCondition") or product.get("itemCondition") or "").casefold()
        item = MarketItem(
            title=name,
            price_gbp=price,
            condition=condition,
            url=str(offers.get("url") or product.get("url") or url),
        )
        snapshot.backmarket_items.append(item)
        if "new" in condition and "refurb" not in condition:
            new_refs.append(price)
        else:
            refurbished.append(price)
        position = visible_text.casefold().find(name.casefold())
        if position >= 0:
            excerpt = visible_text[position:position + 500]
            match = re.search(r"new\\s+versus\\s+£\\s*([0-9,]+(?:\\.[0-9]{2})?)", excerpt, flags=re.I)
            if match:
                reference = _positive_number(match.group(1).replace(",", ""))
                if reference is not None:
                    new_refs.append(reference)
    if refurbished:
        snapshot.backmarket_refurbished_min = min(refurbished)
    if new_refs:
        snapshot.backmarket_new_reference = min(new_refs)


def _jsonld_products(html: str) -> list[dict]:
    products: list[dict] = []
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.I | re.S,
    )
    for script in scripts:
        try:
            payload = json.loads(unescape(script.strip()))
        except (json.JSONDecodeError, TypeError):
            continue
        _walk_products(payload, products)
    return products


def _walk_products(value, output: list[dict]) -> None:
    if isinstance(value, dict):
        kind = value.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if any(str(item).casefold() == "product" for item in kinds):
            output.append(value)
        for child in value.values():
            _walk_products(child, output)
    elif isinstance(value, list):
        for child in value:
            _walk_products(child, output)


def _positive_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0 or number != number or number == float("inf"):
        return None
    return number
