---
name: deepseek-news-pipeline
description: >-
  Навыки для телеграмма (Telegram skills): архитектор пайплайна DeepSeek API (deepseek-chat,
  json_object), квот рубрик (40/30/20/10), памяти data/state.json за 36 часов и GitHub Actions
  cron-workflow с коммитом [skip ci]. Используй этот навык при проектировании оркестратора,
  схемы state.json и CI/CD-деплоя. Активируется по команде «навыки для телеграмма» или «telegram skills».
---

# Архитектор пайплайна DeepSeek + GitHub Actions (`deepseek-news-pipeline`)

Связывает сбор новостей, состояние `data/state.json`, обработку в DeepSeek API, подготовку изображения и публикацию в Telegram в единый идемпотентный цикл для GitHub Actions.

## Интеграция с DeepSeek API

- **SDK**: официальный `openai` Python SDK с кастомным `base_url`.
- **Параметры**:
  - `base_url="https://api.deepseek.com"`
  - `api_key=os.environ["DEEPSEEK_API_KEY"]`
  - `model="deepseek-chat"`
  - `response_format={"type": "json_object"}`
  - `temperature=0.3` (для редактора) / `0.1` (для фактчекера и сжатия).
- **Валидация ответа**: парси `json.loads(...)` и валидируй через `pydantic` / строгую схему; при невалидном JSON или обрыве делай 1 повторный вызов.

## Квоты рубрик (40% / 30% / 20% / 10%)

| Ключ рубрики | Источник | Доля | Режим выхода |
| :--- | :--- | :--- | :--- |
| `laws_wallet` | `sud.ua` (RSS) | **40%** | Обычная лента |
| `kyiv_utility` | `@KyivCityOfficial` (`t.me/s/`) | **30%** | Обычная лента |
| `antistress_digest` | `@suspilnenews` (`t.me/s/`) | **20%** | Дайджесты в **08:15** и **21:00** (`Europe/Kyiv`) |
| `fop_business` | `epravda.com.ua` (RSS) | **10%** | Обычная лента |

### Алгоритм выбора кандидата по квотам

1. Сначала проверь окно дайджеста `@suspilnenews` (08:15 или 21:00 по `Europe/Kyiv`, если дайджест ещё не отправлен в `digests_sent`).
2. Для обычных публикаций считай дефицит каждой рубрики за скользящее окно 36 часов (или текущие сутки):
   `deficit[cat] = target_share[cat] - (published_count[cat] / max(total_published, 1))`.
3. Сортируй доступные кандидаты по убыванию `deficit[cat]`, затем по свежести (`published_at`).
4. Не позволяй одному источнику публиковаться 3 раза подряд, если есть свежие кандидаты из других рубрик.

## Схема `data/state.json` и очистка старше 36 часов

Храни всё состояние в одном детерминированном JSON-файле (отсортированные ключи, UTF-8, `ensure_ascii=False`, `indent=2`):

```json
{
  "schema_version": 1,
  "last_post_at": "2026-12-13T10:30:00Z",
  "seen_urls": {
    "https://sud.ua/...": "2026-12-13T10:00:00Z",
    "KyivCityOfficial/12345": "2026-12-13T10:15:00Z"
  },
  "published_36h": [
    {
      "id": "sud_20261213_01",
      "source": "sud.ua",
      "category": "laws_wallet",
      "url": "https://sud.ua/...",
      "title": "Заголовок",
      "summary": "Краткая суть для дедупликации",
      "published_at": "2026-12-13T10:30:00Z",
      "telegram_message_id": 4821
    }
  ],
  "digests_sent": {
    "2026-12-13": {
      "morning_0815": true,
      "evening_2100": false
    }
  },
  "last_alert_at": null
}
```

### Очистка состояния (Pruning)

