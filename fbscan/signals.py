from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qsl, urlparse

CAPTCHA_PHRASES = (
    "confirm you're human",
    "confirm that you are human",
    "security check",
    "enter the characters you see",
    "i'm not a robot",
)


@dataclass(frozen=True)
class PageView:
    url: str
    title: str
    nav_status: int | None
    header_text: str
    item_link_count: int


def interpret_page(
    view: PageView,
    *,
    require_items: bool,
    require_location: str | None,
) -> str | None:
    """Return a stop kind, or None when the page is usable.

    Kinds: rate_limit, login, checkpoint, captcha, left, location, parse.
    """
    url = (view.url or "").strip()
    low_url = url.lower()
    title = (view.title or "").lower()
    header = (view.header_text or "").lower()
    probe = f"{title}\n{header}"

    if view.nav_status == 429:
        return "rate_limit"
    if not url:
        return "left"
    if _is_login(low_url) or "log in to facebook" in title or title.strip() in {"log in", "login"}:
        return "login"
    if _is_checkpoint(low_url):
        return "checkpoint"
    if "captcha" in low_url or any(phrase in probe for phrase in CAPTCHA_PHRASES):
        return "captcha"
    if not _is_facebook(url):
        return "left"
    if "/marketplace" not in urlparse(url).path.lower():
        return "left"
    if require_location and require_location.casefold() not in header:
        return "location"
    if require_items and view.item_link_count <= 0:
        return "parse"
    return None


def _is_facebook(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host.endswith("facebook.com") or host.endswith("fb.com")


def _is_login(url: str) -> bool:
    return any(
        part in url
        for part in (
            "facebook.com/login",
            "/login.php",
            "login/device-based",
            "/recover/",
            "/login/web",
        )
    )


def _is_checkpoint(url: str) -> bool:
    return any(
        part in url
        for part in (
            "/checkpoint/",
            "two_step_verification",
            "two_factor",
            "/auth_platform/",
        )
    )


_TRACKING_QUERY = {"ref", "refsrc", "locale", "paipv", "_rdr"}


def is_home_url(url: str, home: str) -> bool:
    current = urlparse(url)
    base = urlparse(home)
    path = current.path.rstrip("/")
    home_path = (base.path or "/marketplace").rstrip("/")
    extra = {key for key, _value in parse_qsl(current.query)} - _TRACKING_QUERY
    return path == home_path and not extra
