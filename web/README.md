# flowex / upex 2.5 — веб-студия

Веб-чат для upex 2.5 (база Qwen3-4B-Instruct-2507 в 4-bit + опциональный
LoRA-адаптер). Адаптация студии из заброшенного 400M-проекта
(`~/workspace/flowex-upex/project/web_flowex_upex.py`) под HF-модель.

## Что внутри

| Файл | Назначение |
|---|---|
| `server.py` | FastAPI: UI на `/`, `/health`, `/v1/chat`, `/v1/quota`, `/v1/session/reset`, `/v1/code/check`, `/v1/code/run` (заглушка), `/v1/auth/*` (регистрация/вход) |
| `model.py` | Загрузка базы 4-bit + LoRA, генерация через chat template, парсинг `<\|thought\|>` / `<\|code\|>` / `<\|explain\|>`, identity guard (тот же regex, что в `../inference_upex.py`) |
| `auth.py` | Пользователи в SQLite `data/auth.db`, сессионные JWT (HS256, 30 дней), Google ID token, email-коды (6 цифр, 10 минут, rate limit), отправка писем через SMTP (stdlib) |
| `email_template.html` | HTML-письмо с кодом в стиле flowex (тёмная тема, логотип fx, крупный код) |
| `.env.example` | Пример переменных окружения (Google client id, секрет токенов, SMTP) — без значений |
| `quota.py` | Дневная квота 50 000 токенов/день: HMAC-подписанная cookie устройства, резервирование до генерации, списание по факту, сброс в 00:00 UTC |
| `memory.py` | История сессий (JSON на диске, сжатие в summary после 12 ходов) + долговременные факты пользователя («запомни / мой стек...») |
| `sandbox.py` | Выполнение кода ОТКЛЮЧЕНО (501); только статическая проверка синтаксиса Python через `ast.parse` — код не выполняется |

## Как запустить локально

```bash
cd ~/workspace/flowex/upex-2.5/web
python -m venv .venv
.venv/bin/pip install -r requirements.txt

# Без адаптера (чистая база):
.venv/bin/python server.py --host 127.0.0.1 --port 8000

# С LoRA-адаптером:
.venv/bin/python server.py --adapter /path/to/upex-2.5-lora --host 127.0.0.1 --port 8000

# Без загрузки модели (проверить UI, квоту, /health):
.venv/bin/python server.py --no-model
```

Переменные окружения вместо флагов: `UPEX_BASE_MODEL`, `UPEX_ADAPTER_DIR`,
`UPEX_DAILY_LIMIT`, `UPEX_DATA_DIR` (по умолчанию `./data` — там сессии,
квоты, память, пользователи `auth.db` и HMAC-секреты; не коммитить/не
публиковать `data/`).

## Регистрация и вход (`/v1/auth/*`)

Два варианта входа, оба ведут к одному аккаунту (`data/auth.db`, SQLite):

| Эндпоинт | Что делает |
|---|---|
| `POST /v1/auth/google` | `{"id_token"}` — Google ID token (из Google Sign-In в приложении). Проверяет подпись/iss/aud через `google-auth` (`aud` = `UPEX_GOOGLE_CLIENT_ID`). Дедупликация СТРОГО по `google_sub`, email — запасной ключ: повторный вход тем же Google-аккаунтом возвращает ТОГО ЖЕ пользователя (имя, дата рождения, чаты, квота), нового не создаёт |
| `POST /v1/auth/email/start` | `{"email"}` — генерирует 6-значный код (10 минут) и отправляет HTML-письмо. Rate limit: не чаще 1 раза в 60 сек на email, не более 5 отправок в час; не более 5 неверных вводов на код |
| `POST /v1/auth/email/verify` | `{"email", "code"}` — проверяет код, ищет/создаёт пользователя по email |
| `POST /v1/auth/profile` | `{"name", "birthdate"}` + `Authorization: Bearer <token>` — сохраняет имя и дату рождения (имя непустое, дата `ГГГГ-ММ-ДД`, не в будущем, не раньше 1900) |
| `GET /v1/auth/me` | Профиль по токену; без токена — 401 |

Все успешные входы возвращают `{"token", "token_type": "Bearer",
"expires_in_days": 30, "user": {"id", "email", "name", "birthdate",
"created_at"}, "is_new": true|false}`. Токен — JWT HS256, срок 30 дней.
Передаётся в `Authorization: Bearer <token>` или (для `/v1/chat`) полем
`auth_token` в теле. С токеном `/v1/chat` и `/v1/quota` считают квоту,
память и историю по аккаунту (`user_<id>`); без токена — старый режим
по cookie устройства, как раньше.

### Переменные окружения для входа (см. `.env.example`)

