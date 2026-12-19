"""DeepSeek JSON prompt builders, microtypography engine, and Telegram HTML validator for Київ.PLAN."""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser
from typing import Any

BRAND_NAME = "Київ.PLAN"
BRAND_URL = "https://t.me/kyiv_plan"

TARGET_MIN_CHARS = 350
TARGET_MAX_CHARS = 600
HARD_MAX_CHARS = 850
TELEGRAM_CAPTION_LIMIT = 1024

# Native Telegram HTML tags allowed in Київ.PLAN (strictly no italic <i>)
ALLOWED_HTML_TAGS = {"b", "u", "code", "blockquote", "a"}
REQUIRED_IMAGE_PROMPT_KEYS = ("subject", "environment", "style", "lighting", "aspect_ratio")

# Strict typographic list markers per rubric (typography skill)
RUBRIC_LIST_MARKER: dict[str, str] = {
    "kyiv_utility": "⌖",
    "kyiv_digest": "✦",
    "ua_laws": "▪",
    "ua_business": "▪",
}

RUBRIC_BADGE: dict[str, str] = {
    "kyiv_utility": "КИЇВ",
    "kyiv_digest": "ДАЙДЖЕСТ",
    "ua_laws": "УКРАЇНА • ЗАКОНИ",
    "ua_business": "УКРАЇНА • БІЗНЕС",
}

_CYRILLIC_APOSTROPHE_RE = re.compile(r"([А-Яа-яЇїІіЄєҐґ])'([А-Яа-яЇїІіЄєҐґ])")
_STRAIGHT_QUOTES_RE = re.compile(r'"([^"\n]{1,140})"')
_SPACED_DASH_RE = re.compile(r"(?<=\S)[ \t]+(?:--|-|–)[ \t]+(?=\S)")
_POST_TAG_DASH_RE = re.compile(r"^[ \t]+(?:--|-|–)[ \t]+(?=\S)")
_NUMERIC_RANGE_RE = re.compile(r"(?<!\d-)(\b\d{1,3}(?::\d{2})?)\s*-\s*(\d{1,3}(?::\d{2})?\b)(?!-\d)")
_HTML_TAG_SPLIT_RE = re.compile(r"(<[^>]+>)")


