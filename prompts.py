"""DeepSeek JSON prompt builders, HTML formatter, and strict Telegram caption validator for Київ.PLAN."""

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

ALLOWED_HTML_TAGS = {"b", "u", "i", "blockquote", "a"}
REQUIRED_IMAGE_PROMPT_KEYS = ("subject", "environment", "style", "lighting", "aspect_ratio")

RUBRIC_DEFAULT_EMOJI: dict[str, str] = {
    "kyiv_utility": "🏙",
    "kyiv_digest": "☀️",
    "ua_laws": "⚖️",
    "ua_business": "💼",
}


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
        if tag_lower == "a":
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
    without_tags = re.sub(r"</?(?:b|u|i|blockquote|a)(?:\s+[^>]*)?>", "", markup, flags=re.IGNORECASE)
    return html.unescape(without_tags)


def visible_length(markup: str) -> int:
    return len(strip_html_to_visible_text(markup))


def validate_telegram_html(markup: str) -> tuple[bool, list[str]]:
    errors = _TelegramHTMLValidator().validate(markup)
    if re.search(r"(\*\*|__|\[[^\]]+\]\(https?://)", markup):
        errors.append("Detected Markdown syntax inside Telegram HTML")
    vis_len = visible_length(markup)
    if vis_len > TELEGRAM_CAPTION_LIMIT:
        errors.append(f"Visible caption length {vis_len} exceeds Telegram 1024 limit")
    return (len(errors) == 0, errors)


def escape_text(text: str) -> str:
    return html.escape(text.strip(), quote=False)


def escape_href(url: str) -> str:
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        return BRAND_URL
    return html.escape(cleaned, quote=True)


def sanitize_llm_html_fragment(fragment: str) -> str:
    """
    Safely preserve only Telegram-allowed tags (<b>, <u>, <i>, <blockquote>)
    while escaping any raw &, <, > in plain text so Telegram never rejects the caption.
    """
    text = (fragment or "").replace("\r\n", "\n").strip()
    # Strip markdown bold/italic artifacts if the model accidentally produced them
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)

    # Temporarily tokenize valid simple tags
    tokens: list[tuple[str, str]] = []

    def _stash(match: re.Match[str]) -> str:
        placeholder = f"__TG_TAG_{len(tokens)}__"
        tokens.append((placeholder, match.group(0).lower()))
        return placeholder

    stashed = re.sub(r"</?(?:b|u|i|blockquote)>", _stash, text, flags=re.IGNORECASE)
    escaped = html.escape(html.unescape(stashed), quote=False)
    for placeholder, original_tag in tokens:
        escaped = escaped.replace(placeholder, original_tag)

    ok, _ = validate_telegram_html(escaped)
    if not ok:
        # Fallback: remove tags and return safely escaped plain text
        plain = strip_html_to_visible_text(text)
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
    """Assemble final Kyiv.PLAN Telegram HTML caption ready for sendPhoto."""
    emoji = (header_emoji or RUBRIC_DEFAULT_EMOJI.get(rubric, "📌")).strip()
    clean_headline = escape_text(strip_html_to_visible_text(headline))
    # Avoid duplicating leading emoji if headline already starts with it
    if clean_headline.startswith(emoji):
        header_line = f"<b>{clean_headline}</b>"
    else:
        header_line = f"{emoji} <b>{clean_headline}</b>"

    parts = [header_line, sanitize_llm_html_fragment(body_html)]
    if takeaway_html and takeaway_html.strip():
        clean_takeaway = sanitize_llm_html_fragment(takeaway_html)
        if not clean_takeaway.lower().startswith("<blockquote>"):
            clean_takeaway = f"<blockquote>{clean_takeaway}</blockquote>"
        parts.append(clean_takeaway)

    safe_source_name = escape_text(source_name)
    safe_source_url = escape_href(source_url)
    footer = (
        f'<i>Джерело: <a href="{safe_source_url}">{safe_source_name}</a> • '
        f'<a href="{BRAND_URL}">{BRAND_NAME}</a></i>'
    )
    parts.append(footer)

    caption = "\n\n".join(p for p in parts if p.strip())
    return caption


