"""
booking_playwright_worker.py — Production Playwright booking engine.

Drop-in replacement for flare_bot.run_instance() — no FlareSolverr needed.
Uses real Chrome with persistent browser profile + residential proxy.

Auto-generates personal details (name/phone/zip/country) when not supplied.
Fetches a real email via alias_manager (burner/faker/simplelogin/addy).

Interface (matches flare_bot.run_instance exactly):
    from booking_playwright_worker import run_instance_playwright
    await run_instance_playwright(user_details, instance_id=0, status_callback=cb)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp
from dotenv import load_dotenv
from faker import Faker
from playwright.async_api import async_playwright, Page

from alias_manager import create_alias, _create_faker_email
from util import UserDetails

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOGS_DIR = Path(__file__).resolve().parent / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger("playwright_worker")
if not logger.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

BASE_URL = "https://resa.notredamedeparis.fr"
RESERVATION_URL = f"{BASE_URL}/en/reservationindividuelle/tickets"
TIMESLOTS_URL = f"{BASE_URL}/script/timeslots"
DEFAULT_PAYMENT_TURNSTILE_SITEKEY = "0x4AAAAAAA1IAg9Oedxa-RnI"

# Browser profile base dir — each worker instance gets its own subdirectory
BROWSER_PROFILE_BASE = Path(
    os.getenv("WORKER_BROWSER_PROFILE_BASE_DIR", "browser_profiles")
).resolve()

# Timeouts (milliseconds for Playwright, seconds for Python sleeps)
NAV_TIMEOUT_MS = 90_000       # page navigations
FORM_TIMEOUT_MS = 90_000      # form submit waits
SETTLE_MS = 5_000             # pause after each navigation

# Waiting room
WAITING_ROOM_KEYWORDS = [
    "waiting room", "salle d'attente", "patienter",
    "forte affluence", "queue", "veuillez patienter",
]
WAITING_ROOM_POLL_S = int(os.getenv("WAITING_ROOM_POLL_INTERVAL_SECONDS", "15"))
WAITING_ROOM_MAX_S = int(os.getenv("WAITING_ROOM_MAX_WAIT_SECONDS", "600"))

# Block / site protection keywords
DATADOME_MARKERS = [
    "verification required", "slide right to secure",
    "just a moment", "checking your browser", "enable javascript and cookies",
    "captcha-delivery.com",  # DataDome captcha page URL
]
# Stricter markers only present on the actual challenge page (not on normal pages)
DATADOME_CHALLENGE_MARKERS = [
    "captcha-delivery.com",
    "slide right to secure",
    "verification required",
    # Cloudflare Turnstile / managed challenge
    "challenges.cloudflare.com",
    "cf-mitigated",
]
ORDER_LIMIT_MARKERS = [
    "maximum amount of orders", "orderlimitreached", "order limit reached",
]
SLOT_FULL_MARKERS = [
    "slot capacity reached", "fully booked", "no longer available",
    "no availability",
]
CONFIRMATION_MARKERS = [
    "reservation is confirmed", "booking is confirmed",
    "thank you for your reservation", "your reservation",
    "thank-you", "orderhash", "thank",
]


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------

class PlaywrightBookingError(RuntimeError):
    """Base class — all booking errors inherit from this."""


class DataDomeBlockError(PlaywrightBookingError):
    """DataDome or Cloudflare JS challenge blocked the request.
    Worker will retry with a fresh proxy."""


class WaitingRoomTimeoutError(PlaywrightBookingError):
    """Spent too long in the Notre-Dame waiting room."""


class SlotFullError(PlaywrightBookingError):
    """Requested slot is unavailable or has insufficient capacity."""


class OrderLimitError(PlaywrightBookingError):
    """Site-enforced per-user/IP order cap reached — do NOT retry."""


class TurnstileError(PlaywrightBookingError):
    """CapSolver failed to solve the Turnstile CAPTCHA."""


class CSRFMissingError(PlaywrightBookingError):
    """CSRF token absent from page — session may be broken."""


class ConfirmationError(PlaywrightBookingError):
    """Booking submitted but confirmation page not detected."""


# ---------------------------------------------------------------------------
# Personal-details generator  (deterministic — same task_id → same details)
# ---------------------------------------------------------------------------

_FIRST_NAMES = (
    "James", "Emma", "Noah", "Olivia", "Liam", "Ava",
    "Mason", "Sophia", "Ethan", "Grace", "Henry", "Chloe",
    "Lucas", "Mia", "Logan", "Amelia", "Aiden", "Harper",
    "Jackson", "Ella", "Sebastian", "Scarlett", "Carter", "Victoria",
)
_LAST_NAMES = (
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia",
    "Miller", "Davis", "Wilson", "Taylor", "Anderson", "Clark",
    "Carter", "Lewis", "Walker", "Hall", "Young", "Allen",
    "Wright", "Scott", "Torres", "Nguyen", "Hill", "Flores",
)
_US_PROFILES = (
    {"zip": "02108", "area_codes": ("617", "857")},
    {"zip": "10001", "area_codes": ("212", "332", "646", "917")},
    {"zip": "19103", "area_codes": ("215", "267", "445")},
    {"zip": "30303", "area_codes": ("404", "470", "678")},
    {"zip": "33130", "area_codes": ("305", "786")},
    {"zip": "60601", "area_codes": ("312", "773", "872")},
    {"zip": "75201", "area_codes": ("214", "469", "972")},
    {"zip": "77002", "area_codes": ("281", "346", "713", "832")},
    {"zip": "80202", "area_codes": ("303", "720")},
    {"zip": "85004", "area_codes": ("480", "602", "623")},
    {"zip": "90012", "area_codes": ("213", "323", "310", "424")},
    {"zip": "92101", "area_codes": ("619", "858")},
    {"zip": "94105", "area_codes": ("415", "628")},
    {"zip": "97220", "area_codes": ("503", "971")},
    {"zip": "98101", "area_codes": ("206", "253", "425")},
)


def _stable_int(*parts: object) -> int:
    raw = "|".join(str(p) for p in parts).encode()
    return int(hashlib.sha1(raw).hexdigest()[:12], 16)


def _stable_choice(options: tuple, *parts: object) -> str:
    return options[_stable_int(*parts) % len(options)]


def _stable_digits(length: int, *parts: object) -> str:
    seed = "|".join(str(p) for p in parts)
    digest = hashlib.sha1(seed.encode()).hexdigest()
    digits = ""
    while len(digits) < length:
        digits += "".join(c for c in digest if c.isdigit())
        digest = hashlib.sha1(digest.encode()).hexdigest()
    return digits[:length]


def generate_personal_details(identity_key: str) -> dict[str, str]:
    """Return stable fake US personal details seeded by identity_key."""
    first = _stable_choice(_FIRST_NAMES, identity_key, "first")
    last = _stable_choice(_LAST_NAMES, identity_key, "last")
    profile = _US_PROFILES[_stable_int(identity_key, "profile") % len(_US_PROFILES)]
    area = _stable_choice(profile["area_codes"], identity_key, "area")
    exch_first = str(2 + _stable_int(identity_key, "exch") % 8)
    phone = f"{area}{exch_first}{_stable_digits(6, identity_key, 'phone')}"
    return {
        "firstName": first,
        "lastName": last,
        "phone": phone,
        "zip": profile["zip"],
        "country": "United States Of America",
    }


# ---------------------------------------------------------------------------
# Proxy helpers
# ---------------------------------------------------------------------------

def proxy_from_line(line: str) -> dict | None:
    """Parse 'host:port:user:pass' into a Playwright proxy dict."""
    if not line:
        return None
    parts = line.split(":", 3)
    if len(parts) < 4:
        logger.warning("proxy_from_line: bad format '%s'", line[:40])
        return None
    host, port, user, password = parts
    return {"server": f"http://{host}:{port}", "username": user, "password": password}


def proxy_display(line: str) -> str:
    parts = line.split(":")
    return f"{parts[0]}:{parts[1]}:{parts[2]}:***" if len(parts) >= 4 else line


def _flare_cookies_to_playwright(cookies: list[dict]) -> list[dict]:
    """Convert FlareSolverr cookie dicts to the format Playwright's add_cookies() expects."""
    same_site_map = {"strict": "Strict", "lax": "Lax", "none": "None"}
    result = []
    for c in cookies:
        name = c.get("name", "")
        value = c.get("value", "")
        if not name or value is None:
            continue
        pw: dict = {"name": name, "value": str(value)}
        if c.get("domain"):
            pw["domain"] = c["domain"]
        pw["path"] = c.get("path") or "/"
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            pw["expires"] = float(expires)
        if c.get("httpOnly"):
            pw["httpOnly"] = True
        if c.get("secure"):
            pw["secure"] = True
        ss = same_site_map.get((c.get("sameSite") or "").lower())
        if ss:
            pw["sameSite"] = ss
        result.append(pw)
    return result


