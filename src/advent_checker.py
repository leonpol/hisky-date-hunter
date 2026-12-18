"""Daily Home of Malts & Whizita Advent Promotion Telegram checker."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import html
import inspect
import json
import logging
import os
from pathlib import Path
import re
from typing import Callable, Sequence
from urllib.parse import urljoin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .direct_checkers import Fetcher, default_http_fetch
from .notifier import _strip_html_tags, send_telegram_messages

logger = logging.getLogger("advent_checker")

ADVENT_URL = "https://www.homeofmalts.com/en/24-doors/"
ADVENT_BASE_URL = "https://www.homeofmalts.com"
WHIZITA_ADVENT_URL = "https://www.whizita.de/en/whizita/advent-home-fragment"
WHIZITA_BASE_URL = "https://www.whizita.de"
WHIZITA_CALENDAR_URL = "https://www.whizita.de/en/#whizita-adventskalender"
ADVENT_STOP_DATE = date(2027, 1, 1)

KIND_LABELS: dict[str, str] = {
    "cart": "Basket discount",
    "deal": "Deal of the day",
    "cat": "Range discount",
    "ship": "Shipping",
    "info": "Know-how",
}

_YEAR_RE = re.compile(r"\bvar\s+YEAR\s*=\s*(\d{4})\s*;")
_DOORS_RE = re.compile(r"\bvar\s+D\s*=\s*(\[.*?\])\s*;", re.S)
_BLOCK_BREAK_RE = re.compile(r"</?(?:p|div|ol|ul|h[1-6])\b[^>]*>|<br\s*/?>", re.I)
_LI_OPEN_RE = re.compile(r"<li\b[^>]*>", re.I)
_LI_CLOSE_RE = re.compile(r"</li>", re.I)
_TAG_RE = re.compile(
    r"</?(?:p|div|ol|ul|li|b|strong|i|em|u|s|code|pre|a|span|br|hr|h[1-6]|table|tr|td|th)\b[^>]*>",
    re.I,
)
_WHIZITA_DIALOG_RE = re.compile(
    r"""<dialog\b[^>]*(?:id=["']whizita-advent-home-dialog["']|data-home-advent-dialog)[^>]*>(.*?)</dialog>""",
    re.I | re.S,
)
_WHIZITA_CURRENT_DAY_RE = re.compile(
    r"""<button\b[^>]*class=["'][^"']*is-current[^"']*["'][^>]*>\s*(\d{1,2})\b""",
    re.I | re.S,
)
_WHIZITA_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
_WHIZITA_TITLE_ID_RE = re.compile(
    r"""<h2\b[^>]*id=["']whizita-advent-home-title["'][^>]*>(.*?)</h2>""",
    re.I | re.S,
)
_H2_RE = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.I | re.S)
_WHIZITA_DESC_ID_RE = re.compile(
    r"""<p\b[^>]*id=["']whizita-advent-home-description["'][^>]*>(.*?)</p>""",
    re.I | re.S,
)
_P_TAG_RE = re.compile(r"<p\b([^>]*)>(.*?)</p>", re.I | re.S)
_CODE_TAG_RE = re.compile(r"<code\b[^>]*>(.*?)</code>", re.I | re.S)
_A_TAG_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.I | re.S)
_HREF_ATTR_RE = re.compile(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_WHIZITA_VOUCHER_NOTE_RE = re.compile(
    r"^(?:voucher|promo|coupon|gutschein|rabatt)\s*code\s*[:\-]\s*(.+)$",
    re.I,
)


@dataclass(frozen=True)
class AdventDoor:
    """Single decoded door entry from Home of Malts 24 Doors calendar."""

    day: int
    year: int
    kind: str
    title: str
    offer: str
    short_label: str
    description: str
    cta_label: str
    url: str
    code: str | None = None
    conditions: str = ""
    valid_from: int = 0
    valid_until: int = 0

    def __post_init__(self) -> None:
        if self.valid_from == 0:
            object.__setattr__(self, "valid_from", self.day)
        if self.valid_until == 0:
            object.__setattr__(self, "valid_until", self.day)


@dataclass(frozen=True)
class WhizitaAdventOffer:
    """Today's active Advent offer parsed from WHIZITA's Advent fragment."""

    day: int
    offer_date: date | None
    title: str
    description: str
    cta_label: str
    url: str
    code: str | None = None
    conditions: str = ""


def _html_to_clean_text(raw: str) -> str:
    """Convert HTML fragments (e.g. from 'info' doors) into clean plain text."""
    if not raw:
        return ""
    text = _LI_OPEN_RE.sub("\n• ", raw)
    text = _LI_CLOSE_RE.sub("", text)
    text = _BLOCK_BREAK_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    lines: list[str] = []
    for line in text.splitlines():
        normalized = re.sub(r"[ \t]+", " ", line).strip()
        if normalized:
            lines.append(normalized)
        elif lines and lines[-1] != "":
            lines.append("")
    return "\n".join(lines).strip()


def now_israel() -> datetime:
    """Return current aware datetime in Asia/Jerusalem (IST/IDT)."""
    try:
        return datetime.now(ZoneInfo("Asia/Jerusalem"))
    except ZoneInfoNotFoundError:
        return datetime.now(timezone(timedelta(hours=2)))


def today_israel() -> date:
    """Return today's calendar date in Asia/Jerusalem (IST/IDT)."""
    return now_israel().date()


def today_berlin() -> date:
    """Return today's calendar date in Europe/Berlin (German store calendar day)."""
    try:
        return datetime.now(ZoneInfo("Europe/Berlin")).date()
    except ZoneInfoNotFoundError:
        return datetime.now(timezone(timedelta(hours=1))).date()


def parse_hhmm(raw: str) -> tuple[int, int]:
    """Parse an HH:MM string (00:00..23:59) into `(hour, minute)`."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", raw or "")
    if not m:
        raise ValueError(f"Invalid HH:MM time format: {raw!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range HH:MM time: {raw!r}")
    return hour, minute


def is_expired(target_date: date, stop_date: date = ADVENT_STOP_DATE) -> bool:
    """Return True once the promotion has reached or passed its stop date."""
    return target_date >= stop_date


def parse_whizita_advent_fragment(
    fragment_html: str,
    base_url: str = WHIZITA_BASE_URL,
) -> WhizitaAdventOffer | None:
    """Parse WHIZITA's `/en/whizita/advent-home-fragment` HTML into a WhizitaAdventOffer."""
    if not fragment_html or not fragment_html.strip():
        return None

    dialog_match = _WHIZITA_DIALOG_RE.search(fragment_html)
    if not dialog_match:
        return None
    dialog_html = dialog_match.group(1)

    offer_date: date | None = None
    date_match = _WHIZITA_DATE_RE.search(dialog_html)
    if date_match:
        try:
            offer_date = date(
                int(date_match.group(3)),
                int(date_match.group(2)),
                int(date_match.group(1)),
            )
        except ValueError:
            offer_date = None

    day = offer_date.day if offer_date is not None else 0
    if day == 0:
        btn_match = _WHIZITA_CURRENT_DAY_RE.search(fragment_html)
        if btn_match:
            day = int(btn_match.group(1))

    title_match = _WHIZITA_TITLE_ID_RE.search(dialog_html) or _H2_RE.search(dialog_html)
    title = _html_to_clean_text(title_match.group(1)) if title_match else ""
    if not title:
        return None

    desc_parts: list[str] = []
    desc_match = _WHIZITA_DESC_ID_RE.search(dialog_html)
    if desc_match:
        cleaned_desc = _html_to_clean_text(desc_match.group(1))
        if cleaned_desc:
            desc_parts.append(cleaned_desc)

    code_match = _CODE_TAG_RE.search(dialog_html)
    code = _html_to_clean_text(code_match.group(1)) if code_match else None
    if code == "":
        code = None

    conditions_parts: list[str] = []
    for attrs, body in _P_TAG_RE.findall(dialog_html):
        cleaned = _html_to_clean_text(body)
        if not cleaned:
            continue
        if "whizita-advent-home__note" in attrs.lower():
            if _WHIZITA_DATE_RE.search(cleaned) or cleaned.upper().startswith(("TODAY", "HEUTIGE")):
                continue
            voucher_match = _WHIZITA_VOUCHER_NOTE_RE.match(cleaned)
            if voucher_match:
                if code is None:
                    code = voucher_match.group(1).strip() or None
                continue
            conditions_parts.append(cleaned)
        elif cleaned not in desc_parts:
            desc_parts.append(cleaned)

    cta_label = "View offer"
    cta_url = WHIZITA_CALENDAR_URL
    anchor_matches = _A_TAG_RE.findall(dialog_html)
    chosen_anchor: tuple[str, str] | None = None
    for attrs, inner in anchor_matches:
        if "whizita-advent-home__cta" in attrs.lower():
            chosen_anchor = (attrs, inner)
            break
    if chosen_anchor is None:
        for attrs, inner in anchor_matches:
            if _HREF_ATTR_RE.search(attrs):
                chosen_anchor = (attrs, inner)
                break

    if chosen_anchor is not None:
        attrs, inner = chosen_anchor
        label_clean = _html_to_clean_text(inner)
        if label_clean:
            cta_label = label_clean
        href_match = _HREF_ATTR_RE.search(attrs)
        if href_match:
            raw_href = next((g for g in href_match.groups() if g is not None), "").strip()
            if raw_href:
                cta_url = urljoin(base_url.rstrip("/") + "/", html.unescape(raw_href))

    return WhizitaAdventOffer(
        day=day,
        offer_date=offer_date,
        title=title,
        description="\n\n".join(desc_parts),
        cta_label=cta_label,
        url=cta_url,
        code=code,
        conditions="\n".join(conditions_parts),
    )


def parse_advent_doors(
    page_html: str,
    base_url: str = ADVENT_BASE_URL,
) -> tuple[int, list[AdventDoor]]:
    """Extract and decode the 24 doors array (`var D`) from the Home of Malts page."""
    year_match = _YEAR_RE.search(page_html)
    calendar_year = int(year_match.group(1)) if year_match else 2026

    doors_match = _DOORS_RE.search(page_html)
    if not doors_match:
        raise ValueError("Could not locate `var D = [...]` advent data in HTML.")

    try:
        encoded_items = json.loads(doors_match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Failed to parse `var D` JSON array: {exc}") from exc

    if not isinstance(encoded_items, list) or not encoded_items:
        raise ValueError("Advent data array `var D` is empty.")

    doors: list[AdventDoor] = []
    for day_num, encoded in enumerate(encoded_items, start=1):
        if not isinstance(encoded, str) or not encoded:
            continue
        try:
            decoded_bytes = base64.b64decode(encoded[::-1])
            raw = json.loads(decoded_bytes.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Failed to decode advent door {day_num}: {exc}") from exc

        if not isinstance(raw, dict):
            continue

        lang_data = raw.get("en") or raw.get("de") or {}
        if not isinstance(lang_data, dict):
            lang_data = {}

        rel_url = str(lang_data.get("url") or raw.get("url") or "/en/24-doors/")
        full_url = urljoin(base_url.rstrip("/") + "/", rel_url.lstrip("/"))
        raw_code = raw.get("code")
        code = str(raw_code).strip() if raw_code else None

        doors.append(
            AdventDoor(
                day=day_num,
                year=calendar_year,
                kind=str(raw.get("k") or "deal").strip(),
                title=_html_to_clean_text(str(lang_data.get("t") or f"Door {day_num}")),
                offer=_html_to_clean_text(str(lang_data.get("o") or "")),
                short_label=_html_to_clean_text(str(lang_data.get("s") or "")),
                description=_html_to_clean_text(str(lang_data.get("x") or "")),
                cta_label=_html_to_clean_text(str(lang_data.get("c") or "View offer")),
                url=full_url,
                code=code,
                conditions=_html_to_clean_text(str(lang_data.get("n") or "")),
                valid_from=int(raw.get("from") or day_num),
                valid_until=int(raw.get("until") or day_num),
            )
        )

    if not doors:
        raise ValueError("Decoded zero advent doors from `var D`.")

    return calendar_year, doors


def select_active_doors(
    doors: Sequence[AdventDoor],
    target_date: date,
    calendar_year: int = 2026,
) -> tuple[AdventDoor | None, list[AdventDoor]]:
    """Select today's door (if Dec 1-24) and any earlier multi-day doors still valid today."""
    if target_date.year != calendar_year or target_date.month != 12:
        return None, []

    day = target_date.day
    today_door: AdventDoor | None = None
    if 1 <= day <= 24:
        for d in doors:
            if d.day == day:
                today_door = d
                break

    still_valid = [
        d
        for d in doors
        if d.day < day and d.kind != "info" and d.valid_from <= day <= d.valid_until
    ]
    return today_door, still_valid


def _format_display_date(target_date: date) -> str:
    return f"{target_date:%a}, {target_date.day} {target_date:%b %Y}"


def format_advent_telegram_message(
    target_date: date,
    today_door: AdventDoor | None,
    still_valid_doors: Sequence[AdventDoor],
    calendar_url: str = ADVENT_URL,
) -> str | None:
    """Format the daily promotion into a Telegram HTML message."""
    if today_door is None and not still_valid_doors:
        return None

    formatted_date = html.escape(_format_display_date(target_date))
    safe_calendar_url = html.escape(calendar_url, quote=True)
    lines: list[str] = []

    if today_door is not None:
        kind_label = html.escape(KIND_LABELS.get(today_door.kind, today_door.title))
        lines.append(
            f"🎄 <b>Home of Malts — Advent Door {today_door.day} ({formatted_date})</b>"
        )
        lines.append("")
        lines.append(f"🏷️ <b>{kind_label}:</b> {html.escape(today_door.offer)}")
        if today_door.description:
            lines.append("")
            lines.append(html.escape(today_door.description))
        if today_door.code:
            lines.append("")
            lines.append(
                f"🎟️ <b>Promo Code:</b> <code>{html.escape(today_door.code)}</code>"
            )
        lines.append("")
        lines.append(
            f'🔗 <a href="{html.escape(today_door.url, quote=True)}">'
            f"{html.escape(today_door.cta_label)}</a> · "
            f'<a href="{safe_calendar_url}">All 24 Doors</a>'
        )
        if today_door.conditions:
            lines.append("")
            lines.append(f"<i>{html.escape(today_door.conditions)}</i>")
        if today_door.kind == "ship":
            lines.append("")
            lines.append(
                "⚠️ <i>Note: Free shipping offers on Home of Malts apply to deliveries "
                "within Germany only.</i>"
            )

        if still_valid_doors:
            lines.append("")
            lines.append("📌 <b>Also still valid today:</b>")
            for extra in still_valid_doors:
                code_part = (
                    f" — Code <code>{html.escape(extra.code)}</code>"
                    if extra.code
                    else ""
                )
                lines.append(
                    f"• Door {extra.day}: {html.escape(extra.offer)}{code_part} "
                    f"(valid until {extra.valid_until} Dec) — "
                    f'<a href="{html.escape(extra.url, quote=True)}">View</a>'
                )
    else:
        lines.append(
            f"🎄 <b>Home of Malts — Advent Offers Still Active ({formatted_date})</b>"
        )
        for extra in still_valid_doors:
            lines.append("")
            lines.append(
                f"🏷️ <b>Door {extra.day} ({html.escape(extra.title)}):</b> "
                f"{html.escape(extra.offer)}"
            )
            if extra.description:
                lines.append(html.escape(extra.description))
            if extra.code:
                lines.append(
                    f"🎟️ <b>Promo Code:</b> <code>{html.escape(extra.code)}</code>"
                )
            lines.append(
                f'🔗 <a href="{html.escape(extra.url, quote=True)}">'
                f"{html.escape(extra.cta_label)}</a> · "
                f'<a href="{safe_calendar_url}">All 24 Doors</a>'
            )
            if extra.conditions:
                lines.append(f"<i>{html.escape(extra.conditions)}</i>")
        lines.append("")
        lines.append(
            "<i>Daily Advent updates stop automatically on January 1, 2027.</i>"
        )

    return "\n".join(lines)


def _format_hom_section(
    hom_today_door: AdventDoor | None,
    hom_still_valid: Sequence[AdventDoor],
    *,
    safe_calendar_url: str,
) -> list[str]:
    lines: list[str] = []
    if hom_today_door is not None:
        kind_label = html.escape(KIND_LABELS.get(hom_today_door.kind, hom_today_door.title))
        lines.append(f"🥃 <b>Home of Malts — Door {hom_today_door.day}</b>")
        lines.append("")
        lines.append(f"🏷️ <b>{kind_label}:</b> {html.escape(hom_today_door.offer)}")
        if hom_today_door.description:
            lines.append("")
            lines.append(html.escape(hom_today_door.description))
        if hom_today_door.code:
            lines.append("")
            lines.append(
                f"🎟️ <b>Promo Code:</b> <code>{html.escape(hom_today_door.code)}</code>"
            )
        lines.append("")
        lines.append(
            f'🔗 <a href="{html.escape(hom_today_door.url, quote=True)}">'
            f"{html.escape(hom_today_door.cta_label)}</a> · "
            f'<a href="{safe_calendar_url}">All 24 Doors</a>'
        )
        if hom_today_door.conditions:
            lines.append("")
            lines.append(f"<i>{html.escape(hom_today_door.conditions)}</i>")
        if hom_today_door.kind == "ship":
            lines.append("")
            lines.append(
                "⚠️ <i>Note: Free shipping offers on Home of Malts apply to deliveries "
                "within Germany only.</i>"
            )
        if hom_still_valid:
            lines.append("")
            lines.append("📌 <b>Also still valid today:</b>")
            for extra in hom_still_valid:
                code_part = (
                    f" — Code <code>{html.escape(extra.code)}</code>"
                    if extra.code
                    else ""
                )
                lines.append(
                    f"• Door {extra.day}: {html.escape(extra.offer)}{code_part} "
                    f"(valid until {extra.valid_until} Dec) — "
                    f'<a href="{html.escape(extra.url, quote=True)}">View</a>'
                )
    elif hom_still_valid:
        lines.append("🥃 <b>Home of Malts — Still Active</b>")
        for extra in hom_still_valid:
            lines.append("")
            lines.append(
                f"🏷️ <b>Door {extra.day} ({html.escape(extra.title)}):</b> "
                f"{html.escape(extra.offer)}"
            )
            if extra.description:
                lines.append(html.escape(extra.description))
            if extra.code:
                lines.append(
                    f"🎟️ <b>Promo Code:</b> <code>{html.escape(extra.code)}</code>"
                )
            lines.append(
                f'🔗 <a href="{html.escape(extra.url, quote=True)}">'
                f"{html.escape(extra.cta_label)}</a> · "
                f'<a href="{safe_calendar_url}">All 24 Doors</a>'
            )
            if extra.conditions:
                lines.append(f"<i>{html.escape(extra.conditions)}</i>")
    return lines


def _format_whizita_section(
    offer: WhizitaAdventOffer,
    *,
    safe_calendar_url: str,
) -> list[str]:
    heading = (
        f"🎁 <b>WHIZITA — Door {offer.day}</b>"
        if offer.day > 0
        else "🎁 <b>WHIZITA Advent</b>"
    )
    lines: list[str] = [heading, "", f"🏷️ <b>{html.escape(offer.title)}</b>"]
    if offer.description:
        lines.append("")
        lines.append(html.escape(offer.description))
    if offer.code:
        lines.append("")
        lines.append(f"🎟️ <b>Promo Code:</b> <code>{html.escape(offer.code)}</code>")
    lines.append("")
    safe_offer_url = html.escape(offer.url, quote=True)
    if (
        safe_offer_url.rstrip("/") == safe_calendar_url.rstrip("/")
        or offer.url.rstrip("/") == WHIZITA_CALENDAR_URL.rstrip("/")
    ):
        lines.append(f'🔗 <a href="{safe_calendar_url}">WHIZITA Advent Calendar</a>')
    else:
        lines.append(
            f'🔗 <a href="{safe_offer_url}">'
            f"{html.escape(offer.cta_label)}</a> · "
            f'<a href="{safe_calendar_url}">WHIZITA Advent Calendar</a>'
        )
    if offer.conditions:
        lines.append("")
        lines.append(f"<i>{html.escape(offer.conditions)}</i>")
    return lines


def format_combined_advent_telegram_message(
    target_date: date,
    *,
    hom_today_door: AdventDoor | None = None,
    hom_still_valid: Sequence[AdventDoor] = (),
    whizita_offer: WhizitaAdventOffer | None = None,
    hom_calendar_url: str = ADVENT_URL,
    whizita_calendar_url: str = WHIZITA_CALENDAR_URL,
    warnings: Sequence[str] = (),
) -> str | None:
    """Format daily Home of Malts and/or WHIZITA Advent offers into one Telegram HTML message."""
    if hom_today_door is None and not hom_still_valid and whizita_offer is None:
        return None

    if whizita_offer is None and not warnings:
        return format_advent_telegram_message(
            target_date,
            hom_today_door,
            hom_still_valid,
            calendar_url=hom_calendar_url,
        )

    formatted_date = html.escape(_format_display_date(target_date))
    safe_hom_url = html.escape(hom_calendar_url, quote=True)
    safe_whizita_url = html.escape(whizita_calendar_url, quote=True)

    door_num = (
        hom_today_door.day
        if hom_today_door is not None
        else (whizita_offer.day if whizita_offer is not None else 0)
    )
    if door_num > 0:
        header = (
            f"🎄 <b>Daily Whisky Advent Promotions — Door {door_num} ({formatted_date})</b>"
        )
    else:
        header = f"🎄 <b>Daily Whisky Advent Promotions ({formatted_date})</b>"

    lines: list[str] = [header]

    if hom_today_door is not None or hom_still_valid:
        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.extend(
            _format_hom_section(
                hom_today_door,
                hom_still_valid,
                safe_calendar_url=safe_hom_url,
            )
        )

    if whizita_offer is not None:
        lines.append("")
        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.extend(
            _format_whizita_section(
                whizita_offer,
                safe_calendar_url=safe_whizita_url,
            )
        )

    for warning in warnings:
        lines.append("")
        lines.append(f"⚠️ <i>{html.escape(warning)}</i>")

    return "\n".join(lines)


def load_last_sent_date(state_file: Path) -> str | None:
    """Return the ISO YYYY-MM-DD date stored in `state_file`, or None if unavailable."""
    if not state_file.exists():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return str(data.get("last_sent_date") or "").strip() or None
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read Advent state file %s: %s", state_file, exc)
        return None


def save_last_sent_date(
    state_file: Path,
    sent_date: date,
    door_day: int | None = None,
    stores: Sequence[str] | None = None,
) -> None:
    """Persist the most recently sent Advent promotion date to `state_file`."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "last_sent_date": sent_date.isoformat(),
        "door_day": door_day,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if stores is not None:
        payload["stores"] = list(stores)
    state_file.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )


def write_step_summary(
    message_html: str | None,
    target_date: date,
    expired: bool = False,
    skipped_duplicate: bool = False,
    before_window: bool = False,
) -> None:
    """Write a short Markdown status block to GITHUB_STEP_SUMMARY when running in Actions."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    if expired:
        md = (
            "### 🎄 Daily Whisky Advent Promotions — Ended\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            f"- **Status:** Promotion ended on `{ADVENT_STOP_DATE.isoformat()}`; "
            "skipped fetch and Telegram notification.\n"
        )
    elif before_window:
        md = (
            "### 🎄 Daily Whisky Advent Promotions — Before Morning Window\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            "- **Status:** Current IST time is before the morning send window; "
            "skipped without fetching or sending.\n"
        )
    elif skipped_duplicate:
        md = (
            "### 🎄 Daily Whisky Advent Promotions — Already Sent Today\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            "- **Status:** Today's promotion was already sent by an earlier run; "
            "backup slot exited cleanly without sending a duplicate.\n"
        )
    elif message_html is None:
        md = (
            "### 🎄 Daily Whisky Advent Promotions — No Active Offer\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            "- No active door or extended offer for this date.\n"
        )
    else:
        plain_preview = _strip_html_tags(message_html)
        md = (
            "### 🎄 Daily Whisky Advent Promotions\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n\n"
            "```text\n"
            f"{plain_preview}\n"
            "```\n"
        )

    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    except OSError as exc:
        logger.warning("Could not write GITHUB_STEP_SUMMARY: %s", exc)


def run_advent_check(
    *,
    target_date: date | None = None,
    url: str = ADVENT_URL,
    whizita_url: str | None = WHIZITA_ADVENT_URL,
    dry_run: bool = False,
    state_file: Path | None = None,
    force_send: bool = False,
    not_before_ist: tuple[int, int] | None = None,
    silent_before_ist: tuple[int, int] | None = None,
    current_time_ist: datetime | None = None,
    fetch: Fetcher = default_http_fetch,
    send_fn: Callable[..., int] | None = None,
) -> int:
    """Check Home of Malts & Whizita Advent promotions for `target_date` and notify Telegram."""
    resolved_date = target_date or today_berlin()

    if is_expired(resolved_date):
        logger.info(
            "Home of Malts Advent promotion expired on %s (stop date %s); "
            "skipping fetch and notification.",
            resolved_date.isoformat(),
            ADVENT_STOP_DATE.isoformat(),
        )
        write_step_summary(None, resolved_date, expired=True)
        return 0

    if not_before_ist is not None and not force_send and not dry_run and target_date is None:
        now_ist = current_time_ist or now_israel()
        if (now_ist.hour, now_ist.minute) < not_before_ist:
            logger.info(
                "Current IST time %02d:%02d is before earliest send window %02d:%02d; "
                "skipping until morning window.",
                now_ist.hour,
                now_ist.minute,
                not_before_ist[0],
                not_before_ist[1],
            )
            write_step_summary(None, resolved_date, before_window=True)
            return 0

    if state_file is not None and not force_send and not dry_run:
        if load_last_sent_date(state_file) == resolved_date.isoformat():
            logger.info(
                "Advent promotion for %s already sent (state: %s); "
                "skipping duplicate.",
                resolved_date.isoformat(),
                state_file,
            )
            write_step_summary(None, resolved_date, skipped_duplicate=True)
            return 0

    hom_today_door: AdventDoor | None = None
    hom_still_valid: list[AdventDoor] = []
    whizita_offer: WhizitaAdventOffer | None = None
    warnings: list[str] = []

    enabled_stores = 1
    failed_stores = 0

    status, page_html = fetch(url)
    if status != 200 or not page_html:
        logger.error("Failed to fetch Home of Malts %s (HTTP status %s).", url, status)
        warnings.append(f"Home of Malts check failed (HTTP status {status}).")
        failed_stores += 1
    else:
        try:
            calendar_year, doors = parse_advent_doors(page_html)
            hom_today_door, hom_still_valid = select_active_doors(
                doors, resolved_date, calendar_year=calendar_year
            )
        except ValueError as exc:
            logger.error("Could not parse Home of Malts Advent data: %s", exc)
            warnings.append("Home of Malts Advent data could not be parsed.")
            failed_stores += 1

    whizita_enabled = bool(
        whizita_url and resolved_date.month == 12 and 1 <= resolved_date.day <= 24
    )
    if whizita_enabled and whizita_url is not None:
        enabled_stores += 1
        w_status, w_html = fetch(whizita_url)
        if w_status == 204 or (w_status == 200 and not w_html.strip()):
            logger.info("Whizita returned no active Advent offer (status %s).", w_status)
        elif w_status == 200 and w_html:
            parsed_whizita = parse_whizita_advent_fragment(w_html)
            if parsed_whizita is None:
                logger.info("No active WHIZITA Advent dialog found in %s.", whizita_url)
            elif parsed_whizita.offer_date is not None and parsed_whizita.offer_date != resolved_date:
                logger.info(
                    "Whizita returned offer for %s (requested %s); skipping mismatched date.",
                    parsed_whizita.offer_date.isoformat(),
                    resolved_date.isoformat(),
                )
            else:
                whizita_offer = parsed_whizita
        else:
            logger.warning("Failed to fetch WHIZITA %s (HTTP status %s).", whizita_url, w_status)
            warnings.append(f"WHIZITA check failed (HTTP status {w_status}).")
            failed_stores += 1

    if failed_stores >= enabled_stores:
        logger.error("All enabled Advent store checks failed (%d/%d).", failed_stores, enabled_stores)
        return 1

    message = format_combined_advent_telegram_message(
        resolved_date,
        hom_today_door=hom_today_door,
        hom_still_valid=hom_still_valid,
        whizita_offer=whizita_offer,
        hom_calendar_url=url,
        whizita_calendar_url=WHIZITA_CALENDAR_URL,
        warnings=warnings,
    )

    if message is None:
        logger.info(
            "No active Advent promotion for %s; nothing to send.",
            resolved_date.isoformat(),
        )
        write_step_summary(None, resolved_date, expired=False)
        return 0

    write_step_summary(message, resolved_date, expired=False)

    if dry_run:
        logger.info("DRY RUN — Daily Advent Telegram preview:")
        print(message)
        return 0

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not tg_token or not tg_chat_id:
        logger.error(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set in environment / GitHub Secrets!"
        )
        print(
            "::error::Telegram secrets missing! Go to Settings -> Secrets and variables -> Actions "
            "and add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
        )
        return 1

    silent = False
    if silent_before_ist is not None and not force_send and target_date is None:
        now_ist = current_time_ist or now_israel()
        silent = (now_ist.hour, now_ist.minute) < silent_before_ist

    if send_fn is None:
        sent = send_telegram_messages(
            tg_token,
            tg_chat_id,
            [message],
            disable_notification=silent,
        )
    elif "disable_notification" in inspect.signature(send_fn).parameters:
        sent = send_fn(tg_token, tg_chat_id, [message], disable_notification=silent)
    else:
        sent = send_fn(tg_token, tg_chat_id, [message])

    logger.info(
        "Sent %d Telegram advent promotion message(s) to chat %s%s",
        sent,
        tg_chat_id,
        " (silent)" if silent else "",
    )

    if sent > 0 and state_file is not None:
        included_stores: list[str] = []
        if hom_today_door is not None or hom_still_valid:
            included_stores.append("homeofmalts")
        if whizita_offer is not None:
            included_stores.append("whizita")
        save_last_sent_date(
            state_file,
            resolved_date,
            door_day=resolved_date.day if resolved_date.day <= 24 else None,
            stores=included_stores,
        )
        logger.info(
            "Updated Advent state file %s (last_sent_date=%s)",
            state_file,
            resolved_date.isoformat(),
        )

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Daily Home of Malts & Whizita Advent Promotion Telegram notifier."
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional ISO date override (YYYY-MM-DD). Defaults to ADVENT_DATE_OVERRIDE or today in Europe/Berlin.",
    )
    parser.add_argument(
        "--url",
        default=ADVENT_URL,
        help=f"Home of Malts Advent calendar URL (default: {ADVENT_URL}).",
    )
    parser.add_argument(
        "--whizita-url",
        default=WHIZITA_ADVENT_URL,
        help="Whizita Advent fragment URL (pass empty string to disable).",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Optional JSON file tracking the last sent date to prevent duplicate daily alerts.",
    )
    parser.add_argument(
        "--not-before-ist",
        default=None,
        help="Optional earliest Israel time (HH:MM, e.g. 05:30) before which scheduled sends are skipped.",
    )
    parser.add_argument(
        "--silent-before-ist",
        default=None,
        help="Optional Israel time (HH:MM, e.g. 06:00) before which Telegram notifications are sent silently.",
    )
    parser.add_argument(
        "--force-send",
        action="store_true",
        help="Send promotion even if state file indicates today was already sent.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and print the Telegram HTML message without sending.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    raw_date = (
        args.date
        if args.date is not None
        else os.environ.get("ADVENT_DATE_OVERRIDE", "").strip()
    )
    parsed_date: date | None = None
    if raw_date:
        try:
            parsed_date = date.fromisoformat(raw_date.strip())
        except ValueError as exc:
            logger.error("Invalid --date / ADVENT_DATE_OVERRIDE '%s' (expected YYYY-MM-DD): %s", raw_date, exc)
            return 2

    parsed_not_before: tuple[int, int] | None = None
    if args.not_before_ist:
        try:
            parsed_not_before = parse_hhmm(args.not_before_ist)
        except ValueError as exc:
            logger.error("Invalid --not-before-ist '%s': %s", args.not_before_ist, exc)
            return 2

    parsed_silent_before: tuple[int, int] | None = None
    if args.silent_before_ist:
        try:
            parsed_silent_before = parse_hhmm(args.silent_before_ist)
        except ValueError as exc:
            logger.error("Invalid --silent-before-ist '%s': %s", args.silent_before_ist, exc)
            return 2

    return run_advent_check(
        target_date=parsed_date,
        url=args.url,
        whizita_url=args.whizita_url.strip() or None,
        dry_run=args.dry_run,
        state_file=Path(args.state_file) if args.state_file else None,
        force_send=args.force_send,
        not_before_ist=parsed_not_before,
        silent_before_ist=parsed_silent_before,
    )


if __name__ == "__main__":
    raise SystemExit(main())
