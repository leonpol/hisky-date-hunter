"""Daily Home of Malts 24-Doors Advent Promotion Telegram checker."""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import html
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


def today_israel() -> date:
    """Return today's calendar date in Asia/Jerusalem (IST/IDT)."""
    try:
        return datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    except ZoneInfoNotFoundError:
        return datetime.now(timezone(timedelta(hours=2))).date()


def is_expired(target_date: date, stop_date: date = ADVENT_STOP_DATE) -> bool:
    """Return True once the promotion has reached or passed its stop date."""
    return target_date >= stop_date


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
) -> None:
    """Persist the most recently sent Advent promotion date to `state_file`."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_sent_date": sent_date.isoformat(),
        "door_day": door_day,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    state_file.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )


def write_step_summary(
    message_html: str | None,
    target_date: date,
    expired: bool = False,
    skipped_duplicate: bool = False,
) -> None:
    """Write a short Markdown status block to GITHUB_STEP_SUMMARY when running in Actions."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return

    if expired:
        md = (
            "### 🎄 Home of Malts Daily Advent Promotion — Ended\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            f"- **Status:** Promotion ended on `{ADVENT_STOP_DATE.isoformat()}`; "
            "skipped fetch and Telegram notification.\n"
        )
    elif skipped_duplicate:
        md = (
            "### 🎄 Home of Malts Daily Advent Promotion — Already Sent Today\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            "- **Status:** Today's promotion was already sent by an earlier run; "
            "backup slot exited cleanly without sending a duplicate.\n"
        )
    elif message_html is None:
        md = (
            "### 🎄 Home of Malts Daily Advent Promotion — No Active Offer\n\n"
            f"- **Date checked:** `{target_date.isoformat()}`\n"
            "- No active door or extended offer for this date.\n"
        )
    else:
        plain_preview = _strip_html_tags(message_html)
        md = (
            "### 🎄 Home of Malts Daily Advent Promotion\n\n"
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
    dry_run: bool = False,
    state_file: Path | None = None,
    force_send: bool = False,
    fetch: Fetcher = default_http_fetch,
    send_fn: Callable[[str, str, Sequence[str]], int] | None = None,
) -> int:
    """Check the Home of Malts Advent promotion for `target_date` and notify Telegram."""
    resolved_date = target_date or today_israel()

    if is_expired(resolved_date):
        logger.info(
            "Home of Malts Advent promotion expired on %s (stop date %s); "
            "skipping fetch and notification.",
            resolved_date.isoformat(),
            ADVENT_STOP_DATE.isoformat(),
        )
        write_step_summary(None, resolved_date, expired=True)
        return 0

    if state_file is not None and not force_send and not dry_run:
        if load_last_sent_date(state_file) == resolved_date.isoformat():
            logger.info(
                "Home of Malts Advent promotion for %s already sent (state: %s); "
                "skipping duplicate.",
                resolved_date.isoformat(),
                state_file,
            )
            write_step_summary(None, resolved_date, skipped_duplicate=True)
            return 0

    status, page_html = fetch(url)
    if status != 200 or not page_html:
        logger.error("Failed to fetch %s (HTTP status %s).", url, status)
        return 1

    try:
        calendar_year, doors = parse_advent_doors(page_html)
    except ValueError as exc:
        logger.error("Could not parse Home of Malts Advent data: %s", exc)
        return 1

    today_door, still_valid = select_active_doors(
        doors, resolved_date, calendar_year=calendar_year
    )
    message = format_advent_telegram_message(
        resolved_date, today_door, still_valid, calendar_url=url
    )

    if message is None:
        logger.info(
            "No active Home of Malts Advent promotion for %s; nothing to send.",
            resolved_date.isoformat(),
        )
        write_step_summary(None, resolved_date, expired=False)
        return 0

    write_step_summary(message, resolved_date, expired=False)

    if dry_run:
        logger.info("DRY RUN — Home of Malts Advent Telegram preview:")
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

    sender = send_fn or send_telegram_messages
    sent = sender(tg_token, tg_chat_id, [message])
    logger.info("Sent %d Telegram advent promotion message(s) to chat %s", sent, tg_chat_id)

    if sent > 0 and state_file is not None:
        save_last_sent_date(
            state_file,
            resolved_date,
            door_day=today_door.day if today_door else None,
        )
        logger.info(
            "Updated Advent state file %s (last_sent_date=%s)",
            state_file,
            resolved_date.isoformat(),
        )

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Daily Home of Malts 24-Doors Advent Promotion Telegram notifier."
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Optional ISO date override (YYYY-MM-DD). Defaults to ADVENT_DATE_OVERRIDE or today in Asia/Jerusalem.",
    )
    parser.add_argument(
        "--url",
        default=ADVENT_URL,
        help=f"Advent calendar URL (default: {ADVENT_URL}).",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Optional JSON file tracking the last sent date to prevent duplicate daily alerts.",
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

    return run_advent_check(
        target_date=parsed_date,
        url=args.url,
        dry_run=args.dry_run,
        state_file=Path(args.state_file) if args.state_file else None,
        force_send=args.force_send,
    )


if __name__ == "__main__":
    raise SystemExit(main())