async def _bootstrap_cf_cookies_via_flaresolverr(
    target_url: str,
    proxy_line: str = "",
    flaresolverr_url: str = "http://127.0.0.1:8191/v1",
) -> tuple[list[dict], str]:
    """GET target_url through FlareSolverr to solve Cloudflare, return (cookies, user_agent)."""
    payload: dict = {"cmd": "request.get", "url": target_url, "maxTimeout": 120000}
    if proxy_line:
        parts = proxy_line.split(":", 3)
        if len(parts) >= 4:
            host, port, user, password = parts
            payload["proxy"] = {"url": f"http://{host}:{port}", "username": user, "password": password}

    logger.info("CF bootstrap via FlareSolverr (%s) for %s", flaresolverr_url, target_url)
    async with aiohttp.ClientSession() as sess:
        async with sess.post(
            flaresolverr_url,
            json=payload,
            timeout=aiohttp.ClientTimeout(total=130),
        ) as resp:
            data = await resp.json(content_type=None)

    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr status={data.get('status')!r}: {data.get('message', data)}")

    solution = data.get("solution", {})
    cookies = solution.get("cookies", [])
    user_agent = solution.get("userAgent", "")
    logger.info(
        "FlareSolverr bootstrap OK — %d cookie(s) %s",
        len(cookies),
        [c.get("name") for c in cookies],
    )
    return cookies, user_agent


# ---------------------------------------------------------------------------
# HTML-state detectors
# ---------------------------------------------------------------------------

def _contains(html: str, markers: list[str]) -> bool:
    lowered = html.lower()
    return any(m in lowered for m in markers)


def _is_datadome(html: str) -> bool:
    return _contains(html, DATADOME_MARKERS)


def _is_datadome_cookie_refresh(html: str) -> str | None:
    """Detect DataDome JSON cookie-refresh: {"status":200,"cookie":"datadome=..."}.
    Returns the cookie value (without 'datadome=' prefix) if found, else None."""
    import re
    m = re.search(r'"cookie"\s*:\s*"(datadome=[^"]+)"', html)
    if m:
        return m.group(1)[len("datadome="):]
    return None


async def _inject_datadome_cookie(page: Page, cookie_value: str) -> None:
    """Inject a datadome cookie value into the page via JS (bypasses Playwright validation)."""
    await page.evaluate(
        "v => { document.cookie = 'datadome=' + v + '; path=/; max-age=86400'; }",
        cookie_value,
    )


async def _solve_datadome_2captcha(
    website_url: str,
    captcha_url: str,
    user_agent: str,
    proxy_line: str,
    log: Callable[[str], None],
) -> str | None:
    """Submit DataDomeSliderTask to 2captcha and return solved cookie value."""
    api_key = os.getenv("TWOCAPTCHA_API_KEY") or os.getenv("TWO_CAPTCHA_API_KEY")
    if not api_key:
        log("2captcha API key not set — cannot solve DataDome")
        return None
    if not proxy_line:
        log("Proxy required for DataDome solving — skipping")
        return None

    parts = proxy_line.split(":")
    if len(parts) < 2:
        log(f"Invalid proxy format for 2captcha: {proxy_line[:30]}")
        return None

    host, port = parts[0], parts[1]
    task: dict[str, Any] = {
        "type": "DataDomeSliderTask",
        "websiteURL": website_url,
        "captchaUrl": captcha_url,
        "userAgent": user_agent,
        "proxyType": "http",
        "proxyAddress": host,
        "proxyPort": int(port),
    }
    if len(parts) >= 4:
        task["proxyLogin"] = parts[2]
        task["proxyPassword"] = parts[3]

    create_url = "https://api.2captcha.com/createTask"
    result_url = "https://api.2captcha.com/getTaskResult"

    log(f"Submitting DataDomeSliderTask to 2captcha for {website_url[:60]}")
    async with aiohttp.ClientSession() as session:
        try:
            async with session.post(create_url, json={"clientKey": api_key, "task": task}) as resp:
                if resp.status != 200:
                    log(f"2captcha createTask HTTP {resp.status}")
                    return None
                data = await resp.json()
            if data.get("errorId", 0) != 0:
                log(f"2captcha createTask error: {data.get('errorDescription')}")
                return None
            task_id = data.get("taskId")
            if not task_id:
                log("2captcha did not return taskId")
                return None
            log(f"2captcha task {task_id} created — polling…")
            for _ in range(60):
                await asyncio.sleep(3)
                async with session.post(result_url, json={"clientKey": api_key, "taskId": task_id}) as resp:
                    if resp.status != 200:
                        continue
                    res = await resp.json()
                if res.get("errorId", 0) != 0:
                    log(f"2captcha poll error: {res.get('errorDescription')}")
                    return None
                if res.get("status") == "ready":
                    cookie_str = res.get("solution", {}).get("cookie")
                    log("2captcha DataDome solved successfully")
                    return cookie_str
            log("2captcha solving timed out after 180s")
        except Exception as exc:
            log(f"2captcha exception: {exc}")
    return None


