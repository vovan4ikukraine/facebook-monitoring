from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

from fbscan.config import Config
from fbscan.signals import PageView

log = logging.getLogger("fbscan")


def _is_already_closed_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "targetclosederror",
            "target page, context or browser has been closed",
            "browsercontext.close: target page",
            "connection closed while reading from the driver",
            "connection closed",
        )
    )

_HEADER_JS = """
(label) => {
  const bits = [];
  const banner = document.querySelector('[role="banner"]');
  if (banner) bits.push(banner.innerText || '');
  const city = String(label || '').trim().toLowerCase();
  const radiusRe = /within\\s+\\d+|\\bkm\\b|kilomet|\\bmiles?\\b/i;
  const nodes = document.querySelectorAll('a, [role="button"], [aria-label]');
  const seenText = new Set();
  let seen = 0;
  for (const node of nodes) {
    if (node.closest && node.closest('a[href*="/marketplace/item/"]')) continue;
    const href = ((node.href || (node.getAttribute && node.getAttribute('href')) || '') + '');
    if (href.indexOf('/marketplace/item/') !== -1) continue;
    const text = ((node.getAttribute('aria-label') || node.innerText || '') + '').trim();
    if (!text || text.length > 80) continue;
    const low = text.toLowerCase();
    if (!((city && low.indexOf(city) !== -1) || radiusRe.test(text))) continue;
    if (seenText.has(text)) continue;
    seenText.add(text);
    bits.push(text);
    seen += 1;
    if (seen > 40) break;
  }
  return {
    header: bits.join('\\n'),
    count: document.querySelectorAll('a[href*="/marketplace/item/"]').length
  };
}
"""

_CARDS_JS = """
() => {
  const anchors = Array.from(document.querySelectorAll('a[href*="/marketplace/item/"]'));
  const out = [];
  const seen = new Set();
  const itemRe = /\\/marketplace\\/item\\/(\\d+)/;
  for (const anchor of anchors) {
    const href = anchor.href || '';
    const match = href.match(itemRe);
    if (!match || seen.has(match[1])) continue;
    seen.add(match[1]);
    let text = (anchor.innerText || '').trim();
    let el = anchor.parentElement;
    for (let i = 0; i < 12 && el && el !== document.body; i++) {
      const ids = new Set();
      for (const link of el.querySelectorAll('a[href*="/marketplace/item/"]')) {
        const found = (link.href || '').match(itemRe);
        if (found) ids.add(found[1]);
      }
      if (ids.size > 1) break;
      const next = (el.innerText || '').trim();
      if (next.length > 1200) break;
      if (next.length > text.length) text = next;
      el = el.parentElement;
    }
    if (text.length > 1200) text = text.slice(0, 1200);
    out.push({ id: match[1], href, text });
  }
  return out;
}
"""

_SCROLL_JS = """
() => {
  let best = null;
  let bestDelta = 0;
  for (const el of document.querySelectorAll('div')) {
    const delta = el.scrollHeight - el.clientHeight;
    if (delta < 200 || el.clientHeight < 300) continue;
    if (delta > bestDelta) {
      best = el;
      bestDelta = delta;
    }
  }
  if (best) {
    best.scrollBy(0, Math.max(700, best.clientHeight * 0.8));
  } else {
    window.scrollBy(0, Math.max(700, window.innerHeight * 0.85));
  }
}
"""

