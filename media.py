"""Image acquisition, AI image generation from image_prompt_json, and Pillow fallback card renderer."""

from __future__ import annotations

import base64
import io
import logging
import os
import textwrap
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from PIL import Image, ImageDraw, ImageFont

from prompts import BRAND_NAME, ensure_safe_image_prompt
from state_store import KYIV_TZ, utc_now

logger = logging.getLogger("kyiv_plan.media")

MAX_TELEGRAM_PHOTO_BYTES = 10 * 1024 * 1024
MAX_TELEGRAM_DIM_SUM = 10000
MAX_TELEGRAM_ASPECT_RATIO = 20.0

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RUBRIC_CARD_PALETTE: dict[str, dict[str, Any]] = {
    "kyiv_utility": {
        "badge": "КИЇВ • МІСТО",
        "top_rgb": (15, 34, 58),
        "bottom_rgb": (20, 66, 92),
        "accent_rgb": (56, 189, 248),
    },
    "kyiv_digest": {
        "badge": "КИЇВ • ДАЙДЖЕСТ",
        "top_rgb": (24, 32, 64),
        "bottom_rgb": (52, 46, 94),
        "accent_rgb": (251, 191, 36),
    },
    "ua_laws": {
        "badge": "УКРАЇНА • ЗАКОНИ І ГРОШІ",
        "top_rgb": (20, 38, 66),
        "bottom_rgb": (30, 58, 108),
        "accent_rgb": (96, 165, 250),
    },
    "ua_business": {
        "badge": "УКРАЇНА • ФОП І БІЗНЕС",
        "top_rgb": (24, 34, 42),
        "bottom_rgb": (38, 56, 68),
        "accent_rgb": (52, 211, 153),
    },
}

FONT_CANDIDATES_BOLD = [
    # Linux (GitHub Actions ubuntu-latest)
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    # Windows
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]

FONT_CANDIDATES_REGULAR = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-R.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]


@dataclass(frozen=True)
class PreparedPhoto:
    data: bytes
    filename: str
    mime_type: str
    photo_source: str  # "source_url" | "generated" | "pillow_fallback"


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = FONT_CANDIDATES_BOLD if bold else FONT_CANDIDATES_REGULAR
    for candidate in candidates:
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def normalize_image_bytes_for_telegram(raw_bytes: bytes) -> bytes:
    """
    Validate and normalize image bytes of any working size into a Telegram-compliant JPEG.
    Preserves normal sizes; only resizes/recompresses if Telegram limits are exceeded.
    """
    if not raw_bytes or len(raw_bytes) < 512:
        raise ValueError("Image payload too small or empty")

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        width, height = img.size
        if width < 16 or height < 16:
            raise ValueError(f"Image dimensions too small: {width}x{height}")

        ratio = max(width / height, height / width)
        if ratio > MAX_TELEGRAM_ASPECT_RATIO:
            raise ValueError(f"Image aspect ratio {ratio:.2f} exceeds Telegram limit")

        if width + height > MAX_TELEGRAM_DIM_SUM:
            scale = (MAX_TELEGRAM_DIM_SUM - 200) / (width + height)
            img = img.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS)

        if img.mode not in ("RGB",):
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                bg = Image.new("RGB", img.size, (18, 28, 44))
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                img = bg
            else:
                img = img.convert("RGB")

        quality = 90
        while quality >= 60:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= MAX_TELEGRAM_PHOTO_BYTES:
                return data
            quality -= 10
        raise ValueError("Unable to compress image below Telegram 10 MB limit")


def download_source_image(image_url: str, referer: str | None = None) -> PreparedPhoto:
    headers = {"User-Agent": USER_AGENT}
    if referer:
        headers["Referer"] = referer

    with httpx.Client(headers=headers, follow_redirects=True, timeout=httpx.Timeout(18.0, connect=6.0)) as client:
        resp = client.get(image_url)
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()
        if ctype and not ctype.startswith("image/") and "octet-stream" not in ctype:
            raise ValueError(f"Unexpected content-type for image: {ctype}")
        normalized = normalize_image_bytes_for_telegram(resp.content)
        return PreparedPhoto(
            data=normalized,
            filename="news_source.jpg",
            mime_type="image/jpeg",
            photo_source="source_url",
        )


