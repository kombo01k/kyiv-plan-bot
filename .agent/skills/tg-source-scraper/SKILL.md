---
name: tg-source-scraper
description: >-
  Навыки для телеграмма (Telegram skills): парсер RSS-лент (sud.ua, epravda.com.ua) и открытых
  веб-страниц Telegram-каналов t.me/s/ (@KyivCityOfficial, @suspilnenews) без MTProto.
  Используй этот навык для сбора новостей, извлечения фото любого рабочего размера и фильтрации
  по seen_urls из data/state.json. Активируется по команде «навыки для телеграмма» или «telegram skills».
---

# Парсер источников (`tg-source-scraper`)

Собирает свежие новости и рабочие ссылки на изображения из RSS и публичных веб-страниц `t.me/s/` без использования MTProto, Telethon/Pyrogram и пользовательских аккаунтов.

## Источники проекта

| Источник | Тип | Рубрика | Целевая квота |
| :--- | :--- | :--- | :--- |
| `sud.ua` | RSS (`feedparser` + `httpx`) | Законы / кошелёк / быт | 40% |
| `@KyivCityOfficial` | Web `https://t.me/s/KyivCityOfficial` (`BeautifulSoup` + `httpx`) | Утилитарный Киев | 30% |
| `@suspilnenews` | Web `https://t.me/s/suspilnenews` (`BeautifulSoup` + `httpx`) | Антистресс-дайджест (08:15, 21:00) | 20% |
| `epravda.com.ua` | RSS (`feedparser` + `httpx`) | ФОП / бизнес / деньги | 10% |

## Правила HTTP-клиента (`httpx`)

- Используй `httpx.Client` / `httpx.AsyncClient` с `follow_redirects=True`, `timeout=httpx.Timeout(15.0, connect=5.0)` и реалистичным `User-Agent` (например, современный браузерный или сервисный UA).
- Не падай всем прогоном из-за ошибки одного источника: логируй сбой и переходи к следующему источнику.
- Выполняй до 2 повторов при сетевых таймаутах и ответах `5xx` (с короткой паузой).

## Парсинг RSS (`sud.ua`, `epravda.com.ua`)

1. Скачивай XML-ленту через `httpx`, затем парси `feedparser.parse(response.content)` (не передавай URL напрямую в `feedparser`, чтобы контролировать таймауты и заголовки).
2. Извлекай:
   - `canonical_url` — нормализованный `entry.link` (без `utm_*`, `fbclid`, якорей `#...`).
   - `title`, `summary` / `content` (очищенный от HTML через `BeautifulSoup(..., "html.parser").get_text(" ", strip=True)`).
   - `published_at` в формате UTC ISO-8601.
3. Поиск изображения (берём **любое рабочее фото** без жёсткого минимума по пикселям, кроме отсева пустых 1×1 трекеров):
   - Приоритет 1: `entry.enclosures` / `entry.media_content` / `entry.media_thumbnail` с image MIME или расширением.
   - Приоритет 2: `<img src="...">` внутри `entry.summary` / `entry.content`.
   - Приоритет 3 (опционально): `og:image` / `twitter:image` со страницы статьи, если в RSS нет картинки.

## Парсинг `https://t.me/s/<channel>` (`@KyivCityOfficial`, `@suspilnenews`)

1. Загружай `https://t.me/s/<channel>` через `httpx` и разбирай `BeautifulSoup(html, "html.parser")`.
2. Ищи блоки сообщений `.tgme_widget_message_wrap .tgme_widget_message[data-post]`.
3. Ключевой идентификатор — атрибут `data-post` (например, `KyivCityOfficial/12345`), каноническая ссылка: `https://t.me/<data-post>`.
4. Извлекай:
   - Текст из `.tgme_widget_message_text` (сохраняя переносы `<br>` -> `\n`).
   - Время из `time[datetime]` (ISO-8601 UTC).
   - Изображения из `.tgme_widget_message_photo_wrap` (извлекая URL из `style="background-image:url('...')"` через регулярное выражение) либо из превью видео/ссылок (`.tgme_widget_message_video_thumb`, `.link_preview_image`), если обычного фото нет.
5. Игнорируй сервисные сообщения (закреп, смена фото канала), пустые сообщения без текста и пересылки-рекламу.

## Валидация изображения и дедупликация по `seen_urls`

1. **Фильтр `seen_urls`**:
   - Проверяй `canonical_url` (и `data-post` ID) по `data/state.json["seen_urls"]` **до** вызова DeepSeek или скачивания тяжёлых ресурсов.
   - Также отбрасывай материалы старше 36 часов по `published_at`.
2. **Валидация фото**:
   - Проверь ссылку на изображение запросом `HEAD` (при `405`/`403` делай потоковый `GET` с проверкой заголовков).
   - Фото считается валидным, если `status_code == 200`, `Content-Type` начинается с `image/` (не `image/svg+xml` и не `image/x-icon`) и размер тела `> 1024` байт (отсев 1×1 трекеров) и `<= 10 MB`.
   - Если ссылка битая или фото отсутствует — верни `image_url: null` и `has_valid_photo: false` (дальше сработает генерация через `image_prompt_json`).

## Унифицированный формат элемента (NormalizedItem)

```json
{
  "item_id": "KyivCityOfficial/12345",
  "source": "kyiv_city",
  "category": "kyiv_utility",
  "url": "https://t.me/KyivCityOfficial/12345",
  "title": "Короткий заголовок или первая строка",
  "raw_text": "Полный очищенный текст источника",
  "published_at": "2026-12-13T10:15:00Z",
  "image_url": "https://cdn4.telesco.pe/file/...",
  "has_valid_photo": true
}
```
