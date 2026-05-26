"""
Avito Commercial Real Estate Bot for Saint Petersburg
Monitors listings 40-100 sq.m and sends Telegram notifications
"""

import asyncio
import logging
import random
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

import httpx
from bs4 import BeautifulSoup
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import TelegramError

# ─── Logging setup ───────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ─── Config ──────────────────────────────────────────────────────
from config import BOT_TOKEN, CHAT_ID, CHECK_INTERVAL_SECONDS


# ─── Data ────────────────────────────────────────────────────────
@dataclass
class Listing:
    id: str
    title: str
    price: str
    area: str
    address: str
    url: str
    description: str = ""


# ─── Database ────────────────────────────────────────────────────
DB_PATH = "seen_listings.db"


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS seen (
                id TEXT PRIMARY KEY,
                seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.commit()


def is_seen(listing_id: str) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT 1 FROM seen WHERE id=?", (listing_id,)).fetchone()
        return row is not None


def mark_seen(listing_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO seen (id) VALUES (?)", (listing_id,))
        conn.commit()


# ─── Parser ──────────────────────────────────────────────────────
AVITO_URL = (
    "https://www.avito.ru/sankt-peterburg/kommercheskaya_nedvizhimost/"
    "snyat-ASgBAgICAkSUA9AQ"
    "?f=ASgBAQECAkSUA9AQAUDSAQIJeA%3D%3D"  # площадь 40–100 кв.м
    "&s=104"  # сортировка: по дате (новые сверху)
)

# Несколько User-Agent для ротации
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
]


def get_headers() -> dict:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Referer": "https://www.avito.ru/",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }


async def fetch_page(url: str) -> Optional[str]:
    """Fetch page HTML with retries."""
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(
                timeout=30,
                follow_redirects=True,
                headers=get_headers(),
            ) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    return resp.text
                elif resp.status_code == 429:
                    wait = 60 * (attempt + 1)
                    log.warning(f"Rate limited (429). Waiting {wait}s before retry…")
                    await asyncio.sleep(wait)
                else:
                    log.warning(f"HTTP {resp.status_code} for {url}")
        except httpx.RequestError as e:
            log.error(f"Request error (attempt {attempt + 1}): {e}")
            await asyncio.sleep(10)
    return None


def parse_listings(html: str) -> list[Listing]:
    """Parse Avito search results page."""
    soup = BeautifulSoup(html, "lxml")
    results = []

    # Avito item cards
    cards = soup.select('[data-marker="item"]')
    if not cards:
        # Fallback selector
        cards = soup.select("div[class*='iva-item-root']")

    log.info(f"Found {len(cards)} cards on page")

    for card in cards:
        try:
            # ID
            item_id = card.get("data-item-id") or card.get("id", "")
            if not item_id:
                continue

            # Title
            title_el = card.select_one('[itemprop="name"]') or card.select_one(
                '[data-marker="item-title"]'
            )
            title = title_el.get_text(strip=True) if title_el else "Без названия"

            # Price
            price_el = card.select_one('[data-marker="item-price"]') or card.select_one(
                '[class*="price-text"]'
            )
            price = price_el.get_text(strip=True) if price_el else "Цена не указана"

            # Address
            addr_el = card.select_one('[data-marker="item-address"]') or card.select_one(
                '[class*="geo-address"]'
            )
            address = addr_el.get_text(strip=True) if addr_el else ""

            # Area (from title or description)
            area = extract_area(title, card)

            # URL
            link_el = card.select_one('a[data-marker="item-title"]') or card.select_one(
                "a[href*='/sankt-peterburg/']"
            )
            href = link_el.get("href", "") if link_el else ""
            url = f"https://www.avito.ru{href}" if href.startswith("/") else href

            results.append(
                Listing(
                    id=str(item_id),
                    title=title,
                    price=price,
                    area=area,
                    address=address,
                    url=url,
                )
            )
        except Exception as e:
            log.debug(f"Error parsing card: {e}")
            continue

    return results


import re as _re


def extract_area_sqm(title: str, card) -> Optional[float]:
    """Return numeric area in m² or None if not found."""
    text = title
    desc_el = card.select_one('[data-marker="item-description"]')
    if desc_el:
        text += " " + desc_el.get_text()

    match = _re.search(r"(\d+(?:[.,]\d+)?)\s*(?:м²|кв\.?\s*м)", text, _re.IGNORECASE)
    if match:
        return float(match.group(1).replace(",", "."))
    return None


def extract_area(title: str, card) -> str:
    """Human-readable area string."""
    sqm = extract_area_sqm(title, card)
    return f"{sqm:g} м²" if sqm is not None else "площадь не указана"


def extract_price_rub(price_str: str) -> Optional[float]:
    """Parse total monthly price in roubles from Avito price string.

    Handles formats like:
      "45 000 ₽/мес."   → 45000
      "1 200 000 ₽/год" → 100000  (convert yearly → monthly)
      "350 ₽/м²/мес."  → None    (per-sqm price, handled separately)
    """
    s = price_str.replace("\u00a0", " ").replace(" ", "")  # remove non-breaking spaces

    # Per-sqm prices (₽/м²) — we'll compute total ourselves later; skip raw extraction
    if "м²" in s or "м2" in s:
        return None

    digits = _re.sub(r"[^\d]", "", _re.search(r"[\d\s]+", s).group()) if _re.search(r"[\d\s]+", s) else ""
    if not digits:
        return None
    amount = float(digits)

    # Convert yearly to monthly
    if "год" in price_str.lower():
        amount /= 12

    return amount


def price_per_sqm(price_str: str, area_sqm: Optional[float]) -> Optional[float]:
    """Return price per m²/month or None if cannot compute."""
    s = price_str.replace("\u00a0", " ")

    # Avito sometimes shows price already as ₽/м²/мес
    match = _re.search(r"([\d\s]+)\s*₽\s*/\s*м", s)
    if match:
        digits = _re.sub(r"\s", "", match.group(1))
        return float(digits)

    # Otherwise compute from total price ÷ area
    total = extract_price_rub(price_str)
    if total and area_sqm:
        return total / area_sqm

    return None


def passes_price_filter(listing: "Listing", area_sqm: Optional[float]) -> bool:
    """Return True if price/m²/month ≤ MAX_PRICE_PER_SQM, or if we can't determine."""
    from config import MAX_PRICE_PER_SQM

    pps = price_per_sqm(listing.price, area_sqm)
    if pps is None:
        # Can't calculate — let it through with a warning tag
        return True
    return pps <= MAX_PRICE_PER_SQM


# ─── Telegram sender ─────────────────────────────────────────────
def format_message(listing: Listing, area_sqm: Optional[float] = None) -> str:
    from config import MAX_PRICE_PER_SQM

    pps = price_per_sqm(listing.price, area_sqm)
    if pps is not None:
        pps_line = f"📊 {pps:,.0f} ₽/м²/мес"
    else:
        pps_line = "📊 цена за м² не определена"

    lines = [
        f"🏢 *{listing.title}*",
        f"",
        f"💰 {listing.price}",
        f"📐 {listing.area}",
        pps_line,
    ]
    if listing.address:
        lines.append(f"📍 {listing.address}")
    if listing.url:
        lines.append(f"")
        lines.append(f"[Открыть объявление]({listing.url})")
    return "\n".join(lines)


async def send_listing(bot: Bot, listing: Listing, area_sqm: Optional[float] = None):
    text = format_message(listing, area_sqm)
    try:
        await bot.send_message(
            chat_id=CHAT_ID,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
            disable_web_page_preview=False,
        )
        log.info(f"Sent listing {listing.id}: {listing.title}")
    except TelegramError as e:
        log.error(f"Telegram error sending {listing.id}: {e}")


# ─── Main loop ───────────────────────────────────────────────────
async def check_once(bot: Bot):
    log.info("Checking Avito for new listings…")
    html = await fetch_page(AVITO_URL)
    if not html:
        log.error("Failed to fetch Avito page")
        return

    listings = parse_listings(html)
    new_count = 0
    skipped_price = 0

    # Re-parse area as float for price filter (stored in listing.area as string already)
    soup = BeautifulSoup(html, "lxml")
    cards = soup.select('[data-marker="item"]') or soup.select("div[class*='iva-item-root']")
    area_map: dict[str, Optional[float]] = {}
    for card in cards:
        item_id = str(card.get("data-item-id") or card.get("id", ""))
        title_el = card.select_one('[itemprop="name"]') or card.select_one('[data-marker="item-title"]')
        title = title_el.get_text(strip=True) if title_el else ""
        area_map[item_id] = extract_area_sqm(title, card)

    for listing in listings:
        if is_seen(listing.id):
            continue

        area_sqm = area_map.get(listing.id)

        if not passes_price_filter(listing, area_sqm):
            pps = price_per_sqm(listing.price, area_sqm)
            log.info(f"Skipped (price {pps:,.0f} ₽/м² > limit): {listing.title}")
            mark_seen(listing.id)
            skipped_price += 1
            continue

        await send_listing(bot, listing, area_sqm)
        mark_seen(listing.id)
        new_count += 1
        await asyncio.sleep(1.5)

    log.info(
        f"Done. Sent: {new_count} | Skipped (price): {skipped_price} | Total found: {len(listings)}"
    )


async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN)

    # Send startup message
    try:
        await bot.send_message(
            chat_id=CHAT_ID,
            text=(
                "🤖 *Бот запущен!*\n"
                "Слежу за коммерческой недвижимостью в СПб\n"
                "📐 Площадь: 40–100 м²\n"
                "💰 Не дороже 3 000 ₽/м²/мес\n"
                f"🔄 Проверка каждые {CHECK_INTERVAL_SECONDS // 60} мин."
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
    except TelegramError as e:
        log.error(f"Cannot send startup message: {e}")
        return

    log.info(f"Bot started. Check interval: {CHECK_INTERVAL_SECONDS}s")

    while True:
        try:
            await check_once(bot)
        except Exception as e:
            log.exception(f"Unexpected error in check loop: {e}")

        log.info(f"Sleeping {CHECK_INTERVAL_SECONDS}s until next check…")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
