"""Unit & integration dry-run tests for Київ.PLAN news bot."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot  # noqa: E402
import media  # noqa: E402
import prompts  # noqa: E402
import scraper  # noqa: E402
from state_store import KYIV_TZ, StateCorruptionError, StateStore, to_iso_utc  # noqa: E402


class TestStateStoreAndQuotas(unittest.TestCase):
    def test_36h_pruning_and_atomic_save(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            store = StateStore(path)
            store.load(now=now)

            old_ts = to_iso_utc(now - timedelta(hours=37))
            fresh_ts = to_iso_utc(now - timedelta(hours=5))
            store.state["published_36h"] = [
                {
                    "id": "old_1",
                    "source": "sud.ua",
                    "rubric": "ua_laws",
                    "region": "ukraine",
                    "url": "https://sud.ua/old",
                    "title": "Old",
                    "summary": "Old summary",
                    "published_at": old_ts,
                },
                {
                    "id": "fresh_1",
                    "source": "KyivCityOfficial",
                    "rubric": "kyiv_utility",
                    "region": "kyiv",
                    "url": "https://t.me/KyivCityOfficial/100",
                    "title": "Fresh",
                    "summary": "Fresh summary",
                    "published_at": fresh_ts,
                },
            ]
            store.state["seen_urls"] = {
                "https://sud.ua/ancient": to_iso_utc(now - timedelta(hours=80)),
                "https://t.me/KyivCityOfficial/100": fresh_ts,
            }
            store.save(now=now)

            reloaded = StateStore(path)
            reloaded.load(now=now)
            ids = [x["id"] for x in reloaded.state["published_36h"]]
            self.assertEqual(ids, ["fresh_1"])
            self.assertNotIn("https://sud.ua/ancient", reloaded.state["seen_urls"])
            self.assertIn("https://t.me/KyivCityOfficial/100", reloaded.state["seen_urls"])

    def test_75_25_quota_prioritization(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.load(now=now)
            # Record 3 Kyiv posts (100% Kyiv -> Ukraine has 25% deficit)
            for idx in range(3):
                store.record_publication(
                    item_id=f"KyivCityOfficial/{idx}",
                    source="KyivCityOfficial",
                    rubric="kyiv_utility",
                    url=f"https://t.me/KyivCityOfficial/{idx}",
                    title=f"Kyiv {idx}",
                    summary="Summary",
                    telegram_message_id=idx,
                    photo_source="source_url",
                    now=now - timedelta(hours=3 - idx),
                )

            candidates = [
                {"item_id": "k1", "rubric": "kyiv_utility", "published_at": to_iso_utc(now)},
                {"item_id": "u1", "rubric": "ua_laws", "published_at": to_iso_utc(now - timedelta(minutes=10))},
                {"item_id": "u2", "rubric": "ua_business", "published_at": to_iso_utc(now - timedelta(minutes=20))},
            ]
            ordered = store.prioritize_candidates(candidates)
            self.assertEqual(ordered[0]["rubric"], "ua_laws")

            # After adding 2 Ukraine posts (3 Kyiv / 2 Ukraine = 60% / 40%), Kyiv must retake #1 priority
            for idx in range(2):
                store.record_publication(
                    item_id=f"ua/{idx}",
                    source="sud.ua",
                    rubric="ua_laws",
                    url=f"https://sud.ua/{idx}",
                    title=f"UA {idx}",
                    summary="Summary",
                    telegram_message_id=10 + idx,
                    photo_source="source_url",
                    now=now - timedelta(minutes=10 - idx),
                )
            ordered_after = store.prioritize_candidates(candidates)
            self.assertEqual(ordered_after[0]["rubric"], "kyiv_utility")

    def test_round_robin_prioritization_prevents_rubric_starvation(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.load(now=now)
            candidates = [
                {"item_id": "k1", "rubric": "kyiv_utility", "published_at": to_iso_utc(now - timedelta(minutes=1))},
                {"item_id": "k2", "rubric": "kyiv_utility", "published_at": to_iso_utc(now - timedelta(minutes=2))},
                {"item_id": "k3", "rubric": "kyiv_utility", "published_at": to_iso_utc(now - timedelta(minutes=3))},
                {"item_id": "l1", "rubric": "ua_laws", "published_at": to_iso_utc(now - timedelta(minutes=4))},
                {"item_id": "l2", "rubric": "ua_laws", "published_at": to_iso_utc(now - timedelta(minutes=5))},
                {"item_id": "b1", "rubric": "ua_business", "published_at": to_iso_utc(now - timedelta(minutes=6))},
            ]
            ordered = store.prioritize_candidates(candidates)
            first_three_rubrics = [c["rubric"] for c in ordered[:3]]
            # Top-priority rubric goes first (kyiv_utility), followed by distinct rubrics round-robin
            self.assertEqual(first_three_rubrics[0], "kyiv_utility")
            self.assertEqual(set(first_three_rubrics), {"kyiv_utility", "ua_laws", "ua_business"})
            self.assertEqual([c["item_id"] for c in ordered[:3]], ["k1", "l1", "b1"])
            self.assertEqual(ordered[3]["item_id"], "k2")

    def test_digest_record_does_not_mark_channel_root_url_seen(self) -> None:
        now = datetime(2026, 12, 13, 6, 55, tzinfo=KYIV_TZ)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.load(now=now)
            store.record_publication(
                item_id="digest:2026-12-13:morning_0655",
                source="suspilnenews",
                rubric="kyiv_digest",
                url="https://t.me/suspilnenews",
                title="Ранковий дайджест",
                summary="Коротко",
                telegram_message_id=101,
                photo_source="source_url",
                digest_slot="morning_0655",
                now=now,
            )
            self.assertIn("digest:2026-12-13:morning_0655", store.state["seen_urls"])
            self.assertNotIn("https://t.me/suspilnenews", store.state["seen_urls"])

    def test_digest_schedule_and_quiet_hours(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.load()

            # 06:55 Kyiv -> morning digest
            morning_kyiv = datetime(2026, 12, 13, 6, 55, tzinfo=KYIV_TZ)
            dec = store.evaluate_schedule(now=morning_kyiv)
            self.assertTrue(dec.should_run)
            self.assertEqual(dec.mode, "digest")
            self.assertEqual(dec.digest_slot, "morning_0655")

            # 25-minute cooldown check
            day_kyiv = datetime(2026, 12, 13, 12, 0, tzinfo=KYIV_TZ)
            store.state["last_post_at"] = to_iso_utc(day_kyiv - timedelta(minutes=20))
            self.assertFalse(store.evaluate_schedule(now=day_kyiv).should_run)
            store.state["last_post_at"] = to_iso_utc(day_kyiv - timedelta(minutes=26))
            self.assertTrue(store.evaluate_schedule(now=day_kyiv).should_run)

            # 23:30 Kyiv -> quiet hours skip
            night_kyiv = datetime(2026, 12, 13, 23, 30, tzinfo=KYIV_TZ)
            dec_night = store.evaluate_schedule(now=night_kyiv)
            self.assertFalse(dec_night.should_run)
            self.assertEqual(dec_night.mode, "skip")

    def test_corrupted_state_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{broken json", encoding="utf-8")
            with self.assertRaises(StateCorruptionError):
                StateStore(path).load()


class TestPromptsFormattingAndLimits(unittest.TestCase):
    def test_html_escaping_and_validation(self) -> None:
        caption = prompts.assemble_caption_html(
            headline="Тарифи < 500 грн & нові правила метро",
            body_html="🚇 З <b>15 грудня</b> <u>поїздки для учнів & студентів оновлюються</u>: <i>ліміт < 200 поїздок</i>.",
            takeaway_html="✅ Оновіть картку у додатку <b>Київ Цифровий</b> до <u>20 грудня</u>.",
            source_name="@KyivCityOfficial",
            source_url="https://t.me/KyivCityOfficial/12345?utm_source=test",
            rubric="kyiv_utility",
            header_emoji="🏙",
        )
        ok, errors = prompts.validate_telegram_html(caption)
        self.assertTrue(ok, f"Unexpected HTML validation errors: {errors}")
        self.assertIn("&lt; 500", caption)
        self.assertIn("&amp; нові", caption)
        self.assertIn("<u>", caption)
        self.assertNotIn("<i>", caption)
        self.assertNotIn("</i>", caption)
        self.assertIn("<blockquote>", caption)
        self.assertLessEqual(prompts.visible_length(caption), prompts.HARD_MAX_CHARS)

    def test_microtypography_and_code_tag_preservation(self) -> None:
        caption = prompts.assemble_caption_html(
            headline='Новий графік "Київпастрансу" - з 14-31 грудня',
            body_html=(
                '<u>Об\'єкт на <code>вул. Кирилівська</code> оновлюють</u> -- інтервал 7-10 хв '
                'у години <code>07:00-22:00</code>.\n'
                '- Автобус <code>№19Т</code> дублює маршрут (ліміт 350-600 пасажирів, дата 2026-12-13).'
            ),
            takeaway_html='<u>Перевіряйте розклад у "Київ Цифровий"</u> - оновлення щогодини.',
            source_name="@KyivCityOfficial",
            source_url="https://t.me/KyivCityOfficial/23582",
            rubric="kyiv_utility",
            header_emoji="",
        )
        ok, errors = prompts.validate_telegram_html(caption)
        self.assertTrue(ok, f"Validation failed: {errors}")
        self.assertIn("<code>КИЇВ</code>", caption)
        self.assertIn("«Київпастрансу» — з 14–31 грудня", caption)
        self.assertIn("Об’єкт", caption)
        self.assertIn("</u> — інтервал", caption)
        self.assertIn("</u> — оновлення", caption)
        self.assertIn("<code>вул. Кирилівська</code>", caption)
        self.assertIn("<code>07:00–22:00</code>", caption)
        self.assertIn("7–10 хв", caption)
        self.assertIn("350–600", caption)
        self.assertIn("2026-12-13", caption)
        self.assertIn("⌖ Автобус", caption)
        self.assertIn("«Київ Цифровий»", caption)
        self.assertIn('href="https://t.me/KyivCityOfficial/23582"', caption)
        self.assertNotIn("<i>", caption)

    def test_utf16_visible_length_and_nested_tag_guards(self) -> None:
        # Supplementary-plane emoji 🏙 counts as 2 UTF-16 code units in Telegram
        self.assertEqual(prompts.visible_length("🏙 Київ"), 2 + 1 + 4)
        self.assertEqual(prompts.visible_length("<b>🏙</b> <code>123</code>"), 2 + 1 + 3)

        # Nested <blockquote> and any tag inside <code> must fail validation
        ok_bq, errs_bq = prompts.validate_telegram_html("<blockquote>outer <blockquote>inner</blockquote></blockquote>")
        self.assertFalse(ok_bq)
        self.assertTrue(any("Nested <blockquote>" in e for e in errs_bq))

        ok_code, errs_code = prompts.validate_telegram_html("<code><b>№16</b></code>")
        self.assertFalse(ok_code)
        self.assertTrue(any("inside <code>" in e for e in errs_code))

        # assemble_caption_html must strip any embedded <blockquote> inside takeaway_html before wrapping
        caption = prompts.assemble_caption_html(
            headline="Оновлення графіка метро",
            body_html="<u>Поїзди курсують кожні <b>4 хв</b></u> на <code>червоній гілці</code>.",
            takeaway_html="Важливо: <blockquote><u>плануйте поїздку завчасно</u></blockquote>.",
            source_name="@KyivCityOfficial",
            source_url="https://t.me/KyivCityOfficial/99999",
            rubric="kyiv_utility",
            header_emoji="",
        )
        ok, errs = prompts.validate_telegram_html(caption)
        self.assertTrue(ok, f"Unexpected HTML errors: {errs}")
        self.assertEqual(caption.count("<blockquote>"), 1)
        self.assertEqual(caption.count("</blockquote>"), 1)

    def test_second_pass_compression_triggered_above_850(self) -> None:
        fake_llm = MagicMock()
        fake_llm.complete_json.return_value = {
            "headline": "Зміни у русі транспорту на Подолі з 15 грудня",
            "body_html": (
                "🚇 Через ремонт колій на вул. Кирилівській трамваї №11, №12 та №19 курсуватимуть "
                "за скороченим маршрутом із <b>15 по 20 грудня</b>.\n"
                "🚌 Для пасажирів запустять тимчасовий автобус №19Т з інтервалом <b>7–10 хвилин</b>."
            ),
            "takeaway_html": "✅ Закладайте додаткові <b>15 хвилин</b> на дорогу вранці та користуйтесь автобусом №19Т.",
        }

        overlong_body = "🚇 " + ("Дуже детальний опис маршруту та графіку руху комунального транспорту Києва. " * 14)
        _, _, _, caption = bot._ensure_within_850_chars(
            llm=fake_llm,
            headline="Довгий заголовок новини про транспорт",
            body_html=overlong_body,
            takeaway_html="✅ Плануйте поїздки заздалегідь.",
            source_label="@KyivCityOfficial",
            source_url="https://t.me/KyivCityOfficial/999",
            rubric="kyiv_utility",
            header_emoji="🏙",
        )
        self.assertEqual(fake_llm.complete_json.call_count, 1)
        vis_len = prompts.visible_length(caption)
        self.assertGreaterEqual(vis_len, 250)
        self.assertLessEqual(vis_len, prompts.HARD_MAX_CHARS)
        ok, errors = prompts.validate_telegram_html(caption)
        self.assertTrue(ok, f"Validation errors: {errors}")


class TestScrapersAndMedia(unittest.TestCase):
    def test_parse_rss_bytes_sud_ua(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
          <channel>
            <title>sud.ua</title>
            <item>
              <title>&#1053;&#1086;&#1074;&#1110; &#1087;&#1088;&#1072;&#1074;&#1080;&#1083;&#1072; &#1076;&#1083;&#1103; &#1060;&#1054;&#1055; 2027</title>
              <link>https://sud.ua/uk/news/12345?utm_source=rss&amp;fbclid=abc</link>
              <pubDate>Sun, 13 Dec 2026 10:00:00 GMT</pubDate>
              <description><![CDATA[<p>&#1047;&#1072;&#1082;&#1086;&#1085;&#1086;&#1087;&#1088;&#1086;&#1108;&#1082;&#1090; &#1087;&#1088;&#1086;&#1087;&#1086;&#1085;&#1091;&#1108; &#1086;&#1085;&#1086;&#1074;&#1080;&#1090;&#1080; &#1083;&#1110;&#1084;&#1110;&#1090;&#1080; &#1076;&#1086;&#1093;&#1086;&#1076;&#1110;&#1074; &#1076;&#1083;&#1103; &#1087;&#1110;&#1076;&#1087;&#1088;&#1080;&#1108;&#1084;&#1094;&#1110;&#1074; 1-3 &#1075;&#1088;&#1091;&#1087;&#1080;.</p>]]></description>
              <media:content url="https://sud.ua/img/sample.jpg" type="image/jpeg" />
            </item>
          </channel>
        </rss>"""
        items = scraper.parse_rss_bytes(rss_xml, source_cfg=scraper.SOURCES["ua_laws"], now=now)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://sud.ua/uk/news/12345")
        self.assertEqual(items[0]["image_url"], "https://sud.ua/img/sample.jpg")
        self.assertEqual(items[0]["rubric"], "ua_laws")

    def test_parse_telegram_web_html(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        html_doc = """
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="KyivCityOfficial/54321">
            <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/kyiv_metro.jpg')"></a>
            <div class="tgme_widget_message_text">У Києві на синій гілці метро змінено інтервал руху поїздів у вихідні дні до 5 хвилин.<br>Пасажирів просять врахувати графік.</div>
            <time datetime="2026-12-13T09:30:00+00:00"></time>
          </div>
        </div>
        """
        items = scraper.parse_telegram_web_html(html_doc, source_cfg=scraper.SOURCES["kyiv_utility"], now=now)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["item_id"], "KyivCityOfficial/54321")
        self.assertEqual(items[0]["url"], "https://t.me/KyivCityOfficial/54321")
        self.assertEqual(items[0]["image_url"], "https://cdn4.telesco.pe/file/kyiv_metro.jpg")

    def test_parse_telegram_web_html_ignores_channel_avatar(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        html_doc = """
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="KyivCityOfficial/54322">
            <div class="tgme_widget_message_user">
              <i class="tgme_widget_message_user_photo"><img src="https://cdn4.telesco.pe/file/avatar.jpg"></i>
            </div>
            <div class="tgme_widget_message_bubble">
              <div class="tgme_widget_message_text">Трамвай №16 тимчасово не курсує з 14 до 31 грудня через плановий ремонт колій у Києві.</div>
              <time datetime="2026-12-13T09:40:00+00:00"></time>
            </div>
          </div>
        </div>
        """
        items = scraper.parse_telegram_web_html(html_doc, source_cfg=scraper.SOURCES["kyiv_utility"], now=now)
        self.assertEqual(len(items), 1)
        self.assertIsNone(items[0]["image_url"])

    def test_pillow_fallback_card_generation(self) -> None:
        photo = media.render_pillow_fallback_card(
            headline="У Києві оновили графік руху міської електрички на вихідні",
            rubric="kyiv_utility",
            source_label="@KyivCityOfficial",
        )
        self.assertEqual(photo.photo_source, "pillow_fallback")
        self.assertGreater(len(photo.data), 5000)
        self.assertLessEqual(len(photo.data), media.MAX_TELEGRAM_PHOTO_BYTES)
        with Image.open(io.BytesIO(photo.data)) as img:
            self.assertEqual(img.size, (1280, 720))
            self.assertEqual(img.format, "JPEG")

    def test_pre_llm_junk_filter(self) -> None:
        now_day = datetime(2026, 12, 13, 14, 0, tzinfo=KYIV_TZ)

        stale_siren = {
            "item_id": "KyivCityOfficial/1",
            "rubric": "kyiv_utility",
            "title": "Відбій повітряної тривоги в Києві",
            "raw_text": "Увага! Відбій повітряної тривоги в місті Києві. Слідкуйте за повідомленнями.",
            "published_at": to_iso_utc(now_day - timedelta(minutes=40)),
        }
        fresh_siren = {
            **stale_siren,
            "item_id": "KyivCityOfficial/2",
            "published_at": to_iso_utc(now_day - timedelta(minutes=10)),
        }
        off_hour_silence = {
            "item_id": "KyivCityOfficial/3",
            "rubric": "kyiv_utility",
            "title": "9:00 – загальнонаціональна хвилина мовчання",
            "raw_text": "Щоденна загальнонаціональна хвилина мовчання о 9:00.",
            "published_at": to_iso_utc(now_day - timedelta(minutes=5)),
        }
        crime_outside_kyiv = {
            "item_id": "https://sud.ua/crime",
            "rubric": "ua_laws",
            "title": "Стрілянина в центрі Кам’янського: 54-річний чоловік загинув",
            "raw_text": "У центрі Кам’янського застрелили чоловіка, поліція шукає стрілка.",
            "published_at": to_iso_utc(now_day - timedelta(minutes=15)),
        }
        valid_law = {
            "item_id": "https://sud.ua/law",
            "rubric": "ua_laws",
            "title": "Нові ліміти для ФОП на 2027 рік",
            "raw_text": "Законопроєкт пропонує оновити річні ліміти доходів підприємців 1–3 групи.",
            "published_at": to_iso_utc(now_day - timedelta(minutes=15)),
        }

        kept, rejected = scraper.filter_junk_items(
            [stale_siren, fresh_siren, off_hour_silence, crime_outside_kyiv, valid_law],
            now=now_day,
        )
        self.assertEqual([it["item_id"] for it in kept], ["KyivCityOfficial/2", "https://sud.ua/law"])
        self.assertEqual(len(rejected), 3)

    def test_lazy_photo_validation_skips_http_during_scrape(self) -> None:
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>sud.ua</title>
          <item>
            <title>New tax rules for small business in 2027</title>
            <link>https://sud.ua/uk/news/555</link>
            <pubDate>Sun, 13 Dec 2026 11:30:00 GMT</pubDate>
            <description>Detailed explanation of tax threshold changes for entrepreneurs in Ukraine.</description>
          </item>
        </channel></rss>"""

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.content = rss_xml
        fake_resp.raise_for_status.return_value = None

        mock_client = MagicMock()
        mock_client.get.return_value = fake_resp
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_client
        mock_cm.__exit__.return_value = False

        with (
            patch("scraper.httpx.Client", return_value=mock_cm),
            patch("scraper.extract_og_image") as mock_og,
            patch("scraper.validate_image_url") as mock_val,
        ):
            items, errors = scraper.scrape_sources(
                rubrics=["ua_laws"],
                seen_urls={},
                validate_photos=False,
                now=now,
            )
            self.assertEqual(errors, [])
            self.assertEqual(len(items), 1)
            mock_og.assert_not_called()
            mock_val.assert_not_called()

            # Now resolve photo lazily for the single chosen item
            mock_og.return_value = "https://sud.ua/img/og.jpg"
            mock_val.return_value = True
            resolved = scraper.resolve_item_photo(items[0], client=mock_client)
            self.assertTrue(resolved["has_valid_photo"])
            self.assertEqual(resolved["image_url"], "https://sud.ua/img/og.jpg")
            mock_og.assert_called_once()
            mock_val.assert_called_once()

    def test_pollinations_flat_error_banner_rejected_and_pixel_wrap(self) -> None:
        # Solid single-color 1280x720 image mimics a flat error banner and must be rejected
        flat_img = Image.new("RGB", (1280, 720), (240, 240, 240))
        buf = io.BytesIO()
        flat_img.save(buf, format="JPEG", quality=95)
        with self.assertRaises(ValueError):
            media._validate_generated_image_bytes(buf.getvalue(), "image/jpeg")

        # Very long uppercase Cyrillic headline must wrap cleanly inside 1120px without errors
        card = media.render_pillow_fallback_card(
            headline="НАДЗВИЧАЙНОДОВГИЙ ЗАГОЛОВОК ПРО ОНОВЛЕННЯ ГРАФІКУ КОМУНАЛЬНОГО ТРАНСПОРТУ СТОЛИЦІ НА ВИХІДНІ ДНІ",
            rubric="ua_laws",
            source_label="sud.ua",
        )
        self.assertEqual(card.photo_source, "pillow_fallback")
        with Image.open(io.BytesIO(card.data)) as img:
            self.assertEqual(img.size, (1280, 720))


class TestEndToEndDryRun(unittest.TestCase):
    def test_dry_run_pipeline_does_not_publish_or_mutate_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            initial_json = json.dumps(StateStore(state_path).state)
            state_path.write_text(initial_json, encoding="utf-8")

            fake_item = {
                "item_id": "KyivCityOfficial/77777",
                "source": "KyivCityOfficial",
                "source_label": "@KyivCityOfficial",
                "rubric": "kyiv_utility",
                "region": "kyiv",
                "url": "https://t.me/KyivCityOfficial/77777",
                "title": "Графік роботи фунікулера у Києві",
                "raw_text": (
                    "Київський фунікулер 14 грудня працюватиме з 07:00 до 22:00 у штатному режимі. "
                    "Вартість проїзду залишається 8 гривень, оплатити можна банківською карткою або Київ Цифровий."
                ),
                "published_at": to_iso_utc(datetime.now(timezone.utc) - timedelta(minutes=20)),
                "image_url": None,
                "has_valid_photo": False,
            }

            editor_response = {
                "dedup_status": "NEW",
                "duplicate_of_id": None,
                "header_emoji": "🚡",
                "headline": "Київський фунікулер 14 грудня працює у штатному режимі",
                "body_html": (
                    "🕒 Столичний фунікулер <b>14 грудня</b> відкритий для пасажирів із <b>07:00 до 22:00</b>.\n"
                    "💳 Вартість поїздки не змінюється — <b>8 грн</b>. Оплата працює через Київ Цифровий "
                    "та безконтактні банківські картки на турнікетах."
                ),
                "takeaway_html": "✅ Можна вільно планувати маршрут між Подолом і Верхнім містом без пересадок.",
                "summary_for_memory": "Фунікулер у Києві 14 грудня працює 07:00-22:00, проїзд 8 грн.",
                "key_facts": ["14 грудня", "07:00-22:00", "8 грн"],
                "image_prompt_json": {
                    "subject": "Kyiv funicular cabin climbing a scenic green slope in daylight",
                    "environment": "Historic Kyiv hillside overlooking Podil",
                    "style": "Editorial photojournalism, crisp natural colors, no text, no logos",
                    "lighting": "Clear morning daylight",
                    "aspect_ratio": "16:9",
                },
            }
            factcheck_response = {
                "verdict": "APPROVE",
                "legal_status_verified": True,
                "issues": [],
                "revised_headline": None,
                "revised_body_html": None,
                "revised_takeaway_html": None,
                "sanitized_image_prompt_json": editor_response["image_prompt_json"],
            }

            mock_llm = MagicMock()
            mock_llm.complete_json.side_effect = [editor_response, factcheck_response]

            with (
                patch.dict("os.environ", {"DEEPSEEK_API_KEY": "sk-test-only", "IMAGE_GEN_PROVIDER": "none"}),
                patch("bot.DeepSeekJSONClient", return_value=mock_llm),
                patch("bot.scrape_sources", return_value=([fake_item], [])),
                patch.object(bot.TelegramPublisher, "send_photo") as mock_send,
            ):
                rc = bot.run_pipeline(
                    state_path=str(state_path),
                    mode="regular",
                    dry_run=True,
                    force=True,
                )

            self.assertEqual(rc, 0)
            mock_send.assert_not_called()
            # Ensure state file was untouched during dry-run
            self.assertEqual(state_path.read_text(encoding="utf-8"), initial_json)

    def test_telegram_publisher_guards_1024_and_handles_429_retry_after(self) -> None:
        photo = media.render_pillow_fallback_card(
            headline="Тест публікатора",
            rubric="kyiv_utility",
            source_label="@KyivCityOfficial",
        )
        pub = bot.TelegramPublisher("123:FAKE_TOKEN", "@kyiv_plan")

        # 1. Caption > 1024 visible chars must be rejected before any HTTP call
        with self.assertRaises(ValueError):
            pub.send_photo(photo, "А" * 1025)

        # 2. 429 Too Many Requests must respect retry_after and succeed on retry
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.json.return_value = {"ok": False, "parameters": {"retry_after": 0.01}}

        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.json.return_value = {"ok": True, "result": {"message_id": 4242}}

        mock_client = MagicMock()
        mock_client.post.side_effect = [resp_429, resp_200]
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_client
        mock_cm.__exit__.return_value = False

        with patch("bot.httpx.Client", return_value=mock_cm), patch("bot.time.sleep") as mock_sleep:
            result = pub.send_photo(photo, "🏙 <b>Тестовий пост</b>\n\nПеревірка ретраю 429.")

        self.assertTrue(result["ok"])
        self.assertEqual(result["message_id"], 4242)
        self.assertEqual(mock_client.post.call_count, 2)
        mock_sleep.assert_called_once()

    def test_four_consecutive_429_raises_runtime_error_and_supports_draft_thread(self) -> None:
        photo = media.render_pillow_fallback_card(
            headline="Тест 4x429 і предмодерації",
            rubric="kyiv_utility",
            source_label="@KyivCityOfficial",
        )
        pub = bot.TelegramPublisher(
            "123:FAKE_TOKEN",
            "@kyiv_plan",
            draft_chat_id="-100999888777",
            message_thread_id=42,
        )

        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.json.return_value = {"ok": False, "parameters": {"retry_after": 0.01}}

        mock_client = MagicMock()
        mock_client.post.return_value = resp_429
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_client
        mock_cm.__exit__.return_value = False

        with patch("bot.httpx.Client", return_value=mock_cm), patch("bot.time.sleep") as mock_sleep:
            with self.assertRaises(RuntimeError) as ctx:
                pub.send_photo(photo, "<b>Тест</b>", attempts=4)

        self.assertIn("429", str(ctx.exception))
        self.assertEqual(mock_client.post.call_count, 4)
        # Should sleep only between attempts (3 times for 4 attempts), not after the final failure
        self.assertEqual(mock_sleep.call_count, 3)
        sent_data = mock_client.post.call_args.kwargs["data"]
        self.assertEqual(sent_data["chat_id"], "-100999888777")
        self.assertEqual(sent_data["message_thread_id"], 42)

    def test_process_digest_rejects_empty_body_and_validates_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.load()
            fake_items = [
                {
                    "item_id": "suspilnenews/1",
                    "source": "suspilnenews",
                    "source_label": "@suspilnenews",
                    "rubric": "kyiv_digest",
                    "region": "kyiv",
                    "url": "https://t.me/suspilnenews/1",
                    "title": "Новина",
                    "raw_text": "Детальна новина дня для дайджесту Києва.",
                    "published_at": to_iso_utc(datetime.now(timezone.utc) - timedelta(minutes=10)),
                    "image_url": None,
                    "has_valid_photo": False,
                }
            ]
            mock_llm = MagicMock()
            mock_llm.complete_json.side_effect = [
                {"headline": "Дайджест", "body_html": "", "takeaway_html": "Висновок"},
                {"verdict": "APPROVE", "issues": []},
            ]
            res = bot.process_digest_batch(
                items=fake_items,
                digest_slot="morning_0655",
                store=store,
                llm=mock_llm,
            )
            self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
