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


if __name__ == "__main__":
    unittest.main(verbosity=2)
