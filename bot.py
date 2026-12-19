"""Main orchestrator and Telegram Bot API publisher for Київ.PLAN."""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from openai import OpenAI

from media import PreparedPhoto, prepare_post_photo
from prompts import (
    BRAND_NAME,
    HARD_MAX_CHARS,
    TELEGRAM_CAPTION_LIMIT,
    assemble_caption_html,
    build_compression_messages,
    build_digest_messages,
    build_editor_messages,
    build_factcheck_messages,
    ensure_safe_image_prompt,
    validate_telegram_html,
    visible_length,
)
from scraper import resolve_item_photo, scrape_sources
from state_store import KYIV_TZ, StateCorruptionError, StateStore, utc_now

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("kyiv_plan.bot")


def _get_env(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name)
        if val is not None and val.strip():
            return val.strip()
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


class DeepSeekJSONClient:
    """Thin resilient wrapper over DeepSeek API (deepseek-chat, strict json_object)."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
    ) -> None:
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY is required")
        self.model = model
        self.client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=45.0,
            max_retries=0,
        )

    def complete_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 1200,
        attempts: int = 3,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                content = response.choices[0].message.content or ""
                parsed = json.loads(content)
                if not isinstance(parsed, dict):
                    raise ValueError("DeepSeek returned non-object JSON")
                return parsed
            except Exception as exc:
                last_exc = exc
                status_code = getattr(exc, "status_code", None)
                if status_code in (401, 402, 403):
                    # Auth/balance error — do not retry blindly
                    raise
                logger.warning("DeepSeek JSON call attempt %d/%d failed: %s", attempt, attempts, type(exc).__name__)
                if attempt < attempts:
                    time.sleep((2.0 * attempt) + random.uniform(0.3, 1.0))
        assert last_exc is not None
        raise last_exc


class TelegramPublisher:
    """Telegram Bot API publisher strictly using sendPhoto (parse_mode=HTML) + InputFile."""

    def __init__(
        self,
        bot_token: str,
        channel_id: str,
        admin_id: str | None = None,
        draft_chat_id: str | None = None,
        message_thread_id: int | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.channel_id = channel_id
        self.draft_chat_id = (draft_chat_id or "").strip() or None
        self.target_chat_id = self.draft_chat_id or channel_id
        self.message_thread_id = message_thread_id
        self.admin_id = (admin_id or "").strip() or None
        self.api_base = f"https://api.telegram.org/bot{bot_token}"

    def _safe_error_message(self, text: str) -> str:
        """Ensure bot token can never leak into logs or admin alerts."""
        if self.bot_token:
            return text.replace(self.bot_token, "***REDACTED***")
        return text

    def send_photo(self, photo: PreparedPhoto, caption_html: str, attempts: int = 4) -> dict[str, Any]:
        ok, errors = validate_telegram_html(caption_html)
        if not ok:
            raise ValueError(f"Caption failed Telegram HTML validation: {'; '.join(errors)}")

        vis_len = visible_length(caption_html)
        if vis_len > TELEGRAM_CAPTION_LIMIT:
            raise ValueError(f"Caption visible length {vis_len} exceeds 1024 limit")

        if not self.bot_token or not self.target_chat_id:
            raise ValueError("TG_BOT_TOKEN and TG_CHANNEL_ID (or TG_DRAFT_CHAT_ID) are required for live publishing")

        url = f"{self.api_base}/sendPhoto"
        data: dict[str, Any] = {
            "chat_id": self.target_chat_id,
            "caption": caption_html,
            "parse_mode": "HTML",
        }
        if self.message_thread_id is not None:
            data["message_thread_id"] = self.message_thread_id
        files = {
            "photo": (photo.filename, photo.data, photo.mime_type),
        }

        last_exc: Exception | None = None
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=8.0)) as client:
            for attempt in range(1, attempts + 1):
                try:
                    resp = client.post(url, data=data, files=files)
                    if resp.status_code == 429:
                        payload = resp.json()
                        retry_after = float(payload.get("parameters", {}).get("retry_after", 5))
                        last_exc = RuntimeError(
                            f"Telegram 429 Too Many Requests after attempt {attempt}/{attempts} "
                            f"(retry_after={retry_after}s)"
                        )
                        if attempt < attempts:
                            sleep_sec = retry_after + random.uniform(0.5, 1.5)
                            logger.warning("Telegram 429 rate limit: sleeping %.1fs", sleep_sec)
                            time.sleep(sleep_sec)
                        continue

                    if resp.status_code in (401, 403):
                        raise PermissionError(
                            f"Telegram auth/permission error {resp.status_code}: {self._safe_error_message(resp.text)}"
                        )

                    if resp.status_code == 400:
                        raise ValueError(
                            f"Telegram 400 Bad Request: {self._safe_error_message(resp.text)}"
                        )

                    if resp.status_code >= 500:
                        raise RuntimeError(f"Telegram server error {resp.status_code}")

                    payload = resp.json()
                    if not payload.get("ok"):
                        raise RuntimeError(f"Telegram API error: {self._safe_error_message(str(payload))}")

                    message_id = payload.get("result", {}).get("message_id")
                    return {
                        "ok": True,
                        "message_id": message_id,
                        "chat_id": self.target_chat_id,
                        "is_draft": bool(self.draft_chat_id),
                        "message_thread_id": self.message_thread_id,
                        "photo_source": photo.photo_source,
                    }
                except (PermissionError, ValueError):
                    raise
                except Exception as exc:
                    last_exc = exc
                    logger.warning(
                        "Telegram sendPhoto attempt %d/%d failed: %s",
                        attempt,
                        attempts,
                        self._safe_error_message(str(exc)),
                    )
                    if attempt < attempts:
                        time.sleep((2 ** attempt) + random.uniform(0.3, 1.0))

        assert last_exc is not None
        raise last_exc

    def send_admin_alert(self, message: str, store: StateStore | None = None) -> bool:
        if not self.bot_token or not self.admin_id:
            return False
        if store and not store.can_send_alert():
            logger.info("Admin alert suppressed by 1h cooldown")
            return False

        safe_msg = self._safe_error_message(message)[:3500]
        try:
            with httpx.Client(timeout=httpx.Timeout(12.0, connect=5.0)) as client:
                resp = client.post(
                    f"{self.api_base}/sendMessage",
                    data={"chat_id": self.admin_id, "text": f"⚠️ [{BRAND_NAME}] {safe_msg}"},
                )
                if resp.status_code == 200 and resp.json().get("ok"):
                    if store:
                        store.mark_alert_sent()
                    return True
        except Exception as exc:
            logger.warning("Failed to deliver admin alert: %s", self._safe_error_message(str(exc)))
        return False


def _ensure_within_850_chars(
    *,
    llm: DeepSeekJSONClient,
    headline: str,
    body_html: str,
    takeaway_html: str,
    source_label: str,
    source_url: str,
    rubric: str,
    header_emoji: str | None,
) -> tuple[str, str, str, str]:
    """
    Assemble caption and enforce <= 850 visible chars via a 2nd DeepSeek compression pass
    instead of crude string slicing.
    """
    caption = assemble_caption_html(
        headline=headline,
        body_html=body_html,
        takeaway_html=takeaway_html,
        source_name=source_label,
        source_url=source_url,
        rubric=rubric,
        header_emoji=header_emoji,
    )
    vis_len = visible_length(caption)
    if vis_len <= HARD_MAX_CHARS:
        return headline, body_html, takeaway_html, caption

    logger.info("Draft visible length %d > %d: running 2nd DeepSeek compression pass", vis_len, HARD_MAX_CHARS)
    compressed = llm.complete_json(
        build_compression_messages(
            headline=headline,
            body_html=body_html,
            takeaway_html=takeaway_html,
            current_visible_len=vis_len,
            target_max_chars=580,
        ),
        temperature=0.1,
        max_tokens=900,
    )
    new_headline = str(compressed.get("headline") or headline).strip()
    new_body = str(compressed.get("body_html") or body_html).strip()
    new_takeaway = str(compressed.get("takeaway_html") or takeaway_html).strip()

    new_caption = assemble_caption_html(
        headline=new_headline,
        body_html=new_body,
        takeaway_html=new_takeaway,
        source_name=source_label,
        source_url=source_url,
        rubric=rubric,
        header_emoji=header_emoji,
    )
    new_vis_len = visible_length(new_caption)
    if new_vis_len > HARD_MAX_CHARS:
        raise ValueError(
            f"Caption still exceeds {HARD_MAX_CHARS} visible chars after 2nd compression pass ({new_vis_len})"
        )
    return new_headline, new_body, new_takeaway, new_caption


def process_single_candidate(
    *,
    item: dict[str, Any],
    store: StateStore,
    llm: DeepSeekJSONClient,
) -> dict[str, Any] | None:
    """Run lazy photo check -> Editor -> Fact-Checker -> 850-char Compression Guard -> HTML Formatter."""
    resolve_item_photo(item)
    editor_out = llm.complete_json(
        build_editor_messages(item=item, published_36h=store.get_published_context_for_llm()),
        temperature=0.3,
    )

    dedup_status = str(editor_out.get("dedup_status", "NEW")).upper()
    if dedup_status == "DUPLICATE":
        logger.info("Skipping DUPLICATE item %s (of %s)", item["item_id"], editor_out.get("duplicate_of_id"))
        store.mark_seen(item["url"], item["item_id"])
        return None

    fact_out = llm.complete_json(
        build_factcheck_messages(
            raw_source_text=item["raw_text"],
            draft=editor_out,
            rubric=item["rubric"],
        ),
        temperature=0.1,
    )

    verdict = str(fact_out.get("verdict", "REJECT")).upper()
    if verdict == "REJECT":
        logger.info("Fact-checker REJECTED %s: %s", item["item_id"], fact_out.get("issues"))
        store.mark_seen(item["url"], item["item_id"])
        return None

    headline = str(editor_out.get("headline") or item["title"]).strip()
    body_html = str(editor_out.get("body_html") or "").strip()
    takeaway_html = str(editor_out.get("takeaway_html") or "").strip()

    if verdict == "REVISE":
        headline = str(fact_out.get("revised_headline") or headline).strip()
        body_html = str(fact_out.get("revised_body_html") or body_html).strip()
        takeaway_html = str(fact_out.get("revised_takeaway_html") or takeaway_html).strip()

    if not body_html:
        store.mark_seen(item["url"], item["item_id"])
        return None

    headline, body_html, takeaway_html, caption_html = _ensure_within_850_chars(
        llm=llm,
        headline=headline,
        body_html=body_html,
        takeaway_html=takeaway_html,
        source_label=item["source_label"],
        source_url=item["url"],
        rubric=item["rubric"],
        header_emoji=editor_out.get("header_emoji"),
    )

    ok, html_errors = validate_telegram_html(caption_html)
    if not ok:
        raise ValueError(f"Formatted caption failed HTML validation: {html_errors}")

    sanitized_prompt = None
    if not item.get("has_valid_photo"):
        sanitized_prompt = ensure_safe_image_prompt(
            fact_out.get("sanitized_image_prompt_json") or editor_out.get("image_prompt_json"),
            fallback_topic=item["rubric"],
        )

    return {
        "item": item,
        "dedup_status": dedup_status,
        "headline": headline,
        "caption_html": caption_html,
        "visible_chars": visible_length(caption_html),
        "summary": str(editor_out.get("summary_for_memory") or headline)[:260],
        "sanitized_image_prompt_json": sanitized_prompt,
    }


def process_digest_batch(
    *,
    items: list[dict[str, Any]],
    digest_slot: str,
    store: StateStore,
    llm: DeepSeekJSONClient,
) -> dict[str, Any] | None:
    if not items:
        return None

    kyiv_date = utc_now().astimezone(KYIV_TZ).strftime("%d.%m.%Y")
    photo_item: dict[str, Any] | None = None
    for it in items:
        resolve_item_photo(it)
        if it.get("has_valid_photo") and it.get("image_url"):
            photo_item = it
            break
    has_photo = photo_item is not None

    editor_out = llm.complete_json(
        build_digest_messages(
            items=items,
            digest_slot=digest_slot,
            kyiv_date=kyiv_date,
            published_36h=store.get_published_context_for_llm(),
            has_valid_photo=has_photo,
        ),
        temperature=0.3,
    )

    combined_source_text = "\n\n---\n\n".join(it["raw_text"][:900] for it in items[:10])
    fact_out = llm.complete_json(
        build_factcheck_messages(
            raw_source_text=combined_source_text,
            draft=editor_out,
            rubric="kyiv_digest",
        ),
        temperature=0.1,
    )
    if str(fact_out.get("verdict", "APPROVE")).upper() == "REJECT":
        logger.warning("Digest rejected by fact-checker: %s", fact_out.get("issues"))
        return None

    headline = str(fact_out.get("revised_headline") or editor_out.get("headline") or f"Дайджест Києва • {kyiv_date}").strip()
    body_html = str(fact_out.get("revised_body_html") or editor_out.get("body_html") or "").strip()
    takeaway_html = str(fact_out.get("revised_takeaway_html") or editor_out.get("takeaway_html") or "").strip()

    if not body_html:
        logger.warning("Digest rejected: empty body_html from LLM")
        return None

    anchor = items[0]
    headline, body_html, takeaway_html, caption_html = _ensure_within_850_chars(
        llm=llm,
        headline=headline,
        body_html=body_html,
        takeaway_html=takeaway_html,
        source_label=anchor["source_label"],
        source_url="https://t.me/suspilnenews",
        rubric="kyiv_digest",
        header_emoji=editor_out.get("header_emoji"),
    )

    ok, html_errors = validate_telegram_html(caption_html)
    if not ok:
        raise ValueError(f"Formatted digest caption failed HTML validation: {html_errors}")

    sanitized_prompt = None
    if not has_photo:
        sanitized_prompt = ensure_safe_image_prompt(
            fact_out.get("sanitized_image_prompt_json") or editor_out.get("image_prompt_json"),
            fallback_topic="Kyiv city peaceful skyline",
        )

    synthetic_item = {
        "item_id": f"digest:{utc_now().astimezone(KYIV_TZ).strftime('%Y-%m-%d')}:{digest_slot}",
        "source": "suspilnenews",
        "source_label": "@suspilnenews",
        "rubric": "kyiv_digest",
        "region": "kyiv",
        "url": "https://t.me/suspilnenews",
        "title": headline,
        "image_url": photo_item["image_url"] if photo_item else None,
        "has_valid_photo": has_photo,
    }

    return {
        "item": synthetic_item,
        "source_items": items,
        "digest_slot": digest_slot,
        "headline": headline,
        "caption_html": caption_html,
        "visible_chars": visible_length(caption_html),
        "summary": str(editor_out.get("summary_for_memory") or headline)[:260],
        "sanitized_image_prompt_json": sanitized_prompt,
    }


def run_pipeline(
    *,
    state_path: str = "data/state.json",
    mode: str = "auto",
    dry_run: bool = False,
    force: bool = False,
    max_candidates: int = 6,
) -> int:
    local_env = Path(__file__).resolve().parent / ".env"
    if local_env.is_file():
        load_dotenv(dotenv_path=local_env, override=False)

    tg_token = _get_env("TG_BOT_TOKEN", "TELEGRAM_BOT_TOKEN")
    tg_channel = _get_env("TG_CHANNEL_ID", "TELEGRAM_CHANNEL_ID", default="@kyiv_plan")
    tg_draft_chat_id = _get_env("TG_DRAFT_CHAT_ID")
    tg_thread_raw = _get_env("TG_MESSAGE_THREAD_ID")
    tg_thread_id: int | None = None
    if tg_thread_raw:
        try:
            tg_thread_id = int(tg_thread_raw)
        except ValueError:
            logger.warning("Invalid TG_MESSAGE_THREAD_ID ignored: %r", tg_thread_raw)
    admin_id = _get_env("ADMIN_ID")
    deepseek_key = _get_env("DEEPSEEK_API_KEY")
    deepseek_url = _get_env("DEEPSEEK_BASE_URL", default="https://api.deepseek.com")
    deepseek_model = _get_env("DEEPSEEK_MODEL", default="deepseek-chat")

    publisher = TelegramPublisher(
        tg_token,
        tg_channel,
        admin_id,
        draft_chat_id=tg_draft_chat_id,
        message_thread_id=tg_thread_id,
    )
    store = StateStore(state_path)

    try:
        store.load()
    except StateCorruptionError as exc:
        logger.error("Corrupted state file: %s", exc)
        if not dry_run:
            publisher.send_admin_alert(f"Пошкоджено {state_path}: {exc}")
        return 2

    decision = store.evaluate_schedule(
        mode=mode,
        force=force,
        min_interval_minutes=_env_int("MIN_POST_INTERVAL_MINUTES", 25),
        max_posts_per_day=_env_int("MAX_POSTS_PER_DAY", 22),
        quiet_start_hour=_env_int("QUIET_HOURS_START", 23),
        quiet_end_hour=_env_int("QUIET_HOURS_END", 7),
        quiet_end_minute=_env_int("QUIET_HOURS_END_MINUTE", 0),
    )
    logger.info("Schedule decision: mode=%s should_run=%s (%s)", decision.mode, decision.should_run, decision.reason)
    if not decision.should_run:
        # Avoid touching state.json on skip so quiet hours do not produce noisy git commits
        return 0

    if not deepseek_key:
        logger.error("DEEPSEEK_API_KEY is not configured")
        return 1

    llm = DeepSeekJSONClient(api_key=deepseek_key, base_url=deepseek_url, model=deepseek_model)

    rubrics = ["kyiv_digest"] if decision.mode == "digest" else ["kyiv_utility", "ua_laws", "ua_business"]
    items, scrape_errors = scrape_sources(
        rubrics=rubrics,
        seen_urls=store.state.get("seen_urls", {}),
        validate_photos=False,
    )

    if len(scrape_errors) == len(rubrics):
        msg = "Усі джерела недоступні під час прогону: " + "; ".join(scrape_errors)
        logger.error(msg)
        if not dry_run:
            publisher.send_admin_alert(msg, store=store)
            store.save()
        return 1

    if not items:
        logger.info("No new unseen items found across %s", rubrics)
        if not dry_run:
            store.save()
        return 0

    ready_post: dict[str, Any] | None = None
    try:
        if decision.mode == "digest":
            ready_post = process_digest_batch(
                items=items,
                digest_slot=decision.digest_slot or "morning_0655",
                store=store,
                llm=llm,
            )
        else:
            prioritized = store.prioritize_candidates(items)
            for candidate in prioritized[:max_candidates]:
                try:
                    result = process_single_candidate(item=candidate, store=store, llm=llm)
                    if result is not None:
                        ready_post = result
                        break
                except ValueError as exc:
                    logger.warning("Candidate %s skipped due to editorial/HTML guard: %s", candidate["item_id"], exc)
                    store.mark_seen(candidate["url"], candidate["item_id"])
    except Exception as exc:
        logger.error("LLM pipeline critical error: %s", exc)
        if not dry_run:
            publisher.send_admin_alert(f"Помилка DeepSeek пайплайну: {type(exc).__name__}: {exc}", store=store)
            store.save()
        return 1

    if not ready_post:
        logger.info("No candidate approved for publication in this run")
        if not dry_run:
            store.save()
        return 0

    target_item = ready_post["item"]
    photo = prepare_post_photo(
        image_url=target_item.get("image_url"),
        referer=target_item.get("url"),
        image_prompt_json=ready_post.get("sanitized_image_prompt_json"),
        headline=ready_post["headline"],
        rubric=target_item["rubric"],
        source_label=target_item["source_label"],
    )

    if dry_run:
        logger.info(
            "[DRY-RUN] Would publish to %s (draft=%s, thread=%s) | rubric=%s | visible_chars=%d | photo_source=%s (%d bytes)",
            publisher.target_chat_id,
            bool(publisher.draft_chat_id),
            publisher.message_thread_id,
            target_item["rubric"],
            ready_post["visible_chars"],
            photo.photo_source,
            len(photo.data),
        )
        print("\n=== DRY-RUN CAPTION (HTML) ===\n")
        print(ready_post["caption_html"])
        print(f"\n=== META: visible_chars={ready_post['visible_chars']} | photo={photo.photo_source} ===\n")
        return 0

    try:
        pub_res = publisher.send_photo(photo, ready_post["caption_html"])
    except Exception as exc:
        logger.error("Publication failed: %s", exc)
        publisher.send_admin_alert(
            f"Збій sendPhoto ({target_item['rubric']} / {target_item['item_id']}): {type(exc).__name__}: {exc}",
            store=store,
        )
        store.save()
        return 1

    store.record_publication(
        item_id=target_item["item_id"],
        source=target_item["source"],
        rubric=target_item["rubric"],
        url=target_item["url"],
        title=ready_post["headline"],
        summary=ready_post["summary"],
        telegram_message_id=pub_res.get("message_id"),
        photo_source=photo.photo_source,
        digest_slot=ready_post.get("digest_slot"),
    )
    if ready_post.get("source_items"):
        for src_it in ready_post["source_items"]:
            store.mark_seen(src_it["url"], src_it["item_id"])

    if int(store.state.get("consecutive_pillow_fallbacks", 0)) >= 3:
        publisher.send_admin_alert(
            "Pillow fallback спрацював 3+ рази поспіль — перевірте провайдер генерації зображень.",
            store=store,
        )

    store.save()
    logger.info(
        "Published message_id=%s | rubric=%s | visible_chars=%d | photo=%s | quota=%s",
        pub_res.get("message_id"),
        target_item["rubric"],
        ready_post["visible_chars"],
        photo.photo_source,
        store.state.get("quota_stats"),
    )
    return 0


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"{BRAND_NAME} Telegram news automation bot")
    parser.add_argument("--state", default="data/state.json", help="Path to state.json")
    parser.add_argument("--mode", choices=("auto", "regular", "digest"), default="auto", help="Run mode")
    parser.add_argument("--dry-run", action="store_true", help="Do not post to Telegram or modify state.json")
    parser.add_argument("--force", action="store_true", help="Bypass quiet hours / cooldown / daily cap")
    parser.add_argument("--max-candidates", type=int, default=6, help="Max candidates to evaluate per run")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    dry_run = args.dry_run or _env_bool("DRY_RUN", False)
    return run_pipeline(
        state_path=args.state,
        mode=args.mode,
        dry_run=dry_run,
        force=args.force,
        max_candidates=args.max_candidates,
    )


if __name__ == "__main__":
    sys.exit(main())