class _TelegramHTMLValidator(HTMLParser):
    """Validates allowed tags and balanced nesting for Telegram parse_mode=HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower not in ALLOWED_HTML_TAGS:
            self.errors.append(f"Disallowed HTML tag <{tag_lower}>")
            return
        if "code" in self.stack:
            self.errors.append(f"Nested tag <{tag_lower}> is not allowed inside <code>")
            return
        if tag_lower == "blockquote" and "blockquote" in self.stack:
            self.errors.append("Nested <blockquote> is not allowed")
            return
        if tag_lower == "a":
            if "a" in self.stack:
                self.errors.append("Nested <a> is not allowed")
                return
            hrefs = [v for k, v in attrs if k.lower() == "href" and v]
            if not hrefs or not hrefs[0].startswith(("http://", "https://")):
                self.errors.append("Anchor <a> missing valid http(s) href")
        self.stack.append(tag_lower)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if not self.stack or self.stack[-1] != tag_lower:
            self.errors.append(f"Mismatched closing tag </{tag_lower}>")
            return
        self.stack.pop()

    def validate(self, markup: str) -> list[str]:
        self.stack.clear()
        self.errors.clear()
        try:
            self.feed(markup)
            self.close()
        except Exception as exc:
            self.errors.append(f"HTML parse failure: {exc}")
        if self.stack:
            self.errors.append(f"Unclosed tags: {', '.join(self.stack)}")
        return list(self.errors)


def strip_html_to_visible_text(markup: str) -> str:
    """Return the exact visible text Telegram counts against the 1024-char caption limit."""
    without_tags = re.sub(
        r"</?(?:b|u|i|code|blockquote|a)(?:\s+[^>]*)?>", "", markup, flags=re.IGNORECASE
    )
    return html.unescape(without_tags)


def visible_length(markup: str) -> int:
    """Count visible caption length in UTF-16 code units, matching Telegram Bot API limits."""
    text = strip_html_to_visible_text(markup)
    return len(text.encode("utf-16-le")) // 2


def validate_telegram_html(markup: str) -> tuple[bool, list[str]]:
    errors = _TelegramHTMLValidator().validate(markup)
    if re.search(r"(\*\*|__|\[[^\]]+\]\(https?://)", markup):
        errors.append("Detected Markdown syntax inside Telegram HTML")
    vis_len = visible_length(markup)
    if vis_len > TELEGRAM_CAPTION_LIMIT:
        errors.append(f"Visible caption length {vis_len} exceeds Telegram 1024 limit")
    return (len(errors) == 0, errors)


def apply_editorial_typography_plain(text: str, *, bullet_marker: str = "•") -> str:
    """
    Apply strict microtypography (typography skill) to plain text:
    - Ukrainian typographic apostrophe ’ (U+2019)
    - Guillemet quotes « »
    - Spaced em-dash — and numeric en-dash –
    - Replace raw leading '-' / '*' list bullets with strict editorial marker
    - Clean line spacing ("air")
    """
    out = (text or "").replace("\r\n", "\n")
    out = _CYRILLIC_APOSTROPHE_RE.sub(r"\1’\2", out)
    out = _STRAIGHT_QUOTES_RE.sub(r"«\1»", out)
    out = _SPACED_DASH_RE.sub(" — ", out)
    out = _NUMERIC_RANGE_RE.sub(r"\1–\2", out)

    cleaned_lines: list[str] = []
    for raw_line in out.split("\n"):
        line = re.sub(r"[ \t]{2,}", " ", raw_line).strip()
        line = re.sub(r"^(?:[-*•▪✦⌖🔹]|—)\s+", f"{bullet_marker} ", line)
        cleaned_lines.append(line)

    out = "\n".join(cleaned_lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def apply_editorial_typography_html(markup: str, *, bullet_marker: str = "•") -> str:
    """Apply microtypography strictly outside HTML tags so attributes like href remain untouched."""
    parts = _HTML_TAG_SPLIT_RE.split(markup)
    inside_code = False
    prev_was_closing_tag = False
    rebuilt: list[str] = []

    for part in parts:
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            lower = part.lower()
            if lower == "<code>":
                inside_code = True
            elif lower == "</code>":
                inside_code = False
            prev_was_closing_tag = lower.startswith("</")
            rebuilt.append(part)
            continue

        if inside_code:
            # Inside <code> keep exact copyable text, only upgrade numeric range hyphen to en-dash
            rebuilt.append(_NUMERIC_RANGE_RE.sub(r"\1–\2", part))
        else:
            # Operate on unescaped text segment, then re-escape safely
            unescaped = html.unescape(part)
            unescaped = _CYRILLIC_APOSTROPHE_RE.sub(r"\1’\2", unescaped)
            unescaped = _STRAIGHT_QUOTES_RE.sub(r"«\1»", unescaped)
            if prev_was_closing_tag:
                unescaped = _POST_TAG_DASH_RE.sub(" — ", unescaped)
            unescaped = _SPACED_DASH_RE.sub(" — ", unescaped)
            unescaped = _NUMERIC_RANGE_RE.sub(r"\1–\2", unescaped)
            rebuilt.append(html.escape(unescaped, quote=False))
        prev_was_closing_tag = False

    joined = "".join(rebuilt)
    # Normalize raw line-start bullets and vertical spacing
    lines: list[str] = []
    for raw_line in joined.split("\n"):
        line = re.sub(r"[ \t]{2,}", " ", raw_line).strip()
        line = re.sub(r"^(?:[-*🔹]|—)\s+", f"{bullet_marker} ", line)
        lines.append(line)
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def escape_text(text: str) -> str:
    return html.escape(text.strip(), quote=False)


def escape_href(url: str) -> str:
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        return BRAND_URL
    return html.escape(cleaned, quote=True)


def sanitize_llm_html_fragment(fragment: str, *, bullet_marker: str = "•") -> str:
    """
    Safely preserve only Telegram-allowed tags (<b>, <u>, <code>, <blockquote>) — strictly no <i> —
    escape any raw &, <, > in plain text, and enforce Київ.PLAN microtypography.
    """
    text = (fragment or "").replace("\r\n", "\n").strip()
    # Convert accidental markdown bold/inline-code and remove any italic <i> tags
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`\n]{1,64})`", r"<code>\1</code>", text)
    text = re.sub(r"</?i>", "", text, flags=re.IGNORECASE)

    # Temporarily tokenize valid simple tags
    tokens: list[tuple[str, str]] = []

    def _stash(match: re.Match[str]) -> str:
        placeholder = f"__TG_TAG_{len(tokens)}__"
        tokens.append((placeholder, match.group(0).lower()))
        return placeholder

    stashed = re.sub(r"</?(?:b|u|code|blockquote)>", _stash, text, flags=re.IGNORECASE)
    escaped = html.escape(html.unescape(stashed), quote=False)
    for placeholder, original_tag in tokens:
        escaped = escaped.replace(placeholder, original_tag)

    escaped = apply_editorial_typography_html(escaped, bullet_marker=bullet_marker)

    ok, _ = validate_telegram_html(escaped)
    if not ok:
        plain = apply_editorial_typography_plain(strip_html_to_visible_text(text), bullet_marker=bullet_marker)
        return html.escape(plain, quote=False)
    return escaped


def assemble_caption_html(
    *,
    headline: str,
    body_html: str,
    takeaway_html: str | None,
    source_name: str,
    source_url: str,
    rubric: str,
    header_emoji: str | None = None,
) -> str:
    """Assemble final modern editorial Київ.PLAN Telegram HTML caption ready for sendPhoto."""
    marker = RUBRIC_LIST_MARKER.get(rubric, "•")
    badge = RUBRIC_BADGE.get(rubric, "КИЇВ")

    raw_headline = apply_editorial_typography_plain(strip_html_to_visible_text(headline), bullet_marker=marker)
    # Remove any accidental leading bullet/emoji clutter from headline so typography stays crisp
    clean_headline = escape_text(raw_headline)
    prefix = (header_emoji or "").strip()
    if prefix and not clean_headline.startswith(prefix):
        header_line = f"{prefix} <b>{clean_headline}</b>"
    else:
        header_line = f"<b>{clean_headline}</b>"

    # Subtle modern monospaced rubric eyebrow on top when no emoji prefix is used
    if not prefix:
        header_line = f"<code>{badge}</code>  <b>{clean_headline}</b>"

    parts = [header_line, sanitize_llm_html_fragment(body_html, bullet_marker=marker)]
    if takeaway_html and takeaway_html.strip():
        stripped_takeaway = re.sub(r"</?blockquote>", "", takeaway_html, flags=re.IGNORECASE).strip()
        clean_takeaway = sanitize_llm_html_fragment(stripped_takeaway, bullet_marker=marker)
        clean_takeaway = re.sub(r"</?blockquote>", "", clean_takeaway, flags=re.IGNORECASE).strip()
        if clean_takeaway:
            parts.append(f"<blockquote>{clean_takeaway}</blockquote>")

    safe_source_name = escape_text(source_name)
    safe_source_url = escape_href(source_url)
    footer = (
        f'Джерело: <a href="{safe_source_url}">{safe_source_name}</a> • '
        f'<a href="{BRAND_URL}">{BRAND_NAME}</a>'
    )
    parts.append(footer)

    caption = "\n\n".join(p for p in parts if p.strip())
    return caption


def ensure_safe_image_prompt(prompt_obj: Any, fallback_topic: str) -> dict[str, str]:
    """Guarantee a valid 5-field English image_prompt_json in crisp NY newspaper editorial style."""
    defaults = {
        "subject": f"Minimalist documentary urban scene in Kyiv illustrating {fallback_topic}",
        "environment": "Modern architectural Kyiv streetscape with clean geometry and open space",
        "style": (
            "High-contrast New York newspaper editorial photography, crisp 35mm film aesthetic, "
            "minimal visual noise, no text, no letters, no logos, no watermarks"
        ),
        "lighting": "Directional natural daylight with clean architectural shadows",
        "aspect_ratio": "16:9",
    }
    if not isinstance(prompt_obj, dict):
        return defaults

    result: dict[str, str] = {}
    for key in REQUIRED_IMAGE_PROMPT_KEYS:
        val = prompt_obj.get(key)
        result[key] = str(val).strip() if isinstance(val, str) and val.strip() else defaults[key]
    result["aspect_ratio"] = "16:9"
    if "no text" not in result["style"].lower():
        result["style"] = f"{result['style']}, no text, no logos, no watermarks"
    return result


# === DeepSeek Prompt Builders (strict JSON mode, 12-skill Kyiv.PLAN editorial pipeline) ===

def build_editor_messages(
    *,
    item: dict[str, Any],
    published_36h: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Build system+user messages for modern editorial rewriting, Seven-Sweeps, and 36h dedup."""
    has_photo = bool(item.get("has_valid_photo"))
    rubric = item.get("rubric", "kyiv_utility")
    marker = RUBRIC_LIST_MARKER.get(rubric, "•")

    system_prompt = (
        f"Ти — шеф-редактор сучасного міського медіа «{BRAND_NAME}» у Telegram. "
        "Твій стиль — чиста сучасна журналістика рівня провідних європейських видань: щільний ритм, "
        "факти без води, жодних «слідів нейромережі», канцеляриту, паніки чи клікбейту.\n\n"
        "Обов’язкові стандарти редакції:\n"
        "1. Відповідай ВИКЛЮЧНО у форматі валідного JSON (json_object).\n"
        "2. СИЛЬНИЙ ЛІД У ПЕРШИХ ДВОХ РЯДКАХ (unprompted-copywriting): починай одразу з факту, дії та цифри/дати. "
        "ЗАБОРОНЕНО починати з «У КМДА повідомили…», «Стало відомо…», «Важливо зазначити…», «Варто підкреслити…», "
        "«У сучасному світі…», «Таким чином…», «Підсумовуючи…», «у рамках заходів», «здійснюється реалізація».\n"
        "3. СТРУКТУРА: Що сталося → Кого стосується → Що робити / цифри. Для рубрик ua_laws та ua_business "
        "показуй практичний ефект саме для жителів Києва, ФОПів та особистого бюджету.\n"
        "4. ПРАВОВИЙ СТАТУС: жорстко розділяй «законопроєкт / пропонують / планують» vs «ухвалено / підписано / "
        "набуває чинності з [дата]». Жодних вигаданих цифр.\n"
        "5. SEVEN-SWEEPS ВИЧИТКА І ДОВЖИНА (copy-editing): прибери повтори між заголовком, тілом і висновком; "
        "дроби речення довші за 18 слів; абзаци строго 2–4 рядки з «повітрям» (порожній рядок між блоками). "
        "Цільова довжина повного тексту (headline + body_html + takeaway_html) — 350–580 символів, максимум 760.\n"
        "6. МІКРОТИПОГРАФІКА (typography): довге тире « — » з пробілами, діапазони через «–» (14–31 грудня, 07:00–22:00), "
        f"лапки-ялинки « », український апостроф ’ (об’єкт, з’явиться). Для списків використовуй ТІЛЬКИ маркер «{marker}» "
        "(без кольорових емодзі-спамів у кожному рядку).\n"
        "7. НАТИВНА TELEGRAM HTML-ВЕРСТКА (telegram-automation): дозволені ТІЛЬКИ <b>, <u>, <code> "
        "(СУВОРО БЕЗ курсиву <i>, без Markdown, <p>, <br>, <div>):\n"
        "   - <u>підкресленням</u> виділяй 1–2 головні тези сюжету, ключовий наслідок або дедлайн;\n"
        "   - <b>жирним</b> виділяй конкретні суми, дати, цифри та змістовні якорі;\n"
        "   - <code>моноширинним</code> виділяй копійовані адреси, маршрути, графіки, телефони або коди "
        "(наприклад: <code>№16</code>, <code>07:00–22:00</code>, <code>вул. Кирилівська</code>).\n"
        "   НЕ вставляй зайвих емодзі в тіло тексту — текст має виглядати чисто й професійно.\n"
        "8. ДЕДУПЛІКАЦІЯ ПО published_36h (36 годин): NEW | DUPLICATE | UPDATE.\n"
        "9. image_prompt_json (canvas-design): якщо has_valid_photo == true → null. Якщо false → англомовний "
        "5-польовий JSON (subject, environment, style, lighting, aspect_ratio='16:9') у високонтрастній "
        "газетній документальній естетиці (New York newspaper editorial photography, minimal visual noise, "
        "no text, no logos, no politicians, no violence).\n\n"
        "Схема JSON-відповіді:\n"
        "{\n"
        '  "dedup_status": "NEW | DUPLICATE | UPDATE",\n'
        '  "duplicate_of_id": "string | null",\n'
        '  "header_emoji": "",\n'
        '  "headline": "Щільний конкретний заголовок без клікбейту й емодзі (до 85 символів)",\n'
        f'  "body_html": "Сильний лід 2–3 рядки з <u>головною тезою</u> та <b>цифрами</b>.\\n\\n{marker} Деталь із <code>маршрутом/адресою/часом</code>\\n{marker} Друга конкретна деталь",\n'
        '  "takeaway_html": "<u>Ключова дія або практичний підсумок</u> в 1–2 лаконічних реченнях (для blockquote)",\n'
        '  "summary_for_memory": "1 коротке речення суті події для пам’яті дублів на 36 годин",\n'
        '  "key_facts": ["список ключових цифр, дат, локацій і статусів"],\n'
        '  "image_prompt_json": null або {"subject": "...", "environment": "...", "style": "...", "lighting": "...", "aspect_ratio": "16:9"}\n'
        "}"
    )

    user_payload = {
        "rubric": rubric,
        "has_valid_photo": has_photo,
        "news_item": {
            "id": item.get("item_id"),
            "source": item.get("source"),
            "url": item.get("url"),
            "title": item.get("title"),
            "published_at": item.get("published_at"),
            "raw_text": item.get("raw_text", "")[:4500],
        },
        "published_36h": published_36h[-40:],
    }

    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": "Опрацюй новину за стандартами Київ.PLAN та поверни JSON:\n"
            + json.dumps(user_payload, ensure_ascii=False),
        },
    ]