async def _solve_datadome_on_page(page: Page, proxy_line: str, log: Callable[[str], None]) -> bool:
    """Detect and solve DataDome on the current page. Returns True if solved."""
    import re
    html = await page.content()
    current_url = page.url

    # Case 1: JSON cookie-refresh response
    refresh_value = _is_datadome_cookie_refresh(html)
    if refresh_value:
        log("DataDome cookie-refresh detected — injecting and reloading")
        await _inject_datadome_cookie(page, refresh_value)
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(10_000)
        except Exception as exc:
            log(f"Reload after cookie-refresh failed: {exc}")
        return True

    # Case 2: Full DataDome challenge page — must have the captcha-delivery URL
    captcha_url_match = re.search(r'(https://geo\.captcha-delivery\.com/captcha/[^"\'<>\s]+)', html)
    if not captcha_url_match:
        log("DataDome markers matched but no captcha-delivery URL — may be a false positive, skipping")
        return False

    captcha_url = captcha_url_match.group(1)
    user_agent = await page.evaluate("navigator.userAgent")
    log(f"DataDome challenge detected — submitting to 2captcha")

    solved = await _solve_datadome_2captcha(
        website_url=current_url,
        captcha_url=captcha_url,
        user_agent=user_agent,
        proxy_line=proxy_line,
        log=log,
    )
    if not solved:
        log("DataDome 2captcha solve failed")
        return False

    cookie_value = solved
    if cookie_value.lower().startswith("datadome="):
        cookie_value = cookie_value[len("datadome="):]

    log(f"DataDome solved — injecting cookie and reloading")
    await _inject_datadome_cookie(page, cookie_value)
    try:
        await page.reload(wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(10_000)
    except Exception as exc:
        log(f"Reload after 2captcha inject failed: {exc}")
    return True


def _is_waiting_room(html: str) -> bool:
    return _contains(html, WAITING_ROOM_KEYWORDS)


def _is_order_limit(html: str) -> bool:
    return _contains(html, ORDER_LIMIT_MARKERS)


def _is_slot_full(html: str) -> bool:
    return _contains(html, SLOT_FULL_MARKERS)


def _is_confirmed(url: str, html: str) -> bool:
    """
    Strict confirmation check. Only reliable signals count — the site is a
    'reservation' site whose ordinary pages contain words like 'thank' and
    'your reservation', so loose markers cause false-positive 'completed'
    bookings. A booking is confirmed only when the URL reaches the thank-you /
    orderHash page, or the page text says it unambiguously.
    """
    u = url.lower()
    if (
        "thank-you" in u
        or "thankyou" in u
        or "thank_you" in u
        or "orderhash" in u
    ):
        return True
    lowered = html.lower()
    return any(
        m in lowered
        for m in (
            "reservation is confirmed",
            "booking is confirmed",
            "your reservation is confirmed",
            "your booking is confirmed",
            "thank you for your reservation",
            "thank you for your booking",
            "orderhash",
        )
    )


# ---------------------------------------------------------------------------
# CapSolver — Turnstile solver
# ---------------------------------------------------------------------------

CAPSOLVER_CREATE = "https://api.capsolver.com/createTask"
CAPSOLVER_RESULT = "https://api.capsolver.com/getTaskResult"


async def solve_turnstile(
    page_url: str,
    site_key: str,
    log: Callable[[str], None],
    proxy: str | None = None,
) -> str:
    """Solve a Cloudflare Turnstile via CapSolver. Returns the token string.

    Pass proxy as 'host:port:user:pass' to use AntiTurnstileTask (with proxy),
    which avoids IP mismatch between the solver and the form submission IP.
    """
    api_key = os.getenv("CAPSOLVER_API_KEY", "").strip()
    if not api_key:
        raise TurnstileError("CAPSOLVER_API_KEY is not set")

    task: dict = {
        "websiteURL": page_url,
        "websiteKey": site_key,
    }

    # Use the same proxy for solving so the token IP matches the browser IP.
    if proxy:
        parts = proxy.split(":")
        if len(parts) >= 4:
            task["type"] = "AntiTurnstileTask"
            task["proxyType"] = "http"
            task["proxyAddress"] = parts[0]
            task["proxyPort"] = int(parts[1])
            task["proxyLogin"] = parts[2]
            task["proxyPassword"] = ":".join(parts[3:])
        else:
            task["type"] = "AntiTurnstileTaskProxyLess"
    else:
        task["type"] = "AntiTurnstileTaskProxyLess"

    payload = {
        "clientKey": api_key,
        "task": task,
    }

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
        async with http.post(CAPSOLVER_CREATE, json=payload) as resp:
            create_data = await resp.json(content_type=None)

        if create_data.get("errorId", 0) != 0:
            raise TurnstileError(
                f"CapSolver createTask error: {create_data.get('errorDescription')}"
            )
        task_id = create_data.get("taskId", "")
        if not task_id:
            raise TurnstileError("CapSolver returned no taskId")

        log(f"CapSolver task created: {task_id}")

        for _ in range(90):           # poll up to 3 minutes
            await asyncio.sleep(2)
            async with http.post(
                CAPSOLVER_RESULT,
                json={"clientKey": api_key, "taskId": task_id},
            ) as resp:
                result = await resp.json(content_type=None)

            status = result.get("status", "")
            if status == "ready":
                token = result.get("solution", {}).get("token", "")
                if not token:
                    raise TurnstileError("CapSolver ready but token is empty")
                log(f"Turnstile solved: {token[:22]}…")
                return token
            if status == "failed":
                raise TurnstileError(
                    f"CapSolver task failed: {result.get('errorDescription')}"
                )

    raise TurnstileError("CapSolver polling timed out (180 s)")


# ---------------------------------------------------------------------------
# Low-level page utilities
# ---------------------------------------------------------------------------

async def _post_form(page: Page, url: str, fields: dict[str, str]) -> None:
    """Submit a hidden HTML form via JS and wait for navigation."""
    await page.evaluate(
        """({url, fields}) => {
            const f = document.createElement('form');
            f.method = 'POST'; f.action = url; f.style.display = 'none';
            for (const [n, v] of Object.entries(fields)) {
                const i = document.createElement('input');
                i.type = 'hidden'; i.name = n; i.value = v;
                f.appendChild(i);
            }
            document.body.appendChild(f); f.submit();
        }""",
        {"url": url, "fields": fields},
    )
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=FORM_TIMEOUT_MS)
    except Exception:
        await page.wait_for_timeout(8_000)


async def _get_csrf(page: Page) -> tuple[str, str]:
    result = await page.evaluate("""
    () => ({
        name:  document.querySelector('input[name="csrf_name"]')?.value  || "",
        value: document.querySelector('input[name="csrf_value"]')?.value || ""
    })
    """)
    return result["name"], result["value"]


async def _handle_waiting_room(page: Page, log: Callable[[str], None]) -> None:
    """Block until the site exits the waiting room or raise WaitingRoomTimeoutError."""
    html = await page.content()
    if not _is_waiting_room(html):
        return

    log("Waiting room detected — polling…")
    waited = 0
    while waited < WAITING_ROOM_MAX_S:
        await asyncio.sleep(WAITING_ROOM_POLL_S)
        waited += WAITING_ROOM_POLL_S
        try:
            await page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Exception:
            pass
        html = await page.content()
        if not _is_waiting_room(html):
            log(f"Left waiting room after {waited}s")
            return
        log(f"Still in waiting room — {waited}/{WAITING_ROOM_MAX_S}s")

    raise WaitingRoomTimeoutError(
        f"Waiting room exceeded {WAITING_ROOM_MAX_S}s — giving up"
    )


# ---------------------------------------------------------------------------
# BookingEngine — orchestrates the 6-step flow
# ---------------------------------------------------------------------------

