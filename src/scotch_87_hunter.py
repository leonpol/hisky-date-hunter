"""Daily Scottish whisky deal scanner (Whiskybase > 87.0, <= EUR 80 ex-VAT).

Scans four directly accessible European/UK whisky retailers that ship to Israel:
- Whizita (Shopware 6 HTML, EUR incl. 19% DE VAT)
- Home of Malts (Shopware 6 HTML, EUR incl. 19% DE VAT)
- Thompson Bros (WooCommerce Store REST JSON, GBP already ex-UK-VAT)
- Douglas Laing (Shopify products.json, GBP incl. 20% UK VAT)

Matches live in-stock full-size Scottish whisky bottles strictly against the
curated, verified Whiskybase > 87.0 catalog (`data/whiskybase_87plus.json`) with
zero external pip dependencies (Python 3.12 stdlib only).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import html
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .notifier import TELEGRAM_MAX_CHUNK, send_telegram_messages

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)
ECB_FX_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
DEFAULT_GBP_TO_EUR_FALLBACK = 1.18
DEFAULT_CATALOG_PATH = Path("data/whiskybase_87plus.json")
DEFAULT_STATE_PATH = Path("state/seen_scotch_87.json")
PRICE_DROP_THRESHOLD_EUR = 3.0
DE_VAT_RATE = 0.19
UK_VAT_RATE = 0.20
IST_TZ = ZoneInfo("Asia/Jerusalem")
BERLIN_TZ = ZoneInfo("Europe/Berlin")
WHISKY_MANIAC_BASE_URL = "https://www.whisky-maniac.de"
WHISKY_MANIAC_SHOP_SLUG = "85421402"

NON_FULL_BOTTLE_RE = re.compile(
    r"\b(?:"
    r"mini(?:ature)?s?|sample(?:s|set)?|tasting\s*(?:set|pack|kit)|"
    r"gift\s*(?:pack|set)\s*mini|glass\s*pack|boulevardier|cocktail|"
    r"competition|win\s+xop|e?gift\s*card|voucher|membership|renewal|"
    r"advent\s*calendar|whiskies?\s+of\s+the\s+world"
    r")\b",
    re.IGNORECASE,
)

NON_SCOTCH_RE = re.compile(
    r"(?:"
    r"\birish\b|\bjapanese\b|\bsingle\s+rye\b|\brye\s+whisk(?:e?y)\b|"
    r"\bkentucky\b|\bstraight\s+bourbon\b|\bfilliers\b|\bkavalan\b|"
    r"\bamrut\b|\bredbreast\b|\bmidleton\b|\byamazaki\b|\bhakushu\b|"
    r"\bhibiki\b|\bchichibu\b|\bgin\b|\bcognac\b|\bbrandy\b|"
    r"\barmagnac\b|\btequila\b|\bvodka\b|\bliqueur\b|"
    r"\brum\b(?!\s+(?:cask|barrel|finish|matured|wood))"
    r")",
    re.IGNORECASE,
)

# Reject standalone "bourbon" mentions when they are not cask descriptors.
STANDALONE_BOURBON_RE = re.compile(
    r"\bbourbon\b(?!\s+(?:cask|barrel|finish|matured|wood|hogshead|oak))",
    re.IGNORECASE,
)

EXCLUDED_DISTILLERIES_RE = re.compile(
    r"\b(?:ballechin|ben\s*nevis|ledaig|glen\s*garioch)\b",
    re.IGNORECASE,
)

OOS_TEXT_RE = re.compile(
    r"(?:out\s+of\s+stock|sold\s+out|ausverkauft|nicht\s+verf(?:ü|u)gbar|"
    r"currently\s+unavailable|vergriffen|delivery-not-available)",
    re.IGNORECASE,
)

VOLUME_RE = re.compile(
    r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(litre|liter|l|cl|ml)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    name: str
    distillery: str
    wb_rating: float
    wb_id: str | None
    must_include_patterns: tuple[str, ...]
    must_exclude_patterns: tuple[str, ...]
    notes: str = ""

    def matches(self, text: str) -> bool:
        for pat in self.must_include_patterns:
            if not re.search(pat, text, re.IGNORECASE):
                return False
        for pat in self.must_exclude_patterns:
            if re.search(pat, text, re.IGNORECASE):
                return False
        return True


@dataclass(frozen=True)
class StoreListing:
    store: str
    title: str
    url: str
    gross_price: float
    currency: str
    ex_vat_eur: float
    original_gross_price: float | None = None
    volume_ml: int | None = None
    in_stock: bool = True
    is_discounted: bool = False
    raw_volume: str = ""
    promo_note: str = ""


@dataclass(frozen=True)
class MatchedDeal:
    listing: StoreListing
    entry: CatalogEntry
    alert_reason: str = "current"


def _http_get(url: str, *, timeout: float = 20.0, retries: int = 2) -> str:
    """Fetch URL content as UTF-8 text with realistic headers and light retry."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/json,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9,de;q=0.7",
                },
            )
            with urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            last_exc = exc
            if exc.code in (403, 404, 429):
                raise
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
        except (URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
    assert last_exc is not None
    raise last_exc


def parse_ecb_gbp_to_eur(xml_text: str) -> float:
    """Parse ECB daily eurofxref XML and return EUR value of 1 GBP."""
    m = re.search(r"currency=['\"]GBP['\"]\s+rate=['\"]([0-9.]+)['\"]", xml_text)
    if not m:
        raise ValueError("GBP rate not found in ECB XML feed")
    gbp_per_eur = float(m.group(1))
    if gbp_per_eur <= 0:
        raise ValueError(f"Invalid GBP rate in ECB XML feed: {gbp_per_eur}")
    return 1.0 / gbp_per_eur


def fetch_gbp_to_eur_rate(
    fallback: float = DEFAULT_GBP_TO_EUR_FALLBACK,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[float, str]:
    """Fetch live GBP->EUR rate from ECB XML, falling back cleanly on error."""
    get = fetcher or _http_get
    try:
        xml_text = get(ECB_FX_URL)
        rate = parse_ecb_gbp_to_eur(xml_text)
        return rate, "ECB live"
    except Exception as exc:
        logger.warning("Failed to fetch live ECB FX rate (%s); using fallback %.4f", exc, fallback)
        return fallback, f"fallback ({exc})"


def parse_euro_price(raw: str) -> float | None:
    """Parse storefront price strings like '€89.90', '89,90 €', or '1.029,00 €'."""
    cleaned = html.unescape(raw).replace("€", "").replace("EUR", "").replace("\xa0", " ").strip()
    m = re.search(r"\d[\d.,]*", cleaned)
    if not m:
        return None
    token = m.group(0)
    if "," in token and "." in token:
        if token.rfind(",") > token.rfind("."):
            token = token.replace(".", "").replace(",", ".")
        else:
            token = token.replace(",", "")
    elif "," in token:
        if re.search(r",\d{2}$", token):
            token = token.replace(",", ".")
        else:
            token = token.replace(",", "")
    try:
        val = float(token)
    except ValueError:
        return None
    return val if val > 0 else None


def extract_volume_ml(text: str) -> int | None:
    """Extract bottle volume in milliliters from text, choosing the largest plausible token."""
    matches: list[int] = []
    for num_str, unit in VOLUME_RE.findall(text):
        try:
            value = float(num_str.replace(",", "."))
        except ValueError:
            continue
        unit_l = unit.lower()
        if unit_l in ("l", "liter", "litre"):
            ml = round(value * 1000)
        elif unit_l == "cl":
            ml = round(value * 10)
        else:
            ml = round(value)
        if 10 <= ml <= 5000:
            matches.append(ml)
    if not matches:
        return None
    return matches[0]


def is_full_size_bottle(title: str, volume_text: str = "") -> bool:
    """Return True if listing looks like a full-size bottle (>= 500ml) and not a mini/sample/pack."""
    if NON_FULL_BOTTLE_RE.search(title):
        return False
    # Check explicit volume text first (e.g., Shopware '0.7 Litre'), then title.
    vol = extract_volume_ml(volume_text) if volume_text else None
    if vol is None:
        vol = extract_volume_ml(title)
    if vol is not None and vol < 500:
        return False
    return True


def is_likely_non_scotch(title: str) -> bool:
    """Return True if title clearly denotes a non-Scotch whisky or other spirit."""
    if NON_SCOTCH_RE.search(title):
        return True
    if STANDALONE_BOURBON_RE.search(title):
        return True
    return False


def is_excluded_distillery(title: str) -> bool:
    """Return True if title belongs to an explicitly excluded distillery."""
    return bool(EXCLUDED_DISTILLERIES_RE.search(title))


def _canonical_url(url: str) -> str:
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/")


def _dedupe_listings(listings: Sequence[StoreListing]) -> list[StoreListing]:
    """Deduplicate listings by canonical URL, preferring in-stock and lower price."""
    by_url: dict[str, StoreListing] = {}
    for item in listings:
        key = _canonical_url(item.url)
        existing = by_url.get(key)
        if existing is None:
            by_url[key] = item
            continue
        if item.in_stock and not existing.in_stock:
            by_url[key] = item
        elif item.in_stock == existing.in_stock and item.ex_vat_eur < existing.ex_vat_eur:
            by_url[key] = item
    return list(by_url.values())


def parse_shopware_cards(
    html_text: str,
    store_name: str,
    base_url: str,
    vat_rate: float = DE_VAT_RATE,
) -> list[StoreListing]:
    """Parse Shopware 6 product listing cards (Whizita & Home of Malts)."""
    parts = re.split(r'(?=<div[^>]+class="[^"]*card product-box)', html_text)
    if len(parts) <= 1:
        return []

    listings: list[StoreListing] = []
    for card in parts[1:]:
        title = ""
        gross_price: float | None = None

        info_m = re.search(r'data-product-information="([^"]+)"', card)
        if info_m:
            try:
                info = json.loads(html.unescape(info_m.group(1)))
                title = str(info.get("name") or "").strip()
                raw_p = info.get("price")
                if raw_p is not None and float(raw_p) > 0:
                    gross_price = float(raw_p)
            except (ValueError, TypeError):
                pass

        link_m = re.search(
            r'<a[^>]+href="([^"]+)"[^>]*class="[^"]*product-name[^"]*"[^>]*>(.*?)</a>',
            card,
            re.DOTALL | re.IGNORECASE,
        )
        if not link_m:
            link_m = re.search(
                r'<a[^>]+class="[^"]*product-name[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                card,
                re.DOTALL | re.IGNORECASE,
            )
        if not link_m:
            continue

        href = urljoin(base_url, html.unescape(link_m.group(1).strip()))
        link_title = re.sub(r"<[^>]+>", "", html.unescape(link_m.group(2))).strip()
        if not title:
            title = re.sub(r"\s+", " ", link_title).strip()
        if not title:
            continue

        if gross_price is None:
            price_m = re.search(
                r'class="[^"]*product-price(?:\s+with-list-price)?[^"]*"[^>]*>\s*([^<]+)',
                card,
                re.IGNORECASE,
            )
            if price_m:
                gross_price = parse_euro_price(price_m.group(1))
        if gross_price is None or gross_price <= 0:
            continue

        original_gross: float | None = None
        list_m = re.search(r'class="[^"]*list-price-price[^"]*"[^>]*>([^<]+)', card, re.IGNORECASE)
        if list_m:
            parsed_orig = parse_euro_price(list_m.group(1))
            if parsed_orig and parsed_orig > gross_price + 0.01:
                original_gross = parsed_orig

        vol_m = re.search(r'class="[^"]*price-unit-content[^"]*"[^>]*>([^<]+)', card, re.IGNORECASE)
        raw_volume = re.sub(r"\s+", " ", html.unescape(vol_m.group(1))).strip() if vol_m else ""
        volume_ml = extract_volume_ml(raw_volume) if raw_volume else extract_volume_ml(title)

        in_stock = not bool(OOS_TEXT_RE.search(card))
        if store_name == "Whizita":
            has_buy_action = ("checkout/line-item/add" in card) or ("btn-buy" in card)
            if not has_buy_action:
                in_stock = False

        ex_vat_eur = round(gross_price / (1.0 + vat_rate), 2)
        listings.append(
            StoreListing(
                store=store_name,
                title=title,
                url=href,
                gross_price=round(gross_price, 2),
                currency="EUR",
                ex_vat_eur=ex_vat_eur,
                original_gross_price=round(original_gross, 2) if original_gross else None,
                volume_ml=volume_ml,
                in_stock=in_stock,
                is_discounted=original_gross is not None,
                raw_volume=raw_volume,
            )
        )
    return listings


def _discover_max_page(html_text: str, cap: int) -> int:
    pages = [int(x) for x in re.findall(r"[?&]p=(\d+)", html_text)]
    if not pages:
        return 1
    return max(1, min(max(pages), cap))


def _fetch_shopware_category(
    store_name: str,
    base_url: str,
    category_url: str,
    sale_urls: Sequence[str],
    max_eur: float,
    *,
    max_pages_cap: int,
    max_workers: int = 4,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[StoreListing], list[str]]:
    get = fetcher or _http_get
    errors: list[str] = []
    listings: list[StoreListing] = []
    gross_ceil = math.ceil(max_eur * (1.0 + DE_VAT_RATE)) + 1

    first_url = f"{category_url}?p=1&min-price=35&max-price={gross_ceil}&order=price-desc"
    try:
        first_html = get(first_url)
    except Exception as exc:
        errors.append(f"{store_name}: failed to fetch page 1 ({exc})")
        return [], errors

    listings.extend(parse_shopware_cards(first_html, store_name, base_url, DE_VAT_RATE))
    max_page = _discover_max_page(first_html, max_pages_cap)

    page_urls = [
        f"{category_url}?p={p}&min-price=35&max-price={gross_ceil}&order=price-desc"
        for p in range(2, max_page + 1)
    ]
    if page_urls:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(get, url): url for url in page_urls}
            for future in as_completed(future_map):
                url = future_map[future]
                try:
                    page_html = future.result()
                    listings.extend(parse_shopware_cards(page_html, store_name, base_url, DE_VAT_RATE))
                except Exception as exc:
                    errors.append(f"{store_name}: page error {url} ({exc})")

    # Also check promotional/sale pages in case discounted items sit outside default listing order.
    for sale_url in sale_urls:
        try:
            sale_html = get(sale_url)
            listings.extend(parse_shopware_cards(sale_html, store_name, base_url, DE_VAT_RATE))
            sale_max = min(_discover_max_page(sale_html, 5), 5)
            for p in range(2, sale_max + 1):
                sep = "&" if "?" in sale_url else "?"
                sub_html = get(f"{sale_url}{sep}p={p}")
                listings.extend(parse_shopware_cards(sub_html, store_name, base_url, DE_VAT_RATE))
        except HTTPError as exc:
            if exc.code != 404:
                errors.append(f"{store_name}: sale page {sale_url} HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"{store_name}: sale page {sale_url} ({exc})")

    return _dedupe_listings(listings), errors


def fetch_whizita_scotch(
    max_eur: float = 80.0,
    max_workers: int = 4,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[StoreListing], list[str]]:
    return _fetch_shopware_category(
        store_name="Whizita",
        base_url="https://www.whizita.de",
        category_url="https://www.whizita.de/en/whisky/schottland/",
        sale_urls=(
            "https://www.whizita.de/en/promotions/year-end-sale/",
            "https://www.whizita.de/en/promotions/monthly-offers/",
        ),
        max_eur=max_eur,
        max_pages_cap=50,
        max_workers=max_workers,
        fetcher=fetcher,
    )


def fetch_home_of_malts_scotch(
    max_eur: float = 80.0,
    max_workers: int = 4,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[StoreListing], list[str]]:
    return _fetch_shopware_category(
        store_name="Home of Malts",
        base_url="https://www.homeofmalts.com",
        category_url="https://www.homeofmalts.com/en/scotch-whisky/",
        sale_urls=("https://www.homeofmalts.com/en/sale/whisky-sale/",),
        max_eur=max_eur,
        max_pages_cap=60,
        max_workers=max_workers,
        fetcher=fetcher,
    )


def parse_thompson_bros_products(
    products: Sequence[dict[str, Any]],
    gbp_to_eur: float,
) -> list[StoreListing]:
    """Parse WooCommerce Store API items from Thompson Bros (already ex-UK-VAT GBP)."""
    listings: list[StoreListing] = []
    for prod in products:
        cats = {str(c.get("name") or "") for c in prod.get("categories", [])}
        if "Whisky" not in cats:
            continue
        if any(bad in cats for bad in ("Whisky Bar from afar", "Merchandise", "Gin", "Gift")):
            continue

        title = html.unescape(str(prod.get("name") or "").strip())
        url = str(prod.get("permalink") or "").strip()
        if not title or not url:
            continue

        prices = prod.get("prices") or {}
        minor_unit = int(prices.get("currency_minor_unit", 2))
        scale = 10 ** minor_unit
        try:
            ex_vat_gbp = int(prices.get("price", "0")) / scale
        except (ValueError, TypeError):
            continue
        if ex_vat_gbp <= 0:
            continue

        orig_gbp: float | None = None
        try:
            reg = int(prices.get("regular_price", "0")) / scale
            if reg > ex_vat_gbp + 0.01:
                orig_gbp = reg
        except (ValueError, TypeError):
            pass

        ex_vat_eur = round(ex_vat_gbp * gbp_to_eur, 2)
        listings.append(
            StoreListing(
                store="Thompson Bros",
                title=title,
                url=url,
                gross_price=round(ex_vat_gbp, 2),
                currency="GBP (ex-VAT)",
                ex_vat_eur=ex_vat_eur,
                original_gross_price=round(orig_gbp, 2) if orig_gbp else None,
                volume_ml=extract_volume_ml(title),
                in_stock=bool(prod.get("is_in_stock")),
                is_discounted=orig_gbp is not None,
                raw_volume="",
            )
        )
    return listings


def fetch_thompson_bros_scotch(
    gbp_to_eur: float,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[StoreListing], list[str]]:
    get = fetcher or _http_get
    errors: list[str] = []
    listings: list[StoreListing] = []
    for page in range(1, 11):
        url = f"https://www.thompsonbrosdistillers.com/wp-json/wc/store/v1/products?per_page=100&page={page}"
        try:
            raw = get(url)
            batch = json.loads(raw)
        except Exception as exc:
            errors.append(f"Thompson Bros: page {page} failed ({exc})")
            break
        if not batch or not isinstance(batch, list):
            break
        listings.extend(parse_thompson_bros_products(batch, gbp_to_eur))
        if len(batch) < 100:
            break
    return _dedupe_listings(listings), errors


def parse_douglas_laing_products(
    products: Sequence[dict[str, Any]],
    gbp_to_eur: float,
) -> list[StoreListing]:
    """Parse Shopify products.json items from Douglas Laing (GBP incl. 20% UK VAT)."""
    listings: list[StoreListing] = []
    for prod in products:
        ptype = str(prod.get("product_type") or "").strip()
        if ptype in {"Merchandise", "Non Whisky", "Gift Cards"}:
            continue
        title = html.unescape(str(prod.get("title") or "").strip())
        handle = str(prod.get("handle") or "").strip()
        if not title or not handle:
            continue
        url = f"https://www.douglaslaing.com/products/{handle}"

        for variant in prod.get("variants", []) or []:
            vtitle = str(variant.get("title") or "").strip()
            full_title = title if (not vtitle or vtitle == "Default Title") else f"{title} ({vtitle})"
            try:
                gross_gbp = float(variant.get("price") or 0)
            except (ValueError, TypeError):
                continue
            if gross_gbp <= 0:
                continue

            orig_gbp: float | None = None
            raw_cmp = variant.get("compare_at_price")
            if raw_cmp:
                try:
                    cmp_val = float(raw_cmp)
                    if cmp_val > gross_gbp + 0.01:
                        orig_gbp = cmp_val
                except (ValueError, TypeError):
                    pass

            ex_vat_eur = round((gross_gbp / (1.0 + UK_VAT_RATE)) * gbp_to_eur, 2)
            listings.append(
                StoreListing(
                    store="Douglas Laing",
                    title=full_title,
                    url=url,
                    gross_price=round(gross_gbp, 2),
                    currency="GBP",
                    ex_vat_eur=ex_vat_eur,
                    original_gross_price=round(orig_gbp, 2) if orig_gbp else None,
                    volume_ml=extract_volume_ml(full_title),
                    in_stock=bool(variant.get("available")),
                    is_discounted=orig_gbp is not None,
                    raw_volume="",
                )
            )
    return listings


def fetch_douglas_laing_scotch(
    gbp_to_eur: float,
    fetcher: Callable[[str], str] | None = None,
) -> tuple[list[StoreListing], list[str]]:
    get = fetcher or _http_get
    errors: list[str] = []
    listings: list[StoreListing] = []
    for page in range(1, 11):
        url = f"https://www.douglaslaing.com/collections/scotch-whisky/products.json?limit=250&page={page}"
        try:
            raw = get(url)
            payload = json.loads(raw)
        except Exception as exc:
            errors.append(f"Douglas Laing: page {page} failed ({exc})")
            break
        batch = payload.get("products") if isinstance(payload, dict) else None
        if not batch:
            break
        listings.extend(parse_douglas_laing_products(batch, gbp_to_eur))
        if len(batch) < 250:
            break
    return _dedupe_listings(listings), errors


def _strip_html(raw: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def parse_whisky_maniac_promo(
    home_html: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[float, str]:
    """Detect active sitewide percentage promo code from Whisky-Maniac's ePages header banner."""
    m = re.search(r'storeInitialState:\s*("(?:\\.|[^"\\])*")', home_html)
    if not m:
        return 0.0, ""
    try:
        state = json.loads(json.loads(m.group(1)))
    except (ValueError, TypeError):
        return 0.0, ""

    shop = state.get("shop") or {}
    announcement = (shop.get("userSettings") or {}).get("headerAnnouncement")
    if not announcement:
        shops = shop.get("shops") or []
        if shops and isinstance(shops[0], dict):
            announcement = (shops[0].get("userSettings") or {}).get("headerAnnouncement")
    if not isinstance(announcement, dict) or not announcement.get("active"):
        return 0.0, ""

    text = _strip_html(str(announcement.get("announcementHtml") or ""))
    if not text:
        return 0.0, ""

    # Check optional German expiry date: "bis 29.12.2026 23:59" (or date only -> 23:59).
    exp_m = re.search(r"\bbis\s+(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2}):(\d{2}))?", text, re.IGNORECASE)
    if exp_m:
        day, month, year = int(exp_m.group(1)), int(exp_m.group(2)), int(exp_m.group(3))
        hour = int(exp_m.group(4)) if exp_m.group(4) is not None else 23
        minute = int(exp_m.group(5)) if exp_m.group(5) is not None else 59
        try:
            expiry_berlin = datetime(year, month, day, hour, minute, 59, tzinfo=BERLIN_TZ)
        except ValueError:
            return 0.0, ""
        current = (now_utc or datetime.now(timezone.utc)).astimezone(BERLIN_TZ)
        if current > expiry_berlin:
            return 0.0, ""

    # Only apply percentages clearly describing a sitewide / code-based discount.
    if not re.search(r"(?:auf\s+alles|\ball\b|\bcode\b|\brabatt\b|\bdiscount\b|\boff\b)", text, re.IGNORECASE):
        return 0.0, ""

    pct_m = re.search(r"(?<!\d)(\d{1,2}(?:[.,]\d+)?)\s*%", text)
    if not pct_m:
        return 0.0, ""
    pct = float(pct_m.group(1).replace(",", "."))
    if not (0 < pct < 100):
        return 0.0, ""

    code = ""
    code_m = re.search(r"\b([A-Z0-9_-]{4,24})\s+[Cc]ode\b", text)
    if not code_m:
        code_m = re.search(r"\b[Cc]ode[:\s]+([A-Z0-9_-]{4,24})\b", text)
    if code_m:
        code = code_m.group(1).upper()

    return pct, code


def parse_whisky_maniac_products(
    items: Sequence[dict[str, Any]],
    *,
    discount_pct: float = 0.0,
    promo_code: str = "",
) -> list[StoreListing]:
    """Parse ePages Now REST API items from Whisky-Maniac (EUR incl. 19% DE VAT)."""
    listings: list[StoreListing] = []
    has_promo = 0.0 < discount_pct < 100.0
    promo_note = (
        f"code {promo_code}" if (has_promo and promo_code)
        else ("sitewide promo" if has_promo else "")
    )

    for item in items:
        title = html.unescape(str(item.get("name") or "").strip())
        raw_url = str(item.get("sfUrl") or "").strip()
        if not title or not raw_url:
            continue
        url = raw_url.replace("http://www.whisky-maniac.de/", f"{WHISKY_MANIAC_BASE_URL}/")
        if url.startswith("/"):
            url = urljoin(WHISKY_MANIAC_BASE_URL, url)

        price_info = item.get("priceInfo") or {}
        raw_amount = (price_info.get("price") or {}).get("amount")
        if raw_amount is None:
            continue
        try:
            list_gross = float(raw_amount)
        except (ValueError, TypeError):
            continue
        if list_gross <= 0:
            continue

        if has_promo:
            effective_gross = round(list_gross * (1.0 - discount_pct / 100.0), 2)
            original_gross: float | None = round(list_gross, 2)
        else:
            effective_gross = round(list_gross, 2)
            original_gross = None

        ex_vat_eur = round(effective_gross / (1.0 + DE_VAT_RATE), 2)

        stock_raw = item.get("stocklevel")
        stock_ok = True
        if stock_raw is not None:
            try:
                stock_ok = float(stock_raw) > 0
            except (ValueError, TypeError):
                stock_ok = True
        in_stock = bool(item.get("forSale")) and str(item.get("availability") or "") == "OnStock" and stock_ok

        desc_text = _strip_html(str(item.get("shortDescription") or ""))
        raw_volume = ""
        vol_m = re.search(r"Volumen\s*:\s*([0-9]+(?:[.,][0-9]+)?\s*(?:Litre|Liter|L|cl|ml))", desc_text, re.IGNORECASE)
        if vol_m:
            raw_volume = vol_m.group(1)
        volume_ml = extract_volume_ml(raw_volume) if raw_volume else extract_volume_ml(title)

        listings.append(
            StoreListing(
                store="Whisky-Maniac",
                title=title,
                url=url,
                gross_price=effective_gross,
                currency="EUR",
                ex_vat_eur=ex_vat_eur,
                original_gross_price=original_gross,
                volume_ml=volume_ml,
                in_stock=in_stock,
                is_discounted=has_promo,
                raw_volume=raw_volume,
                promo_note=promo_note,
            )
        )
    return listings


def fetch_whisky_maniac_scotch(
    max_workers: int = 4,
    fetcher: Callable[[str], str] | None = None,
    now_utc: datetime | None = None,
) -> tuple[list[StoreListing], list[str]]:
    """Fetch Whisky-Maniac catalog via ePages REST API and apply any active sitewide promo."""
    get = fetcher or _http_get
    errors: list[str] = []

    discount_pct, promo_code = 0.0, ""
    try:
        home_html = get(f"{WHISKY_MANIAC_BASE_URL}/")
        discount_pct, promo_code = parse_whisky_maniac_promo(home_html, now_utc=now_utc)
        if discount_pct > 0:
            logger.info(
                "Whisky-Maniac active promo detected: -%s%% (code=%s)",
                discount_pct,
                promo_code or "none",
            )
    except Exception as exc:
        logger.warning("Whisky-Maniac: homepage promo check failed (%s); continuing with 0%% promo", exc)

    base_api = f"{WHISKY_MANIAC_BASE_URL}/rs/shops/{WHISKY_MANIAC_SHOP_SLUG}/products?resultsPerPage=100"
    try:
        first_payload = json.loads(get(f"{base_api}&page=1"))
    except Exception as exc:
        errors.append(f"Whisky-Maniac: failed to fetch page 1 ({exc})")
        return [], errors

    all_items: list[dict[str, Any]] = list(first_payload.get("items") or [])
    total = int(first_payload.get("results") or len(all_items))
    max_page = max(1, min(math.ceil(total / 100), 40))

    if max_page >= 2:
        page_urls = [f"{base_api}&page={p}" for p in range(2, max_page + 1)]
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {executor.submit(get, url): url for url in page_urls}
            for future in as_completed(future_map):
                url = future_map[future]
                try:
                    payload = json.loads(future.result())
                    all_items.extend(payload.get("items") or [])
                except Exception as exc:
                    errors.append(f"Whisky-Maniac: page error {url} ({exc})")

    listings = parse_whisky_maniac_products(
        all_items,
        discount_pct=discount_pct,
        promo_code=promo_code,
    )
    return _dedupe_listings(listings), errors


def load_catalog(path: Path = DEFAULT_CATALOG_PATH) -> list[CatalogEntry]:
    """Load and validate the curated Whiskybase > 87.0 catalog JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError(f"Catalog {path} must contain a non-empty 'entries' list")

    entries: list[CatalogEntry] = []
    seen_ids: set[str] = set()
    for raw in raw_entries:
        entry_id = str(raw["id"]).strip()
        if entry_id in seen_ids:
            raise ValueError(f"Duplicate catalog entry id: {entry_id}")
        seen_ids.add(entry_id)

        wb_rating = float(raw["wb_rating"])
        if wb_rating <= 87.0:
            raise ValueError(f"Catalog entry {entry_id} rating {wb_rating} must be strictly > 87.0")

        inc = tuple(str(p) for p in raw.get("must_include_patterns", []))
        exc = tuple(str(p) for p in raw.get("must_exclude_patterns", []))
        if not inc:
            raise ValueError(f"Catalog entry {entry_id} must define must_include_patterns")
        for pat in inc + exc:
            re.compile(pat, re.IGNORECASE)

        entries.append(
            CatalogEntry(
                id=entry_id,
                name=str(raw["name"]).strip(),
                distillery=str(raw.get("distillery") or "").strip(),
                wb_rating=wb_rating,
                wb_id=str(raw["wb_id"]).strip() if raw.get("wb_id") else None,
                must_include_patterns=inc,
                must_exclude_patterns=exc,
                notes=str(raw.get("notes") or "").strip(),
            )
        )
    return entries


def match_listings(
    listings: Sequence[StoreListing],
    catalog: Sequence[CatalogEntry],
    *,
    max_eur: float = 80.0,
    min_rating: float = 87.0,
) -> list[MatchedDeal]:
    """Filter listings strictly by stock, price, full bottle, Scotch, and WB rating."""
    eligible_entries = [e for e in catalog if e.wb_rating > min_rating]
    by_key: dict[tuple[str, str], MatchedDeal] = {}

    for item in listings:
        if not item.in_stock:
            continue
        if item.ex_vat_eur <= 0 or item.ex_vat_eur > max_eur:
            continue
        if not is_full_size_bottle(item.title, item.raw_volume):
            continue
        if is_likely_non_scotch(item.title):
            continue
        if is_excluded_distillery(item.title):
            continue

        matches = [entry for entry in eligible_entries if entry.matches(item.title)]
        if not matches:
            continue

        # Prefer most specific pattern match (more include rules), then highest rating.
        best_entry = max(
            matches,
            key=lambda e: (len(e.must_include_patterns), e.wb_rating),
        )
        key = (item.store, _canonical_url(item.url))
        existing = by_key.get(key)
        if existing is None or best_entry.wb_rating > existing.entry.wb_rating:
            by_key[key] = MatchedDeal(listing=item, entry=best_entry, alert_reason="current")

    return sorted(
        by_key.values(),
        key=lambda d: (-d.entry.wb_rating, d.listing.ex_vat_eur, d.listing.store, d.listing.title),
    )


def _state_key(deal: MatchedDeal) -> str:
    return f"{deal.listing.store}|{_canonical_url(deal.listing.url)}"


def load_seen_state(path: Path = DEFAULT_STATE_PATH) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("Could not read state file %s (%s); starting fresh", path, exc)
        return {}


def save_seen_state(path: Path, state: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def filter_new_or_changed_deals(
    deals: Sequence[MatchedDeal],
    seen_state: dict[str, dict[str, Any]],
    *,
    price_drop_eur: float = PRICE_DROP_THRESHOLD_EUR,
) -> tuple[list[MatchedDeal], dict[str, dict[str, Any]]]:
    """Return deals needing alert (new, restock, or >= price_drop_eur drop) and updated state."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated: dict[str, dict[str, Any]] = {k: dict(v) for k, v in seen_state.items()}
    active_keys: set[str] = set()
    alerts: list[MatchedDeal] = []

    for deal in deals:
        key = _state_key(deal)
        active_keys.add(key)
        prev = seen_state.get(key)
        reason: str | None = None

        if prev is None:
            reason = "new"
        elif not prev.get("in_stock", False):
            reason = "restock"
        else:
            prev_eur = float(prev.get("ex_vat_eur", deal.listing.ex_vat_eur))
            if deal.listing.ex_vat_eur <= prev_eur - price_drop_eur:
                reason = "price_drop"

        if reason is not None:
            alerts.append(MatchedDeal(listing=deal.listing, entry=deal.entry, alert_reason=reason))

        updated[key] = {
            "entry_id": deal.entry.id,
            "name": deal.entry.name,
            "store": deal.listing.store,
            "url": _canonical_url(deal.listing.url),
            "ex_vat_eur": deal.listing.ex_vat_eur,
            "wb_rating": deal.entry.wb_rating,
            "in_stock": True,
            "last_seen": now_iso,
        }

    # Mark previously active listings not present in this run as out of stock so restocks re-alert.
    for key, rec in updated.items():
        if key not in active_keys:
            rec["in_stock"] = False

    return alerts, updated


def _format_storefront_price(listing: StoreListing) -> str:
    symbol = "€" if listing.currency == "EUR" else "£"
    suffix = " ex-VAT" if "ex-VAT" in listing.currency else " gross"
    base = f"{symbol}{listing.gross_price:.2f}{suffix}"
    if listing.original_gross_price and listing.original_gross_price > listing.gross_price:
        pct = round((1.0 - listing.gross_price / listing.original_gross_price) * 100)
        extra = f", {listing.promo_note}" if listing.promo_note else ""
        return f"{base} (was {symbol}{listing.original_gross_price:.2f}, -{pct}%{extra})"
    if listing.promo_note:
        return f"{base} ({listing.promo_note})"
    return base


def format_scotch_87_telegram_messages(
    deals: Sequence[MatchedDeal],
    *,
    max_eur: float,
    min_rating: float,
    gbp_to_eur: float,
    store_counts: dict[str, int],
    store_errors: Sequence[str] = (),
    max_chunk_len: int = TELEGRAM_MAX_CHUNK,
) -> list[str]:
    """Format matched Scotch 87+ deals into Telegram HTML chunks under max_chunk_len."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    header = (
        f"🥃 <b>Scotch WB &gt;{min_rating:.1f} Deals ≤ €{max_eur:.0f} ex-VAT ({today})</b>\n"
        f"Found <b>{len(deals)}</b> deal(s) | FX: <code>1 GBP = €{gbp_to_eur:.4f}</code>\n"
    )

    reason_labels = {
        "new": "🆕 NEW",
        "price_drop": "📉 PRICE DROP",
        "restock": "🔄 RESTOCK",
        "current": "✓ MATCH",
    }

    blocks: list[str] = []
    for idx, d in enumerate(deals, start=1):
        badge = reason_labels.get(d.alert_reason, "✓ MATCH")
        safe_url = html.escape(d.listing.url, quote=True)
        safe_title = html.escape(d.listing.title)
        safe_store = html.escape(d.listing.store)
        safe_price = html.escape(_format_storefront_price(d.listing))
        wb_tag = f"WB {d.entry.wb_rating:.2f}"
        if d.entry.wb_id:
            wb_tag += f" ({html.escape(d.entry.wb_id)})"
        lines = [
            f"<b>{idx}. [{badge}] <a href=\"{safe_url}\">{safe_title}</a></b>",
            f"• <b>{wb_tag}</b> | <b>€{d.listing.ex_vat_eur:.2f} ex-VAT</b> | {safe_store}",
            f"• Storefront: {safe_price}",
        ]
        blocks.append("\n".join(lines))

    scanned_summary = ", ".join(f"{k}: {v}" for k, v in sorted(store_counts.items()))
    footer_lines = [f"\n<i>Scanned — {html.escape(scanned_summary)}</i>"]
    if store_errors:
        footer_lines.append(f"<i>⚠️ Errors: {len(store_errors)} (check workflow logs)</i>")
    footer = "\n".join(footer_lines)

    chunks: list[str] = []
    current = header
    for block in blocks:
        addition = "\n" + block + "\n"
        if len(current) + len(addition) + len(footer) > max_chunk_len and current != header:
            chunks.append(current.rstrip())
            current = "🥃 <b>Scotch WB 87+ Deals (continued)</b>\n\n" + block + "\n"
        else:
            current += addition

    current += footer
    chunks.append(current)
    return chunks


def _should_send_silent(silent_before_ist: str, now_utc: datetime | None = None) -> bool:
    """Return True if current Israel time is before HH:MM."""
    if not silent_before_ist:
        return False
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", silent_before_ist.strip())
    if not m:
        return False
    cutoff_hour, cutoff_min = int(m.group(1)), int(m.group(2))
    now_ist = (now_utc or datetime.now(timezone.utc)).astimezone(IST_TZ)
    return (now_ist.hour, now_ist.minute) < (cutoff_hour, cutoff_min)


STORE_ALIASES: dict[str, str] = {
    "whizita": "Whizita",
    "home-of-malts": "Home of Malts",
    "homeofmalts": "Home of Malts",
    "hom": "Home of Malts",
    "thompson-bros": "Thompson Bros",
    "thompson": "Thompson Bros",
    "douglas-laing": "Douglas Laing",
    "dl": "Douglas Laing",
    "whisky-maniac": "Whisky-Maniac",
    "whiskymaniac": "Whisky-Maniac",
    "wm": "Whisky-Maniac",
}


def normalize_store_selection(stores: Sequence[str] | str | None) -> list[str] | None:
    """Normalize comma-separated or list store names/aliases into canonical store names."""
    if not stores:
        return None
    raw_tokens = [stores] if isinstance(stores, str) else list(stores)
    tokens: list[str] = []
    for item in raw_tokens:
        for part in item.split(","):
            part_clean = part.strip().lower().replace("_", "-").replace(" ", "-")
            if part_clean:
                tokens.append(part_clean)
    if not tokens:
        return None
    canonical: list[str] = []
    for tok in tokens:
        if tok not in STORE_ALIASES:
            valid = ", ".join(sorted(set(STORE_ALIASES.values())))
            raise ValueError(f"Unknown store '{tok}'. Valid stores: {valid}")
        name = STORE_ALIASES[tok]
        if name not in canonical:
            canonical.append(name)
    return canonical


def run_scan(
    *,
    max_eur: float = 80.0,
    min_rating: float = 87.0,
    catalog_path: Path = DEFAULT_CATALOG_PATH,
    stores: Sequence[str] | None = None,
) -> tuple[list[MatchedDeal], float, str, dict[str, int], list[str]]:
    """Run a live scan across selected (or all 5) stores and return matched deals + diagnostics."""
    catalog = load_catalog(catalog_path)
    selected = normalize_store_selection(stores)
    gbp_to_eur, fx_source = fetch_gbp_to_eur_rate()
    all_listings: list[StoreListing] = []
    store_counts: dict[str, int] = {}
    store_errors: list[str] = []

    fetchers: list[tuple[str, Callable[[], tuple[list[StoreListing], list[str]]]]] = [
        ("Whizita", lambda: fetch_whizita_scotch(max_eur=max_eur)),
        ("Home of Malts", lambda: fetch_home_of_malts_scotch(max_eur=max_eur)),
        ("Whisky-Maniac", lambda: fetch_whisky_maniac_scotch()),
        ("Thompson Bros", lambda: fetch_thompson_bros_scotch(gbp_to_eur=gbp_to_eur)),
        ("Douglas Laing", lambda: fetch_douglas_laing_scotch(gbp_to_eur=gbp_to_eur)),
    ]

    for store_name, fn in fetchers:
        if selected is not None and store_name not in selected:
            continue
        items, errs = fn()
        store_counts[store_name] = len(items)
        all_listings.extend(items)
        store_errors.extend(errs)

    matched = match_listings(
        all_listings,
        catalog,
        max_eur=max_eur,
        min_rating=min_rating,
    )
    return matched, gbp_to_eur, fx_source, store_counts, store_errors


def _print_report(
    deals: Sequence[MatchedDeal],
    *,
    max_eur: float,
    min_rating: float,
    gbp_to_eur: float,
    fx_source: str,
    store_counts: dict[str, int],
    store_errors: Sequence[str],
) -> None:
    print(f"FX: 1 GBP = €{gbp_to_eur:.4f} ({fx_source})")
    print("Store listings fetched:")
    for store, count in sorted(store_counts.items()):
        print(f"  - {store}: {count}")
    if store_errors:
        print("Errors:")
        for err in store_errors:
            print(f"  ! {err}")
    print(f"\nMatched Scotch deals (WB > {min_rating:.1f}, <= €{max_eur:.2f} ex-VAT): {len(deals)}")
    for idx, d in enumerate(deals, start=1):
        sf = _format_storefront_price(d.listing)
        print(
            f"  {idx:2d}. [{d.alert_reason.upper()}] WB {d.entry.wb_rating:.2f} | "
            f"€{d.listing.ex_vat_eur:.2f} ex-VAT | {d.listing.store} | "
            f"{d.listing.title} | {sf} | {d.listing.url}"
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Daily Scottish whisky deal scanner (Whiskybase > 87.0, <= EUR 80 ex-VAT)."
    )
    parser.add_argument("--max-eur", type=float, default=80.0, help="Maximum price in EUR ex-VAT (default: 80.0)")
    parser.add_argument("--min-rating", type=float, default=87.0, help="Minimum strict Whiskybase rating (default: 87.0)")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH, help="Path to verified WB 87+ catalog JSON")
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH, help="Path to seen-deals deduplication JSON")
    parser.add_argument("--stores", default="", help="Comma-separated store filter (e.g. whisky-maniac,whizita)")
    parser.add_argument("--dry-run", action="store_true", help="Print matches without updating state or sending Telegram")
    parser.add_argument("--force-notify", action="store_true", help="Notify on all current matches even if previously seen")
    parser.add_argument("--silent-before-ist", default="", help="Send silently before HH:MM Asia/Jerusalem (e.g. 06:00)")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write matched deals JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_arg_parser().parse_args(argv)
    selected_stores = normalize_store_selection(args.stores)

    matched, gbp_to_eur, fx_source, store_counts, store_errors = run_scan(
        max_eur=args.max_eur,
        min_rating=args.min_rating,
        catalog_path=args.catalog,
        stores=selected_stores,
    )

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "max_eur": args.max_eur,
            "min_rating": args.min_rating,
            "gbp_to_eur": round(gbp_to_eur, 6),
            "fx_source": fx_source,
            "store_counts": store_counts,
            "store_errors": store_errors,
            "deals": [
                {
                    "store": d.listing.store,
                    "title": d.listing.title,
                    "url": d.listing.url,
                    "ex_vat_eur": d.listing.ex_vat_eur,
                    "gross_price": d.listing.gross_price,
                    "currency": d.listing.currency,
                    "original_gross_price": d.listing.original_gross_price,
                    "is_discounted": d.listing.is_discounted,
                    "promo_note": d.listing.promo_note,
                    "volume_ml": d.listing.volume_ml,
                    "wb_rating": d.entry.wb_rating,
                    "wb_id": d.entry.wb_id,
                    "catalog_id": d.entry.id,
                    "catalog_name": d.entry.name,
                    "alert_reason": d.alert_reason,
                }
                for d in matched
            ],
        }
        args.json_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if args.dry_run:
        _print_report(
            matched,
            max_eur=args.max_eur,
            min_rating=args.min_rating,
            gbp_to_eur=gbp_to_eur,
            fx_source=fx_source,
            store_counts=store_counts,
            store_errors=store_errors,
        )
        return 0

    seen_state = load_seen_state(args.state_file)
    alerts, updated_state = filter_new_or_changed_deals(matched, seen_state)
    to_notify = matched if args.force_notify else alerts

    _print_report(
        to_notify,
        max_eur=args.max_eur,
        min_rating=args.min_rating,
        gbp_to_eur=gbp_to_eur,
        fx_source=fx_source,
        store_counts=store_counts,
        store_errors=store_errors,
    )

    if to_notify:
        tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if tg_token and tg_chat_id:
            silent = _should_send_silent(args.silent_before_ist)
            messages = format_scotch_87_telegram_messages(
                to_notify,
                max_eur=args.max_eur,
                min_rating=args.min_rating,
                gbp_to_eur=gbp_to_eur,
                store_counts=store_counts,
                store_errors=store_errors,
            )
            sent = send_telegram_messages(
                tg_token,
                tg_chat_id,
                messages,
                disable_notification=silent,
            )
            logger.info("Sent %d Telegram message(s) (silent=%s)", sent, silent)
        else:
            logger.warning("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set; skipping Telegram send.")
    else:
        logger.info("No new, restocked, or discounted deals to notify.")

    save_seen_state(args.state_file, updated_state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
