"""Local Facebook Marketplace scanner.

Usage:
    python scanner.py --setup
    python scanner.py

--setup opens a visible Chrome window. Log in, set Cardiff with a 40 mile
radius, open the Date listed feed once, then press Enter. The scanner stores
that address and does not invent a "newest" URL.

The run command uses the same Chrome profile, keeps the window minimised, and
loops. Captchas, checkpoints, and HTTP 429 stop the cycle. They are not retried
and not bypassed.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path

from fbscan.browser import Browser, is_offline_error
from fbscan.config import load_config, require_secrets
from fbscan.cycle import ScanStop, flush_pending, run_cycle
from fbscan.db import Database
from fbscan.ledger import book_report_line, book_status_line, handle_message, handle_taken
from fbscan.messages import STOP_TEXT, daily_report_text, status_text
from fbscan.schedule import in_active_hours, report_due
from fbscan.setup import run_setup
from fbscan.telegram import Telegram
from fbscan.util import LONDON, iso, london_now, parse_iso, rand_seconds, utcnow

log = logging.getLogger("fbscan")
ROOT = Path(__file__).resolve().parent


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        description="Локальный сканер Facebook Marketplace. Обычный Chrome, без обхода капчи."
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Видимый Chrome: логин, Cardiff, радиус 40 миль, снять URL ленты Date listed",
    )
    args = parser.parse_args()
    _setup_logging()
    cfg = load_config(ROOT)
    lock = SingleInstance(ROOT / "data" / "scanner.lock")
    db = Database(cfg.db_path)
    try:
        if args.setup:
            run_setup(cfg, db)
            return
        require_secrets(cfg)
        run_forever(cfg, db)
    finally:
        db.close()
        lock.close()


def run_forever(cfg, db: Database) -> None:
    tg = Telegram(
        cfg.telegram_token,
        cfg.telegram_chat_id,
        db.set_user_label,
        lambda: build_status(db),
        on_text=lambda text, reply_to: handle_message(db, text, reply_to, utcnow()),
        on_taken=lambda item_id: handle_taken(db, item_id, utcnow()),
        db=db,
    )
    tg.start()
    browser: Browser | None = None
    reminded = False
    last_flush = 0.0
    try:
        while True:
            _maybe_report(cfg, db, tg)
            if time.time() - last_flush > 120:
                try:
                    flush_pending(db, tg, cfg, utcnow())
                except Exception:
                    log.exception("flush pending alerts")
                last_flush = time.time()
            if db.needs_setup():
                if not reminded:
                    log.warning("setup required, marketplace stays closed")
                    tg.send_text(STOP_TEXT["login"])
                    reminded = True
                _sleep(30, cfg, db, tg)
                continue
            reminded = False
            pause = db.paused_until()
            if pause is not None and pause > utcnow():
                _close_browser(browser)
                browser = None
                _sleep(30, cfg, db, tg)
                continue
            if not in_active_hours(
                cfg.active_hours_enabled,
                cfg.active_hours_start,
                cfg.active_hours_end,
                london_now(),
            ):
                _close_browser(browser)
                browser = None
                log.info("outside active hours")
                _sleep(60, cfg, db, tg)
                continue
            if browser is None:
                browser = Browser(cfg, minimized=True)
                browser.start()
            try:
                run_cycle(browser, db, tg, cfg)
            except ScanStop as exc:
                _handle_stop(exc, db, tg)
                if exc.needs_setup or exc.pause_minutes:
                    _close_browser(browser)
                    browser = None
                    continue
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                log.exception("cycle crashed")
                db.add_event("cycle_error", str(exc), utcnow())
                if is_offline_error(exc):
                    tg.send_text(STOP_TEXT["network"])
                else:
                    tg.send_text(STOP_TEXT["network"])
                _close_browser(browser)
                browser = None
            _sleep_between_cycles(cfg, db, tg)
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        _close_browser(browser)
        tg.stop()


def _handle_stop(exc: ScanStop, db: Database, tg: Telegram) -> None:
    now = utcnow()
    db.add_event(exc.kind, exc.detail, now)
    if exc.needs_setup:
        db.set_needs_setup(True)
    extra = ""
    if exc.pause_minutes:
        until = now + timedelta(minutes=exc.pause_minutes)
        db.set_paused_until(until)
        extra = " Пауза до " + until.astimezone(LONDON).strftime("%Y-%m-%d %H:%M %Z") + "."
        log.warning("stop %s until %s", exc.kind, extra)
    else:
        log.warning("stop %s", exc.kind)
    if exc.kind == "parse" and db.get_state("parse_alerted") == "1":
        return
    if exc.kind == "parse":
        db.set_state("parse_alerted", "1")
    tg.send_text(STOP_TEXT.get(exc.kind, exc.kind) + extra)


def _maybe_report(cfg, db: Database, tg: Telegram) -> None:
    now_local = london_now()
    last = db.get_state("last_daily_report_date")
    if not report_due(now_local, cfg.daily_report_time, last):
        return
    start_local = datetime.combine(now_local.date(), clock_time.min, tzinfo=now_local.tzinfo)
    totals = db.day_totals(iso(start_local), iso(now_local + timedelta(minutes=1)))
    depth, age = db.queue_stats(utcnow())
    oldest = None if age is None else age / 60
    today = now_local.date().isoformat()
    if db.get_state("queue_old_streak_date") == today:
        streak = int(db.get_state("queue_old_streak") or "0")
    else:
        if oldest is not None and oldest > cfg.queue_warn_minutes:
            streak = int(db.get_state("queue_old_streak") or "0") + 1
        else:
            streak = 0
        db.set_state("queue_old_streak", str(streak))
        db.set_state("queue_old_streak_date", today)
    pause = db.paused_until()
    if db.needs_setup():
        pause_text = "ждёт setup"
    elif pause is not None and pause > utcnow():
        pause_text = "до " + pause.astimezone(LONDON).strftime("%H:%M")
    else:
        pause_text = "нет"
    text = daily_report_text(
        when_label=now_local.strftime("%d %b %H:%M"),
        seen=totals["seen"],
        filtered=totals["filtered"],
        opened=totals["opened"],
        sent=totals["sent"],
        queue_depth=depth,
        oldest_minutes=oldest,
        pause_text=pause_text,
        needs_setup=db.needs_setup(),
        queue_old_days=streak,
        book=book_report_line(db, iso(start_local), iso(now_local + timedelta(minutes=1))),
    )
    if tg.send_text(text):
        db.set_state("last_daily_report_date", now_local.date().isoformat())
        log.info("daily report sent")


def build_status(db: Database) -> str:
    last = db.last_cycle()
    if last is None:
        last_text = "ещё не было"
    else:
        moment = parse_iso(last["finished_at"] or last["started_at"])
        stamp = moment.astimezone(LONDON).strftime("%Y-%m-%d %H:%M") if moment else "—"
        last_text = (
            f"{stamp} (увидено {last['seen']}, открыто {last['opened']}, отправлено {last['sent']})"
        )
    depth, age = db.queue_stats(utcnow())
    pause = db.paused_until()
    needs = db.needs_setup()
    if needs:
        pause_text = "ждёт setup"
    elif pause is not None and pause > utcnow():
        pause_text = "до " + pause.astimezone(LONDON).strftime("%Y-%m-%d %H:%M")
    else:
        pause_text = "нет"
    oldest = None if age is None else age / 60
    return status_text(
        last_cycle=last_text,
        queue_depth=depth,
        oldest_minutes=oldest,
        pause_text=pause_text,
        needs_setup=needs,
        book=book_status_line(db),
    )


def _sleep_between_cycles(cfg, db, tg) -> None:
    seconds = rand_seconds(cfg.pause_between_cycles_min * 60, cfg.pause_between_cycles_max * 60)
    log.info("pause %.0f min", seconds / 60)
    _sleep(seconds, cfg, db, tg)


def _sleep(seconds: float, cfg, db, tg) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        _maybe_report(cfg, db, tg)
        time.sleep(min(30, max(0.0, deadline - time.time())))


def _close_browser(browser: Browser | None) -> None:
    if browser is not None:
        browser.stop()


def _setup_logging() -> None:
    log_dir = ROOT / "data"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_dir / "scanner.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


class SingleInstance:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(path, "a+b")
        if os.path.getsize(path) == 0:
            self._fh.write(b" ")
            self._fh.flush()
        self._fh.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("Сканер уже запущен.") from exc

    def close(self) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        self._fh.close()


if __name__ == "__main__":
    main()