def _prompt_json_to_text(prompt_json: dict[str, str]) -> str:
    return (
        f"{prompt_json['subject']}. "
        f"Setting: {prompt_json['environment']}. "
        f"Style: {prompt_json['style']}. "
        f"Lighting: {prompt_json['lighting']}. "
        "Photorealistic editorial frame, 16:9 composition, strictly no text, no letters, no logos, no watermarks."
    )


def generate_image_from_prompt(
    prompt_json: dict[str, str],
    *,
    provider: str | None = None,
    api_key: str | None = None,
) -> PreparedPhoto:
    """Generate a 16:9 image from sanitized image_prompt_json with retry."""
    active_provider = (provider or os.getenv("IMAGE_GEN_PROVIDER", "pollinations")).strip().lower()
    active_key = api_key if api_key is not None else os.getenv("IMAGE_GEN_API_KEY", "").strip()
    prompt_text = _prompt_json_to_text(prompt_json)

    if active_provider in ("none", "off", "pillow"):
        raise RuntimeError("External image generation disabled by IMAGE_GEN_PROVIDER")

    last_exc: Exception | None = None
    for attempt in range(1, 3):
        try:
            if active_provider == "openai":
                if not active_key:
                    raise RuntimeError("IMAGE_GEN_API_KEY missing for openai image provider")
                with httpx.Client(timeout=httpx.Timeout(45.0, connect=8.0)) as client:
                    resp = client.post(
                        "https://api.openai.com/v1/images/generations",
                        headers={"Authorization": f"Bearer {active_key}"},
                        json={
                            "model": os.getenv("IMAGE_GEN_MODEL", "gpt-image-1"),
                            "prompt": prompt_text,
                            "size": "1536x1024",
                        },
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    first = payload["data"][0]
                    if first.get("b64_json"):
                        raw = base64.b64decode(first["b64_json"])
                    elif first.get("url"):
                        raw = client.get(first["url"]).content
                    else:
                        raise RuntimeError("Image provider returned neither b64_json nor url")
                    normalized = normalize_image_bytes_for_telegram(raw)
                    return PreparedPhoto(
                        data=normalized,
                        filename="kyiv_plan_generated.jpg",
                        mime_type="image/jpeg",
                        photo_source="generated",
                    )

            if active_provider == "pollinations":
                encoded = quote(prompt_text, safe="")
                url = f"https://image.pollinations.ai/prompt/{encoded}?width=1280&height=720&nologo=true"
                headers = {"User-Agent": USER_AGENT}
                if active_key:
                    headers["Authorization"] = f"Bearer {active_key}"
                with httpx.Client(headers=headers, follow_redirects=True, timeout=httpx.Timeout(40.0, connect=8.0)) as client:
                    resp = client.get(url)
                    resp.raise_for_status()
                    normalized = normalize_image_bytes_for_telegram(resp.content)
                    return PreparedPhoto(
                        data=normalized,
                        filename="kyiv_plan_generated.jpg",
                        mime_type="image/jpeg",
                        photo_source="generated",
                    )

            raise RuntimeError(f"Unsupported IMAGE_GEN_PROVIDER: {active_provider}")
        except Exception as exc:
            last_exc = exc
            logger.warning("Image generation attempt %d failed (%s): %s", attempt, active_provider, exc)
            if attempt < 2:
                time.sleep(3.0 * attempt)

    assert last_exc is not None
    raise last_exc


def render_pillow_fallback_card(
    *,
    headline: str,
    rubric: str,
    source_label: str,
    now: datetime | None = None,
) -> PreparedPhoto:
    """Render a crisp 1280x720 Kyiv.PLAN editorial card via Pillow when no photo or generator is available."""
    width, height = 1280, 720
    palette = RUBRIC_CARD_PALETTE.get(rubric, RUBRIC_CARD_PALETTE["kyiv_utility"])
    top_rgb = palette["top_rgb"]
    bottom_rgb = palette["bottom_rgb"]
    accent_rgb = palette["accent_rgb"]

    img = Image.new("RGB", (width, height), top_rgb)
    draw = ImageDraw.Draw(img)

    # Vertical smooth gradient
    for y in range(height):
        t = y / (height - 1)
        r = int(top_rgb[0] + (bottom_rgb[0] - top_rgb[0]) * t)
        g = int(top_rgb[1] + (bottom_rgb[1] - top_rgb[1]) * t)
        b = int(top_rgb[2] + (bottom_rgb[2] - top_rgb[2]) * t)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    # Subtle geometric accent bar on the left & top decorative line
    draw.rectangle([(0, 0), (18, height)], fill=accent_rgb)
    draw.rectangle([(80, 620), (1200, 623)], fill=(255, 255, 255))

    badge_font = _load_font(28, bold=True)
    headline_font = _load_font(54, bold=True)
    footer_font = _load_font(28, bold=False)
    brand_font = _load_font(34, bold=True)

    # Rubric badge pill
    badge_text = palette["badge"]
    badge_bbox = draw.textbbox((0, 0), badge_text, font=badge_font)
    badge_w = badge_bbox[2] - badge_bbox[0] + 44
    badge_h = badge_bbox[3] - badge_bbox[1] + 24
    draw.rounded_rectangle([(80, 74), (80 + badge_w, 74 + badge_h)], radius=12, fill=accent_rgb)
    draw.text((102, 84), badge_text, fill=(12, 20, 32), font=badge_font)

    # Wrapped headline (up to 4 clean lines)
    clean_headline = " ".join((headline or BRAND_NAME).split())
    lines = textwrap.wrap(clean_headline, width=32)[:4]
    if len(lines) == 4 and len(clean_headline) > sum(len(l) for l in lines) + 4:
        lines[-1] = lines[-1].rstrip(".,:; ") + "…"

    y_cursor = 188
    for line in lines:
        draw.text((80, y_cursor), line, fill=(248, 250, 252), font=headline_font)
        y_cursor += 78

    # Footer: Kyiv.PLAN brand + date + source
    now_kyiv = (now or utc_now()).astimezone(KYIV_TZ)
    date_str = now_kyiv.strftime("%d.%m.%Y • %H:%M")
    draw.text((80, 646), BRAND_NAME, fill=accent_rgb, font=brand_font)
    meta_text = f"{date_str}  |  {source_label}"
    meta_bbox = draw.textbbox((0, 0), meta_text, font=footer_font)
    meta_w = meta_bbox[2] - meta_bbox[0]
    draw.text((1200 - meta_w, 650), meta_text, fill=(203, 213, 225), font=footer_font)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90, optimize=True)
    return PreparedPhoto(
        data=buf.getvalue(),
        filename="kyiv_plan_card.jpg",
        mime_type="image/jpeg",
        photo_source="pillow_fallback",
    )


def prepare_post_photo(
    *,
    image_url: str | None,
    referer: str | None,
    image_prompt_json: dict[str, Any] | None,
    headline: str,
    rubric: str,
    source_label: str,
    allow_external_gen: bool = True,
) -> PreparedPhoto:
    """
    Guarantee 100% photo availability:
    1) Working source image of any size downloaded into memory
    2) AI-generated 16:9 image from sanitized image_prompt_json
    3) Branded Kyiv.PLAN Pillow fallback card
    """
    if image_url:
        try:
            return download_source_image(image_url, referer=referer)
        except Exception as exc:
            logger.warning("Failed to download source image (%s), switching to fallback: %s", image_url, exc)

    if allow_external_gen:
        safe_prompt = ensure_safe_image_prompt(image_prompt_json, fallback_topic=rubric)
        try:
            return generate_image_from_prompt(safe_prompt)
        except Exception as exc:
            logger.warning("Image generator unavailable, rendering Pillow fallback card: %s", exc)

    return render_pillow_fallback_card(headline=headline, rubric=rubric, source_label=source_label)