В начале и перед сохранением каждого запуска удаляй:
- из `published_36h` — все записи, у которых `now_utc - published_at > 36 hours`;
- из `seen_urls` — все записи старше 36 часов (или 72 часов, если RSS долго держит старые элементы, но `published_36h` строго 36 часов);
- из `digests_sent` — даты старше 7 дней.

## Единый идемпотентный цикл прогона

1. Загрузить и валидировать `data/state.json` -> выполнить очистку `> 36h`.
2. Проверить временной интервал с `last_post_at` и окно дайджеста (`tg-channel-admin`).
3. Собрать свежие кандидаты (`tg-source-scraper`), отсеивая `seen_urls`.
4. Выбрать приоритетного кандидата по квотам (или собрать пачку для дайджеста `@suspilnenews`).
5. Прогнать через `tg-news-editor` (дедупликация `NEW` | `DUPLICATE` | `UPDATE`, рерайт 350–600 / ≤ 850, при необходимости 2-й проход сжатия, `image_prompt_json`).
6. Прогнать через `tg-fact-checker` (`APPROVE` | `REVISE` | `REJECT` + санитизация `image_prompt_json`).
7. Сверстать HTML (`tg-post-formatter`) и подготовить фото:
   - рабочее фото из источника -> иначе генерация по `sanitized_image_prompt_json` -> иначе резервная карточка Pillow.
8. Опубликовать через `tg-bot-publisher` (`sendPhoto`, `parse_mode="HTML"`).
9. Обновить `data/state.json` (`seen_urls`, `published_36h`, `last_post_at`, `digests_sent`) и атомарно записать файл на диск.

## GitHub Actions Workflow (`.github/workflows/news-bot.yml`)

Обязательные элементы workflow:

- **Триггеры**: `schedule` (`cron`) + `workflow_dispatch` (для ручного запуска).
- **Защита от гонок**: `concurrency: { group: news-bot-state, cancel-in-progress: false }` — чтобы два запуска не конфликтовали при пуше `data/state.json`.
- **Права**: `permissions: { contents: write }`.
- **Секреты**: `DEEPSEEK_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `ADMIN_ID` (и ключ генератора изображений).
- **Сохранение `data/state.json`** (только если файл реально изменился):
  ```bash
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git add data/state.json
  if ! git diff --cached --quiet; then
    git commit -m "chore(state): update state.json [skip ci]"
    git pull --rebase origin main
    git push origin main
  fi
  ```
- Обязательно включай `[skip ci]` в сообщение коммита, чтобы пуш состояния не запускал лишние CI-проверки.

## Карта маршрутизации расширенных навыков (Київ.PLAN)

При генерации постов, редактировании промптов (`prompts.py`) и формировании `image_prompt_json` / карточек (`media.py`) автоматически подключай связку из 5 профильных скиллов поверх базовых 7 Telegram-навыков:

- **Написание и живой ритм**: `tg-news-editor` → **`unprompted-copywriting`** (сильный лид в первых 2 строках, удаление AI-воды и канцелярита).
- **Вычитка и удержание лимита**: `tg-fact-checker` → **`copy-editing`** (7 проходов Seven-Sweeps, удержание 350–600 / потолок 850 символов).
- **Микротипографика**: **`typography`** (длинное тире `—`, кавычки `« »`, апостроф `’`, маркеры `•`/`▪`/`✦`/`⌖`, абзацы 2–4 строки и «воздух»).
- **Нативная Telegram HTML-вёрстка**: `tg-post-formatter` + **`telegram-automation`** (`<b>`, `<u>`, `<code>`, `<blockquote>`, `<a href="...">`, валидация тегов; в основной ленте «Київ.PLAN» без `<i>`).
- **Визуальная упаковка и `image_prompt_json`**: **`canvas-design`** (ч/б газетная эстетика New York newspaper style, 1:1 / 4:5 / 16:9, безопасные зоны Telegram) + `tg-fact-checker` + `tg-channel-admin` (Pillow fallback).

