from __future__ import annotations

import logging

from fbscan.browser import Browser
from fbscan.config import Config, write_newest_url
from fbscan.db import Database
from fbscan.filters import make_card
from fbscan.signals import interpret_page, is_home_url

log = logging.getLogger("fbscan")


def _card_miss(card) -> str:
    reasons = []
    if not card.title.strip():
        reasons.append("пустой заголовок")
    if card.price.reason == "price_range":
        reasons.append("несколько цен")
    elif not card.price.ok:
        reasons.append("нет цены")
    return ", ".join(reasons) or "не разобрана"


_BLOCKED = {
    "login": "Нужен вход в Facebook. Войдите в окне Chrome и запустите --setup ещё раз.",
    "checkpoint": "Facebook показал чекпоинт. Пройдите его вручную в этом окне и запустите --setup ещё раз.",
    "captcha": "Facebook показал капчу. Пройдите её вручную и запустите --setup ещё раз.",
    "rate_limit": "Marketplace ответил 429. Подождите и запустите --setup позже. Повторов не делаю.",
    "left": "Открыта не страница Marketplace. Откройте ленту и нажмите Enter ещё раз.",
    "location": "Локация Cardiff не найдена. Поставьте Cardiff и радиус в диалоге, затем повторите --setup.",
}


def run_setup(cfg: Config, db: Database) -> None:
    print(
        "\nОткрылся обычный Chrome, без флагов автоматизации.\n"
        "1. Войдите в аккаунт, если ещё не вошли. Код двухфакторной проверки вводите сами.\n"
        "2. В Marketplace поставьте локацию Cardiff и нужный радиус. 20 км подходит.\n"
        "   Код всё равно отсечёт объявления дальше 22 миль.\n"
        "3. Сортировки «сначала новые» на главной ленте нет. Если её нет, оставьте эту ленту.\n"
        "4. Вернитесь сюда и нажмите Enter. Скрипт снимет адресную строку.\n"
    )
    browser = Browser(cfg, minimized=False)
    browser.open_for_setup()
    try:
        try:
            input("Нажмите Enter на ленте Marketplace. ")
        except EOFError:
            print("Нет ввода. Setup не сохранён.")
            db.set_needs_setup(True)
            return
        try:
            browser.attach_setup()
        except Exception as exc:
            print(f"Не удалось прочитать окно Chrome: {exc}")
            db.set_needs_setup(True)
            return
        view = browser.view(None)
        kind = interpret_page(
            view,
            require_items=False,
            require_location=cfg.location_label,
        )
        if kind in _BLOCKED:
            print(_BLOCKED[kind])
            if kind == "location":
                print(f"Адрес вкладки: {view.url or '(пусто)'}")
            if view.header_text.strip():
                print("Текст локации:")
                print(view.header_text[:500])
            db.set_needs_setup(True)
            return
        good = []
        rejected = None
        raw_cards = browser.cards()
        for raw in raw_cards:
            item_id = str(raw.get("id") or "")
            if not item_id.isdigit():
                continue
            card = make_card(item_id, raw.get("href") or "", raw.get("text") or "")
            if card.title.strip() and card.price.ok:
                good.append(card)
            elif rejected is None:
                rejected = card
        if not good:
            print("Не разобрал ни одной карточки с id, заголовком и одной ценой.")
            print(f"Адрес вкладки: {view.url or '(пусто)'}")
            print(f"Ссылок на лоты: {len(raw_cards)}.")
            if rejected is None:
                print("Ни у одной ссылки нет числового id.")
            else:
                print(f"Первая отброшена: {_card_miss(rejected)}.")
                sample = " ".join(rejected.raw_text.split())[:240]
                if sample:
                    print(sample)
            db.set_needs_setup(True)
            return
        current = browser.page.url if browser.page is not None else ""
        newest = "" if is_home_url(current, cfg.marketplace_home) else current
        write_newest_url(cfg.root, newest)
        db.set_state("newest_url", newest)
        db.set_state("newest_missing_notified", "0")
        db.set_needs_setup(False)
        db.set_paused_until(None)
        print(f"Setup готов. Разобрано карточек с ценой: {len(good)}.")
        if newest:
            print(f"URL «сначала новые»: {newest}")
        else:
            print(
                "Адрес «сначала новые» не снят: вы остались на главной ленте. "
                "Сканер будет работать только с ней и один раз напишет об этом в Telegram."
            )
        log.info("setup ok cards=%s newest=%s", len(good), bool(newest))
    finally:
        browser.stop()
