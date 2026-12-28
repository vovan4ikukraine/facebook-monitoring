from __future__ import annotations

import re
from dataclasses import dataclass

from fbscan.config import COLLECTION_PHRASE, Config

_KM_TO_MILES = 0.621371

_PRICE_RE = re.compile(
    r"(?:£|\bgbp\b)[^\S\n]*(\d{1,3}(?:[, ]\d{3})+|\d+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_PRICE_RANGE_RE = re.compile(
    r"(?:£|\bgbp\b)\s*\d[\d,]*(?:\.\d{1,2})?\s*(?:-|–|—|to)\s*"
    r"(?:£|\bgbp\b)?\s*\d[\d,]*(?:\.\d{1,2})?",
    re.IGNORECASE,
)
_FREE_RE = re.compile(r"\bfree\b", re.IGNORECASE)
_POA_RE = re.compile(
    r"\b(?:price on request|price on application|\bpoa\b|ask for price|contact for price)\b",
    re.IGNORECASE,
)
_UNIT_RE = r"(miles|mile|mi|kilometres|kilometre|kilometers|kilometer|km)"
_DIST_RE = re.compile(
    rf"(\d+(?:\.\d+)?)\s*{_UNIT_RE}\b",
    re.IGNORECASE,
)
_DIST_LT_RE = re.compile(
    rf"(?:less than|under|<)\s*(\d+(?:\.\d+)?)\s*{_UNIT_RE}\b",
    re.IGNORECASE,
)
_BADGE_LINE = re.compile(r"^(?:pending|sold|sale pending)$", re.IGNORECASE)
_COLLECTION_RE = re.compile(r"\bcollection\s+only\b", re.IGNORECASE)