def ensure_safe_image_prompt(prompt_obj: Any, fallback_topic: str) -> dict[str, str]:
    """Guarantee a valid 5-field English image_prompt_json dictionary."""
    defaults = {
        "subject": f"Clean editorial illustration of urban life in Kyiv related to {fallback_topic}",
        "environment": "Modern European city street in Kyiv, clean daylight atmosphere",
        "style": "Editorial photojournalism, crisp focus, modern magazine aesthetic, no text, no logos, no watermarks",
        "lighting": "Natural soft daylight, balanced realistic tones",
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


# === DeepSeek Prompt Builders (strict JSON mode) ===

def build_editor_messages(
    *,
    item: dict[str, Any],
    published_36h: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Build system+user messages for regular news editing & 36h deduplication."""
    has_photo = bool(item.get("has_valid_photo"))
    rubric = item.get("rubric", "kyiv_utility")

    system_prompt = (
        f"Ти — головний редактор інформаційного Telegram-каналу «{BRAND_NAME}» для жителів Києва. "
        "Твоє завдання — переписувати новини простою, живою, людяною українською мовою без канцеляризмів, "
        "штампів, паніки та клікбейту.\n\n"
        "Обов'язкові правила:\n"
        "1. Відповідай ВИКЛЮЧНО у форматі валідного JSON (json_object).\n"
        "2. Структура тексту: Що сталося -> Кого стосується -> Що робити / точні цифри та строки.\n"
        "3. Якщо рубрика загальноукраїнська (ua_laws або ua_business), подай користь і практичний вплив "
        "саме для жителів столиці, ФОПів та сімейного бюджету.\n"
        "4. Чітко розділяй статус: «законопроєкт / пропонують / планують» vs «ухвалено / підписано / "
        "набуває чинності з [дата]». Ніколи не перебільшуй статус і не вигадуй цифр.\n"
        "5. Цільова довжина повного тексту (headline + body_html + takeaway_html разом) — 350–600 символів, "
        "жорсткий максимум — 780 символів (щоб разом із підписом джерела не перевищити 850 символів).\n"
        "6. У body_html та takeaway_html дозволені ТІЛЬКИ теги <b>, <u>, <i> (жодного Markdown, <p>, <br>, <div>). "
        "ОБОВ'ЯЗКОВО візуально виділяй головні тези сюжету, щоб пост миттєво сканувався очима:\n"
        "   - <u>підкресленням</u> виділяй головну тезу, ключовий наслідок, критичний дедлайн або правило (1–3 рази на пост);\n"
        "   - <i>курсивом</i> виділяй важливі уточнення, статус норми («законопроєкт ще не ухвалено») або головний смисловий акцент (1–2 рази на пост);\n"
        "   - <b>жирним</b> виділяй конкретні цифри, суми, дати й локації.\n"
        "   Використовуй 3–5 доречних смислових емодзі на пост (без спам-ланцюжків типу 🔥🔥🔥).\n"
        "7. Перевір дублікати по списку published_36h за останні 36 годин:\n"
        "   - NEW: нова тема.\n"
        "   - DUPLICATE: та сама подія без суттєвих нових фактів.\n"
        "   - UPDATE: продовження теми з важливим новим фактом (підписали, назвали дату/суму, скасували).\n"
        "8. Поле image_prompt_json: якщо has_valid_photo == true, поверни null. "
        "Якщо has_valid_photo == false, згенеруй безпечний англомовний JSON-промпт із 5 полів "
        "(subject, environment, style, lighting, aspect_ratio='16:9') БЕЗ імен політиків, логотипів, "
        "насильства, зброї та тексту на картинці.\n\n"
        "Схема JSON-відповіді:\n"
        "{\n"
        '  "dedup_status": "NEW | DUPLICATE | UPDATE",\n'
        '  "duplicate_of_id": "string | null",\n'
        '  "header_emoji": "1 емодзі",\n'
        '  "headline": "Конкретний заголовок без клікбейту (до 90 символів)",\n'
        '  "body_html": "1–2 коротких абзаци або пункти з <u>головними тезами</u>, <i>акцентами</i>, <b>цифрами/датами</b> та 2–3 емодзі",\n'
        '  "takeaway_html": "Головний практичний висновок / що робити з <u>ключовою дією</u> або <i>акцентом</i> (1–2 речення для blockquote)",\n'
        '  "summary_for_memory": "1 коротке речення суті події для пам\'яті дублів на 36 годин",\n'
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
            "content": "Опрацюй новину та поверни JSON:\n" + json.dumps(user_payload, ensure_ascii=False),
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
    """Build system+user messages for morning (08:15) / evening (21:00) anti-stress Kyiv digest."""
    is_morning = digest_slot == "morning_0815"
    slot_title = "Ранковий дайджест Києва" if is_morning else "Вечірній дайджест Києва"
    default_emoji = "☀️" if is_morning else "🌙"

    system_prompt = (
        f"Ти — редактор антистрес-дайджесту каналу «{BRAND_NAME}». "
        f"Склади {slot_title.lower()} на {kyiv_date} на основі стрічки Суспільного.\n\n"
        "Правила:\n"
        "1. Відповідай ВИКЛЮЧНО у форматі JSON (json_object).\n"
        "2. Обери 3–4 найважливіші факти (пріоритет — Київ, столична інфраструктура, ключові рішення України). "
        "Пиши спокійно, стисло, без паніки, зайвої драми і повторення новин із published_36h.\n"
        "3. Кожен пункт — 1 коротке речення з конкретикою, з емодзі 🔹 на початку рядка.\n"
        "4. Загальна довжина (headline + body_html + takeaway_html) — 400–650 символів, максимум 780 символів.\n"
        "5. Дозволені ТІЛЬКИ HTML-теги <b>, <u>, <i>. ОБОВ'ЯЗКОВО виділяй головні тези всередині КОЖНОГО пункту:\n"
        "   - ключову тему або цифру/дату на початку — <b>жирним</b> або <u>підкресленням</u>;\n"
        "   - головну тезу чи важливу деталь сюжету — <u>підкресленням</u> або <i>курсивом</i> (чергуй так, щоб текст легко сканувався, без суцільного плоского полотна).\n"
        "6. Якщо has_valid_photo == false, заповни безпечний англомовний image_prompt_json "
        "(спокійна міська ранкова/вечірня атмосфера Києва, 16:9, no text, no logos, no weapons/violence).\n\n"
        "Схема JSON:\n"
        "{\n"
        '  "dedup_status": "NEW",\n'
        f'  "header_emoji": "{default_emoji}",\n'
        f'  "headline": "{slot_title}: головне на {kyiv_date}",\n'
        '  "body_html": "🔹 <b>Тема:</b> <u>головна теза</u> — <i>ключова деталь</i>\\n🔹 ...",\n'
        '  "takeaway_html": "Коротке спокійне побажання або <i>головний орієнтир дня/вечора</i>",\n'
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
            "content": "Сформуй антистрес-дайджест у JSON:\n" + json.dumps(user_payload, ensure_ascii=False),
        },
    ]


def build_compression_messages(
    *,
    headline: str,
    body_html: str,
    takeaway_html: str,
    current_visible_len: int,
    target_max_chars: int = 580,
) -> list[dict[str, str]]:
    """Second-pass LLM compression when draft exceeds the 850-char hard limit (never crude slicing)."""
    system_prompt = (
        f"Ти — випусковий редактор «{BRAND_NAME}». Текст вийшов задовгим ({current_visible_len} символів, "
        f"ліміт — {HARD_MAX_CHARS}). Стисни його до 420–{target_max_chars} видимих символів, "
        "ЗБЕРІГШИ всі ключові цифри, суми, дати, локації, правовий статус і практичну користь.\n"
        "Відповідай ВИКЛЮЧНО у форматі JSON з ключами headline, body_html, takeaway_html. "
        "Дозволені лише Telegram HTML-теги <b>, <u>, <i> — обов'язково збережи виділення головних тез "
        "<u>підкресленням</u>, <i>курсивом</i> і <b>жирним</b>."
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
    """Fact-checking, jeansa/rumor filter, and image_prompt_json safety sanitizer."""
    system_prompt = (
        f"Ти — фактчекер і редакторський фільтр каналу «{BRAND_NAME}». "
        "Звір черновик поста з оригіналом і поверни вердикт ВИКЛЮЧНО у форматі JSON (json_object).\n\n"
        "Перевір:\n"
        "1. Точність усіх цифр, сум, відсотків, дат, строків і локацій (жодного додумування).\n"
        "2. Правовий статус: чи не поданий законопроєкт/ініціатива як уже ухвалений чи чинний закон.\n"
        "3. Відсікання сміття (REJECT): джинса, прихована реклама, промокоди, порожні обіцянки політиків "
        "без конкретних рішень/наслідків, непідтверджені чутки.\n"
        "   Якщо виставляєш REVISE, у revised_body_html та revised_takeaway_html обов'язково збережи HTML-виділення "
        "головних тез через <u>підкреслення</u>, <i>курсив</i> та <b>жирний</b>.\n"
        "4. Якщо image_prompt_json не null — очисти його від імен політиків/персон, логотипів, брендів, "
        "насильства, зброї, крові, руйнувань із людьми та тексту на зображенні (заміни на нейтральні "
        "редакційні образи, залишивши всі 5 полів: subject, environment, style, lighting, aspect_ratio='16:9').\n\n"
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
