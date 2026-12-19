"""RSS and public t.me/s/ web scraper for Київ.PLAN (no MTProto required)."""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import httpx
from bs4 import BeautifulSoup

from state_store import KYIV_TZ, RETENTION_HOURS, parse_iso_utc, to_iso_utc, utc_now

logger = logging.getLogger("kyiv_plan.scraper")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "yclid",
    "ref",
}

BG_IMAGE_RE = re.compile(r"background-image\s*:\s*url\(['\"]?(https?://[^'\"\)]+)['\"]?\)", re.IGNORECASE)

STALE_ALERT_MAX_AGE_MINUTES = 25

_AIR_RAID_ALERT_RE = re.compile(
    r"(?:повітрян\w+\s+тривог|відбій\s+повітрян\w+\s+тривог|ракетн\w+\s+(?:загроз|небезпек)|"
    r"дрон\w+\s+(?:загроз|небезпек)|загроз\w+\s+(?:балістик|ударн\w+\s+бпла)|"
    r"прямуйте\s+(?:до|в)\s+укрит|прой(?:діть|ти)\s+(?:до|в)\s+укрит|укрит\w+\s+цивільн\w+\s+захист)",
    re.IGNORECASE,
)
_MINUTE_OF_SILENCE_RE = re.compile(
    r"(?:загальнонаціональн\w+\s+хвилин\w+\s+мовчання|хвилин\w+\s+мовчання\s+о\s+0?9[:.]00|"
    r"щоденн\w+\s+хвилин\w+\s+мовчання|0?9[:.]00\s*[—–-]\s*(?:загальнонаціональн\w+\s+)?хвилин\w+\s+мовчання)",
    re.IGNORECASE,
)
_DOMESTIC_CRIME_RE = re.compile(
    r"(?:стрілянин\w*|застрели\w+|заріза\w+|ножов\w+\s+поранен|убивств\w*|вбивств\w*|"
    r"поліція\s+(?:шукає|розшукує)\s+стрілка|розбійн\w+\s+напад|зґвалтуван\w+|"
    r"смертельн\w+\s+дтп|наркопритон|затримали\s+закладчик)",
    re.IGNORECASE,
)
_KYIV_MENTION_RE = re.compile(r"(?:київ|києв|столиц|київщин)", re.IGNORECASE)
_LEGAL_POLICY_EXEMPT_RE = re.compile(
    r"(?:законопроєкт|верховн\w+\s+суд|кпк|кку|кримінальн\w+\s+кодекс|зміни\s+до\s+закону|постанова\s+кму)",
    re.IGNORECASE,
)

SOURCES: dict[str, dict[str, str]] = {
    "kyiv_utility": {
        "type": "telegram_web",
        "source": "KyivCityOfficial",
        "source_label": "@KyivCityOfficial",
        "url": "https://t.me/s/KyivCityOfficial",
        "rubric": "kyiv_utility",
        "region": "kyiv",
    },
    "kyiv_digest": {
        "type": "telegram_web",
        "source": "suspilnenews",
        "source_label": "@suspilnenews",
        "url": "https://t.me/s/suspilnenews",
        "rubric": "kyiv_digest",
        "region": "kyiv",
    },
    "ua_laws": {
        "type": "rss",
        "source": "sud.ua",
        "source_label": "sud.ua",
        "url": "https://sud.ua/rss/rss_news_uk.xml",
        "rubric": "ua_laws",
        "region": "ukraine",
    },
    "ua_business": {
        "type": "rss",
        "source": "epravda.com.ua",
        "source_label": "Економічна правда",
        "url": "https://www.epravda.com.ua/rss/",
        "rubric": "ua_business",
        "region": "ukraine",
    },
}


def normalize_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    filtered_query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k.lower() not in TRACKING_QUERY_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered_query), ""))