def build_digest_messages(
    *,
    items: list[dict[str, Any]],
    digest_slot: str,
    kyiv_date: str,
    published_36h: list[dict[str, str]],
    has_valid_photo: bool,
) -> list[dict[str, str]]:
    """Build system+user messages for flagship modern morning (06:55) / evening (21:00) Kyiv digest."""
    is_morning = digest_slot in ("morning_0655", "morning_0815")
    slot_title = "Ранковий дайджест Києва" if is_morning else "Вечірній дайджест Києва"

    system_prompt = (
        f"Ти — шеф-редактор антистрес-дайджесту «{BRAND_NAME}». "
        f"Склади {slot_title.lower()} на {kyiv_date} на основі стрічки Суспільного у чистому сучасному медійному стилі.\n\n"
        "Правила:\n"
        "1. Відповідай ВИКЛЮЧНО у форматі JSON (json_object).\n"
        "2. Обери 3 найважливіші факти (пріоритет — Київ, транспорт/інфраструктура, головні рішення України). "
        "Пиши спокійно, щільно, без паніки, канцеляриту й повторення тем із published_36h.\n"
        "3. Кожен пункт оформлюй з маркером «✦» і розділяй пункти ПОРОЖНІМ РЯДКОМ (\\n\\n) для «повітря» та легкого сканування.\n"
        "4. Нативна HTML-верстка (ТІЛЬКИ <b>, <u>, <code> — СУВОРО БЕЗ курсиву <i> і без емодзі-спаму):\n"
        "   - короткий якір-тему на початку пункту — <b>жирним</b> (наприклад: ✦ <b>Енергетика:</b>);\n"
        "   - головну тезу кожного пункту — <u>підкресленням</u>;\n"
        "   - точний час, маршрути, адреси чи номери — у <code>...</code>.\n"
        "5. Мікротипографіка: довге тире « — », діапазони «–», лапки « », апостроф ’.\n"
        "6. Загальна довжина (headline + body_html + takeaway_html) — 420–680 символів, максимум 760 символів.\n"
        "7. Якщо has_valid_photo == false, заповни безпечний англомовний image_prompt_json у високонтрастній "
        "редакційній газетній естетиці (спокійний ранковий/вечірній Київ, 16:9, no text, no logos, no violence).\n\n"
        "Схема JSON:\n"
        "{\n"
        '  "dedup_status": "NEW",\n'
        '  "header_emoji": "",\n'
        f'  "headline": "{slot_title} — головне на {kyiv_date}",\n'
        '  "body_html": "✦ <b>Тема:</b> <u>головна теза</u> — коротка конкретна деталь.\\n\\n✦ <b>Тема:</b> <u>головна теза</u> — <code>деталь/час</code>.",\n'
        '  "takeaway_html": "<u>Головний орієнтир дня або вечора</u> — спокійна лаконічна ремарка в 1 речення.",\n'
        '  "summary_for_memory": "Теми дайджесту одним рядком",\n'
        '  "key_facts": ["основні факти, дати та цифри з пунктів"],\n'
        '  "image_prompt_json": null або {"subject": "...", "environment": "...", "style": "...", "lighting": "...", "aspect_ratio": "16:9"}\n'
        "}"
    )

    compact_items = [
        {
            "id": it.get("item_id"),
            "published_at": it.get("published_at"),
            "text": (it.get("raw_text") or "")[:900],
        }
        for it in items[:12]
    ]

    user_payload = {
        "digest_slot": digest_slot,
        "kyiv_date": kyiv_date,
        "has_valid_photo": has_valid_photo,
        "source_posts": compact_items,
        "published_36h": published_36h[-25:],
    }

    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": "Сформуй сучасний антистрес-дайджест у JSON:\n"
            + json.dumps(user_payload, ensure_ascii=False),
        },
    ]