_DETAIL_JS = """
() => {
  const main = document.querySelector('[role="main"]') || document.body;
  const dialogs = Array.from(main.querySelectorAll('[role="dialog"]'));
  const dialog = dialogs.find(node => node.querySelector('h1')) || null;
  const root = dialog || main;
  const titleEl = root.querySelector('h1');
  const title = titleEl ? (titleEl.innerText || '').trim() : '';
  const text = (root.innerText || '').slice(0, 8000);
  const images = [];
  const seen = new Set();
  const relatedRe = /today's picks|suggested for you|related items|more from this seller|you may also like|sponsored/i;
  const excluded = (img) => {
    if (img.closest('[role="complementary"], [aria-label*="Suggested"], [aria-label*="Related"]')) return true;
    let node = img.parentElement;
    while (node && node !== root) {
      const label = [
        node.getAttribute('aria-label') || '',
        node.getAttribute('data-pagelet') || '',
        (node.innerText || '').slice(0, 500)
      ].join(' ');
      if (relatedRe.test(label)) return true;
      node = node.parentElement;
    }
    return false;
  };
  for (const img of root.querySelectorAll('img')) {
    const src = img.currentSrc || img.src || '';
    if (!src || seen.has(src) || excluded(img)) continue;
    if (img.closest('a[href*="/marketplace/item/"]')) continue;
    const w = img.naturalWidth || 0;
    const h = img.naturalHeight || 0;
    if (w < 200 || h < 200) continue;
    seen.add(src);
    images.push(src);
    if (images.length >= 6) break;
  }
  return { title, text, images };
}
"""


def is_offline_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    markers = (
        "err_internet_disconnected",
        "err_name_not_resolved",
        "err_network_changed",
        "err_connection_reset",
        "err_connection_refused",
        "err_connection_closed",
        "err_address_unreachable",
        "err_timed_out",
        "target closed",
        "has been closed",
        "context or browser",
    )
    return any(marker in text for marker in markers)