| Переменная | Зачем | Где взять |
|---|---|---|
| `UPEX_GOOGLE_CLIENT_ID` | `aud` для проверки Google ID token | Уже вшит как значение по умолчанию в `auth.py` (проект flowex, Web client `986907564730-de5mp0j7j09619m90of2dnf30o3mv049.apps.googleusercontent.com`). Переменная окружения необязательна, только переопределяет его. Нужен только Client ID, не секрет |
| `UPEX_AUTH_SECRET` | Секрет подписи JWT (мин. 16 символов) | Любая длинная случайная строка. Если пусто — сервер сам создаст `data/.auth_secret` (0600) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM` | Отправка писем с кодом | Данные вашего почтового сервера. Для Gmail: `smtp.gmail.com:587`, `SMTP_PASS` — пароль приложения (16 символов, Google-аккаунт → Безопасность → Пароли приложений), обычный пароль не подойдёт |

Google-вход настроен по умолчанию (Client ID вшит в код). Без SMTP `/v1/auth/email/start` отвечает 503 «Почта не
настроена» — честно, а не видом, что код отправлен. `/health` показывает
`"auth": {"google_configured": ..., "smtp_configured": ...}`.

Требования: GPU ~16 ГБ VRAM (проверено на Colab T4), ~8 ГБ скачанных весов
базы, первый запуск скачивает их с Hugging Face (~1 мин на быстром канале).

## Как подключить адаптер после скачивания с Диска

1. Скачать папку `MyDrive/flowex/upex-2.5-lora/` с Google Drive (аккаунт
   greccoice@gmail.com) в любое место, например `~/workspace/flowex/upex-2.5-lora/`.
2. Проверить, что внутри есть `adapter_config.json` и `adapter_model.safetensors`
   (без `adapter_config.json` сервер честно упадёт обратно на чистую базу
   и напишет об этом в лог — см. `model.py: adapter_available()`).
3. Перезапустить сервер с флагом `--adapter ~/workspace/flowex/upex-2.5-lora`
   (или `UPEX_ADAPTER_DIR=...`).
4. Проверить `/health`: должно быть `"adapter_loaded": true`, и задать
   модели «Привет! Кто ты?» — ответ должен быть «upex 2.5, разработан flowex.».

Перезапуск обязателен: адаптер подключается один раз при загрузке модели,
горячей смены адаптера без рестарта нет.

## API

- `GET /health` — `model_loaded`, `adapter_loaded`, `device`, лимит квоты,
  `auth.google_configured` / `auth.smtp_configured`.
- `GET /v1/quota?user_id=...` — остаток дневного лимита (ставит cookie устройства).
  С `Authorization: Bearer <token>` — квота аккаунта + поле `user`.
- `POST /v1/chat` — `{"session_id", "user_id", "message", "max_new_tokens", "temperature", "top_p", "auth_token?"}` →
  `{"thought", "code", "explain", "tokens_generated", "identity_blocked", "quota"}`.
  При исчерпанном лимите — HTTP 429, при незагруженной модели — HTTP 503.
  Rate limit: 30 запросов/мин с одного IP. С токеном (заголовок Bearer или
  поле `auth_token`) — квота и история по аккаунту; ответ содержит `user`.
- `POST /v1/auth/google`, `POST /v1/auth/email/start`,
  `POST /v1/auth/email/verify`, `POST /v1/auth/profile`,
  `GET /v1/auth/me` — регистрация/вход, см. раздел выше.
- `POST /v1/session/reset` — очистить историю сессии.
- `POST /v1/code/check` — статическая проверка синтаксиса Python (без выполнения).
- `POST /v1/code/run` — всегда HTTP 501: выполнение кода отключено намеренно.

## Что переиспользовано, а что переписано

- **Переиспользовано (логика, не код дословно):** квота — резервирование/
  списание, HMAC-cookie, сброс в 00:00 UTC; память — сессии на диске,
  rolling summary, LTM-факты по ключевым словам; UI — раскладка, бейдж
  квоты, блоки thought/code/explain, скачивание кода.
- **Переписано:** загрузка модели (кастомный 400M-трансформер →
  HF AutoModel 4-bit + PeftModel), генерация (свои спец-токены →
  chat template Qwen3), подсчёт токенов (HF tokenizer), парсинг ответа.
- **Убрано:** потоковая генерация SSE (старый `iter_sse` опирался на
  кастомный движок; `/v1/chat` синхронный), авто-ремонт кода через
  песочницу, анализатор проекта/сканер рабочей папки.

## Что ещё не сделано

1. **LoRA-адаптер** — в Colab, на диске его пока нет; сервер работает на
   чистой базе до его появления (см. выше).
2. **Потоковая генерация (SSE)** — чат синхронный; UI ждёт полный ответ.
   Нужен `TextIteratorStreamer` из transformers.
3. **Безопасная песочница выполнения кода** — `/v1/code/run` возвращает 501.
   Нужна изоляция (контейнер/отдельный процесс без сети и ФС) + ревью;
   изоляция старого проекта (временный каталог + таймаут) для публичного
   сервиса недостаточна.
4. **Аутентификация** — готова (см. раздел «Регистрация и вход»):
   Google-вход и email-код, SQLite в `data/auth.db`, JWT на 30 дней, квота
   по аккаунту. Не проверено вживую: Google-вход без Client ID и отправка
   письма без SMTP (нужны данные от пользователя).
5. **Продакшн-развёртывание** — нет HTTPS, reverse proxy, логов в файл,
   метрик; сервер рассчитан на `127.0.0.1` / доверенную сеть.
6. **Тесты** — есть только `py_compile` + smoke-тест эндпоинтов без модели;
   нет автотестов квоты/памяти/identity guard.