_LOCATION_LABEL_RE = re.compile(
    r"(?:listed(?:\s+\d+\s+(?:minutes?|mins?|hours?|hrs?|days?|weeks?|months?)\s+ago)?\s+(?:in|here)|located\s+in|approx(?:imate)?\s+location|location|"
    r"размещено(?:\s+\d+\s+\S+(?:\s+\S+)?\s+назад)?\s+(?:здесь|в)|местоположение(?:\s+указано\s+приблизительно)?)"
    r"\s*[:·-]?\s*(.*)$",
    re.IGNORECASE,
)
_NOISE_LINE = re.compile(
    r"^(?:just listed|listed today|cardiff|free|pending|sold|sale pending)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PriceRead:
    value: float | None
    reason: str | None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.value is not None


@dataclass(frozen=True)
class Card:
    item_id: str
    url: str
    title: str
    price: PriceRead
    distance_miles: float | None
    pending_or_sold: bool
    raw_text: str


class StopList:
    def __init__(self, words: tuple[str, ...] | list[str], phrases: tuple[str, ...] | list[str]):
        parts: list[str] = []
        phrases_sorted = sorted((p.strip() for p in phrases if p.strip()), key=len, reverse=True)
        for phrase in phrases_sorted:
            if phrase.casefold() == COLLECTION_PHRASE:
                continue
            body = re.escape(phrase).replace(r"\ ", r"\s+")
            parts.append(rf"\b{body}\b")
        for word in words:
            word = word.strip()
            if not word or word.casefold() == COLLECTION_PHRASE:
                continue
            parts.append(rf"\b{re.escape(word)}\b")
        self._re = re.compile("|".join(parts), re.IGNORECASE) if parts else None

    def hit(self, text: str) -> str | None:
        if not self._re or not text:
            return None
        match = self._re.search(text)
        return match.group(0) if match else None


def normalize(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _number(raw: str) -> float:
    return float(raw.replace(",", "").replace(" ", ""))


def _to_miles(value: float, unit: str) -> float:
    unit = unit.lower()
    if unit.startswith("k"):
        return value * _KM_TO_MILES
    return value


def read_price(text: str) -> PriceRead:
    text = normalize(text)
    if _POA_RE.search(text):
        return PriceRead(None, "price_poa")
    if _PRICE_RANGE_RE.search(text):
        return PriceRead(None, "price_range")
    if _FREE_RE.search(text):
        return PriceRead(None, "price_free")
    values: list[float] = []
    for match in _PRICE_RE.finditer(text):
        try:
            values.append(_number(match.group(1)))
        except ValueError:
            continue
    unique = {round(v, 2) for v in values}
    if len(unique) == 1:
        return PriceRead(unique.pop(), None)
    if len(unique) > 1:
        return PriceRead(None, "price_range")
    return PriceRead(None, "price_unparsed")


def read_distance(text: str) -> float | None:
    text = normalize(text)
    less = _DIST_LT_RE.search(text)
    if less:
        miles = _to_miles(float(less.group(1)), less.group(2))
        return max(0.0, miles - 0.1)
    match = _DIST_RE.search(text)
    if not match:
        return None
    return _to_miles(float(match.group(1)), match.group(2))


def extract_location(text: str) -> str | None:
    """Extract a seller-place label from Facebook's listing details."""
    lines = normalize(text).splitlines()
    for index, line in enumerate(lines):
        match = _LOCATION_LABEL_RE.search(line.strip())
        if not match:
            continue
        value = match.group(1).strip(" \t:·-.,")
        if not value and index + 1 < len(lines):
            value = lines[index + 1].strip(" \t:·-.,")
        value = re.sub(r"\s+", " ", value).strip()
        if value and len(value) <= 120:
            return value
    return None


_AGE_RE = re.compile(
    r"\b(?:listed|posted)\s+(\d+)\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?|mo|years?|y)\s+ago\b",
    re.IGNORECASE,
)
_JUST_LISTED_RE = re.compile(
    r"\\b(?:just listed|listed today|posted today)\\b|(?:только что размещено|размещено сегодня|опубликовано сегодня)",
    re.IGNORECASE,
)
_RU_AGE_RE = re.compile(
    r"размещено\\s+(\\d+)\\s*(мин(?:\\.|ут(?:а|ы)?)?|ч(?:\\.|ас(?:а|ов)?)?|д(?:\\.|ень|ня|ней)?|нед(?:\\.|еля|ели|ель)?|мес(?:\\.|яц|яца|яцев)?|год(?:\\.|а|лет)?)\\s+назад",
    re.IGNORECASE,
)

def listing_age_minutes(text: str) -> float | None:
    """Return the advertised listing age in minutes; None means freshness is unverified."""
    normalized = normalize(text)
    if _JUST_LISTED_RE.search(normalized):
        return 0.0
    match = _AGE_RE.search(normalized)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).casefold()
        if unit.startswith("mo"):
            factor = 30 * 24 * 60
        elif unit.startswith("m"):
            factor = 1
        elif unit.startswith("h"):
            factor = 60
        elif unit.startswith("d"):
            # Facebook rounds "1 day ago"; it can already mean more than 24 hours.
            factor = 24 * 60 + 1
        elif unit.startswith("w"):
            factor = 7 * 24 * 60
        else:
            factor = 365 * 24 * 60
    else:
        match = _RU_AGE_RE.search(normalized)
        if not match:
            return None
        amount = int(match.group(1))
        unit = match.group(2).casefold()
        if unit.startswith("мин"):
            factor = 1
        elif unit.startswith("ч"):
            factor = 60
        elif unit.startswith("д"):
            # Russian Facebook day labels are rounded too.
            factor = 24 * 60 + 1
        elif unit.startswith("нед"):
            factor = 7 * 24 * 60
        elif unit.startswith("мес"):
            factor = 30 * 24 * 60
        else:
            factor = 365 * 24 * 60
    return float(amount * factor)


def has_badge(text: str) -> bool:
    for line in normalize(text).splitlines():
        if _BADGE_LINE.match(line.strip(" ·•-|")):
            return True
    return False


def has_collection_only(text: str) -> bool:
    return _COLLECTION_RE.search(normalize(text)) is not None


def estimated_distance_reject_reason(
    distance: float | None,
    collection_only: bool,
    cfg: Config,
) -> str | None:
    """Apply the hard distance limits after an estimate; unknown is never accepted."""
    if distance is None:
        return "location_unknown"
    if distance < 0:
        return "location_unknown"
    if distance is not None and distance > cfg.max_distance_miles:
        return "distance"
    if collection_only and distance > cfg.collection_only_max_miles:
        return "collection_only"
    return None


def extract_title(text: str) -> str:
    text = normalize(text)
    found: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or _NOISE_LINE.match(line.strip(" ·•-|")):
            continue
        if _BADGE_LINE.match(line.strip(" ·•-|")):
            continue
        rest = _PRICE_RE.sub(" ", line)
        rest = _DIST_RE.sub(" ", rest)
        rest = _DIST_LT_RE.sub(" ", rest)
        rest = re.sub(r"\s+", " ", rest).strip(" ·•-|,")
        if len(rest) >= 3 and not _NOISE_LINE.match(rest):
            found.append(rest)
    if found:
        return found[0][:200]
    flat = _PRICE_RE.sub(" ", text)
    flat = _DIST_RE.sub(" ", flat)
    flat = re.sub(r"\s+", " ", flat).strip()
    return flat[:200]


def collection_reject(text: str, distance: float | None, max_miles: float) -> bool:
    """Collection-only is kept only when the distance is known and within the limit."""
    if not has_collection_only(text):
        return False
    if distance is None or distance > max_miles:
        return True
    return False


def card_reject_reason(card: Card, cfg: Config, stops: StopList) -> str | None:
    if card.pending_or_sold:
        return "pending_or_sold"
    if not card.price.ok or card.price.value is None:
        return card.price.reason or "price_unparsed"
    if card.price.value < cfg.price_min or card.price.value > cfg.price_max:
        return "price_range"
    if card.distance_miles is not None and card.distance_miles > cfg.max_distance_miles:
        return "distance"
    title = card.title.strip()
    if len(title) < cfg.min_title_chars:
        return "title_short"
    if stops.hit(title):
        return "stop_word"
    # An unknown-distance collection-only card is allowed to reach the detail
    # page; it is not approved here. The detail filter still rejects it unless
    # a seller location can be estimated and the result is within 15 miles.
    if card.distance_miles is not None and has_collection_only(card.raw_text):
        if card.distance_miles > cfg.collection_only_max_miles:
            return "collection_only"
    return None


def detail_reject_reason(
    title: str,
    body: str,
    distance: float | None,
    photo_count: int,
    price: PriceRead,
    cfg: Config,
    stops: StopList,
    *,
    allow_unknown_distance: bool = False,
) -> str | None:
    if not price.ok or price.value is None:
        return price.reason or "price_unparsed"
    if price.value < cfg.price_min or price.value > cfg.price_max:
        return "price_range"
    blob = f"{title}\n{body}"
    if stops.hit(blob):
        return "stop_word"
    if has_collection_only(blob):
        if distance is None and not allow_unknown_distance:
            return "collection_only"
        if distance is not None and distance > cfg.collection_only_max_miles:
            return "collection_only"
    if distance is None and not allow_unknown_distance:
        return "distance_unknown"
    if distance is not None and distance > cfg.max_distance_miles:
        return "distance"
    if photo_count < 1:
        return "no_photo"
    return None


def price_drop_reopen(old: float | None, new: float | None, pct: float, gbp: float) -> bool:
    if old is None or new is None:
        return False
    if new >= old:
        return False
    return (old - new) >= max(old * pct, gbp)


_RELATED_RE = re.compile(
    r"\b(?:today's picks|suggested for you|related items|more from this seller)\b",
    re.IGNORECASE,
)


def focus_listing_text(text: str) -> str:
    """Keep the listing itself. Suggested items further down carry other prices."""
    text = normalize(text)
    match = _RELATED_RE.search(text)
    if match and match.start() > 8:
        text = text[: match.start()]
    return text[:4000]


def make_card(item_id: str, href: str, text: str) -> Card:
    text = normalize(text)
    price = read_price(text)
    return Card(
        item_id=item_id,
        url=canonical_item_url(item_id),
        title=extract_title(text),
        price=price,
        distance_miles=read_distance(text),
        pending_or_sold=has_badge(text),
        raw_text=text,
    )


def canonical_item_url(item_id: str) -> str:
    return f"https://www.facebook.com/marketplace/item/{item_id}/"
