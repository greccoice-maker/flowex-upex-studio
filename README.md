# flowex / upex 2.5 — студия (FastAPI)

Веб-чат для **upex 2.5** — ассистента по программированию от **flowex**.
База: `Qwen/Qwen3-4B-Instruct-2507` в 4-bit + LoRA-адаптер upex 2.5
(адаптер в репозиторий **не входит** — он лежит на Google Drive,
`MyDrive/flowex/upex-2.5-lora/`, 1.6 ГБ).

## Что внутри

| Путь | Назначение |
|---|---|
| `web/server.py` | FastAPI: UI на `/`, `/health`, `/v1/chat`, `/v1/quota`, `/v1/session/reset`, `/v1/code/check`, `/v1/code/run` (всегда 501 — выполнение кода отключено) |
| `web/model.py` | Загрузка базы 4-bit + LoRA, генерация, парсинг `<\|thought\|>` / `<\|code\|>` / `<\|explain\|>`, identity guard |
| `web/quota.py` | Дневная квота 50 000 токенов/день (HMAC-cookie устройства) |
| `web/memory.py` | История сессий + долговременные факты пользователя |
| `web/sandbox.py` | Только статическая проверка синтаксиса Python, код не выполняется |
| `SYSTEM_PROMPT.md` | Системный промпт upex 2.5 (идентичность: всегда upex 2.5 от flowex) |
| `FLOWEX_UPEX_Studio_Colab.ipynb` | Готовый ноутбук: Colab (бесплатный T4) + Cloudflare Tunnel |
| `web/COLAB_CLOUDFLARE.md` | Инструкция бесплатного запуска |
| `web/Dockerfile` | Образ для постоянного хостинга (HF Spaces, порт 7860) |

## Быстрый старт — бесплатно (Colab + Cloudflare Tunnel)

Подробно: [`web/COLAB_CLOUDFLARE.md`](web/COLAB_CLOUDFLARE.md).

1. Откройте ноутбук в Colab:
   `https://colab.research.google.com/github/greccoice-maker/flowex-upex-studio/blob/main/FLOWEX_UPEX_Studio_Colab.ipynb`
2. Включите GPU: Среда выполнения → Изменить тип среды выполнения → GPU (T4).
3. Запустите все ячейки по порядку (Runtime → Run all).
4. Разрешите доступ к Google Drive, когда ноутбук попросит, — оттуда
   берётся LoRA-адаптер.
5. Ноутбук сам скачает модель (~8 ГБ), запустит сервер и поднимет
   Cloudflare Tunnel. Публичный адрес вида
   `https://xxxx.trycloudflare.com` будет напечатан в выводе ячейки
   с туннелем и сохранён в `/content/public_url.txt`.
6. Проверьте: `GET https://xxxx.trycloudflare.com/health` —
   `"model_loaded": true, "adapter_loaded": true`.
7. Вставьте этот адрес в APK flowex: Настройки → адрес сервера →
   «Проверить» → «Сохранить». Баннер «Сервер студии не задан» исчезнет.

## Локальный запуск

```bash
pip install -r web/requirements.txt
python web/server.py --adapter /path/to/upex-2.5-lora --host 0.0.0.0 --port 8000
# Без модели (проверка UI/квоты): python web/server.py --no-model
```

Требования: GPU ~16 ГБ VRAM (проверено на Colab T4), ~8 ГБ весов базы
(скачиваются с Hugging Face при первом запуске).

## API

- `GET /health` — `model_loaded`, `adapter_loaded`, `device`, лимит квоты.
- `GET /v1/quota` — остаток дневного лимита.
- `POST /v1/chat` — `{"session_id", "user_id", "message", "max_new_tokens",
  "temperature", "top_p"}` → `{"thought", "code", "explain",
  "tokens_generated", "identity_blocked", "quota"}`.
  При исчерпанном лимите — HTTP 429, при незагруженной модели — HTTP 503.

## Безопасность

- В репозитории **нет** данных (`data/` — сессии, квоты и HMAC-секрет
  создаются при запуске и никогда не публикуются), **нет** LoRA-адаптера
  и **нет** ключей/токенов. Секрет квоты генерируется при первом запуске
  сервера и хранится только на машине с сервером.
- Выполнение сгенерированного кода отключено намеренно (`/v1/code/run`
  всегда возвращает 501).
- Публичный туннель Cloudflare открывает чат всем, у кого есть его адрес.
  Не публикуйте адрес туннеля в открытых местах; для постоянного
  публичного сервиса нужна аутентификация (её в студии пока нет).

## Честные ограничения бесплатного варианта

- Сессия Colab живёт несколько часов и отключается при простое; после
  остановки чат в APK перестанет работать до следующего запуска.
- Адрес `trycloudflare.com` меняется при каждом запуске туннеля — после
  перезапуска его нужно заново вписать в APK.
- Для постоянного сервера смотрите `web/HOSTING.md` (платные варианты:
  HF Spaces T4, Vast.ai и др.).
