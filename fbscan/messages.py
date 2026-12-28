from __future__ import annotations

from fbscan.config import Config
from fbscan.pricing import draft_message
from fbscan.util import miles_text, money


def format_alert(
    *,
    title: str,
    asking: float,
    sell: float,
    net: float,
    confidence: float,
    liquidity: str,
    distance: float | None,
    location: str,
    risks: list[str],
    red_flags: list[str],
    offer: int | None,
    url: str,
    draft: str,
    old_price: float | None = None,
    verdict: str | None = None,
    market_lines: list[str] | None = None,
    fee_rate: float = 0.0,
    fee_fixed: float = 0.0,
    fuel: float = 0.0,
    max_buy: int | None = None,
    seller_questions: list[str] | None = None,
) -> str:
    if old_price is not None and abs(old_price - asking) >= 0.01:
        head = f"🟢 КАНДИДАТ НА ПЕРЕПРОДАЖУ · {money(old_price)} → {money(asking)}"
    else:
        head = "🟢 КАНДИДАТ НА ПЕРЕПРОДАЖУ"
    lines = [head]
    if title:
        lines.append(title.strip())
    lines.append("")
    lines.append(f"💰 Покупка {money(asking)} → оценка продажи {money(sell)}")
    fee_cost = sell * fee_rate + fee_fixed
    liquidity_ru = {"high": "высокая", "medium": "средняя", "low": "низкая"}.get(liquidity.casefold(), liquidity)
    lines.append(
        f"📈 Чистая прибыль ~{money(round(net))} | Уверенность {confidence:.2f} | Ликвидность: {liquidity_ru}"
    )
    lines.append(f"💸 Комиссии ~{money(fee_cost)} | Топливо ~{money(fuel)}")
    if max_buy is not None:
        lines.append(f"🧾 Максимальная цена покупки: {money(max_buy)}")
    lines.append(f"📍 Расстояние: {miles_text(distance)} | {location}")
    if distance is None:
        lines.append(
            "⚠️ Местоположение продавца не удалось определить после всех проверок. "
            "Топливо рассчитано консервативно по максимальному радиусу."
        )
    if verdict:
        lines.append(f"Вердикт: {verdict.strip()}")
    if market_lines:
        lines.append("")
        lines.extend(str(line) for line in market_lines)
    lines.append("")
    risk_line = _risks(risks, red_flags)
    if risk_line:
        lines.append(f"Риски: {risk_line}")
    if offer is not None:
        lines.append(f"Предложение продавцу: до {money(offer)}")
    if seller_questions:
        lines.append("")
        lines.append("Вопросы продавцу:")
        lines.extend(f"• {question}" for question in seller_questions[:4])
    lines.append("")
    lines.append(f"🔗 {url}")
    lines.append("💬 Черновик сообщения продавцу (на английском):")
    lines.append(f"\"{draft}\"")
    lines.append("")
    lines.append("Сделка: ответьте «купил 85», после продажи — «продал 140».")
    return "\n".join(lines)


def _risks(risks: list[str], red_flags: list[str]) -> str:
    seen: list[str] = []
    for item in list(risks) + list(red_flags):
        text = str(item).strip()
        if text and text not in seen:
            seen.append(text)
    return ", ".join(seen)


def alert_from_eval(
    *,
    title: str,
    asking: float,
    sell: float,
    confidence: float,
    liquidity: str,
    channel: str,
    distance: float | None,
    location: str,
    risks: list[str],
    red_flags: list[str],
    url: str,
    cfg: Config,
    old_price: float | None = None,
    net: float,
    offer: int | None,
    verdict: str | None = None,
    market_lines: list[str] | None = None,
    fee_rate: float = 0.0,
    fee_fixed: float = 0.0,
    fuel: float = 0.0,
    max_buy: int | None = None,
    seller_questions: list[str] | None = None,
) -> str:
    del channel
    draft = draft_message(asking, offer, cfg)
    return format_alert(
        title=title,
        asking=asking,
        sell=sell,
        net=net,
        confidence=confidence,
        liquidity=liquidity,
        distance=distance,
        location=location,
        risks=risks,
        red_flags=red_flags,
        offer=offer,
        url=url,
        draft=draft,
        old_price=old_price,
        verdict=verdict,
        market_lines=market_lines,
        fee_rate=fee_rate,
        fee_fixed=fee_fixed,
        fuel=fuel,
        max_buy=max_buy,
        seller_questions=seller_questions,
    )