class BookingEngine:
    """
    Runs the full Notre-Dame ticket booking flow for a single task.

    Steps:
      1. Navigate to tickets page, handle DataDome/waiting-room, submit ticket count
      2. Fetch timeslots, validate seat count, submit calendar (date + time)
      3. Fill personal details (name / email / phone / zip / country)
      4. Submit zero-donation → lands on summary page
      5. Submit summary → lands on final payment page
      6. Check T&C, solve Turnstile via CapSolver, click Complete, verify thank-you
    """

    def __init__(
        self,
        *,
        task_id: str,
        first_name: str,
        last_name: str,
        email: str,
        phone: str,
        zip_code: str,
        country: str,
        date: str,
        time: str,
        ticket_count: int,
        proxy_line: str,
        profile_dir: Path,
        instance_id: int,
        log: Callable[[str, int], None],
        stage_cb: Callable[[str], None],
    ) -> None:
        self.task_id = task_id
        self.first_name = first_name
        self.last_name = last_name
        self.email = email
        self.phone = phone
        self.zip_code = zip_code
        self.country = country
        self.date = date
        self.time = time
        self.ticket_count = ticket_count
        self.proxy_line = proxy_line
        self.profile_dir = profile_dir
        self.instance_id = instance_id
        self._log = log
        self._stage = stage_cb
        self._confirmed_url: str = ""
        self._flare_cookies: list = []
        self._context: Any = None

    # ------------------------------------------------------------------
    # Public entry-point
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Execute the full booking. Raises PlaywrightBookingError on failure."""
        proxy = proxy_from_line(self.proxy_line)
        self._log(
            f"Starting booking | {self.first_name} {self.last_name} | "
            f"{self.date} {self.time} ×{self.ticket_count} | "
            f"proxy={proxy_display(self.proxy_line)} | profile={self.profile_dir.name}",
            logging.INFO,
        )

        self.profile_dir.mkdir(parents=True, exist_ok=True)

        # Bootstrap Cloudflare clearance via FlareSolverr before launching Playwright.
        # cf_clearance is bound to the UA that solved the challenge, so we carry both.
        flare_cookies: list[dict] = []
        flare_ua: str = ""
        _flare_raw = os.getenv("FLARESOLVERR_URLS", os.getenv("FLARESOLVERR_URL", "http://127.0.0.1:8191/v1"))
        _flare_urls = [u.strip() for u in _flare_raw.split(",") if u.strip()]
        flaresolverr_url = random.choice(_flare_urls)
        try:
            raw_cookies, flare_ua = await _bootstrap_cf_cookies_via_flaresolverr(
                RESERVATION_URL,
                proxy_line=self.proxy_line,
                flaresolverr_url=flaresolverr_url,
            )
            # Only inject CF-bypass cookies — NOT GTPHPSESSID.
            # FlareSolverr's PHP session has no booking state (it only did a GET);
            # injecting it overwrites the fresh session Playwright would create,
            # and the booking form won't appear on the personal-details page.
            _CF_COOKIES = {"cf_clearance", "__cf_bm", "_cfuvid", "__cfwaitingroom_notredame", "datadome"}
            flare_cookies = [c for c in _flare_cookies_to_playwright(raw_cookies)
                             if c.get("name") in _CF_COOKIES]
            self._log(f"CF bootstrap OK — {len(flare_cookies)} CF cookie(s) (GTPHPSESSID excluded)", logging.INFO)
        except Exception as exc:
            self._log(f"CF bootstrap failed — proceeding without: {exc}", logging.WARNING)

        async with async_playwright() as p:
            ctx_kwargs: dict = {
                "user_data_dir": str(self.profile_dir),
                "headless": True,
                "locale": "en-US",
                "no_viewport": True,
                "proxy": proxy,
                "args": [
                    "--window-size=1440,900",
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            }
            if flare_ua:
                ctx_kwargs["user_agent"] = flare_ua
            context = await p.chromium.launch_persistent_context(**ctx_kwargs)
            # Store for cookie restoration after AJAX 403 (DataDome cookie poisoning fix)
            self._flare_cookies = flare_cookies
            self._context = context
            try:
                if flare_cookies:
                    await context.add_cookies(flare_cookies)
                    self._log(
                        f"Injected {len(flare_cookies)} CF cookie(s): {[c['name'] for c in flare_cookies]}",
                        logging.INFO,
                    )
                page = await context.new_page()
                await self._run_flow(page)
            finally:
                try:
                    await context.close()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Private: full flow
    # ------------------------------------------------------------------

    async def _run_flow(self, page: Page) -> None:
        self._stage("STEP 1/6: Tickets Page")
        await self._step1_tickets(page)

        self._stage("STEP 2/6: Calendar Page")
        await self._step2_calendar(page)

        self._stage("STEP 3/6: Personal Details")
        await self._step3_details(page)

        # Steps 4→5→6 may need one retry: if the Turnstile token is stale the
        # server rejects the final submission and bounces back to /donation.
        # Retrying re-solves the Turnstile with a fresh token.
        for _donation_attempt in range(2):
            self._stage("STEP 4/6: Donation Page")
            await self._step4_donation(page)

            self._stage("STEP 5/6: Summary Page")
            await self._step5_summary(page)

            self._stage("STEP 6/6: Final Payment")
            try:
                await self._step6_complete(page)
                break
            except ConfirmationError:
                if _donation_attempt == 0 and "donation" in page.url.lower():
                    self._log(
                        "Server bounced back to /donation after Complete — "
                        "Turnstile token likely stale. Retrying steps 4→5→6.",
                        logging.WARNING,
                    )
                    continue
                raise

        self._log("Booking complete ✅", logging.INFO)

    # ------------------------------------------------------------------
    # Step 1 — Tickets page
    # ------------------------------------------------------------------

    async def _step1_tickets(self, page: Page) -> None:
        self._log(f"Navigating to {RESERVATION_URL}", logging.INFO)
        try:
            await page.goto(RESERVATION_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Exception as exc:
            raise PlaywrightBookingError(f"Tickets page navigation failed: {exc}") from exc

        await page.wait_for_timeout(10_000)  # 10s — matches lane file; gives CF time to settle

        await self._guard_block_with_solve(page, "tickets page after load")
        await _handle_waiting_room(page, lambda m: self._log(m, logging.WARNING))
        html = await page.content()

        if "csrf_name" not in html:
            raise CSRFMissingError(
                "Tickets page missing CSRF after waiting-room exit — "
                "may need a fresh browser profile"
            )

        # Extract product id from ticket select element
        product_id = await page.evaluate("""
        () => {
            const sel = document.querySelector('select[name^="tickets["]');
            const m = sel?.getAttribute('name')?.match(/tickets\\[(\\d+)\\]/);
            return m ? m[1] : "411622";
        }
        """)
        csrf_name, csrf_value = await _get_csrf(page)
        token_tickets = await page.evaluate(
            "() => document.querySelector('input[name=\"token_tickets\"]')?.value || ''"
        )

        await _post_form(page, f"{BASE_URL}/en/reservationindividuelle/date", {
            "csrf_name": csrf_name,
            "csrf_value": csrf_value,
            "token_tickets": token_tickets,
            f"tickets[{product_id}]": str(self.ticket_count),
            "donation-input": "0",
            "donationCheck": "true",
        })
        await page.wait_for_timeout(8_000)  # 8s — matches lane file

        await self._guard_block_with_solve(page, "after ticket submit")
        self._log(f"Ticket submit OK → {page.url}", logging.INFO)

    # ------------------------------------------------------------------
    # Step 2 — Calendar / timeslot
    # ------------------------------------------------------------------

    async def _step2_calendar(self, page: Page) -> None:
        html = await page.content()
        if "ticketDate" not in html and "csrf_name" not in html:
            raise PlaywrightBookingError(
                f"Calendar page not reached. Current URL: {page.url}"
            )

        # Parse date components for jQuery UI datepicker selectors.
        # data-month is 0-indexed (January=0, June=5).
        try:
            y, m, d = self.date.split("-")
            js_month = str(int(m) - 1)
            js_day = str(int(d))
        except ValueError:
            raise PlaywrightBookingError(f"Invalid date format: {self.date!r}")

        # Click the actual calendar date cell — real UI interaction,
        # which CF treats as legitimate human navigation.
        self._log(
            f"Clicking calendar date {self.date} "
            f"(year={y}, js_month={js_month}, day={js_day})",
            logging.INFO,
        )
        # The jQuery datepicker renders its day cells only after an availability
        # XHR completes — poll for the target cell (up to ~24s) before giving up,
        # so a slow proxy/render doesn't fall through to the weaker direct-POST path.
        clicked = None
        for _attempt in range(8):
            clicked = await page.evaluate(
                """({year, month, day}) => {
                    const cells = document.querySelectorAll(
                        'td[data-handler="selectDay"][data-month="' + month +
                        '"][data-year="' + year + '"]'
                    );
                    for (const cell of cells) {
                        const a = cell.querySelector('a');
                        if (a && a.textContent.trim() === day) {
                            a.click();
                            return 'clicked day ' + day;
                        }
                    }
                    return null;
                }""",
                {"year": y, "month": js_month, "day": js_day},
            )
            if clicked:
                break
            await page.wait_for_timeout(3_000)  # wait for datepicker XHR, retry

        if clicked:
            self._log(
                f"Calendar date click OK: {clicked} (after {_attempt + 1} attempt(s))",
                logging.INFO,
            )
            await page.wait_for_timeout(3_000)   # let any UI update settle
        else:
            self._log(
                "Calendar date cell not found after polling — will inject ticketDate directly",
                logging.WARNING,
            )

        # Call the timeslot AJAX to register the selection in the server session.
        # booking_browser_lane.py does this explicitly; without it the server returns
        # a blank personal-details page (no firstName form) because the session has
        # no confirmed timeslot.
        try:
            product_id_js = await page.evaluate("""
            () => {
                const inp = document.querySelector('input[name^="ticketNumbers["]');
                const m = (inp?.getAttribute('name') || 'ticketNumbers[411622]').match(/ticketNumbers\\[(\\d+)\\]/);
                return m ? m[1] : '411622';
            }
            """)
            from urllib.parse import urlencode as _urlencode
            ts_body = _urlencode({
                "tag": "notredame",
                "eventId": "1",
                "productEventId": "",
                "ticketDate": self.date,
                "ticketNumber": str(self.ticket_count),
                f"ticketNumbers[{product_id_js}]": str(self.ticket_count),
                "timeslotsGroup": "",
                "streetname": "reservationindividuelle",
            })
            ts_result = await page.evaluate(
                """
                async ({url, body}) => {
                    const res = await fetch(url, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                            'X-Requested-With': 'XMLHttpRequest'
                        },
                        body,
                        credentials: 'include'
                    });
                    return {status: res.status, text: await res.text()};
                }
                """,
                {"url": TIMESLOTS_URL, "body": ts_body},
            )
            ts_text = ts_result.get("text", "")
            try:
                import json as _json
                ts_data = _json.loads(ts_text)
                ts_slots = ts_data.get("timeslots", {})
                # Find the requested slot in the response
                matched_slot = next(
                    (info for info in ts_slots.values()
                     if isinstance(info, dict) and info.get("time") == self.time),
                    None,
                )
                if matched_slot:
                    avail = int(matched_slot.get("totalAvailable") or 0)
                    sold_out = bool(matched_slot.get("soldOut"))
                    expired = bool(matched_slot.get("expired"))
                    self._log(
                        f"Timeslot AJAX: {self.date} {self.time} → available={avail}, soldOut={sold_out}, expired={expired}",
                        logging.INFO,
                    )
                    if sold_out or expired or avail < self.ticket_count:
                        avail_times = [v.get("time") for v in ts_slots.values()
                                       if isinstance(v, dict) and v.get("active") and not v.get("soldOut") and not v.get("expired")]
                        raise PlaywrightBookingError(
                            f"Slot {self.date} {self.time} unavailable (soldOut={sold_out}, expired={expired}, totalAvailable={avail}). Active slots: {avail_times}"
                        )
                else:
                    avail_times = [v.get("time") for v in ts_slots.values()
                                   if isinstance(v, dict) and v.get("active") and not v.get("soldOut") and not v.get("expired")]
                    self._log(
                        f"Timeslot AJAX: {self.date} {self.time} NOT FOUND in response. Active slots: {avail_times}",
                        logging.WARNING,
                    )
                    raise PlaywrightBookingError(
                        f"Slot {self.date} {self.time} not found in timeslots response. Active slots: {avail_times}"
                    )
            except PlaywrightBookingError:
                raise
            except Exception as _parse_exc:
                _ts_status = ts_result.get('status') if ts_result else None
                self._log(f"Timeslot AJAX: HTTP {_ts_status} | parse error: {_parse_exc} | body[0:300]: {ts_text[:300]}", logging.WARNING)
                if _ts_status == 403:
                    # DataDome blocked the XHR endpoint. The 403 response may have
                    # set a poisoned datadome cookie that will break the personal-details
                    # navigation. Re-inject the original FlareSolverr cookies to
                    # overwrite it before proceeding.
                    await self._restore_flare_cookies("AJAX 403")
        except PlaywrightBookingError:
            raise
        except Exception as exc:
            self._log(f"Timeslot AJAX failed (non-fatal): {exc}", logging.WARNING)

        # Verify CSRF is present before form submission
        csrf_name, csrf_value = await _get_csrf(page)
        if not csrf_name:
            raise CSRFMissingError("Calendar page: CSRF token missing")

        self._log(f"Submitting calendar: {self.date} {self.time}", logging.INFO)

        # Inject ticketDate/ticketTime into the EXISTING page form and submit it.
        # This carries all the hidden fields the server already put on the page
        # (product IDs, ticket counts, etc.) and avoids creating a synthetic form
        # that CF may reject due to missing expected fields.
        inject_result = await page.evaluate(
            """({ticketDate, ticketTime}) => {
                const form = document.querySelector('form') || document.forms[0];
                if (!form) return {ok: false, reason: 'no form on page'};

                const setOrCreate = (name, val) => {
                    let el = form.querySelector('input[name="' + name + '"]');
                    if (!el) {
                        el = document.createElement('input');
                        el.type = 'hidden';
                        el.name = name;
                        form.appendChild(el);
                    }
                    el.value = val;
                };

                setOrCreate('ticketDate', ticketDate);
                setOrCreate('ticketTime', ticketTime);

                const names = Array.from(form.querySelectorAll('input')).map(i => i.name);
                return {ok: true, action: form.action, fields: names};
            }""",
            {"ticketDate": self.date, "ticketTime": self.time},
        )

        form_action = inject_result.get("action", "") if inject_result.get("ok") else ""
        self._log(
            f"Calendar form fields: {inject_result.get('fields')} → action={form_action}",
            logging.INFO,
        )

        if "/personal-details" in form_action:
            # Date click updated the form action — submit the existing form as-is.
            # This carries token_tickets and any other fields the server expects.
            try:
                async with page.expect_navigation(
                    wait_until="domcontentloaded", timeout=FORM_TIMEOUT_MS
                ):
                    await page.locator("form").evaluate("f => f.submit()")
            except Exception as exc:
                self._log(f"Calendar form nav warning: {exc}", logging.WARNING)
                await page.wait_for_timeout(8_000)
        else:
            # Date click didn't update form action to /personal-details.
            # Submit the form as-is to its current action (typically /date with token_tickets).
            # The server needs this POST to set up the reservation session before it will
            # serve the personal-details form — bypassing it causes error/expire on arrival.
            self._log(
                f"Form action is {form_action!r} — submitting and following redirect",
                logging.WARNING,
            )
            try:
                async with page.expect_navigation(
                    wait_until="domcontentloaded", timeout=FORM_TIMEOUT_MS
                ):
                    await page.locator("form").evaluate("f => f.submit()")
            except Exception as exc:
                self._log(f"Calendar form nav warning: {exc}", logging.WARNING)
                await page.wait_for_timeout(8_000)

        await page.wait_for_timeout(10_000)

    # ------------------------------------------------------------------
    # Human-like interaction helpers (anti-bot — mimic a real user)
    # ------------------------------------------------------------------

    async def _human_pause(self, page: Page, lo: int = 120, hi: int = 360) -> None:
        await page.wait_for_timeout(random.randint(lo, hi))

    async def _human_move_to(self, page: Page, locator) -> bool:
        """Move the mouse to a random point inside the element along a natural path."""
        try:
            box = await locator.bounding_box()
            if not box:
                return False
            tx = box["x"] + box["width"] * random.uniform(0.3, 0.7)
            ty = box["y"] + box["height"] * random.uniform(0.35, 0.65)
            await page.mouse.move(tx, ty, steps=random.randint(8, 20))
            return True
        except Exception:
            return False

    async def _human_type_field(self, page: Page, name: str, value: str) -> str:
        """
        Fill one form field the way a person would: move mouse → click to focus →
        clear → type character-by-character with jittered delays → blur.
        Falls back to JS for hidden fields. Returns 'typed' | 'js' | 'missing'.
        """
        locator = page.locator(f'input[name="{name}"]').first
        try:
            if await locator.count() == 0:
                return "missing"
            visible = await locator.is_visible()
            editable = await locator.is_editable()
        except Exception:
            visible = editable = False

        if visible and editable:
            await self._human_move_to(page, locator)
            await self._human_pause(page, 80, 220)
            try:
                await locator.click()
            except Exception:
                try:
                    await locator.focus()
                except Exception:
                    pass
            await self._human_pause(page, 60, 180)
            try:
                await locator.fill("")  # clear any pre-filled value
            except Exception:
                pass
            for ch in value:
                await page.keyboard.type(ch)
                await page.wait_for_timeout(random.randint(45, 140))
                if random.random() < 0.07:  # occasional "thinking" pause
                    await page.wait_for_timeout(random.randint(220, 520))
            await self._human_pause(page, 120, 300)
            try:
                await locator.evaluate(
                    "el => { el.dispatchEvent(new Event('change', {bubbles:true})); el.blur(); }"
                )
            except Exception:
                pass
            self._log(f"  typed {name} (human)", logging.INFO)
            return "typed"

        # Field present but not visible — set via JS so it is still POSTed
        try:
            await locator.evaluate(
                "(el, v) => { el.value = v;"
                " el.dispatchEvent(new Event('input',{bubbles:true}));"
                " el.dispatchEvent(new Event('change',{bubbles:true})); }",
                value,
            )
            self._log(f"  set {name} (hidden/js)", logging.INFO)
            return "js"
        except Exception:
            return "missing"

    async def _human_select_country(self, page: Page, country: str) -> None:
        sel = page.locator('select[name="country"]').first
        try:
            if await sel.count() == 0:
                return
        except Exception:
            return
        code = await sel.evaluate(
            """(el, wanted) => {
                wanted = (wanted || '').toLowerCase().trim();
                let code = el.value || 'US';
                for (const opt of el.querySelectorAll('option')) {
                    const t = (opt.textContent || '').toLowerCase().trim();
                    if (!t || t === 'choose a country') continue;
                    if (t === wanted || t.includes(wanted) || wanted.includes(t)) {
                        code = opt.value; break;
                    }
                }
                return code;
            }""",
            country,
        )
        await self._human_move_to(page, sel)
        await self._human_pause(page, 120, 320)
        try:
            await sel.select_option(code)
        except Exception:
            try:
                await sel.evaluate(
                    "(el, v) => { el.value = v;"
                    " el.dispatchEvent(new Event('change', {bubbles:true})); }",
                    code,
                )
            except Exception:
                pass
        self._log(f"  selected country={code}", logging.INFO)
        await self._human_pause(page, 150, 360)

    async def _ensure_form_fields(self, page: Page, fields: dict[str, str]) -> None:
        """Guarantee required fields are present/non-empty for the POST (creates hidden ones)."""
        await page.evaluate(
            """(fields) => {
                const form = document.querySelector('form') || document.forms[0];
                if (!form) return;
                for (const [name, val] of Object.entries(fields)) {
                    let el = form.querySelector('[name="' + name + '"]');
                    if (el) {
                        if (!el.value) {
                            el.value = val;
                            el.dispatchEvent(new Event('input',{bubbles:true}));
                            el.dispatchEvent(new Event('change',{bubbles:true}));
                        }
                    } else {
                        el = document.createElement('input');
                        el.type = 'hidden'; el.name = name; el.value = val;
                        form.appendChild(el);
                    }
                }
            }""",
            fields,
        )

    async def _human_submit_form(self, page: Page) -> None:
        """Click a real submit button if present (human), else fall back to form.submit()."""
        btn = None
        for sel in (
            'form button[type="submit"]',
            'form input[type="submit"]',
            'button[type="submit"]',
            'button.btn-primary',
            'form button',
        ):
            loc = page.locator(sel).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    btn = loc
                    break
            except Exception:
                continue
        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded", timeout=FORM_TIMEOUT_MS
            ):
                if btn is not None:
                    await self._human_move_to(page, btn)
                    await self._human_pause(page, 160, 420)
                    await btn.click()
                else:
                    await page.locator("form").evaluate("f => f.submit()")
        except Exception as exc:
            self._log(f"Personal details submit nav warning: {exc}", logging.WARNING)
            await page.wait_for_timeout(10_000)

    # ------------------------------------------------------------------
    # Step 3 — Personal details
    # ------------------------------------------------------------------

    async def _step3_details(self, page: Page) -> None:
        html = await page.content()
        # CF may auto-redirect after a few seconds — retry up to 30s total
        for _wait in (5, 8, 10):
            if "firstName" in html or "emailAddress" in html:
                break
            if _is_datadome(html):
                break  # let _guard_block_with_solve handle it below
            self._log(
                f"Personal details form not yet visible — waiting {_wait}s for CF redirect",
                logging.WARNING,
            )
            await page.wait_for_timeout(_wait * 1_000)
            html = await page.content()

        await self._guard_block_with_solve(page, "personal details page")
        html = await page.content()

        if "firstName" not in html and "emailAddress" not in html:
            # Log a section that includes the body to see errors, not just the DOCTYPE
            body_start = html.find("<body")
            snippet = html[body_start:body_start + 2000] if body_start >= 0 else html[:2000]
            self._log(f"Personal details body[0:2000]: {snippet}", logging.WARNING)
            # Also log whether CF/DataDome markers are present
            markers = [m for m in ["challenges.cloudflare.com", "datadome", "error", "session", "expire", "unavailable"] if m.lower() in html.lower()]
            if markers:
                self._log(f"Personal details HTML markers: {markers}", logging.WARNING)
            raise PlaywrightBookingError(
                f"Personal details page not reached. URL: {page.url}"
            )

        self._log(
            f"Filling details (human mode): {self.first_name} {self.last_name} | "
            f"email={self.email} | phone={self.phone} | zip={self.zip_code}",
            logging.INFO,
        )

        # Settle + a little idle mouse movement before touching the form,
        # the way a person orients on a new page.
        await self._human_pause(page, 500, 1100)
        try:
            await page.mouse.move(
                random.randint(220, 640), random.randint(160, 420),
                steps=random.randint(8, 16),
            )
        except Exception:
            pass

        # Fill each field one at a time — real mouse move, click, char-by-char typing.
        await self._human_type_field(page, "firstName", self.first_name)
        await self._human_type_field(page, "surname", self.last_name)
        await self._human_type_field(page, "emailAddress", self.email)
        await self._human_type_field(page, "emailAddressConfirm", self.email)

        # Phone: type whichever phone input is visible; guarantee both POST values.
        phone_typed = await self._human_type_field(page, "phoneNumber", self.phone)
        if phone_typed == "missing":
            await self._human_type_field(page, "phone-number", f"+44{self.phone}")

        await self._human_type_field(page, "zipcode", self.zip_code)

        # Country dropdown (human-ish: move → select)
        await self._human_select_country(page, self.country)

        # Brief review pause (human) before submitting.
        await self._human_pause(page, 400, 900)

        # Submit EXACTLY like the proven reference (booking_browser_lane.submit_details):
        # an explicit POST to /payment with the resolved payload. The personal-details
        # form's native submit button does NOT reliably navigate to /payment, which
        # desyncs the whole donation→summary→payment sequence (Step 6 then runs on the
        # wrong page with no Turnstile). Forcing the POST here keeps the flow aligned.
        csrf_name, csrf_value = await _get_csrf(page)
        if not csrf_name or not csrf_value:
            raise CSRFMissingError("Personal details page: CSRF token missing")

        country_code = await page.evaluate(
            """(wanted) => {
                wanted = (wanted || '').toLowerCase().trim();
                const sel = document.querySelector('select[name="country"]');
                if (!sel) return 'US';
                for (const opt of sel.querySelectorAll('option')) {
                    const t = (opt.textContent || '').toLowerCase().trim();
                    if (!t || t === 'choose a country') continue;
                    if (t === wanted || t.includes(wanted) || wanted.includes(t)) return opt.value;
                }
                return sel.value || 'US';
            }""",
            self.country,
        )

        await _post_form(
            page,
            f"{BASE_URL}/en/reservationindividuelle/payment",
            {
                "csrf_name": csrf_name,
                "csrf_value": csrf_value,
                "firstName": self.first_name,
                "surname": self.last_name,
                "zipcode": self.zip_code,
                "country": country_code,
                "phoneNumber": self.phone,
                "phone-number": f"+44{self.phone}",
                "emailAddress": self.email,
                "emailAddressConfirm": self.email,
            },
        )

        await page.wait_for_timeout(10_000)

        html = await page.content()
        if _is_order_limit(html):
            raise OrderLimitError("Order limit reached after personal details submit")

    # ------------------------------------------------------------------
    # Step 4 — Donation (zero) → summary
    # ------------------------------------------------------------------

    async def _step4_donation(self, page: Page) -> None:
        await self._guard_block_with_solve(page, "donation page")
        html = await page.content()

        if "/payment" not in page.url and "donation" not in html:
            raise PlaywrightBookingError(
                f"Donation page not reached. URL: {page.url}"
            )

        # Uncheck donation and set amount to 0 via JS (same as booking_browser_lane.py)
        result = await page.evaluate("""
        async () => {
            const form = document.forms[0];
            if (!form) return {ok:false, reason:"no form"};
            const csrfName = document.querySelector('input[name="csrf_name"]')?.value || "";
            const csrfValue = document.querySelector('input[name="csrf_value"]')?.value || "";
            if (!csrfName || !csrfValue) return {ok:false, reason:"missing csrf"};
            const check = document.querySelector('input[name="donation-check"]');
            if (check) check.checked = false;
            const hiddenCheck = document.querySelector('input[name="donationCheck"]');
            if (hiddenCheck) hiddenCheck.value = 'true';
            const radios = Array.from(document.querySelectorAll('input[name="donation-input"][type="radio"]'));
            for (const r of radios) r.checked = false;
            const num = document.querySelector('input[name="donation-input"][type="number"]');
            if (num) num.value = '0';
            return {ok: true, action: form.action, csrfName, csrfValue};
        }
        """)
        if not result.get("ok"):
            raise PlaywrightBookingError(f"Donation form prepare failed: {result}")
        self._log(f"Donation form ready: action={result.get('action')}", logging.INFO)

        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
            ):
                await page.locator("form").evaluate("(form) => form.submit()")
        except Exception as exc:
            self._log(f"Donation nav warning: {exc}", logging.WARNING)
            await page.wait_for_timeout(12_000)

        await page.wait_for_timeout(5_000)
        self._log(f"Donation submit → {page.url}", logging.INFO)

    # ------------------------------------------------------------------
    # Step 5 — Summary → final /payment
    # ------------------------------------------------------------------

    async def _step5_summary(self, page: Page) -> None:
        await self._guard_block_with_solve(page, "summary page")
        html = await page.content()

        if "csrf_name" not in html:
            raise CSRFMissingError(f"Summary page missing CSRF. URL: {page.url}")

        self._log("Submitting summary → final payment page", logging.INFO)
        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
            ):
                await page.locator("form").evaluate("f => f.submit()")
        except Exception as exc:
            self._log(f"Summary nav warning: {exc}", logging.WARNING)
            await page.wait_for_timeout(8_000)

        await page.wait_for_timeout(SETTLE_MS)
        self._log(f"Summary submit → {page.url}", logging.INFO)

    # ------------------------------------------------------------------
    # Step 6 — T&C + Turnstile + Complete
    # ------------------------------------------------------------------

    async def _step6_complete(self, page: Page) -> None:
        await self._guard_block_with_solve(page, "final payment page")
        # Re-inject FlareSolverr cookies before polling for the Turnstile widget.
        # DataDome can poison cookies across Step 4→5→6 navigation, blocking
        # challenges.cloudflare.com requests and preventing the widget from rendering.
        await self._restore_flare_cookies("Step 6 entry")

        # The T&C form + Turnstile widget render asynchronously after navigation.
        # Poll up to ~40s for the widget / T&C to appear. Broadened selector to
        # include challenges.cloudflare.com iframes (Turnstile's actual iframe domain).
        for _ in range(20):
            ready = await page.evaluate(
                """() => ({
                    widget: !!document.querySelector(
                        '.cf-turnstile, [data-sitekey], '
                        + 'iframe[src*="turnstile"], iframe[src*="challenges.cloudflare.com"]'
                    ),
                    terms: !!document.querySelector('input[name="terms-and-conditions"]'),
                })"""
            )
            if ready.get("widget") and ready.get("terms"):
                break
            await page.wait_for_timeout(2_000)

        html = await page.content()
        current_url = page.url

        # Diagnostic: dump payment page structure to understand Turnstile rendering
        self._log(
            f"Payment page HTML[0:800]: {html[:800]}",
            logging.WARNING,
        )

        if _is_order_limit(html):
            raise OrderLimitError("Order limit on final payment page")

        if (
            "terms-and-conditions" not in html
            and "cf-turnstile-response" not in html
            and "data-sitekey" not in html
        ):
            raise PlaywrightBookingError(
                f"Final payment page has unexpected structure at {current_url}. "
                f"HTML snippet: {html[:400]}"
            )

        # --- Sitekey extraction: DOM first, then raw HTML, then fallback ---
        site_key = await page.evaluate("""
        () => {
            const el = document.querySelector('.cf-turnstile, [data-sitekey]');
            if (el) return el.getAttribute('data-sitekey') || '';
            // Turnstile iframes live on challenges.cloudflare.com, sitekey in ?k= param
            const iframe = document.querySelector(
                'iframe[src*="turnstile"], iframe[src*="challenges.cloudflare.com"]'
            );
            if (iframe) {
                const src = iframe.src || '';
                const m = src.match(/[?&]k=([^&]+)/);
                if (m) return m[1];
                const m2 = src.match(/sitekey=([^&]+)/);
                if (m2) return m2[1];
            }
            for (const s of document.querySelectorAll('script')) {
                const t = s.textContent || '';
                const m = t.match(/sitekey["\\s:=]+["']([0-9a-zA-Z_-]+)["']/);
                if (m) return m[1];
                // All CF Turnstile keys start with 0x4
                const m2 = t.match(/(0x4[A-Za-z0-9_-]{10,})/);
                if (m2) return m2[1];
            }
            return '';
        }
        """)

        # If DOM gave nothing, try Python regex on raw HTML
        if not site_key:
            _m = re.search(r'data-sitekey=["\']([^"\']+)["\']', html)
            if _m:
                site_key = _m.group(1)
        if not site_key:
            # All Turnstile sitekeys begin with 0x4
            _m = re.search(r'(0x4[A-Za-z0-9_-]{10,})', html)
            if _m:
                site_key = _m.group(1)
        if not site_key:
            _m = re.search(r'"sitekey"\s*:\s*"([^"]+)"', html)
            if not _m:
                _m = re.search(r"'sitekey'\s*:\s*'([^']+)'", html)
            if _m:
                site_key = _m.group(1)

        if site_key:
            self._log(f"Turnstile sitekey extracted: {site_key[:12]}…", logging.INFO)
        else:
            iframe_srcs = await page.evaluate(
                "() => Array.from(document.querySelectorAll('iframe'))"
                ".map(f => f.src).filter(Boolean)"
            )
            # Dump the portion of HTML around sitekey/turnstile mentions for diagnosis
            _sk_ctx = ""
            for _kw in ("sitekey", "turnstile", "cf-turnstile"):
                _idx = html.lower().find(_kw)
                if _idx >= 0:
                    _sk_ctx += f"[{_kw}@{_idx}]: {html[max(0,_idx-40):_idx+120]} | "
            self._log(
                f"Turnstile sitekey NOT found in DOM or HTML — "
                f"iframes: {iframe_srcs} | "
                f"html_ctx: {_sk_ctx[:600] or 'none'} | "
                f"using fallback {DEFAULT_PAYMENT_TURNSTILE_SITEKEY[:12]}…",
                logging.WARNING,
            )
            site_key = DEFAULT_PAYMENT_TURNSTILE_SITEKEY

        # Solve Turnstile using the same proxy so the token IP matches our browser IP.
        self._stage("STEP 6/6: Solving Turnstile")
        token = await solve_turnstile(
            current_url, site_key, lambda m: self._log(m, logging.INFO),
            proxy=self.proxy_line,
        )

        # Inject T&C + token
        await page.evaluate(
            """(token) => {
                const cb = document.querySelector('input[name="terms-and-conditions"]');
                if (cb) {
                    cb.checked = true;
                    cb.dispatchEvent(new Event('change', {bubbles: true}));
                }
                // Inject into all existing hidden inputs
                document.querySelectorAll('input[name="cf-turnstile-response"]')
                    .forEach(i => { i.value = token; });
                // Also add to any .cf-turnstile widget that might be missing the input
                document.querySelectorAll('.cf-turnstile').forEach(w => {
                    let inp = w.querySelector('input[name="cf-turnstile-response"]');
                    if (!inp) {
                        inp = document.createElement('input');
                        inp.type = 'hidden';
                        inp.name = 'cf-turnstile-response';
                        w.appendChild(inp);
                    }
                    inp.value = token;
                });
                // Fallback: Turnstile widget never rendered (no iframe, no widget div).
                // Inject the token directly into the payment form so the POST includes it.
                if (!document.querySelector('input[name="cf-turnstile-response"]')) {
                    const form = document.querySelector('form');
                    if (form) {
                        const inp = document.createElement('input');
                        inp.type = 'hidden';
                        inp.name = 'cf-turnstile-response';
                        inp.value = token;
                        form.appendChild(inp);
                    }
                }
            }""",
            token,
        )
        self._log("T&C checked, Turnstile token injected", logging.INFO)

        # Click Complete — use form.submit() directly to bypass any client-side
        # Turnstile validation JS that fires on button click and would redirect
        # to /donation when the widget didn't render in this browser session.
        self._stage("STEP 6/6: Clicking Complete")
        try:
            async with page.expect_navigation(
                wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
            ):
                await page.evaluate("""
                () => {
                    const form = document.forms[0] || document.querySelector('form');
                    if (form) { form.submit(); return true; }
                    const btn = document.querySelector(
                        'button[type="submit"], input[type="submit"], button.complete, .btn-complete'
                    );
                    if (btn) { btn.click(); return true; }
                    return false;
                }
                """)
        except Exception as exc:
            self._log(f"Complete nav warning (may be OK): {exc}", logging.WARNING)
            await page.wait_for_timeout(15_000)

        await page.wait_for_timeout(5_000)
        final_url = page.url
        final_html = await page.content()

        self._log(f"Post-Complete URL: {final_url}", logging.INFO)

        if _is_order_limit(final_html):
            raise OrderLimitError("Order limit on thank-you redirect")

        if not _is_confirmed(final_url, final_html):
            self._log(f"Post-Complete HTML[400:900]: {final_html[400:900]}", logging.WARNING)
            raise ConfirmationError(
                f"Confirmation not detected. URL={final_url} | "
                f"html_snippet={final_html[:600]}"
            )

        self._log(f"BOOKING CONFIRMED ✅  {final_url}", logging.INFO)
        self._confirmed_url = final_url

    # ------------------------------------------------------------------
    # Cookie restoration helper
    # ------------------------------------------------------------------

    async def _restore_flare_cookies(self, reason: str) -> None:
        """Re-inject FlareSolverr cookies to overwrite any poisoned datadome cookie."""
        if not self._flare_cookies or self._context is None:
            return
        try:
            await self._context.add_cookies(self._flare_cookies)
            self._log(
                f"CF cookies re-injected after {reason} — datadome cookie restored",
                logging.INFO,
            )
        except Exception as exc:
            self._log(f"Cookie re-inject failed (non-fatal): {exc}", logging.WARNING)

    # ------------------------------------------------------------------
    # Guard helper — check for blocks on any page
    # ------------------------------------------------------------------

    def _guard_block(self, html: str, context: str) -> None:
        if _is_datadome(html):
            raise DataDomeBlockError(f"DataDome/CF block detected at: {context}")

    async def _guard_block_with_solve(self, page: Page, context: str) -> None:
        """
        Solve a *real* DataDome challenge before raising.

        The site embeds DataDome's tracking script (and a benign
        "enable javascript and cookies" noscript) on EVERY page, so the broad
        marker set produces false positives on legitimate pages (e.g. the
        summary page). A page is only genuinely blocked when it carries an
        actual challenge: the captcha-delivery interstitial, the strict
        challenge markers, or the JSON cookie-refresh payload. Benign boilerplate
        is not a block — proceed.
        """
        html = await page.content()
        is_real_challenge = (
            _contains(html, DATADOME_CHALLENGE_MARKERS)
            or _is_datadome_cookie_refresh(html) is not None
        )
        if not is_real_challenge:
            return
        self._log(f"DataDome challenge at: {context} — attempting solve", logging.WARNING)
        solved = await _solve_datadome_on_page(page, self.proxy_line, lambda m: self._log(m, logging.INFO))
        html = await page.content()
        # Pass if the booking form re-appeared or no strict challenge markers remain —
        # covers both "solved=True and challenge gone" and "false positive with no real challenge".
        if "csrf_name" in html or not _contains(html, DATADOME_CHALLENGE_MARKERS):
            if solved:
                self._log(f"DataDome cleared at: {context}", logging.INFO)
            else:
                self._log(f"DataDome false positive at: {context} — proceeding", logging.INFO)
            return
        raise DataDomeBlockError(f"DataDome/CF block detected at: {context} (solve failed)")


# ---------------------------------------------------------------------------
# run_instance_playwright — drop-in for flare_bot.run_instance
# ---------------------------------------------------------------------------

async def run_instance_playwright(
    user_details: UserDetails,
    instance_id: int = 0,
    instance_status: dict | None = None,
    flaresolverr_url: str | None = None,        # kept for interface compat, unused
    flaresolverr_urls: list[str] | None = None,  # kept for interface compat, unused
    status_callback: Callable[[dict[str, Any]], None] | None = None,
    run_metadata: dict[str, Any] | None = None,
) -> None:
    """
    Run a single Notre-Dame booking via direct Playwright/Chrome.

    Fires status_callback with:
        {"outcome": "running"|"success"|"failed"|"interrupted",
         "stage": <current step>, "error": <message>}

    Raises DataDomeBlockError so worker_main can classify it as CloudflareBlockException
    and retry with a fresh proxy.
    """
    run_metadata = run_metadata or {}
    worker_id = str(run_metadata.get("worker_id", f"w{instance_id}"))
    task_id = str(run_metadata.get("task_id", user_details.unique_id))
    prefix = f"[W:{worker_id}][T:{task_id}][I:{instance_id}]"

    def _log(msg: str, level: int = logging.INFO) -> None:
        logger.log(level, "%s %s", prefix, msg)

    def _stage(label: str) -> None:
        _log(f"Stage: {label}")
        if status_callback:
            status_callback({"outcome": "running", "stage": label, "error": ""})

    def _finish(outcome: str, stage: str, error: str = "", extra: dict | None = None) -> None:
        _log(
            f"outcome={outcome} | stage={stage}"
            + (f" | error={error[:200]}" if error else ""),
            logging.INFO if outcome == "success" else logging.WARNING,
        )
        if status_callback:
            payload: dict = {"outcome": outcome, "stage": stage, "error": error}
            if extra:
                payload.update(extra)
            status_callback(payload)

    _stage("Initialising")

    country = (user_details.country or "").strip() or "United States Of America"

    # Per-attempt seed → unique phone/zip each attempt (anti-detection).
    attempt_seed = (
        f"{task_id}|{instance_id}|{os.getpid()}|{time.time_ns()}|{random.getrandbits(64)}"
    )
    contact = generate_personal_details(attempt_seed)
    phone = contact["phone"]
    zip_code = contact["zip"]

    # Use firstName/lastName from the sheet when provided — ticket will then
    # show the client's real name. Fall back to fresh faker only when blank.
    sheet_first = (user_details.firstName or "").strip()
    sheet_last = (user_details.lastName or "").strip()
    if sheet_first and sheet_last:
        first, last = sheet_first, sheet_last
        _log(f"Using sheet name: {first} {last} | phone={phone} | zip={zip_code}")
    else:
        try:
            _fake = Faker()
            first = _fake.first_name()
            last = _fake.last_name()
        except Exception:
            first, last = contact["firstName"], contact["lastName"]
        _log(f"Generated name (sheet blank): {first} {last} | phone={phone} | zip={zip_code}")

    # Use the client-provided email from the sheet when available — ticket
    # confirmation PDF will then go directly to the client's inbox.
    # If the sheet had no email (user_details.email is blank), generate a
    # fresh burner alias per attempt for anti-detection.
    _sheet_email = (user_details.email or "").strip()
    if _sheet_email:
        email = _sheet_email
        _log(f"Using sheet email: {email}")
    else:
        email_provider = os.getenv("WORKER_EMAIL_PROVIDER", "faker").strip() or "faker"
        _stage("Generating email")
        try:
            email = await create_alias(email_provider, first_name=first, last_name=last)
            _log(f"Email ({email_provider}): {email}")
        except Exception as exc:
            _log(
                f"Email provider '{email_provider}' failed: {exc} — falling back to faker",
                logging.WARNING,
            )
            email = _create_faker_email(first, last)
            _log(f"Faker email: {email}")

    # ── Resolve proxy ─────────────────────────────────────────────────
    proxy_line = (user_details.upstream_proxy or user_details.proxy or "").strip()
    if not proxy_line:
        _finish("failed", "Proxy missing", "No upstream_proxy or proxy on task — cannot book")
        return

    _log(f"Proxy: {proxy_display(proxy_line)}")

    # ── Resolve browser profile dir — stable per task across retries ──
    # Using the same profile on every retry means CF/DataDome cookies accumulate,
    # so each subsequent attempt has a warmer session and is less likely to be blocked.
    profile_base = Path(
        os.getenv("WORKER_BROWSER_PROFILE_BASE_DIR", "browser_profiles")
    ).resolve()
    profile_index = _stable_int(task_id) % 50
    profile_dir = profile_base / f"worker_{profile_index}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    _log(f"Browser profile: {profile_dir} (task-stable index {profile_index})")

    # ── Run booking ───────────────────────────────────────────────────
    engine = BookingEngine(
        task_id=task_id,
        first_name=first,
        last_name=last,
        email=email,
        phone=phone,
        zip_code=zip_code,
        country=country,
        date=user_details.date,
        time=user_details.time,
        ticket_count=user_details.ticket_count,
        proxy_line=proxy_line,
        profile_dir=profile_dir,
        instance_id=instance_id,
        log=_log,
        stage_cb=_stage,
    )

    try:
        await engine.run()
        extra: dict = {}
        if engine._confirmed_url:
            import re as _re
            m = _re.search(r"[?&]orderhash=([^&#]+)", engine._confirmed_url, _re.IGNORECASE)
            extra["booking_ref"] = m.group(1) if m else engine._confirmed_url
            _log(f"Booking reference: {extra['booking_ref']}", logging.INFO)
        # Report the actual email and phone used so master can write them back
        # to the sheet — these differ from the task's original values when the
        # worker generated a fresh identity.
        extra["resolved_email"] = email
        extra["resolved_phone"] = phone
        extra["resolved_firstName"] = first
        extra["resolved_lastName"] = last
        _finish("success", "Completed", extra=extra)

    except OrderLimitError as exc:
        # Non-retryable — site hard limit, don't waste another attempt
        _finish("failed", "Order limit reached", str(exc))

    except SlotFullError as exc:
        # Non-retryable — slot is gone
        _finish("failed", "Slot full or unavailable", str(exc))

    except DataDomeBlockError as exc:
        # Treated as a CF block — worker_main will retry with new proxy
        _finish("failed", "CF/DataDome block", str(exc))
        raise  # re-raise so worker_main catches CloudflareBlockException

    except TurnstileError as exc:
        _finish("failed", "Turnstile solve failed", str(exc))

    except CSRFMissingError as exc:
        _finish("failed", "CSRF error", str(exc))

    except ConfirmationError as exc:
        _finish("failed", "Confirmation not detected", str(exc))

    except WaitingRoomTimeoutError as exc:
        _finish("failed", "Waiting room timeout", str(exc))

    except asyncio.CancelledError:
        _finish("interrupted", "Cancelled", "Task was cancelled externally")
        raise

    except Exception as exc:
        _log(f"Unexpected error: {type(exc).__name__}: {exc}", logging.ERROR)
        _finish("failed", "Unexpected error", f"{type(exc).__name__}: {exc}")