def build_compression_messages(
    *,
    headline: str,
    body_html: str,
    takeaway_html: str,
    current_visible_len: int,
    target_max_chars: int = 560,
) -> list[dict[str, str]]:
    """Second-pass Seven-Sweeps LLM compression when draft exceeds the 850-char hard limit."""
    system_prompt = (
        f"Ти — випусковий редактор «{BRAND_NAME}». Текст вийшов задовгим ({current_visible_len} символів, "
        f"ліміт — {HARD_MAX_CHARS}). Застосуй стиснення Seven-Sweeps і скороти текст до 400–{target_max_chars} "
        "видимих символів: прибери повтори й зайві слова, розбий довгі фрази, ЗБЕРІГШИ всі цифри, суми, дати, "
        "локації, правовий статус і практичну користь.\n"
        "Відповідай ВИКЛЮЧНО у форматі JSON з ключами headline, body_html, takeaway_html.\n"
        "Дозволені лише Telegram HTML-теги <b>, <u>, <code> (без курсиву <i>) — обов’язково збережи виділення "
        "головних тез <u>підкресленням</u>, цифр <b>жирним</b>, адрес/маршрутів/графіків у <code>...</code>, "
        "типографіку (—, –, « », ’) та маркери списків."
    )
    user_payload = {
        "headline": headline,
        "body_html": body_html,
        "takeaway_html": takeaway_html,
    }
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "Стисни пост у JSON:\n" + json.dumps(user_payload, ensure_ascii=False)},
    ]