def status_text(
    *,
    last_cycle: str,
    queue_depth: int,
    oldest_minutes: float | None,
    pause_text: str,
    needs_setup: bool,
    book: str = "",
) -> str:
    if oldest_minutes is None:
        oldest = "—"
    else:
        oldest = f"{int(oldest_minutes)} мин"
    setup = "нужен python scanner.py --setup" if needs_setup else "не нужен"
    text = (
        "Статус сканера\n"
        f"Последний цикл: {last_cycle}\n"
        f"Очередь: {queue_depth}, самый старый: {oldest}\n"
        f"Пауза: {pause_text}\n"
        f"Setup: {setup}"
    )
    if book:
        text += "\n" + book
    return text


def daily_report_text(
    *,
    when_label: str,
    seen: int,
    filtered: int,
    opened: int,
    sent: int,
    queue_depth: int,
    oldest_minutes: float | None,
    pause_text: str,
    needs_setup: bool,
    queue_old_days: int,
    book: str = "",
) -> str:
    if oldest_minutes is None:
        oldest = "—"
    else:
        oldest = f"{int(oldest_minutes)} мин"
    setup = "нужен" if needs_setup else "не нужен"
    lines = [
        f"Суточный отчёт · {when_label}",
        "",
        f"Увидено: {seen}",
        f"Отфильтровано: {filtered}",
        f"Открыто: {opened}",
        f"Отправлено: {sent}",
        f"В очереди: {queue_depth}",
        f"Самый старый в очереди: {oldest}",
        f"Пауза: {pause_text}",
        f"Setup: {setup}",
    ]
    if book:
        lines.append(book)
    if queue_old_days >= 2:
        lines.append("")
        lines.append(
            "Очередь старше 30 минут уже несколько дней. "
            "Поднимите max_opens_per_cycle до 30."
        )
    return "\n".join(lines)


STOP_TEXT = {
    "login": (
        "Сессия Marketplace остановилась: нужен вход. "
        "Запустите python scanner.py --setup. Сам я логин не повторяю."
    ),
    "location": (
        "В шапке Marketplace нет локации Cardiff. "
        "Запустите python scanner.py --setup и поставьте Cardiff, радиус 40 миль."
    ),
    "checkpoint": (
        "Facebook показал чекпоинт. Сканер остановлен. "
        "Нужен ручной python scanner.py --setup. Чекпоинт я не прохожу."
    ),
    "captcha": (
        "Facebook показал капчу. Сканер остановлен. "
        "Нужен ручной python scanner.py --setup. Капчу я не решаю."
    ),
    "rate_limit": (
        "Marketplace ответил 429. Цикл остановлен, пауза не меньше 45 минут. Повторных запросов не будет."
    ),
    "left": (
        "Страница ушла с Marketplace. Цикл остановлен, пауза не меньше 45 минут."
    ),
    "parse": (
        "На поверхности нет ни одной ссылки /marketplace/item/. "
        "Это поломка разбора, не пустой рынок. Цикл остановлен."
    ),
    "network": (
        "Нет сети или Marketplace не открылся. Цикл закончен, следующая попытка через обычную паузу."
    ),
    "model": (
        "Модель три раза подряд вернула ошибку или JSON мимо схемы. "
        "Цикл закончен, следующая попытка через обычную паузу."
    ),
    "newest_missing": (
        "URL ленты «сначала новые» не снят. Сканер работает только с главной лентой. "
        "Чтобы добирать свежие лоты, откройте Date listed в python scanner.py --setup."
    ),
}
