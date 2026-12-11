"""Unit tests for the Home of Malts Daily Advent Promotion checker."""

from __future__ import annotations

import base64
from datetime import date
import json
import os
from pathlib import Path
import tempfile
from typing import Sequence
import unittest
from unittest.mock import patch

from src.advent_checker import (
    ADVENT_URL,
    AdventDoor,
    format_advent_telegram_message,
    is_expired,
    main,
    parse_advent_doors,
    run_advent_check,
    select_active_doors,
)


def _encode_door(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")[::-1]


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

                # Run 2 on Dec 11: skips without calling fetch or send_fn
                with self.assertLogs("advent_checker", level="INFO") as logs:
                    rc2 = run_advent_check(
                        target_date=date(2026, 12, 11),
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
                dry_run=True,
                state_file=state_path,
                fetch=mock_fetch,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(fetch_calls, 1)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