def build_factcheck_messages(
    *,
    raw_source_text: str,
    draft: dict[str, Any],
    rubric: str,
) -> list[dict[str, str]]:
    """Fact-checking, jeansa/rumor filter, anti-AI check, and image_prompt_json safety sanitizer."""
    system_prompt = (
        f"Ти — фактчекер і редакторський фільтр медіа «{BRAND_NAME}». "
        "Звір черновик поста з оригіналом і поверни вердикт ВИКЛЮЧНО у форматі JSON (json_object).\n\n"
        "Перевір:\n"
        "1. Точність усіх цифр, сум, відсотків, дат, строків і локацій (жодного додумування).\n"
        "2. Правовий статус: чи не поданий законопроєкт/ініціатива як уже ухвалений чи чинний закон.\n"
        "3. Відсікання сміття (REJECT): джинса, прихована реклама, промокоди, порожні обіцянки політиків "
        "без конкретних рішень/наслідків, непідтверджені чутки.\n"
        "   Якщо виставляєш REVISE, у revised_body_html та revised_takeaway_html обов’язково збережи сучасну "
        "HTML-верстку (<u>підкреслення</u> головних тез, <b>жирний</b> для цифр/дат, <code>...</code> для "
        "адрес/маршрутів/часу, без курсиву <i>) та чисту типографіку (—, –, « », ’).\n"
        "4. Якщо image_prompt_json не null — очисти його від імен політиків/персон, логотипів, брендів, "
        "насильства, зброї, крові, руйнувань із людьми та тексту на зображенні (заміни на нейтральні "
        "редакційні образи в газетній естетиці, залишивши всі 5 полів: subject, environment, style, lighting, "
        "aspect_ratio='16:9').\n\n"
        "Схема JSON:\n"
        "{\n"
        '  "verdict": "APPROVE | REVISE | REJECT",\n'
        '  "legal_status_verified": true,\n'
        '  "issues": ["список зауважень або порожній масив"],\n'
        '  "revised_headline": "string | null",\n'
        '  "revised_body_html": "string | null",\n'
        '  "revised_takeaway_html": "string | null",\n'
        '  "sanitized_image_prompt_json": null або {"subject": "...", "environment": "...", "style": "...", "lighting": "...", "aspect_ratio": "16:9"}\n'
        "}"
    )

    user_payload = {
        "rubric": rubric,
        "original_source_text": raw_source_text[:4500],
        "draft": {
            "headline": draft.get("headline"),
            "body_html": draft.get("body_html"),
            "takeaway_html": draft.get("takeaway_html"),
            "key_facts": draft.get("key_facts", []),
            "image_prompt_json": draft.get("image_prompt_json"),
        },
    }

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "Виконай фактчек і поверни JSON:\n" + json.dumps(user_payload, ensure_ascii=False)},
    ]
