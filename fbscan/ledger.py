"""Operator buy/sell book.

Telegram text is parsed here. Closed and open deals are stored in SQLite and
turned into a short ledger that the model sees with each listing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime

from fbscan.db import Database, Trade
from fbscan.util import iso, money, parse_iso

_WAIT_KEY = "trade_wait"
_HINT_KEY = "trade_model_hint"
_RANGE = "Цена должна быть от 1 до 100000 фунтов."
_HELP = (
    "Как записывать:\n"
    "купил 85 Dyson V8\n"
    "купил Dyson V8 за 85\n"
    "продал 140\n"
    "продал 1 140\n"
    "сделка 60 95 Dyson V7\n"
    "На алерте можно нажать «Взял» и ответить ценой.\n"
    "Открытую позицию снимает: отмена 1\n"
    "Список: сделки"
)

_BUY = {"купил", "купила", "buy", "взял", "взяла"}
_SELL = {"продал", "продала", "sold", "sell"}
_FLIP = {"сделка", "сделку", "deal", "flip"}
_LIST = {"сделки", "deals", "история", "history", "holding", "склад"}
_CANCEL = {"отмена", "cancel"}
_HELP_CMD = {"help", "помощь", "команды"}
_COMMANDS = _BUY | _SELL | _FLIP | _LIST | _CANCEL | _HELP_CMD

_STOP = frozenset(
    "the and for with from used new good condition size only collection item lot".split()
)


@dataclass
class Parsed:
    kind: str
    buy: float | None = None
    sell: float | None = None
    title: str = ""
    index: int | None = None
    error: str = ""


def handle_message(
    db: Database,
    text: str,
    reply_to: int | None,
    now: datetime,
) -> str | None:
    parsed = parse_operator_text(text)
    if parsed is None:
        return None
    if parsed.error:
        return parsed.error
    if parsed.kind == "price":
        return _apply_buy(
            db,
            price=parsed.buy,
            title="",
            reply_to=reply_to,
            now=now,
            explicit=False,
        )
    if parsed.kind == "buy":
        return _apply_buy(
            db,
            price=parsed.buy,
            title=parsed.title,
            reply_to=reply_to,
            now=now,
            explicit=True,
        )
    if parsed.kind == "sell":
        return _apply_sell(
            db,
            price=parsed.sell,
            title=parsed.title,
            index=parsed.index,
            reply_to=reply_to,
            now=now,
        )
    if parsed.kind == "flip":
        return _apply_flip(
            db,
            buy=parsed.buy,
            sell=parsed.sell,
            title=parsed.title,
            reply_to=reply_to,
            now=now,
        )
    if parsed.kind == "list":
        return format_deals(db, now)
    if parsed.kind == "help":
        return _HELP
    if parsed.kind == "cancel":
        return _apply_cancel(db, parsed.index)
    return None


def handle_taken(db: Database, item_id: str, now: datetime) -> str:
    listing = db.get_listing(item_id)
    title = _clean_title(listing.title if listing and listing.title else "") or f"лот {item_id}"
    existing = db.find_open_by_item(item_id)
    if existing is not None and existing.buy_price is not None:
        return (
            f"Уже записано: {existing.title} за {money(existing.buy_price)}.\n"
            "Когда продашь, напиши: продал 140"
        )
    if existing is None:
        trade_id = db.add_trade(
            item_id=item_id,
            title=title,
            buy_price=None,
            sell_price=None,
            bought_at=None,
            sold_at=None,
            now=now,
        )
    else:
        trade_id = existing.id
        if title and existing.title != title:
            db.update_trade(existing.id, {"title": title, "updated_at": iso(now)})
    _set_wait(db, trade_id)
    return (
        f"Взял: {title}\n"
        "За сколько купил? Ответь числом, например 85.\n"
        "Когда продашь: продал 140"
    )


def format_deals(db: Database, now: datetime) -> str:
    opens = db.open_trades()
    closed = db.recent_closed(15)
    holding, closed_n, cash = db.trade_totals()
    if holding == 0 and closed_n == 0:
        return "Сделок пока нет.\n\n" + _HELP
    lines = ["Сделки", ""]
    if opens:
        lines.append("В руках:")
        lines.append(_open_list(opens, now))
        lines.append("")
    else:
        lines.append("В руках: пусто")
        lines.append("")
    if closed:
        lines.append("Закрытые:")
        for trade in closed:
            profit = (trade.sell_price or 0) - (trade.buy_price or 0)
            lines.append(
                f"{trade.title} — {money(trade.buy_price or 0)} → {money(trade.sell_price or 0)} · "
                f"{signed_money(profit)}{_age_ru(trade, now)}"
            )
        if closed_n > len(closed):
            lines.append(f"Показаны последние {len(closed)} из {closed_n}.")
        lines.append("")
    lines.append(f"Кэш по закрытым: {signed_money(cash)} за {closed_n} сделок.")
    lines.append("Команды: купил 85 название · продал 140 · сделка 60 95 название · отмена 1")
    return "\n".join(lines)


def book_status_line(db: Database) -> str:
    holding, closed, cash = db.trade_totals()
    if holding == 0 and closed == 0:
        return ""
    return (
        f"Сделки: в руках {holding}, закрыто {closed}, кэш {signed_money(cash)}. Список: /сделки"
    )


def book_report_line(db: Database, start_iso: str, end_iso: str) -> str:
    holding, closed, cash = db.trade_totals()
    if holding == 0 and closed == 0:
        return ""
    today_n, today_cash = db.closed_between(start_iso, end_iso)
    return (
        f"Сделки: в руках {holding}, закрыто {closed}, кэш {signed_money(cash)}. "
        f"Сегодня закрыто {today_n}, кэш {signed_money(today_cash)}."
    )


def ledger_for_model(db: Database, *, title: str, now: datetime) -> str:
    closed_n, cash = db.closed_stats()
    closed = db.recent_closed(40)
    holding = [trade for trade in db.open_trades() if trade.buy_price is not None]
    if closed_n == 0 and not holding:
        return ""
    priced = closed + holding
    categories = _categories(db, priced)
    lines = [
        "Operator ledger (this flipper's real buys and sells; cash difference before fees and fuel):",
        f"Closed flips: {closed_n}, cash {signed_money(cash)}. Still holding: {len(holding)}.",
    ]
    shown: set[int] = set()
    closest = _closest(priced, title, 5)
    if closest:
        lines.append("Closest to this listing:")
        for trade in closest:
            lines.append("- " + _model_line(trade, now, categories))
            shown.add(trade.id)
    still = [trade for trade in holding if trade.id not in shown][:8]
    if still:
        lines.append("Still holding:")
        for trade in still:
            lines.append("- " + _model_line(trade, now, categories))
            shown.add(trade.id)
    recent = [trade for trade in closed if trade.id not in shown][:8]
    if recent:
        lines.append("Recent sales:")
        for trade in recent:
            lines.append("- " + _model_line(trade, now, categories))
    return "\n".join(lines)


def parse_operator_text(text: str) -> Parsed | None:
    line = _normalize(text)
    if not line:
        return None
    if " " not in line:
        amount, recognized = _parse_amount(line)
        if recognized and amount is None:
            return Parsed(kind="price", error=_RANGE)
        if amount is not None:
            return Parsed(kind="price", buy=amount)
    head, _, rest = line.partition(" ")
    key = head.casefold()
    if key not in _COMMANDS:
        return None
    if key in _LIST:
        return Parsed(kind="list")
    if key in _HELP_CMD:
        return Parsed(kind="help")
    if key in _CANCEL:
        return _parse_cancel(rest)
    if key in _BUY:
        return _parse_buy(rest)
    if key in _SELL:
        return _parse_sell(rest)
    return _parse_flip(rest)


def signed_money(value: float) -> str:
    if value < -0.005:
        return "−" + money(abs(value))
    if value > 0.005:
        return "+" + money(value)
    return "+£0"


def _apply_buy(
    db: Database,
    *,
    price: float | None,
    title: str,
    reply_to: int | None,
    now: datetime,
    explicit: bool,
) -> str | None:
    if price is None:
        return "Напиши, что купил: купил 85 Dyson V8"
    listing = _listing_from_reply(db, reply_to)
    wait = _wait_trade(db)
    named = _clean_title(title)
    target: Trade | None = None
    item_id: str | None = None

    if listing is not None:
        item_id = listing.item_id
        target = db.find_open_by_item(item_id)
        if not named:
            named = _clean_title(listing.title)
    elif wait is not None and (not named or _related(wait.title, named)):
        target = wait
        item_id = wait.item_id
        if not named:
            named = _clean_title(wait.title)
    elif not named:
        priceless = [trade for trade in db.open_trades() if trade.buy_price is None]
        if len(priceless) == 1:
            target = priceless[0]
            item_id = target.item_id
            named = _clean_title(target.title)
        elif len(priceless) > 1:
            return (
                "Несколько покупок ждут цену. Напиши название: купил 85 Dyson V8\n\n"
                + _open_list(priceless, now)
            )
        elif explicit:
            return "Напиши, что купил: купил 85 Dyson V8"
        else:
            return None

    if len(named) < 2:
        return "Напиши, что купил: купил 85 Dyson V8"

    if target is None:
        trade_id = db.add_trade(
            item_id=item_id,
            title=named,
            buy_price=price,
            sell_price=None,
            bought_at=iso(now),
            sold_at=None,
            now=now,
        )
    else:
        fields: dict[str, object] = {"buy_price": price, "updated_at": iso(now)}
        if target.bought_at is None:
            fields["bought_at"] = iso(now)
        if title.strip():
            fields["title"] = named
        db.update_trade(target.id, fields)
        trade_id = target.id
        item_id = item_id or target.item_id

    _clear_wait_if(db, trade_id)
    if item_id:
        db.set_user_label(item_id, "taken")
    saved = db.get_trade(trade_id)
    label = saved.title if saved else named
    return _with_hint(
        db,
        f"Записал покупку: {label} за {money(price)}.\nКогда продашь, напиши: продал 140",
    )


def _apply_sell(
    db: Database,
    *,
    price: float | None,
    title: str,
    index: int | None,
    reply_to: int | None,
    now: datetime,
) -> str:
    if price is None:
        return "Не вижу цену продажи. Пример: продал 140"
    opens = db.open_trades()
    target: Trade | None = None
    if index is not None:
        if index < 1 or index > len(opens):
            return "Нет такой позиции. Список: сделки"
        target = opens[index - 1]
    else:
        listing = _listing_from_reply(db, reply_to)
        if listing is not None:
            target = db.find_open_by_item(listing.item_id)
            if target is None:
                return f"По «{listing.title}» нет покупки. Сначала: купил 85"
        elif title.strip():
            hits = [trade for trade in opens if _related(trade.title, title)]
            if len(hits) == 1:
                target = hits[0]
            elif len(hits) > 1:
                return (
                    "Подходят несколько покупок. Напиши номер из списка, например: продал 1 140\n\n"
                    + _open_list(hits, now)
                )
            else:
                return "Не нашёл такую покупку среди открытых. Список: сделки"
        else:
            priced = [trade for trade in opens if trade.buy_price is not None]
            if len(priced) == 1:
                target = priced[0]
            elif len(opens) == 1:
                target = opens[0]
            elif not opens:
                return "Открытых покупок нет. Запиши так: купил 85 название"
            else:
                return (
                    "Несколько покупок в руках. Напиши номер, например: продал 1 140\n\n"
                    + _open_list(opens, now)
                )
    if target is None:
        return "Не нашёл такую покупку. Список: сделки"
    if target.buy_price is None:
        _set_wait(db, target.id)
        return f"По «{target.title}» ещё нет цены покупки. Ответь числом, например 85."
    db.update_trade(
        target.id,
        {"sell_price": price, "sold_at": iso(now), "updated_at": iso(now)},
    )
    _clear_wait_if(db, target.id)
    cash = price - target.buy_price
    return _with_hint(
        db,
        f"Закрыл: {target.title}, {money(target.buy_price)} → {money(price)}, кэш {signed_money(cash)}.",
    )


def _apply_flip(
    db: Database,
    *,
    buy: float | None,
    sell: float | None,
    title: str,
    reply_to: int | None,
    now: datetime,
) -> str:
    if buy is None or sell is None:
        return "Пример: сделка 85 140 Dyson V8"
    named = _clean_title(title)
    if len(named) < 2:
        return "Пример: сделка 85 140 Dyson V8"
    listing = _listing_from_reply(db, reply_to)
    target: Trade | None = None
    item_id: str | None = None
    if listing is not None:
        item_id = listing.item_id
        target = db.find_open_by_item(item_id)
    else:
        hits = [trade for trade in db.open_trades() if _related(trade.title, named)]
        if len(hits) == 1:
            target = hits[0]
            item_id = target.item_id
        elif len(hits) > 1:
            return (
                "Подходят несколько открытых покупок. Закрой нужную: продал 1 140\n\n"
                + _open_list(hits, now)
            )
    if target is not None:
        db.update_trade(
            target.id,
            {
                "title": named,
                "buy_price": buy,
                "sell_price": sell,
                "bought_at": target.bought_at or iso(now),
                "sold_at": iso(now),
                "updated_at": iso(now),
            },
        )
        _clear_wait_if(db, target.id)
    else:
        db.add_trade(
            item_id=item_id,
            title=named,
            buy_price=buy,
            sell_price=sell,
            bought_at=iso(now),
            sold_at=iso(now),
            now=now,
        )
    if item_id:
        db.set_user_label(item_id, "taken")
    return _with_hint(
        db,
        f"Записал сделку: {named}, {money(buy)} → {money(sell)}, кэш {signed_money(sell - buy)}.",
    )


def _apply_cancel(db: Database, index: int | None) -> str:
    if index is None:
        waiting = _wait_trade(db)
        if waiting is None:
            return "Нет ожидания цены. Снять открытую позицию: отмена 1"
        if waiting.buy_price is None:
            db.delete_open_trade(waiting.id)
            _set_wait(db, None)
            return f"Убрал «{waiting.title}» и сбросил ожидание цены."
        _set_wait(db, None)
        return "Сбросил ожидание цены. Покупка осталась в списке сделок."
    opens = db.open_trades()
    if index < 1 or index > len(opens):
        return "Нет такой позиции. Список: сделки"
    deleted = db.delete_open_trade(opens[index - 1].id)
    if deleted is None:
        return "Эту позицию уже нельзя снять."
    _clear_wait_if(db, deleted.id)
    if deleted.buy_price is None:
        return f"Убрал «{deleted.title}»."
    return f"Убрал из рук: {deleted.title}, покупка {money(deleted.buy_price)}."


def _parse_buy(rest: str) -> Parsed:
    rest = rest.strip()
    titled = _price_after_za(rest)
    if titled is not None:
        amount, title, error = titled
        if error:
            return Parsed(kind="buy", error=error)
        if amount is None:
            return Parsed(kind="buy", error="Не вижу цену. Пример: купил 85 Dyson V8")
        return Parsed(kind="buy", buy=amount, title=title)
    rest = re.sub(r"^за\s+", "", rest, flags=re.IGNORECASE)
    amount, tail, error = _take_price(rest)
    if error:
        return Parsed(kind="buy", error=error)
    if amount is None:
        return Parsed(kind="buy", error="Не вижу цену. Пример: купил 85 Dyson V8")
    tail = re.sub(r"^(?:gbp|фунтов|фунта|фунт)\s+", "", tail, flags=re.IGNORECASE)
    return Parsed(kind="buy", buy=amount, title=tail.strip())


def _parse_sell(rest: str) -> Parsed:
    rest = rest.strip()
    if not rest:
        return Parsed(kind="sell", error="Не вижу цену продажи. Пример: продал 140")
    indexed = re.fullmatch(r"(\d{1,2})\s+(\S+)(?:\s+(.+))?", rest)
    if indexed and 1 <= int(indexed.group(1)) <= 20:
        amount, recognized = _parse_amount(indexed.group(2))
        if recognized:
            if amount is None:
                return Parsed(kind="sell", error=_RANGE)
            return Parsed(
                kind="sell",
                sell=amount,
                index=int(indexed.group(1)),
                title=(indexed.group(3) or "").strip(),
            )
    titled = _price_after_za(rest)
    if titled is not None:
        amount, title, error = titled
        if error:
            return Parsed(kind="sell", error=error)
        if amount is None:
            return Parsed(kind="sell", error="Не вижу цену продажи. Пример: продал dyson за 140")
        return Parsed(kind="sell", sell=amount, title=title)
    rest = re.sub(r"^за\s+", "", rest, flags=re.IGNORECASE)
    amount, tail, error = _take_price(rest)
    if error:
        return Parsed(kind="sell", error=error)
    if amount is None:
        return Parsed(kind="sell", error="Не вижу цену продажи. Пример: продал 140")
    tail = re.sub(r"^(?:gbp|фунтов|фунта|фунт)\s+", "", tail, flags=re.IGNORECASE)
    return Parsed(kind="sell", sell=amount, title=tail.strip())


def _parse_flip(rest: str) -> Parsed:
    parts = rest.split()
    if len(parts) >= 3:
        buy, buy_ok = _parse_amount(parts[0])
        sell, sell_ok = _parse_amount(parts[1])
        if buy_ok and sell_ok:
            if buy is None or sell is None:
                return Parsed(kind="flip", error=_RANGE)
            return Parsed(kind="flip", buy=buy, sell=sell, title=" ".join(parts[2:]))
        buy, buy_ok = _parse_amount(parts[-2])
        sell, sell_ok = _parse_amount(parts[-1])
        if buy_ok and sell_ok:
            if buy is None or sell is None:
                return Parsed(kind="flip", error=_RANGE)
            return Parsed(kind="flip", buy=buy, sell=sell, title=" ".join(parts[:-2]))
    return Parsed(kind="flip", error="Пример: сделка 85 140 Dyson V8")


def _parse_cancel(rest: str) -> Parsed:
    rest = rest.strip()
    if not rest:
        return Parsed(kind="cancel")
    if re.fullmatch(r"\d{1,2}", rest):
        return Parsed(kind="cancel", index=int(rest))
    return Parsed(kind="cancel", error="Пример: отмена 1")


def _price_after_za(rest: str) -> tuple[float | None, str, str] | None:
    match = re.fullmatch(r"(.+?)\s+за\s+(\S+)", rest.strip(), flags=re.IGNORECASE)
    if match is None or re.fullmatch(r"\d{1,2}", match.group(1).strip()):
        return None
    amount, recognized = _parse_amount(match.group(2))
    if not recognized:
        return None, "", "Не вижу цену. Пример: купил Dyson V8 за 85"
    if amount is None:
        return None, "", _RANGE
    return amount, match.group(1).strip(), ""


def _take_price(rest: str) -> tuple[float | None, str, str]:
    rest = rest.strip()
    if not rest:
        return None, "", ""
    token, _, tail = rest.partition(" ")
    amount, recognized = _parse_amount(token)
    if recognized and amount is None:
        return None, tail.strip(), _RANGE
    if not recognized:
        return None, rest, ""
    return amount, tail.strip(), ""


def _parse_amount(token: str) -> tuple[float | None, bool]:
    raw = token.strip().casefold().replace("£", "").replace(" ", "")
    raw = raw.strip(".,;")
    raw = re.sub(r"(?:gbp|фунтов|фунта|фунт)$", "", raw)
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", raw):
        number = float(raw.replace(",", ""))
    elif re.fullmatch(r"\d{1,6}(?:[.,]\d{1,2})?", raw):
        number = float(raw.replace(",", "."))
    else:
        return None, False
    if number <= 0 or number > 100000:
        return None, True
    return number, True


def _normalize(text: str) -> str:
    line = (text or "").strip().splitlines()[0].strip()
    if line.startswith("/"):
        line = line[1:]
    line = re.sub(r"^([^\s@]+)@\S+", r"\1", line)
    return re.sub(r"\s+", " ", line).strip()


def _clean_title(title: str) -> str:
    return " ".join(title.replace("\n", " ").split()).strip(" -–—:;")[:140]


def _tokens(title: str) -> set[str]:
    words = re.findall(r"[0-9a-zа-яё]+", title.casefold())
    return {word for word in words if word not in _STOP and (len(word) > 2 or any(ch.isdigit() for ch in word))}


def _score(query: set[str], title: str) -> float:
    if not query:
        return 0.0
    tokens = _tokens(title)
    if not tokens:
        return 0.0
    return len(query & tokens) / len(query)


def _related(left: str, right: str) -> bool:
    query = right.casefold().strip()
    host = left.casefold().strip()
    if len(query) >= 4 and (query in host or (len(host) >= 4 and host in query)):
        return True
    return _score(_tokens(right), left) >= 0.5


def _closest(trades: list[Trade], title: str, limit: int) -> list[Trade]:
    query = _tokens(title)
    if not query:
        return []
    ranked: list[tuple[float, int, Trade]] = []
    for trade in trades:
        if trade.buy_price is None:
            continue
        score = _score(query, trade.title)
        if score >= 0.5:
            ranked.append((score, trade.id, trade))
    ranked.sort(key=lambda item: (-item[0], -item[1]))
    return [trade for _score_value, _trade_id, trade in ranked[:limit]]


def _model_line(trade: Trade, now: datetime, categories: dict[str, str]) -> str:
    title = _clean_title(trade.title)
    category = categories.get(trade.item_id or "", "")
    name = f"{title} ({category})" if category else title
    days = _held_days(trade, now)
    held = f", held {days} days" if days is not None else ""
    if trade.sell_price is not None and trade.buy_price is not None:
        cash = trade.sell_price - trade.buy_price
        return (
            f"{name}: paid {money(trade.buy_price)}, sold {money(trade.sell_price)}, "
            f"cash {signed_money(cash)}{held}"
        )
    return f"{name}: paid {money(trade.buy_price or 0)}, not sold yet{held}"


def _categories(db: Database, trades: list[Trade]) -> dict[str, str]:
    found: dict[str, str] = {}
    for trade in trades:
        if not trade.item_id or trade.item_id in found:
            continue
        row = db.last_evaluation(trade.item_id)
        found[trade.item_id] = _category(row.raw_json if row else "")
    return found


def _category(raw: str) -> str:
    if not raw:
        return ""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    assessment = payload.get("assessment")
    source = assessment if isinstance(assessment, dict) else payload
    category = source.get("category_guess")
    if not isinstance(category, str):
        return ""
    return " ".join(category.split())[:40]


def _held_days(trade: Trade, now: datetime) -> int | None:
    if trade.buy_price is None:
        return None
    start = parse_iso(trade.bought_at) or parse_iso(trade.created_at)
    if start is None:
        return None
    end = parse_iso(trade.sold_at) or now
    return max(0, (end - start).days)


def _age_ru(trade: Trade, now: datetime) -> str:
    days = _held_days(trade, now)
    if days is None:
        return ""
    if days == 0:
        return " · сегодня"
    return f" · {days} дн"


def _open_list(trades: list[Trade], now: datetime) -> str:
    lines: list[str] = []
    for index, trade in enumerate(trades, start=1):
        if trade.buy_price is None:
            price = "жду цену"
        else:
            price = f"купил {money(trade.buy_price)}{_age_ru(trade, now)}"
        lines.append(f"{index}. {trade.title} — {price}")
    return "\n".join(lines)


def _listing_from_reply(db: Database, reply_to: int | None):
    if reply_to is None:
        return None
    return db.listing_by_telegram(reply_to)


def _wait_trade(db: Database) -> Trade | None:
    raw = db.get_state(_WAIT_KEY)
    if not raw or not str(raw).isdigit():
        return None
    trade = db.get_trade(int(raw))
    if trade is None or trade.sell_price is not None:
        return None
    return trade


def _set_wait(db: Database, trade_id: int | None) -> None:
    db.set_state(_WAIT_KEY, None if trade_id is None else str(trade_id))


def _clear_wait_if(db: Database, trade_id: int) -> None:
    raw = db.get_state(_WAIT_KEY)
    if raw and str(raw).isdigit() and int(raw) == trade_id:
        _set_wait(db, None)


def _with_hint(db: Database, text: str) -> str:
    if db.get_state(_HINT_KEY) == "1":
        return text
    db.set_state(_HINT_KEY, "1")
    return text + "\nДальше модель учитывает эти цены, когда оценивает похожие лоты."
