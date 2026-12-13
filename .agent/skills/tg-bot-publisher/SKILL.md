---
name: tg-bot-publisher
description: >-
  Навыки для телеграмма (Telegram skills): публикатор постов через Telegram Bot API (sendPhoto,
  parse_mode=HTML). Используй этот навык при отправке фото с подписью, контроле лимита caption
  1024 символа, обработке ошибок 429 Too Many Requests (retry_after) и загрузке фото через
  буфер памяти как InputFile. Активируется по команде «навыки для телеграмма» или «telegram skills».
---

# Публикатор Telegram Bot API (`tg-bot-publisher`)

Надёжно публикует готовые посты в Telegram-канал строго в формате фото + подпись (`sendPhoto`, `parse_mode="HTML"`).

## Жёсткие правила публикации

1. **Только с изображением**: используй метод `sendPhoto`. Никогда не деградируй к `sendMessage` без фото — если нет картинки из источника, используй сгенерированную картинку или резервную карточку Pillow (см. `tg-channel-admin`).
2. **Только `parse_mode="HTML"`**: передавай валидный HTML из `tg-post-formatter`.
3. **Лимит `caption` — 1024 символа**:
   - Перед отправкой проверь видимую длину `caption` (после снятия тегов и `html.unescape`).
   - Если видимая длина `> 1024` — немедленно останови отправку и подними исключение (пост должен был пройти 2-й проход сжатия до ≤ 850 символов).
4. **Безопасность токена**: читай `TELEGRAM_BOT_TOKEN` и `TELEGRAM_CHANNEL_ID` из переменных окружения; никогда не логируй URL вида `https://api.telegram.org/bot<TOKEN>/...` целиком.

## Стратегия передачи изображения (`URL` vs `InputFile` в памяти)

Многие CDN (`telesco.pe`, новостные сайты с anti-hotlink или защитой Cloudflare) отклоняют запросы серверов Telegram при передаче `photo` строкой URL.

1. **Рекомендуемый (надёжный) путь**:
   - Скачай изображение в буфер памяти (`io.BytesIO`) через `httpx` (с нужным `User-Agent` и `Referer` источника, если требуется).
   - Проверь ограничения Telegram Bot API для фото:
     - Размер файла `<= 10 MB`.
     - Формат JPEG / PNG / WEBP (если WEBP/нестандартный формат вызывает ошибку — перекодируй через Pillow в JPEG в памяти).
     - Сумма сторон `width + height <= 10000`, соотношение сторон `<= 20`.
   - Отправь через `multipart/form-data` как `InputFile`:
     - Для `httpx`: `files={"photo": ("image.jpg", buffer.getvalue(), "image/jpeg")}`, `data={"chat_id": channel_id, "caption": html_caption, "parse_mode": "HTML"}`.
     - Для `aiogram` / `python-telegram-bot`: `BufferedInputFile(buffer.getvalue(), filename="image.jpg")` / `InputFile(buffer, filename="image.jpg")`.
2. **Если сначала пробуешь URL**:
   - При ошибке `400 Bad Request` (`failed to get HTTP URL content` / `wrong file identifier/HTTP URL specified` / `WEBPAGE_CURL_FAILED`) автоматически скачай картинку в `BytesIO` и повтори отправку как `InputFile`.

## Обработка ошибок и `429 Too Many Requests`

Реализуй цикл отправки с ограничением числа попыток (до 4 попыток):

- **`429 Too Many Requests`**:
  - Извлеки `response.json()["parameters"]["retry_after"]` (в секундах).
  - Сделай паузу `retry_after + random.uniform(0.5, 1.5)` и повтори запрос.
- **`5xx` / сетевые ошибки (`httpx.TimeoutException`, `ConnectError`)**:
  - Экспоненциальная пауза: `2s -> 4s -> 8s` (+ jitter).
- **`400 Bad Request` с ошибкой парсинга HTML (`can't parse entities`)**:
  - Не ретрай вслепую: зафиксируй ошибку, проверь экранирование/закрытие тегов через `tg-post-formatter` или уведоми `ADMIN_ID`.
- **`401 Unauthorized` / `403 Forbidden` (бот не админ канала)**:
  - Критическая ошибка без ретраев — немедленный алерт на `ADMIN_ID`.

## Контракт результата публикации

Возвращай структурированный результат для записи в `data/state.json`:

```json
{
  "ok": true,
  "message_id": 4821,
  "chat_id": "@your_channel",
  "published_at": "2026-12-13T12:00:05Z",
  "photo_source": "source_url | generated | pillow_fallback"
}
```
