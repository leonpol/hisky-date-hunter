"""Unit tests for the daily Scottish whisky WB > 87.0 scanner."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import unittest

from src.scotch_87_hunter import (
    DEFAULT_CATALOG_PATH,
    StoreListing,
    _format_storefront_price,
    extract_volume_ml,
    filter_new_or_changed_deals,
    format_scotch_87_telegram_messages,
    is_excluded_distillery,
    is_full_size_bottle,
    is_likely_non_scotch,
    load_catalog,
    match_listings,
    normalize_store_selection,
    parse_douglas_laing_products,
    parse_ecb_gbp_to_eur,
    parse_euro_price,
    parse_shopware_cards,
    parse_thompson_bros_products,
    parse_whisky_maniac_products,
    parse_whisky_maniac_promo,
)


class TestCatalogValidation(unittest.TestCase):
    def test_default_catalog_entries_strictly_above_87(self) -> None:
        entries = load_catalog(DEFAULT_CATALOG_PATH)
        self.assertGreaterEqual(len(entries), 19)
        ids = set()
        for entry in entries:
            self.assertNotIn(entry.id, ids)
            ids.add(entry.id)
            self.assertGreater(entry.wb_rating, 87.0, f"{entry.id} must be > 87.0")
            self.assertFalse(
                is_excluded_distillery(entry.name) or is_excluded_distillery(entry.distillery),
                f"{entry.id} should not be in excluded distilleries",
            )
            self.assertTrue(entry.must_include_patterns)
            for pat in entry.must_include_patterns + entry.must_exclude_patterns:
                re.compile(pat, re.IGNORECASE)


class TestFxAndPriceParsing(unittest.TestCase):
    def test_parse_ecb_gbp_to_eur(self) -> None:
        xml = """
        <gesmes:Envelope>
          <Cube><Cube time='2026-12-28'>
            <Cube currency='USD' rate='1.05'/>
            <Cube currency='GBP' rate='0.80'/>
          </Cube></Cube>
        </gesmes:Envelope>
        """
        self.assertAlmostEqual(parse_ecb_gbp_to_eur(xml), 1.25, places=6)

    def test_parse_ecb_gbp_missing_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_ecb_gbp_to_eur("<Cube><Cube currency='USD' rate='1.05'/></Cube>")

    def test_parse_euro_price_formats(self) -> None:
        self.assertAlmostEqual(parse_euro_price("€89.90") or 0.0, 89.90)
        self.assertAlmostEqual(parse_euro_price("89,90 €") or 0.0, 89.90)
        self.assertAlmostEqual(parse_euro_price("1.029,00 €") or 0.0, 1029.00)


class TestVolumeAndScotchFilters(unittest.TestCase):
    def test_extract_volume_ml(self) -> None:
        self.assertEqual(extract_volume_ml("0.7 Litre"), 700)
        self.assertEqual(extract_volume_ml("0,7l"), 700)
        self.assertEqual(extract_volume_ml("70CL"), 700)
        self.assertEqual(extract_volume_ml("750ml"), 750)
        self.assertEqual(extract_volume_ml("20CL"), 200)
        self.assertEqual(extract_volume_ml("2cl"), 20)
        self.assertIsNone(extract_volume_ml("Ardbeg Uigeadail"))

    def test_is_full_size_bottle(self) -> None:
        self.assertTrue(is_full_size_bottle("Ardbeg Uigeadail", "0.7 Litre"))
        self.assertTrue(is_full_size_bottle("Bunnahabhain 12 Year Old Cask Strength 70CL"))
        self.assertFalse(is_full_size_bottle("Ardbeg Uigeadail 20cl"))
        self.assertFalse(is_full_size_bottle("Kilchoman Sample 2cl"))
        self.assertFalse(is_full_size_bottle("Glenfarclas 25 35cl"))
        self.assertFalse(is_full_size_bottle("Ardbeg Uigeadail Miniature"))
        self.assertFalse(is_full_size_bottle("Scallywag Glass Pack"))
        self.assertFalse(is_full_size_bottle("Ardbeg Tasting Set"))

    def test_is_likely_non_scotch(self) -> None:
        self.assertTrue(is_likely_non_scotch("Filliers Single Rye Whisky 8 Years Old"))
        self.assertTrue(is_likely_non_scotch("Redbreast 12 Irish Whiskey"))
        self.assertTrue(is_likely_non_scotch("Yamazaki 12 Japanese Whisky"))
        self.assertTrue(is_likely_non_scotch("The Botanist Gin 50%"))
        self.assertTrue(is_likely_non_scotch("Kentucky Straight Bourbon 10 Year"))
        self.assertFalse(is_likely_non_scotch("Kilkerran 8 Year Old Bourbon Cask Matured"))
        self.assertFalse(is_likely_non_scotch("Springbank 12 Rum Cask Finish"))
        self.assertFalse(is_likely_non_scotch("Ardbeg Uigeadail"))

    def test_is_excluded_distillery(self) -> None:
        self.assertTrue(is_excluded_distillery("Ballechin 2009 Oloroso SFTC #348"))
        self.assertTrue(is_excluded_distillery("Ben Nevis 10 Years Old"))
        self.assertTrue(is_excluded_distillery("BenNevis 1996 Single Cask"))
        self.assertTrue(is_excluded_distillery("Ledaig 18 Years Old"))
        self.assertTrue(is_excluded_distillery("Glen Garioch 15 year old Sherry Cask"))
        self.assertTrue(is_excluded_distillery("GlenGarioch 12 Years Old"))
        self.assertFalse(is_excluded_distillery("Ardbeg Uigeadail"))
        self.assertFalse(is_excluded_distillery("Kilkerran 8 Years Cask Strength"))


class TestStoreParsersAndVatMath(unittest.TestCase):
    def test_whizita_shopware_card_parsing_and_vat(self) -> None:
        html = """
        <div class="card product-box box-standard" data-product-information="{&quot;name&quot;:&quot;Ardbeg Uigeadail - 54,2%&quot;,&quot;price&quot;:79.90}">
          <div class="product-info">
            <a href="https://www.whizita.de/en/ardbeg-uigeadail/wsm123" class="product-name stretched-link">Ardbeg Uigeadail - 54,2%</a>
            <span class="price-unit-content"> 0.7 Litre </span>
            <span class="product-price with-list-price">€79.90 <span class="list-price-price">€94.90</span></span>
            <form action="/en/checkout/line-item/add" method="post" class="buy-widget"></form>
          </div>
        </div>
        <div class="card product-box box-standard" data-product-information="{&quot;name&quot;:&quot;Springbank 10 - 46%&quot;,&quot;price&quot;:69.90}">
          <div class="product-info">
            <a href="https://www.whizita.de/en/springbank-10/wsm456" class="product-name stretched-link">Springbank 10 - 46%</a>
            <span class="price-unit-content"> 0.7 Litre </span>
            <span class="product-price">€69.90</span>
          </div>
        </div>
        """
        items = parse_shopware_cards(html, "Whizita", "https://www.whizita.de", vat_rate=0.19)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].in_stock)
        self.assertTrue(items[0].is_discounted)
        self.assertAlmostEqual(items[0].original_gross_price or 0.0, 94.90)
        self.assertAlmostEqual(items[0].ex_vat_eur, round(79.90 / 1.19, 2))
        self.assertEqual(items[0].volume_ml, 700)
        self.assertFalse(items[1].in_stock)  # No checkout/line-item/add on Whizita card

    def test_home_of_malts_btn_detail_and_delivery_status(self) -> None:
        html = """
        <div class="card product-box box-standard" data-product-information="{&quot;name&quot;:&quot;Bunnahabhain 12 year old Cask Strength 2026 Edition&quot;,&quot;price&quot;:89.99}">
          <div class="product-info">
            <a href="https://www.homeofmalts.com/en/999/bunnahabhain-12-cs" class="product-name stretched-link">Bunnahabhain 12 year old Cask Strength 2026 Edition</a>
            <span class="price-unit-content"> 0.7 Liter </span>
            <p class="delivery-information delivery-available">Available, delivery time: 3-6 business days</p>
            <span class="product-price">€89.99</span>
            <a href="https://www.homeofmalts.com/en/999/bunnahabhain-12-cs" class="btn btn-light btn-detail">Details &amp; Buy</a>
          </div>
        </div>
        <div class="card product-box box-standard" data-product-information="{&quot;name&quot;:&quot;Ardbeg Corryvreckan&quot;,&quot;price&quot;:84.99}">
          <div class="product-info">
            <a href="https://www.homeofmalts.com/en/888/ardbeg-corryvreckan" class="product-name stretched-link">Ardbeg Corryvreckan</a>
            <p class="delivery-information delivery-not-available">Currently unavailable</p>
            <span class="product-price">€84.99</span>
            <a href="https://www.homeofmalts.com/en/888/ardbeg-corryvreckan" class="btn btn-light btn-detail">Details &amp; Buy</a>
          </div>
        </div>
        """
        items = parse_shopware_cards(html, "Home of Malts", "https://www.homeofmalts.com", vat_rate=0.19)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].in_stock)
        self.assertAlmostEqual(items[0].ex_vat_eur, round(89.99 / 1.19, 2))
        self.assertFalse(items[1].in_stock)

    def test_thompson_bros_already_ex_vat(self) -> None:
        fx = 1.20
        products = [
            {
                "name": "Springbank Single Malt Scotch Whisky, 10 Years Old, 70CL, 46% ABV",
                "permalink": "https://www.thompsonbrosdistillers.com/product/sb10/",
                "is_in_stock": True,
                "categories": [{"name": "Whisky"}],
                "prices": {"price": "5000", "regular_price": "5500", "currency_minor_unit": 2},
            },
            {
                "name": "Springbank 10 Sample 2CL",
                "permalink": "https://www.thompsonbrosdistillers.com/product/sb10-2cl/",
                "is_in_stock": True,
                "categories": [{"name": "Whisky"}, {"name": "Whisky Bar from afar"}],
                "prices": {"price": "500", "regular_price": "500", "currency_minor_unit": 2},
            },
        ]
        items = parse_thompson_bros_products(products, fx)
        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(items[0].gross_price, 50.00)
        self.assertAlmostEqual(items[0].ex_vat_eur, 60.00)  # No /1.20!
        self.assertTrue(items[0].is_discounted)

    def test_douglas_laing_strips_20_percent_uk_vat(self) -> None:
        fx = 1.20
        products = [
            {
                "title": "Ardbeg Corryvreckan",
                "handle": "ardbeg-corryvreckan",
                "product_type": "Single Malt",
                "variants": [
                    {"title": "Default Title", "price": "72.00", "compare_at_price": "90.00", "available": True}
                ],
            },
            {
                "title": "Branded Glass",
                "handle": "glass",
                "product_type": "Merchandise",
                "variants": [{"title": "Default Title", "price": "10.00", "available": True}],
            },
        ]
        items = parse_douglas_laing_products(products, fx)
        self.assertEqual(len(items), 1)
        # 72 / 1.20 = 60 GBP ex-VAT * 1.20 FX = 72.00 EUR ex-VAT
        self.assertAlmostEqual(items[0].ex_vat_eur, 72.00)
        self.assertTrue(items[0].is_discounted)


class TestMatchingAndState(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = load_catalog(DEFAULT_CATALOG_PATH)

    def test_cs_vs_standard_and_price_ceiling(self) -> None:
        listings = [
            StoreListing("Whizita", "Bunnahabhain 12 Years - 46,3%", "https://www.whizita.de/b12", 54.90, "EUR", 46.13, volume_ml=700, in_stock=True),
            StoreListing("Home of Malts", "Bunnahabhain 12 year old Cask Strength 2026 Edition", "https://www.homeofmalts.com/b12cs", 89.99, "EUR", 75.62, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Laphroaig 10 Years - 40%", "https://www.whizita.de/l10", 39.90, "EUR", 33.53, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Laphroaig 10 Cask Strength Batch 16", "https://www.whizita.de/l10cs", 89.90, "EUR", 75.55, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Kilchoman Sanaig - 46%", "https://www.whizita.de/ks", 49.90, "EUR", 41.93, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Kilchoman Sanaig Cask Strength 2026", "https://www.whizita.de/kscs", 77.90, "EUR", 65.46, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Glen Scotia 1832 Campbeltown", "https://www.whizita.de/gs1832", 39.90, "EUR", 33.53, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Ballechin 2009 Oloroso SFTC #348 - 58,1%", "https://www.whizita.de/ballechin", 84.90, "EUR", 71.34, volume_ml=700, in_stock=True),
            StoreListing("Home of Malts", "Glen Garioch 15 year old Sherry Cask", "https://www.homeofmalts.com/gg15", 70.99, "EUR", 59.66, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Ben Nevis 10 Years Old", "https://www.whizita.de/bn10", 59.90, "EUR", 50.34, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Ledaig 18 Years Old", "https://www.whizita.de/ledaig18", 89.90, "EUR", 75.55, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Ardbeg Uigeadail", "https://www.whizita.de/uige-ok", 95.20, "EUR", 80.00, volume_ml=700, in_stock=True),
            StoreListing("Whizita", "Ardbeg Corryvreckan", "https://www.whizita.de/corry-high", 95.90, "EUR", 80.59, volume_ml=700, in_stock=True),
        ]
        matched = match_listings(listings, self.catalog, max_eur=80.0, min_rating=87.0)
        matched_urls = {d.listing.url for d in matched}
        self.assertEqual(
            matched_urls,
            {
                "https://www.homeofmalts.com/b12cs",
                "https://www.whizita.de/l10cs",
                "https://www.whizita.de/kscs",
                "https://www.whizita.de/uige-ok",
            },
        )

    def test_state_dedup_price_drop_and_restock(self) -> None:
        listing = StoreListing(
            "Home of Malts",
            "Ardbeg Uigeadail",
            "https://www.homeofmalts.com/en/1/ardbeg-uigeadail",
            68.99,
            "EUR",
            57.97,
            volume_ml=700,
            in_stock=True,
        )
        deals = match_listings([listing], self.catalog)
        self.assertEqual(len(deals), 1)

        alerts1, state1 = filter_new_or_changed_deals(deals, {})
        self.assertEqual([a.alert_reason for a in alerts1], ["new"])

        alerts2, state2 = filter_new_or_changed_deals(deals, state1)
        self.assertEqual(alerts2, [])

        # Price drop >= €3.00 re-alerts
        cheaper = StoreListing(
            listing.store,
            listing.title,
            listing.url,
            64.00,
            "EUR",
            53.78,
            volume_ml=700,
            in_stock=True,
        )
        deals_cheaper = match_listings([cheaper], self.catalog)
        alerts3, state3 = filter_new_or_changed_deals(deals_cheaper, state2)
        self.assertEqual([a.alert_reason for a in alerts3], ["price_drop"])

        # Goes out of stock then restocks
        alerts_oos, state_oos = filter_new_or_changed_deals([], state3)
        self.assertEqual(alerts_oos, [])
        alerts_restock, _ = filter_new_or_changed_deals(deals_cheaper, state_oos)
        self.assertEqual([a.alert_reason for a in alerts_restock], ["restock"])

    def test_telegram_formatting_escapes_and_chunks(self) -> None:
        deals = match_listings(
            [
                StoreListing(
                    "Home of Malts",
                    f"Ardbeg Uigeadail Batch & Special #{i} <Edition>",
                    f"https://www.homeofmalts.com/en/{i}/ardbeg-uigeadail",
                    68.99,
                    "EUR",
                    57.97,
                    original_gross_price=79.99,
                    volume_ml=700,
                    in_stock=True,
                    is_discounted=True,
                )
                for i in range(30)
            ],
            self.catalog,
        )
        chunks = format_scotch_87_telegram_messages(
            deals,
            max_eur=80.0,
            min_rating=87.0,
            gbp_to_eur=1.1945,
            store_counts={"Whizita": 700, "Home of Malts": 900, "Thompson Bros": 20, "Douglas Laing": 80},
            max_chunk_len=1200,
        )
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1200)
            self.assertNotIn("<Edition>", chunk)
            self.assertIn("&lt;Edition&gt;", chunk)


class TestWhiskyManiacAndStoreSelection(unittest.TestCase):
    def _wrap_ep_state(self, announcement_html: str, active: bool = True) -> str:
        state = {
            "shop": {
                "userSettings": {
                    "headerAnnouncement": {
                        "announcementHtml": announcement_html,
                        "active": active,
                    }
                }
            }
        }
        encoded = json.dumps(json.dumps(state))
        return f"<script>window.__EP = {{ storeInitialState: {encoded} }};</script>"

    def test_parse_whisky_maniac_promo_active_expired_inactive(self) -> None:
        html_active = self._wrap_ep_state(
            "<p><strong>INVENTUR2026</strong> Code 20% auf ALLES (bis 29.12.2026 23:59)</p>",
            active=True,
        )
        pct, code = parse_whisky_maniac_promo(
            html_active,
            now_utc=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual((pct, code), (20.0, "INVENTUR2026"))

        # After expiry (2026-12-30 UTC -> 2026-12-30 Berlin)
        pct_exp, code_exp = parse_whisky_maniac_promo(
            html_active,
            now_utc=datetime(2026, 12, 30, 0, 5, tzinfo=timezone.utc),
        )
        self.assertEqual((pct_exp, code_exp), (0.0, ""))

        # Inactive banner
        html_inactive = self._wrap_ep_state(
            "<p><strong>INVENTUR2026</strong> Code 20% auf ALLES (bis 29.12.2026 23:59)</p>",
            active=False,
        )
        self.assertEqual(parse_whisky_maniac_promo(html_inactive), (0.0, ""))

    def test_parse_whisky_maniac_products_discount_volume_and_stock(self) -> None:
        raw_items = [
            {
                "name": "Bunnahabhain 12 Jahre - Cask Strength - Edition 2026",
                "sfUrl": "http://www.whisky-maniac.de/p/BUNNA12CS",
                "forSale": True,
                "availability": "OnStock",
                "stocklevel": 3.0,
                "shortDescription": "<p>Volumen:0.7 Liter|Alkoholgehalt:56.8%</p>",
                "priceInfo": {"price": {"amount": 84.90}},
            },
            {
                "name": "Springbank 10 Years Old Sample",
                "sfUrl": "http://www.whisky-maniac.de/p/SB10MINI",
                "forSale": True,
                "availability": "OnStock",
                "stocklevel": 2.0,
                "shortDescription": "<p>Volumen:0.1 Liter</p>",
                "priceInfo": {"price": {"amount": 19.90}},
            },
            {
                "name": "Ardbeg Corryvreckan",
                "sfUrl": "http://www.whisky-maniac.de/p/CORRY-OOS",
                "forSale": True,
                "availability": "OnStock",
                "stocklevel": 0.0,
                "shortDescription": "<p>Volumen:0.7 Liter</p>",
                "priceInfo": {"price": {"amount": 99.90}},
            },
            {
                "name": "Ardbeg Uigeadail",
                "sfUrl": "http://www.whisky-maniac.de/p/UIGE-50CL",
                "forSale": True,
                "availability": "OnStock",
                "stocklevel": 1.0,
                "shortDescription": "<p>Volumen:0.5 Liter</p>",
                "priceInfo": {"price": {"amount": 75.00}},
            },
        ]
        listings = parse_whisky_maniac_products(raw_items, discount_pct=20.0, promo_code="INVENTUR2026")
        self.assertEqual(len(listings), 4)

        bunna = listings[0]
        self.assertEqual(bunna.url, "https://www.whisky-maniac.de/p/BUNNA12CS")
        self.assertTrue(bunna.in_stock)
        self.assertTrue(bunna.is_discounted)
        self.assertAlmostEqual(bunna.original_gross_price or 0.0, 84.90)
        self.assertAlmostEqual(bunna.gross_price, 67.92)
        self.assertAlmostEqual(bunna.ex_vat_eur, round(67.92 / 1.19, 2))
        self.assertEqual(bunna.volume_ml, 700)
        self.assertIn("INVENTUR2026", _format_storefront_price(bunna))

        self.assertFalse(is_full_size_bottle(listings[1].title, listings[1].raw_volume))
        self.assertFalse(listings[2].in_stock)
        self.assertEqual(listings[3].volume_ml, 500)
        self.assertTrue(is_full_size_bottle(listings[3].title, listings[3].raw_volume))

    def test_springbank_10_rejects_campbeltown_connection_blend(self) -> None:
        catalog = load_catalog(DEFAULT_CATALOG_PATH)
        listings = [
            StoreListing(
                "Whisky-Maniac",
                "The Campbeltown Connection 2015/2025 - 10 Jahre North Star Spirits (NSS) - Springbank & Glen Scotia",
                "https://www.whisky-maniac.de/p/BLEND10",
                55.12,
                "EUR",
                46.32,
                volume_ml=700,
                in_stock=True,
            ),
            StoreListing(
                "Whisky-Maniac",
                "Springbank 10 Years Old - 46%",
                "https://www.whisky-maniac.de/p/SB10",
                70.00,
                "EUR",
                58.82,
                volume_ml=700,
                in_stock=True,
            ),
        ]
        matched = match_listings(listings, catalog, max_eur=80.0, min_rating=87.0)
        self.assertEqual([d.listing.url for d in matched], ["https://www.whisky-maniac.de/p/SB10"])

    def test_normalize_store_selection(self) -> None:
        self.assertIsNone(normalize_store_selection(""))
        self.assertIsNone(normalize_store_selection(None))
        self.assertEqual(normalize_store_selection("whisky-maniac"), ["Whisky-Maniac"])
        self.assertEqual(
            normalize_store_selection("wm, whizita, hom, dl, thompson"),
            ["Whisky-Maniac", "Whizita", "Home of Malts", "Douglas Laing", "Thompson Bros"],
        )
        with self.assertRaises(ValueError):
            normalize_store_selection("unknown-shop")


if __name__ == "__main__":
    unittest.main()
