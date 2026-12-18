"""Unit tests for the Home of Malts Daily Advent Promotion checker."""

from __future__ import annotations

import base64
from datetime import date, datetime
import json
import os
from pathlib import Path
import tempfile
from typing import Sequence
import unittest
from unittest.mock import patch

from src.advent_checker import (
    ADVENT_URL,
    WHIZITA_ADVENT_URL,
    AdventDoor,
    WhizitaAdventOffer,
    format_advent_telegram_message,
    format_combined_advent_telegram_message,
    is_expired,
    main,
    parse_advent_doors,
    parse_hhmm,
    parse_whizita_advent_fragment,
    run_advent_check,
    select_active_doors,
)


def _encode_door(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")[::-1]


def _sample_whizita_fragment(
    day: int = 16,
    *,
    year: int = 2026,
    title: str = "Free sample: Glendronach 2014/2026 #3635 (57.6% ABV)",
    description: str = "On 16 December, the first 15 orders over €150 receive a free sample.",
    cta_href: str = "/en/checkout/cart",
    cta_label: str = "View cart",
    code: str | None = None,
    has_image: bool = False,
) -> str:
    code_html = f"<p>Use code: <code>{code}</code></p>" if code else ""
    img_html = '<img src="/media/test.png" alt="Offer">' if has_image else ""
    offer_cls = "whizita-advent-home__offer has-image" if has_image else "whizita-advent-home__offer"
    return f"""
    <details id="whizita-adventskalender" class="whizita-advent-home" data-whizita-advent-home>
      <div class="whizita-advent-home__content">
        <div class="whizita-advent-home__grid">
          <button type="button" class="whizita-advent-home__door is-current" data-home-advent-door>{day}<span>✦</span></button>
        </div>
        <dialog id="whizita-advent-home-dialog" class="whizita-advent-home__dialog" data-home-advent-dialog>
          <p class="whizita-advent-home__note">TODAY’S SURPRISE · {day:02d}.12.{year}</p>
          <div class="{offer_cls}">
            {img_html}
            <div>
              <h2 id="whizita-advent-home-title">{title}</h2>
              <p id="whizita-advent-home-description">{description}</p>
              {code_html}
              <a class="whizita-advent-home__cta" href="{cta_href}">{cta_label}</a>
            </div>
          </div>
          <p class="whizita-advent-home__note">While stocks last. Prices and availability are shown in the shop.</p>
        </dialog>
      </div>
    </details>
    """


def _sample_doors_payloads() -> list[dict[str, object]]:
    doors: list[dict[str, object]] = []
    for day in range(1, 25):
        if day == 4:
            doors.append(
                {
                    "k": "ship",
                    "code": "TUER04",
                    "en": {
                        "t": "Shipping",
                        "o": "Free delivery within Germany from €50",
                        "s": "Free shipping",
                        "x": "Save shipping within Germany today.",
                        "c": "Shop now",
                        "url": "/en/",
                        "n": "Valid today only.",
                    },
                }
            )
        elif day == 9:
            doors.append(
                {
                    "k": "info",
                    "en": {
                        "t": "Tasting tip",
                        "o": "How to taste whisky",
                        "s": "Tasting tip",
                        "x": (
                            "<p>Three steps that make every dram better:</p>"
                            "<ol><li><b>Look:</b> swirl the glass gently.</li>"
                            "<li><b>Nose:</b> first from a distance.</li>"
                            "<li><b>Taste:</b> take a small sip &amp; enjoy.</li></ol>"
                        ),
                        "c": "Read the full article",
                        "url": "/en/24-doors/how-to-taste-whisky/",
                    },
                }
            )
        elif day == 10:
            doors.append(
                {
                    "k": "deal",
                    "code": "TUER10",
                    "en": {
                        "t": "Deal of the day",
                        "o": "Today only: 20% off Edradour 10 & <Limited>",
                        "s": "−20% Edradour",
                        "x": "Anniversary bottling celebrating 200 years.",
                        "c": "See the Edradour",
                        "url": "/en/24703/edradour-10-year-old-200-years-edition",
                        "n": "Valid today only, 0:00–23:59 German time.",
                    },
                }
            )
        elif day == 12:
            doors.append(
                {
                    "k": "deal",
                    "code": "TUER12",
                    "until": 13,
                    "en": {
                        "t": "Weekend deal",
                        "o": "20% off Kilchoman Sanaig Cask Strength all weekend",
                        "s": "−20% Kilchoman",
                        "x": "Islay peat at cask strength on Saturday and Sunday.",
                        "c": "See the Kilchoman",
                        "url": "/en/29702/kilchoman-sanaig-cask-strength-2026",
                        "n": "Valid Saturday and Sunday, 12 and 13 December.",
                    },
                }
            )
        elif day == 22:
            doors.append(
                {
                    "k": "deal",
                    "code": "SELBST26",
                    "until": 31,
                    "en": {
                        "t": "Treat yourself",
                        "o": "10% off Planteray Barbados XO, valid until 31 Dec",
                        "s": "−10% Planteray",
                        "x": "Valid until New Year's Eve.",
                        "c": "See the Planteray XO",
                        "url": "/en/24720/planteray-barbados-xo",
                        "n": "Valid 22 to 31 December.",
                    },
                }
            )
        else:
            doors.append(
                {
                    "k": "cat",
                    "code": f"TUER{day:02d}",
                    "en": {
                        "t": f"Range discount {day}",
                        "o": f"10% off range #{day}",
                        "s": f"−10% #{day}",
                        "x": f"Special offer for door {day}.",
                        "c": "Shop now",
                        "url": f"/en/door-{day}/",
                    },
                }
            )
    return doors


def _sample_page_html(year: int = 2026) -> str:
    encoded = [_encode_door(p) for p in _sample_doors_payloads()]
    return (
        "<html><body><script>"
        f"var YEAR = {year};\n"
        f"var D = {json.dumps(encoded)};\n"
        "</script></body></html>"
    )


class TestAdventChecker(unittest.TestCase):
    def test_parse_advent_doors_decodes_reversed_base64_and_resolves_urls(self) -> None:
        html_doc = _sample_page_html(2026)
        year, doors = parse_advent_doors(html_doc)
        self.assertEqual(year, 2026)
        self.assertEqual(len(doors), 24)

        door10 = doors[9]
        self.assertEqual(door10.day, 10)
        self.assertEqual(door10.kind, "deal")
        self.assertEqual(door10.code, "TUER10")
        self.assertEqual(
            door10.url,
            "https://www.homeofmalts.com/en/24703/edradour-10-year-old-200-years-edition",
        )
        self.assertEqual(door10.valid_from, 10)
        self.assertEqual(door10.valid_until, 10)

        door12 = doors[11]
        self.assertEqual(door12.valid_from, 12)
        self.assertEqual(door12.valid_until, 13)

        with self.assertRaises(ValueError):
            parse_advent_doors("<html><body>No script data here</body></html>")

    def test_select_active_doors_regular_day_and_multiday_overlap(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))

        # Dec 10: Door 10 only
        t10, extra10 = select_active_doors(doors, date(2026, 12, 10), calendar_year=2026)
        self.assertIsNotNone(t10)
        assert t10 is not None
        self.assertEqual(t10.day, 10)
        self.assertEqual(extra10, [])

        # Dec 13: Door 13 + still-valid Door 12 (until=13)
        t13, extra13 = select_active_doors(doors, date(2026, 12, 13), calendar_year=2026)
        self.assertIsNotNone(t13)
        assert t13 is not None
        self.assertEqual(t13.day, 13)
        self.assertEqual([d.day for d in extra13], [12])

        # Dec 26: No daily door, but Door 22 still valid through Dec 31
        t26, extra26 = select_active_doors(doors, date(2026, 12, 26), calendar_year=2026)
        self.assertIsNone(t26)
        self.assertEqual([d.day for d in extra26], [22])

        # Nov 30: Nothing active
        t_nov, extra_nov = select_active_doors(doors, date(2026, 11, 30), calendar_year=2026)
        self.assertIsNone(t_nov)
        self.assertEqual(extra_nov, [])

    def test_format_message_deal_and_html_escaping(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))
        msg10 = format_advent_telegram_message(date(2026, 12, 10), doors[9], [])
        self.assertIsNotNone(msg10)
        assert msg10 is not None
        self.assertIn("Advent Door 10 (Thu, 10 Dec 2026)", msg10)
        self.assertIn("<code>TUER10</code>", msg10)
        self.assertIn("Edradour 10 &amp; &lt;Limited&gt;", msg10)
        self.assertIn("https://www.homeofmalts.com/en/24703/edradour-10-year-old-200-years-edition", msg10)
        self.assertIn(ADVENT_URL, msg10)

        msg13 = format_advent_telegram_message(date(2026, 12, 13), doors[12], [doors[11]])
        self.assertIsNotNone(msg13)
        assert msg13 is not None
        self.assertIn("Also still valid today:", msg13)
        self.assertIn("Door 12:", msg13)
        self.assertIn("<code>TUER12</code>", msg13)

    def test_format_message_info_door_strips_unsupported_html(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))
        msg9 = format_advent_telegram_message(date(2026, 12, 9), doors[8], [])
        self.assertIsNotNone(msg9)
        assert msg9 is not None
        self.assertNotIn("<p>", msg9)
        self.assertNotIn("</p>", msg9)
        self.assertNotIn("<ol>", msg9)
        self.assertNotIn("<li>", msg9)
        self.assertNotIn("Promo Code", msg9)
        self.assertIn("• Look: swirl the glass gently.", msg9)
        self.assertIn("small sip &amp; enjoy.", msg9)

    def test_format_message_ship_door_includes_germany_only_note(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))
        msg4 = format_advent_telegram_message(date(2026, 12, 4), doors[3], [])
        self.assertIsNotNone(msg4)
        assert msg4 is not None
        self.assertIn("apply to deliveries within Germany only", msg4)

    def test_format_message_post_christmas_active_offer(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))
        msg26 = format_advent_telegram_message(date(2026, 12, 26), None, [doors[21]])
        self.assertIsNotNone(msg26)
        assert msg26 is not None
        self.assertIn("Advent Offers Still Active (Sat, 26 Dec 2026)", msg26)
        self.assertIn("<code>SELBST26</code>", msg26)
        self.assertIn("stop automatically on January 1, 2027", msg26)

    def test_expired_date_skips_fetch_and_exits_zero(self) -> None:
        self.assertTrue(is_expired(date(2027, 1, 1)))
        self.assertFalse(is_expired(date(2026, 12, 31)))

        fetch_called = False

        def failing_fetch(url: str) -> tuple[int, str]:
            nonlocal fetch_called
            fetch_called = True
            raise AssertionError(f"Should not fetch {url} when expired")

        with self.assertLogs("advent_checker", level="INFO") as logs:
            rc = run_advent_check(target_date=date(2027, 1, 1), fetch=failing_fetch)

        self.assertEqual(rc, 0)
        self.assertFalse(fetch_called)
        self.assertTrue(any("expired on 2027-01-01" in msg for msg in logs.output))

    def test_live_send_logs_expected_confirmation_and_handles_missing_secrets(self) -> None:
        sample_html = _sample_page_html(2026)

        def mock_fetch(url: str) -> tuple[int, str]:
            return 200, sample_html

        sent_calls: list[tuple[str, str, list[str]]] = []

        def mock_send(token: str, chat_id: str, messages: Sequence[str]) -> int:
            sent_calls.append((token, chat_id, list(messages)))
            return len(messages)

        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
            clear=False,
        ):
            with self.assertLogs("advent_checker", level="INFO") as logs:
                rc = run_advent_check(
                    target_date=date(2026, 12, 10),
                    whizita_url=None,
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )

        self.assertEqual(rc, 0)
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "123:ABC")
        self.assertEqual(sent_calls[0][1], "99999")
        self.assertIn("<code>TUER10</code>", sent_calls[0][2][0])
        self.assertTrue(
            any("Sent 1 Telegram advent promotion message(s)" in msg for msg in logs.output)
        )

        # Missing secrets returns 1
        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""},
            clear=False,
        ):
            rc_missing = run_advent_check(
                target_date=date(2026, 12, 10),
                whizita_url=None,
                fetch=mock_fetch,
                send_fn=mock_send,
            )
        self.assertEqual(rc_missing, 1)

    def test_cli_dry_run_and_invalid_date(self) -> None:
        rc_expired = main(["--date", "2027-01-01", "--dry-run"])
        self.assertEqual(rc_expired, 0)

        rc_invalid = main(["--date", "bad-date"])
        self.assertEqual(rc_invalid, 2)

    def test_state_dedup_prevents_duplicate_and_allows_force_send_and_next_day(self) -> None:
        sample_html = _sample_page_html(2026)
        fetch_calls = 0
        send_calls: list[str] = []

        def mock_fetch(url: str) -> tuple[int, str]:
            nonlocal fetch_calls
            fetch_calls += 1
            return 200, sample_html

        def mock_send(token: str, chat_id: str, messages: Sequence[str]) -> int:
            send_calls.extend(messages)
            return len(messages)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "advent_last_sent.json"
            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
                clear=False,
            ):
                # Run 1 on Dec 11: sends and writes state
                rc1 = run_advent_check(
                    target_date=date(2026, 12, 11),
                    whizita_url=None,
                    state_file=state_path,
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc1, 0)
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(len(send_calls), 1)
                saved1 = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved1["last_sent_date"], "2026-12-11")
                self.assertEqual(saved1["door_day"], 11)
                self.assertEqual(saved1["stores"], ["homeofmalts"])

                # Run 2 on Dec 11: skips without calling fetch or send_fn
                with self.assertLogs("advent_checker", level="INFO") as logs:
                    rc2 = run_advent_check(
                        target_date=date(2026, 12, 11),
                        whizita_url=None,
                        state_file=state_path,
                        fetch=mock_fetch,
                        send_fn=mock_send,
                    )
                self.assertEqual(rc2, 0)
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(len(send_calls), 1)
                self.assertTrue(any("already sent" in msg for msg in logs.output))

                # Run 3 on Dec 11 with force_send=True: sends again
                rc3 = run_advent_check(
                    target_date=date(2026, 12, 11),
                    whizita_url=None,
                    state_file=state_path,
                    force_send=True,
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc3, 0)
                self.assertEqual(fetch_calls, 2)
                self.assertEqual(len(send_calls), 2)

                # Run 4 on Dec 12: sends and updates state
                rc4 = run_advent_check(
                    target_date=date(2026, 12, 12),
                    whizita_url=None,
                    state_file=state_path,
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc4, 0)
                self.assertEqual(fetch_calls, 3)
                self.assertEqual(len(send_calls), 3)
                saved2 = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved2["last_sent_date"], "2026-12-12")
                self.assertEqual(saved2["door_day"], 12)

    def test_dry_run_does_not_skip_or_mutate_state_file(self) -> None:
        sample_html = _sample_page_html(2026)
        fetch_calls = 0

        def mock_fetch(url: str) -> tuple[int, str]:
            nonlocal fetch_calls
            fetch_calls += 1
            return 200, sample_html

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "advent_last_sent.json"
            original = json.dumps({"last_sent_date": "2026-12-11", "door_day": 11})
            state_path.write_text(original, encoding="utf-8")

            rc = run_advent_check(
                target_date=date(2026, 12, 11),
                whizita_url=None,
                dry_run=True,
                state_file=state_path,
                fetch=mock_fetch,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(fetch_calls, 1)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)

    def test_parse_whizita_advent_fragment_extracts_offer_and_handles_inactive(self) -> None:
        html_16 = _sample_whizita_fragment(
            16,
            code="GLEN16",
            has_image=True,
        )
        offer = parse_whizita_advent_fragment(html_16)
        self.assertIsNotNone(offer)
        assert offer is not None
        self.assertEqual(offer.day, 16)
        self.assertEqual(offer.offer_date, date(2026, 12, 16))
        self.assertEqual(offer.title, "Free sample: Glendronach 2014/2026 #3635 (57.6% ABV)")
        self.assertEqual(offer.code, "GLEN16")
        self.assertEqual(offer.cta_label, "View cart")
        self.assertEqual(offer.url, "https://www.whizita.de/en/checkout/cart")
        self.assertEqual(
            offer.conditions,
            "While stocks last. Prices and availability are shown in the shop.",
        )

        # Attribute ordering on <a> should not matter
        reordered = html_16.replace(
            '<a class="whizita-advent-home__cta" href="/en/checkout/cart">View cart</a>',
            '<a href="/en/special/" class="whizita-advent-home__cta" rel="noopener">Open Offer</a>',
        )
        offer_reordered = parse_whizita_advent_fragment(reordered)
        assert offer_reordered is not None
        self.assertEqual(offer_reordered.url, "https://www.whizita.de/en/special/")
        self.assertEqual(offer_reordered.cta_label, "Open Offer")

        # Door 17 style: voucher code inside note paragraph + form CTA (no <a>)
        door17_html = """
        <details id="whizita-adventskalender" class="whizita-advent-home" data-whizita-advent-home>
          <dialog id="whizita-advent-home-dialog" data-home-advent-dialog>
            <p class="whizita-advent-home__note">TODAY’S SURPRISE · 17.12.2026</p>
            <div class="whizita-advent-home__offer">
              <div>
                <h2 id="whizita-advent-home-title">20% off samples</h2>
                <p id="whizita-advent-home-description">17 December only: 20% off samples.</p>
                <p class="whizita-advent-home__note">Voucher code: <strong>Advent2026-17</strong></p>
                <form method="post" action="/en/whizita/advent-public-claim">
                  <button class="whizita-advent-home__cta" type="submit">Explore offer</button>
                </form>
              </div>
            </div>
            <p class="whizita-advent-home__note">While stocks last.</p>
          </dialog>
        </details>
        """
        offer17 = parse_whizita_advent_fragment(door17_html)
        self.assertIsNotNone(offer17)
        assert offer17 is not None
        self.assertEqual(offer17.code, "Advent2026-17")
        self.assertNotIn("Voucher code", offer17.conditions)
        self.assertEqual(offer17.conditions, "While stocks last.")
        msg17 = format_combined_advent_telegram_message(
            date(2026, 12, 17),
            whizita_offer=offer17,
        )
        assert msg17 is not None
        self.assertIn("<code>Advent2026-17</code>", msg17)
        self.assertEqual(msg17.count("WHIZITA Advent Calendar"), 1)
        self.assertNotIn("View offer · WHIZITA Advent Calendar", msg17)

        # Empty or dialog-less HTML returns None
        self.assertIsNone(parse_whizita_advent_fragment(""))
        self.assertIsNone(parse_whizita_advent_fragment("<div>No dialog</div>"))

    def test_format_combined_message_includes_both_stores_and_escapes_html(self) -> None:
        _, doors = parse_advent_doors(_sample_page_html(2026))
        hom_door16 = doors[15]
        whizita_offer = WhizitaAdventOffer(
            day=16,
            offer_date=date(2026, 12, 16),
            title="Glendronach <Single Cask> & Sample",
            description="Orders over €150 & <free> shipping note.",
            cta_label="View cart & checkout",
            url="https://www.whizita.de/en/checkout/cart?a=1&b=2",
            code="WHIZ16",
            conditions="While stocks last.",
        )
        msg = format_combined_advent_telegram_message(
            date(2026, 12, 16),
            hom_today_door=hom_door16,
            whizita_offer=whizita_offer,
        )
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("Daily Whisky Advent Promotions — Door 16 (Wed, 16 Dec 2026)", msg)
        self.assertIn("Home of Malts — Door 16", msg)
        self.assertIn("WHIZITA — Door 16", msg)
        self.assertIn("Glendronach &lt;Single Cask&gt; &amp; Sample", msg)
        self.assertIn("Orders over €150 &amp; &lt;free&gt; shipping note.", msg)
        self.assertIn("<code>WHIZ16</code>", msg)
        self.assertIn("a=1&amp;b=2", msg)
        self.assertNotIn("<p>", msg)
        self.assertNotIn("<dialog", msg)

    def test_whizita_date_mismatch_and_post_christmas_skip(self) -> None:
        hom_html = _sample_page_html(2026)
        whizita_html_16 = _sample_whizita_fragment(16)
        fetched_urls: list[str] = []
        sent_messages: list[str] = []

        def mock_fetch(url: str) -> tuple[int, str]:
            fetched_urls.append(url)
            if "whizita" in url:
                return 200, whizita_html_16
            return 200, hom_html

        def mock_send(token: str, chat_id: str, messages: Sequence[str]) -> int:
            sent_messages.extend(messages)
            return len(messages)

        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
            clear=False,
        ):
            # Requesting Dec 15 while Whizita still shows 16.12.2026 -> skips Whizita, sends HoM
            rc_mismatch = run_advent_check(
                target_date=date(2026, 12, 15),
                fetch=mock_fetch,
                send_fn=mock_send,
            )
            self.assertEqual(rc_mismatch, 0)
            self.assertEqual(len(sent_messages), 1)
            self.assertNotIn("WHIZITA", sent_messages[0])
            self.assertIn("<code>TUER15</code>", sent_messages[0])

            # Dec 26: Whizita is skipped without fetching; HoM Door 22 still sent
            fetched_urls.clear()
            sent_messages.clear()
            rc_dec26 = run_advent_check(
                target_date=date(2026, 12, 26),
                fetch=mock_fetch,
                send_fn=mock_send,
            )
            self.assertEqual(rc_dec26, 0)
            self.assertEqual(fetched_urls, [ADVENT_URL])
            self.assertIn("<code>SELBST26</code>", sent_messages[0])

    def test_combined_run_tolerates_single_store_http_error(self) -> None:
        hom_html = _sample_page_html(2026)
        sent_messages: list[str] = []

        def mock_whizita_503(url: str) -> tuple[int, str]:
            if "whizita" in url:
                return 503, ""
            return 200, hom_html

        def mock_both_503(url: str) -> tuple[int, str]:
            return 503, ""

        def mock_send(token: str, chat_id: str, messages: Sequence[str]) -> int:
            sent_messages.extend(messages)
            return len(messages)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "advent_last_sent.json"
            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
                clear=False,
            ):
                rc_partial = run_advent_check(
                    target_date=date(2026, 12, 16),
                    state_file=state_path,
                    fetch=mock_whizita_503,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_partial, 0)
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("Home of Malts — Door 16", sent_messages[0])
                self.assertIn("WHIZITA check failed (HTTP status 503)", sent_messages[0])
                saved = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["stores"], ["homeofmalts"])

                rc_fail = run_advent_check(
                    target_date=date(2026, 12, 17),
                    fetch=mock_both_503,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_fail, 1)

    def test_not_before_ist_window_skips_overnight_and_allows_morning_or_force(self) -> None:
        self.assertEqual(parse_hhmm("05:30"), (5, 30))
        self.assertEqual(parse_hhmm(" 0:05 "), (0, 5))
        for bad in ("", "24:00", "05:60", "abc", "5"):
            with self.assertRaises(ValueError):
                parse_hhmm(bad)

        hom_html = _sample_page_html(2026)

        def failing_fetch(url: str) -> tuple[int, str]:
            raise AssertionError(f"Should not fetch {url} before morning window")

        def mock_fetch(url: str) -> tuple[int, str]:
            if "whizita" in url:
                return 204, ""
            return 200, hom_html

        sent_messages: list[str] = []

        def mock_send(token: str, chat_id: str, messages: Sequence[str]) -> int:
            sent_messages.extend(messages)
            return len(messages)

        with patch("src.advent_checker.today_berlin", return_value=date(2026, 12, 17)):
            with self.assertLogs("advent_checker", level="INFO") as logs:
                rc_early = run_advent_check(
                    not_before_ist=(5, 30),
                    current_time_ist=datetime(2026, 12, 17, 4, 59),
                    fetch=failing_fetch,
                    send_fn=mock_send,
                )
            self.assertEqual(rc_early, 0)
            self.assertEqual(sent_messages, [])
            self.assertTrue(any("before earliest send window" in msg for msg in logs.output))

            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
                clear=False,
            ):
                rc_morning = run_advent_check(
                    not_before_ist=(5, 30),
                    current_time_ist=datetime(2026, 12, 17, 5, 30),
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_morning, 0)
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("<code>TUER17</code>", sent_messages[0])

                rc_forced = run_advent_check(
                    not_before_ist=(5, 30),
                    current_time_ist=datetime(2026, 12, 17, 3, 0),
                    force_send=True,
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_forced, 0)
                self.assertEqual(len(sent_messages), 2)

        self.assertEqual(main(["--not-before-ist", "99:99"]), 2)

    def test_silent_before_ist_sends_silently_overnight_and_loudly_at_morning(self) -> None:
        from src.notifier import send_telegram_messages

        posted: list[dict[str, object]] = []

        def mock_post(endpoint: str, payload: dict[str, object]) -> dict[str, object]:
            posted.append(payload)
            if payload.get("parse_mode") == "HTML":
                raise RuntimeError("Force plain-text fallback")
            return {"ok": True}

        send_telegram_messages(
            "123:ABC",
            "99999",
            ["<b>Silent test</b>"],
            disable_notification=True,
            post_json=mock_post,
        )
        self.assertEqual(len(posted), 2)
        self.assertTrue(posted[0].get("disable_notification"))
        self.assertTrue(posted[1].get("disable_notification"))

        posted.clear()
        send_telegram_messages(
            "123:ABC",
            "99999",
            ["<b>Loud test</b>"],
            disable_notification=False,
            post_json=lambda _e, p: posted.append(p) or {"ok": True},
        )
        self.assertEqual(len(posted), 1)
        self.assertNotIn("disable_notification", posted[0])

        hom_html = _sample_page_html(2026)

        def mock_fetch(url: str) -> tuple[int, str]:
            if "whizita" in url:
                return 204, ""
            return 200, hom_html

        recorded_silent: list[bool] = []

        def mock_send(
            token: str,
            chat_id: str,
            messages: Sequence[str],
            *,
            disable_notification: bool = False,
        ) -> int:
            recorded_silent.append(disable_notification)
            return len(messages)

        with patch("src.advent_checker.today_berlin", return_value=date(2026, 12, 18)):
            with patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:ABC", "TELEGRAM_CHAT_ID": "99999"},
                clear=False,
            ):
                rc_night = run_advent_check(
                    silent_before_ist=(6, 0),
                    current_time_ist=datetime(2026, 12, 18, 1, 38),
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_night, 0)

                rc_morning = run_advent_check(
                    silent_before_ist=(6, 0),
                    current_time_ist=datetime(2026, 12, 18, 6, 0),
                    fetch=mock_fetch,
                    send_fn=mock_send,
                )
                self.assertEqual(rc_morning, 0)

        self.assertEqual(recorded_silent, [True, False])
        self.assertEqual(main(["--silent-before-ist", "99:99"]), 2)


if __name__ == "__main__":
    unittest.main()