def find_chrome() -> str:
    candidates = [
        os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    raise SystemExit(
        "Не удалось открыть обычный Chrome. Установите Google Chrome. Headless не используется."
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _debugging_ready(port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


class Browser:
    def __init__(self, cfg: Config, *, minimized: bool):
        self.cfg = cfg
        self.minimized = minimized
        self._playwright = None
        self._cdp_browser = None
        self._chrome_proc: subprocess.Popen | None = None
        self._debug_port: int | None = None
        self._context = None
        self.page = None

    def start(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise SystemExit(
                "Нет пакета playwright. Выполните: pip install -r requirements.txt"
            ) from exc
        self.cfg.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = sync_playwright().start()
        args = [
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if self.minimized:
            args.append("--start-minimized")
        try:
            self._context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.cfg.chrome_profile_dir),
                channel="chrome",
                headless=False,
                no_viewport=True,
                locale="en-GB",
                chromium_sandbox=True,
                args=args,
            )
        except Exception as exc:
            self.stop()
            message = str(exc)
            lowered = message.lower()
            if "executable doesn't exist" in lowered or "channel" in lowered:
                raise SystemExit(
                    "Не удалось открыть обычный Chrome. Установите Google Chrome. "
                    "Headless не используется."
                ) from exc
            raise SystemExit(
                "Не удалось открыть профиль Chrome. Закройте другие окна с этим профилем "
                "и повторите.\n" + message
            ) from exc
        self._context.set_default_timeout(20_000)
        self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
        if self.minimized:
            self._minimize()

    def open_for_setup(self) -> None:
        """Open stock Chrome. Playwright attaches only after the user presses Enter."""
        exe = find_chrome()
        self.cfg.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        port = _free_port()
        self._debug_port = port
        launch: dict = {}
        if os.name == "nt":
            launch["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            self._chrome_proc = subprocess.Popen(
                [
                    exe,
                    f"--user-data-dir={self.cfg.chrome_profile_dir}",
                    f"--remote-debugging-port={port}",
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-allow-origins=*",
                    self.cfg.marketplace_home,
                ],
                **launch,
            )
        except OSError as exc:
            raise SystemExit(f"Не удалось запустить Chrome: {exc}") from exc
        if not _debugging_ready(port, 20):
            self.stop()
            raise SystemExit(
                "Chrome не открылся. Закройте другие окна с профилем chrome-profile и повторите."
            )

    def attach_setup(self) -> None:
        if self._debug_port is None:
            raise RuntimeError("Chrome для setup не запущен")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise SystemExit(
                "Нет пакета playwright. Выполните: pip install -r requirements.txt"
            ) from exc
        self._playwright = sync_playwright().start()
        self._cdp_browser = self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self._debug_port}"
        )
        self.page = self._pick_page()
        self._context = self.page.context
        self._context.set_default_timeout(20_000)

    def stop(self) -> None:
        try:
            if self._cdp_browser is not None:
                self._cdp_browser.close()
            elif self._debug_port is not None and _debugging_ready(self._debug_port, 1):
                self._close_debug_chrome()
            elif self._context is not None:
                self._context.close()
        except Exception as exc:
            if _is_already_closed_error(exc):
                log.info("Chrome was already closed before Playwright cleanup")
            else:
                log.exception("close chrome")
        if self._chrome_proc is not None and self._chrome_proc.poll() is None:
            self._chrome_proc.terminate()
            try:
                self._chrome_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._chrome_proc.kill()
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception as exc:
            if _is_already_closed_error(exc):
                log.info("Playwright driver was already closed during shutdown")
            else:
                log.exception("stop playwright")
        self._cdp_browser = None
        self._chrome_proc = None
        self._debug_port = None
        self._context = None
        self._playwright = None
        self.page = None

    def _close_debug_chrome(self) -> None:
        started_here = self._playwright is None
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return
        if started_here:
            self._playwright = sync_playwright().start()
        browser = self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self._debug_port}"
        )
        browser.close()

    def _pick_page(self):
        pages = []
        for context in self._cdp_browser.contexts:
            pages.extend(context.pages)
        facebook = [page for page in pages if "facebook.com" in (page.url or "")]
        if facebook:
            return facebook[-1]
        if pages:
            return pages[-1]
        raise RuntimeError("В Chrome нет открытой вкладки")

    def goto(self, url: str) -> int | None:
        if self.page is None:
            raise RuntimeError("browser is not started")
        response = self.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        try:
            self.page.wait_for_selector('a[href*="/marketplace/item/"]', timeout=12_000)
        except Exception:
            pass
        if response is None:
            return None
        return response.status

    def view(self, nav_status: int | None) -> PageView:
        if self.page is None:
            return PageView("", "", nav_status, "", 0)
        title = ""
        try:
            title = self.page.title()
        except Exception:
            title = ""
        header = ""
        count = 0
        try:
            payload = self.page.evaluate(_HEADER_JS, self.cfg.location_label)
            header = (payload or {}).get("header") or ""
            count = int((payload or {}).get("count") or 0)
        except Exception:
            log.exception("read page")
        return PageView(
            url=self.page.url or "",
            title=title,
            nav_status=nav_status,
            header_text=header,
            item_link_count=count,
        )

    def cards(self) -> list[dict]:
        if self.page is None:
            return []
        data = self.page.evaluate(_CARDS_JS)
        return list(data or [])

    def scroll(self) -> None:
        if self.page is None:
            return
        self.page.evaluate(_SCROLL_JS)

    def detail(self) -> dict:
        if self.page is None:
            return {"title": "", "text": "", "images": []}
        self._click_see_more()
        try:
            self.page.wait_for_function(
                """() => {
                  const main = document.querySelector('[role="main"]') || document.body;
                  return Array.from(main.querySelectorAll('img')).some(
                    img => (img.naturalWidth || 0) >= 200
                  );
                }""",
                timeout=8_000,
            )
        except Exception:
            pass
        data = self.page.evaluate(_DETAIL_JS)
        return data or {"title": "", "text": "", "images": []}

    def download(self, url: str) -> bytes:
        if self._context is None or not url:
            return b""
        try:
            response = self._context.request.get(url, timeout=20_000)
        except Exception:
            log.info("image download failed")
            return b""
        if not response.ok:
            return b""
        body = response.body()
        if not body or len(body) < 800:
            return b""
        return body

    def _click_see_more(self) -> None:
        try:
            button = self.page.get_by_role("button", name=re.compile(r"^see more$", re.I))
            if button.count():
                button.first.click(timeout=1500)
                self.page.wait_for_timeout(400)
        except Exception:
            return

    def _minimize(self) -> None:
        try:
            session = self._context.new_cdp_session(self.page)
            info = session.send("Browser.getWindowForTarget")
            session.send(
                "Browser.setWindowBounds",
                {"windowId": info["windowId"], "bounds": {"windowState": "minimized"}},
            )
        except Exception:
            log.info("chrome stayed as the OS opened it")