def _extract_entry_datetime(entry: Any, fallback_now: datetime) -> datetime:
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None) or (entry.get(attr) if isinstance(entry, dict) else None)
        if parsed:
            try:
                return datetime(*parsed[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    for attr in ("published", "updated"):
        raw = getattr(entry, attr, None) or (entry.get(attr) if isinstance(entry, dict) else None)
        if raw:
            try:
                dt = parsedate_to_datetime(str(raw))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                dt_iso = parse_iso_utc(str(raw))
                if dt_iso:
                    return dt_iso
    return fallback_now


def _extract_rss_image_url(entry: Any, base_url: str) -> str | None:
    # 1. Enclosures
    for enc in entry.get("enclosures", []) or []:
        href = enc.get("href") or enc.get("url")
        mime = (enc.get("type") or "").lower()
        if href and (mime.startswith("image/") or re.search(r"\.(?:jpe?g|png|webp)(?:\?|$)", href, re.I)):
            return urljoin(base_url, href)

    # 2. media:content / media:thumbnail
    for key in ("media_content", "media_thumbnail"):
        for media in entry.get(key, []) or []:
            href = media.get("url")
            mime = (media.get("type") or "").lower()
            if href and (not mime or mime.startswith("image/")):
                return urljoin(base_url, href)

    # 3. Embedded <img> inside summary/content HTML
    html_blobs = [entry.get("summary", "")]
    for content_item in entry.get("content", []) or []:
        html_blobs.append(content_item.get("value", ""))

    for blob in html_blobs:
        if not blob or "<img" not in blob.lower():
            continue
        soup = BeautifulSoup(blob, "html.parser")
        img = soup.find("img", src=True)
        if img and img["src"]:
            src = str(img["src"]).strip()
            if not src.startswith("data:"):
                return urljoin(base_url, src)
    return None


def parse_rss_bytes(
    xml_bytes: bytes,
    *,
    source_cfg: dict[str, str],
    now: datetime | None = None,
    max_items: int = 20,
) -> list[dict[str, Any]]:
    """Pure RSS XML parser into normalized candidate dictionaries."""
    now_utc = now.astimezone(timezone.utc) if now else utc_now()
    cutoff = now_utc - timedelta(hours=RETENTION_HOURS)
    parsed = feedparser.parse(xml_bytes)
    results: list[dict[str, Any]] = []

    for entry in parsed.entries[:max_items]:
        raw_link = entry.get("link") or entry.get("id") or ""
        canonical = normalize_url(str(raw_link))
        if not canonical:
            continue

        published_dt = _extract_entry_datetime(entry, fallback_now=now_utc)
        if published_dt < cutoff:
            continue

        raw_title = BeautifulSoup(str(entry.get("title", "")), "html.parser").get_text(" ", strip=True)
        summary_html = str(entry.get("summary") or "")
        if not summary_html and entry.get("content"):
            summary_html = str(entry["content"][0].get("value", ""))
        raw_summary = BeautifulSoup(summary_html, "html.parser").get_text(" ", strip=True)

        combined_text = f"{raw_title}\n\n{raw_summary}".strip() if raw_summary else raw_title
        if len(combined_text) < 40:
            continue

        image_url = _extract_rss_image_url(entry, base_url=canonical)

        results.append(
            {
                "item_id": canonical,
                "source": source_cfg["source"],
                "source_label": source_cfg["source_label"],
                "rubric": source_cfg["rubric"],
                "region": source_cfg["region"],
                "url": canonical,
                "title": raw_title[:240],
                "raw_text": combined_text,
                "published_at": to_iso_utc(published_dt),
                "image_url": image_url,
                "has_valid_photo": False,
            }
        )
    return results


def parse_telegram_web_html(
    html_text: str,
    *,
    source_cfg: dict[str, str],
    now: datetime | None = None,
    max_items: int = 20,
) -> list[dict[str, Any]]:
    """Pure parser for https://t.me/s/<channel> pages using data-post IDs (no MTProto)."""
    now_utc = now.astimezone(timezone.utc) if now else utc_now()
    cutoff = now_utc - timedelta(hours=RETENTION_HOURS)
    soup = BeautifulSoup(html_text, "html.parser")
    message_nodes = soup.select(".tgme_widget_message[data-post]")
    results: list[dict[str, Any]] = []

    for msg in reversed(message_nodes):
        if len(results) >= max_items:
            break
        # Skip service messages (pinned, channel photo changed, etc.)
        if "service_message" in (msg.get("class") or []):
            continue

        data_post = str(msg.get("data-post", "")).strip()
        if not data_post or "/" not in data_post:
            continue

        text_node = msg.select_one(".tgme_widget_message_text")
        if not text_node:
            continue

        # Convert <br> tags into newlines before extracting text
        for br in text_node.find_all("br"):
            br.replace_with("\n")
        raw_text = text_node.get_text("", strip=False)
        raw_text = re.sub(r"\n{3,}", "\n\n", raw_text).strip()
        if len(raw_text) < 45:
            continue

        time_node = msg.select_one("time[datetime]")
        published_dt = parse_iso_utc(str(time_node.get("datetime"))) if time_node else None
        if published_dt is None:
            published_dt = now_utc
        if published_dt < cutoff:
            continue

        # Extract any working photo URL (photo wrap, video thumb, or link preview image)
        image_url: str | None = None
        for selector in (
            ".tgme_widget_message_photo_wrap",
            ".tgme_widget_message_video_thumb",
            ".link_preview_image",
        ):
            el = msg.select_one(selector)
            if el and el.get("style"):
                match = BG_IMAGE_RE.search(str(el["style"]))
                if match:
                    image_url = match.group(1).strip()
                    break
        if not image_url:
            for img in msg.select(".tgme_widget_message_bubble img[src]"):
                # Never treat channel/author avatars or inline emoji images as post media
                if img.find_parent(class_="tgme_widget_message_user_photo") or img.find_parent(
                    class_="tgme_widget_message_author"
                ):
                    continue
                src = str(img.get("src", "")).strip()
                if src and not src.startswith("data:") and "emoji" not in src.lower():
                    image_url = src
                    break

        first_line = next((line.strip() for line in raw_text.splitlines() if line.strip()), raw_text[:120])
        canonical_url = f"https://t.me/{data_post}"

        results.append(
            {
                "item_id": data_post,
                "source": source_cfg["source"],
                "source_label": source_cfg["source_label"],
                "rubric": source_cfg["rubric"],
                "region": source_cfg["region"],
                "url": canonical_url,
                "title": first_line[:240],
                "raw_text": raw_text,
                "published_at": to_iso_utc(published_dt),
                "image_url": image_url,
                "has_valid_photo": False,
            }
        )
    return results


def _http_get_with_retry(client: httpx.Client, url: str, attempts: int = 3) -> httpx.Response:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            resp = client.get(url)
            if resp.status_code >= 500 and attempt < attempts:
                time.sleep(1.5 * attempt)
                continue
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(1.5 * attempt)
    assert last_exc is not None
    raise last_exc


def extract_og_image(client: httpx.Client, article_url: str) -> str | None:
    """Fallback lookup for og:image / twitter:image on RSS article page."""
    try:
        resp = client.get(article_url, timeout=8.0)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text[:80000], "html.parser")
        for attr_name, attr_val in (("property", "og:image"), ("name", "twitter:image")):
            tag = soup.find("meta", attrs={attr_name: attr_val})
            if tag and tag.get("content"):
                return urljoin(article_url, str(tag["content"]).strip())
    except Exception:
        return None
    return None


def validate_image_url(client: httpx.Client, image_url: str | None, referer: str | None = None) -> bool:
    """Check whether image_url resolves to a real image of any working size (rejecting 1x1 trackers/SVGs)."""
    if not image_url or not image_url.startswith(("http://", "https://")):
        return False

    headers = {"User-Agent": USER_AGENT}
    if referer:
        headers["Referer"] = referer

    try:
        resp = client.head(image_url, headers=headers, timeout=8.0)
        if resp.status_code in (403, 405) or resp.status_code >= 400:
            with client.stream("GET", image_url, headers=headers, timeout=10.0) as stream_resp:
                if stream_resp.status_code != 200:
                    return False
                ctype = (stream_resp.headers.get("content-type") or "").lower()
                if not ctype.startswith("image/") or "svg" in ctype or "icon" in ctype:
                    return False
                clen = stream_resp.headers.get("content-length")
                if clen and clen.isdigit():
                    size = int(clen)
                    return 1024 < size <= 10 * 1024 * 1024
                chunk = next(stream_resp.iter_bytes(chunk_size=2048), b"")
                return len(chunk) > 512

        if resp.status_code != 200:
            return False
        ctype = (resp.headers.get("content-type") or "").lower()
        if not ctype.startswith("image/") or "svg" in ctype or "icon" in ctype:
            return False
        clen = resp.headers.get("content-length")
        if clen and clen.isdigit():
            size = int(clen)
            return 1024 < size <= 10 * 1024 * 1024
        return True
    except Exception:
        return False


def is_junk_or_stale_item(
    item: dict[str, Any],
    *,
    now: datetime | None = None,
    max_alert_age_minutes: int = STALE_ALERT_MAX_AGE_MINUTES,
) -> tuple[bool, str]:
    """Pre-LLM noise filter: stale air-raid alerts (>25m), off-hour ritual posts, off-topic domestic crime."""
    now_utc = now.astimezone(timezone.utc) if now else utc_now()
    now_kyiv = now_utc.astimezone(KYIV_TZ)
    rubric = str(item.get("rubric") or "")
    text = f"{item.get('title') or ''}\n{item.get('raw_text') or ''}".strip()

    # 1. Operational air-raid alerts / all-clear older than 25 minutes
    if rubric in ("kyiv_utility", "kyiv_digest") and len(text) < 700 and _AIR_RAID_ALERT_RE.search(text):
        pub_dt = parse_iso_utc(item.get("published_at"))
        if pub_dt is not None:
            age_min = (now_utc - pub_dt).total_seconds() / 60.0
            if age_min > max_alert_age_minutes:
                return True, f"stale_air_raid_alert ({age_min:.0f}m > {max_alert_age_minutes}m)"

    # 2. Daily ritual 09:00 minute-of-silence notices outside 08:45-09:15 Kyiv window
    if _MINUTE_OF_SILENCE_RE.search(text):
        hm = (now_kyiv.hour, now_kyiv.minute)
        if not ((8, 45) <= hm <= (9, 15)):
            return True, f"off_hour_minute_of_silence ({now_kyiv.strftime('%H:%M')} Kyiv)"

    # 3. Off-topic domestic crime blotter outside Kyiv (unless legal/policy precedent)
    if rubric in ("ua_laws", "ua_business") and _DOMESTIC_CRIME_RE.search(text):
        if not _KYIV_MENTION_RE.search(text) and not _LEGAL_POLICY_EXEMPT_RE.search(text):
            return True, "off_topic_domestic_crime_outside_kyiv"

    return False, ""


def filter_junk_items(
    items: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Split scraped items into (clean_items, rejected_with_reason)."""
    kept: list[dict[str, Any]] = []
    rejected: list[tuple[dict[str, Any], str]] = []
    for item in items:
        is_junk, reason = is_junk_or_stale_item(item, now=now)
        if is_junk:
            rejected.append((item, reason))
        else:
            kept.append(item)
    return kept, rejected


def resolve_item_photo(
    item: dict[str, Any],
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """
    Lazy photo resolution & HTTP validation for a single selected candidate.
    Avoids N+1 network requests across all scraped items.
    """
    if item.get("_photo_resolved"):
        return item

    def _run(http_client: httpx.Client) -> None:
        rubric = str(item.get("rubric") or "")
        cfg = SOURCES.get(rubric, {})
        if not item.get("image_url") and cfg.get("type") == "rss" and item.get("url"):
            item["image_url"] = extract_og_image(http_client, str(item["url"]))
        if item.get("image_url"):
            is_valid = validate_image_url(http_client, str(item["image_url"]), referer=item.get("url"))
            item["has_valid_photo"] = is_valid
            if not is_valid:
                item["image_url"] = None
        else:
            item["has_valid_photo"] = False
        item["_photo_resolved"] = True

    if client is not None:
        _run(client)
    else:
        timeout = httpx.Timeout(12.0, connect=5.0)
        with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=timeout) as local_client:
            _run(local_client)
    return item


def scrape_sources(
    *,
    rubrics: list[str],
    seen_urls: dict[str, str],
    validate_photos: bool = False,
    max_items_per_source: int = 15,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Fetch, normalize, and pre-filter unseen items from requested rubrics.
    Photo validation is lazy by default (validate_photos=False) to prevent N+1 HTTP calls.
    """
    items: list[dict[str, Any]] = []
    errors: list[str] = []

    timeout = httpx.Timeout(15.0, connect=6.0)
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=timeout) as client:
        for rubric in rubrics:
            cfg = SOURCES.get(rubric)
            if not cfg:
                continue
            try:
                resp = _http_get_with_retry(client, cfg["url"])
                if cfg["type"] == "rss":
                    parsed_items = parse_rss_bytes(
                        resp.content, source_cfg=cfg, now=now, max_items=max_items_per_source
                    )
                else:
                    parsed_items = parse_telegram_web_html(
                        resp.text, source_cfg=cfg, now=now, max_items=max_items_per_source
                    )

                unseen = [
                    it
                    for it in parsed_items
                    if it["url"] not in seen_urls and it["item_id"] not in seen_urls
                ]
                clean_unseen, dropped = filter_junk_items(unseen, now=now)
                if dropped:
                    logger.info(
                        "Pre-filtered %d junk/stale items from %s: %s",
                        len(dropped),
                        cfg["source"],
                        ", ".join(f"{it['item_id']}({reason})" for it, reason in dropped[:5]),
                    )

                for it in clean_unseen:
                    if validate_photos:
                        resolve_item_photo(it, client=client)
                    items.append(it)

                logger.info("Scraped %s (%s): %d clean unseen items", cfg["source"], rubric, len(clean_unseen))
            except Exception as exc:
                msg = f"{cfg['source']} ({rubric}): {type(exc).__name__}: {exc}"
                logger.warning("Source scrape failed: %s", msg)
                errors.append(msg)

    return items, errors
