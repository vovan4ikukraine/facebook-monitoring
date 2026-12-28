from __future__ import annotations

import math
from dataclasses import dataclass

from fbscan.config import Config


@dataclass(frozen=True)
class Money:
    net: float
    offer: int | None
    fee_rate: float
    fee_fixed: float
    fuel: float
    max_buy: int | None = None


def channel_fees(channel: str, cfg: Config) -> tuple[float, float]:
    if channel == "ebay":
        return cfg.ebay_fee_rate, cfg.ebay_fee_fixed
    return 0.0, 0.0


def fuel_cost(distance_miles: float | None, cfg: Config) -> float:
    # Unknown distance is costed at the full configured radius, never as free fuel.
    effective_distance = cfg.max_distance_miles if distance_miles is None else distance_miles
    return effective_distance * 2 * cfg.fuel_per_mile


def compute_money(sell: float, asking: float, distance_miles: float | None, channel: str, cfg: Config) -> Money:
    rate, fixed = channel_fees(channel, cfg)
    fuel = fuel_cost(distance_miles, cfg)
    net = sell * (1 - rate) - fixed - asking - fuel
    raw_offer = sell * (1 - rate) - fixed - fuel - cfg.min_net_profit
    floored = math.floor(raw_offer / cfg.offer_round_to) * cfg.offer_round_to
    max_buy: int | None = int(floored) if floored > 0 else None
    offer = max_buy
    if offer is not None and offer >= asking:
        offer = None
    return Money(net=net, offer=offer, fee_rate=rate, fee_fixed=fixed, fuel=fuel, max_buy=max_buy)


def implausible(sell: float, asking: float, multiple: float) -> bool:
    if asking <= 0:
        return True
    return sell > asking * multiple


def telegram_block_reason(*, sell: float, asking: float, take: bool, cfg: Config) -> str | None:
    """Telegram is sent only when Gemini's overall verdict is to take the listing."""
    if implausible(sell, asking, cfg.implausible_multiple):
        return "implausible_sell_price"
    if not take:
        return "verdict_no"
    return None


def post_filter_reason(
    *,
    worth_flip: bool,
    sell: float,
    asking: float,
    net: float,
    confidence: float,
    liquidity: str,
    cfg: Config,
) -> str | None:
    if implausible(sell, asking, cfg.implausible_multiple):
        return "implausible_sell_price"
    if not worth_flip:
        return "not_worth_flip"
    if net < cfg.min_net_profit:
        return "low_profit"
    if confidence < cfg.min_confidence:
        return "low_confidence"
    if liquidity == "low":
        return "low_liquidity"
    return None


def draft_message(asking: float, offer: int | None, cfg: Config) -> str:
    base = "Hi, is this still available? I can collect today."
    if offer is None or asking <= 0:
        return base
    ratio = offer / asking
    if ratio >= cfg.offer_no_haggle_ratio or ratio < cfg.offer_hide_ratio:
        return base
    return f"Hi, is this still available? Would you take £{offer} if I can collect today?"
