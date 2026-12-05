"""flowex / upex 2.5 — регистрация и вход (auth.py).

Два варианта входа, оба ведут к одному аккаунту:
  1. Google — POST /v1/auth/google (проверка Google ID token через google-auth).
  2. Email + 6-значный код — POST /v1/auth/email/start и /v1/auth/email/verify.

Хранение — SQLite в data/auth.db (data/ никогда не публикуется, см. .gitignore).
Дедупликация СТРОГО по google_sub; email — запасной ключ: повторный вход
через тот же Google-аккаунт возвращает ТОГО ЖЕ пользователя (имя, дата
рождения, чаты, квота), нового не создаёт.

Сессионный токен — JWT HS256, срок 30 дней. Секрет подписи: env
UPEX_AUTH_SECRET, иначе файл data/.auth_secret (0600, создаётся сам).
Никаких паролей/ключей в коде нет — см. .env.example.

Зависимости: PyJWT (токены), google-auth (только для Google-входа, импорт
ленивый — без него остальные эндпоинты работают). Отправка писем — stdlib
smtplib; если SMTP не настроен, /v1/auth/email/start честно отвечает 503.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Dict, Optional, Tuple

SESSION_TTL_DAYS = 30
CODE_TTL_MINUTES = 10
CODE_RESEND_INTERVAL_SEC = 60      # не чаще 1 раза в 60 сек на email
CODE_SENDS_PER_HOUR = 5            # не более 5 отправок кода в час на email
CODE_MAX_VERIFY_ATTEMPTS = 5       # не более 5 неверных вводов на один код

# Google OAuth client id (тип «Web application», проект flowex,
# ID flowex-516813) — audience для проверки ID-токенов. Это только
# Client ID, не секрет: его безопасно хранить в коде и в репозитории.
# Переменная окружения UPEX_GOOGLE_CLIENT_ID имеет приоритет.
DEFAULT_GOOGLE_CLIENT_ID = "986907564730-de5mp0j7j09619m90of2dnf30o3mv049.apps.googleusercontent.com"


def google_client_id() -> str:
    """Client ID для проверки Google ID token: env или значение по умолчанию."""
    return os.environ.get("UPEX_GOOGLE_CLIENT_ID", "").strip() or DEFAULT_GOOGLE_CLIENT_ID

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class AuthError(Exception):
    """Ошибка аутентификации с HTTP-статусом для FastAPI."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class SmtpNotConfigured(AuthError):
    def __init__(self) -> None:
        super().__init__(503, "Почта не настроена: задайте SMTP_HOST и SMTP_FROM (см. .env.example).")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise AuthError(400, "Некорректный email.")
    return email


def validate_profile(name: Optional[str], birthdate: Optional[str]) -> Tuple[str, str]:
    """Имя — непустое (1..100 символов); дата — валидная, не в будущем,
    год не раньше 1900 (возраст разумный: 0..~126 лет)."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise AuthError(400, "Имя не может быть пустым.")
    if len(clean_name) > 100:
        raise AuthError(400, "Имя слишком длинное (максимум 100 символов).")
    if not birthdate:
        raise AuthError(400, "Укажите дату рождения.")
    try:
        born = date.fromisoformat(str(birthdate).strip())
    except ValueError:
        raise AuthError(400, "Дата рождения должна быть в формате ГГГГ-ММ-ДД.")
    today = date.today()
    if born > today:
        raise AuthError(400, "Дата рождения не может быть в будущем.")
    if born.year < 1900:
        raise AuthError(400, "Дата рождения выглядит неправдоподобно (раньше 1900 года).")
    return clean_name, born.isoformat()


def public_profile(row: sqlite3.Row) -> Dict[str, object]:
    return {
        "id": int(row["id"]),
        "email": row["email"],
        "name": row["name"],
        "birthdate": row["birthdate"],
        "created_at": row["created_at"],
    }


class AuthStore:
    """Пользователи + коды подтверждения в SQLite (data/auth.db)."""

    def __init__(self, data_dir: str = "./data") -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "auth.db"
        self._lock = threading.RLock()
        self._secret = self._load_or_create_secret()
        self._init_db()

    # -- секрет подписи токенов -------------------------------------------
    def _load_or_create_secret(self) -> bytes:
        env_secret = os.environ.get("UPEX_AUTH_SECRET", "").strip()
        if env_secret:
            if len(env_secret) < 16:
                raise AuthError(500, "UPEX_AUTH_SECRET слишком короткий (минимум 16 символов).")
            return env_secret.encode("utf-8")
        secret_file = self.data_dir / ".auth_secret"
        if secret_file.exists():
            raw = secret_file.read_bytes().strip()
            if len(raw) >= 32:
                return raw
        new_secret = secrets.token_bytes(32)
        tmp = secret_file.with_suffix(".tmp")
        tmp.write_bytes(new_secret)
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, secret_file)
        return new_secret

    # -- БД ----------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    google_sub  TEXT UNIQUE,
                    email       TEXT NOT NULL UNIQUE,
                    name        TEXT,
                    birthdate   TEXT,
                    created_at  TEXT NOT NULL,
                    quota_used  INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS email_codes (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    email       TEXT NOT NULL,
                    code_hash   TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    expires_at  TEXT NOT NULL,
                    attempts    INTEGER NOT NULL DEFAULT 0,
                    consumed    INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_email_codes_email
                    ON email_codes (email, created_at);
                """
            )

    # -- пользователи ------------------------------------------------------
    def get_user_by_id(self, user_id: int) -> Optional[sqlite3.Row]:
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def get_user_by_google_sub(self, google_sub: str) -> Optional[sqlite3.Row]:
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()

    def get_user_by_email(self, email: str) -> Optional[sqlite3.Row]:
        with self._lock, self._connect() as conn:
            return conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

    def _create_user(self, conn: sqlite3.Connection, email: str,
                     google_sub: Optional[str], name: Optional[str]) -> sqlite3.Row:
        cur = conn.execute(
            "INSERT INTO users (google_sub, email, name, birthdate, created_at)"
            " VALUES (?, ?, ?, NULL, ?)",
            (google_sub, email, (name or "").strip() or None, _iso(_utcnow())),
        )
        return conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()

    def get_or_create_google_user(self, google_sub: str, email: str,
                                  name: Optional[str]) -> Tuple[sqlite3.Row, bool]:
        """Дедупликация СТРОГО по google_sub, затем по email (запасной ключ).

        1) Пользователь с таким google_sub уже есть -> возвращаем его
           (имя/дата рождения/квота сохраняются; имя из Google берём, только
           если у пользователя имя пустое; email обновляем, только если он
           свободен).
        2) Иначе пользователь с таким email уже есть -> привязываем к нему
           google_sub и возвращаем его (тот же аккаунт, без дубля).
        3) Иначе создаём нового пользователя, is_new=True.
        """
        email = normalize_email(email)
        if not google_sub:
            raise AuthError(400, "Google ID token не содержит sub.")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
            if row is not None:
                new_name = row["name"] or ((name or "").strip() or None)
                new_email = row["email"]
                if email != row["email"]:
                    clash = conn.execute(
                        "SELECT id FROM users WHERE email = ? AND id != ?", (email, row["id"])
                    ).fetchone()
                    if clash is None:
                        new_email = email
                if new_name != row["name"] or new_email != row["email"]:
                    conn.execute(
                        "UPDATE users SET name = ?, email = ? WHERE id = ?",
                        (new_name, new_email, row["id"]),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
                return row, False
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if row is not None:
                conn.execute("UPDATE users SET google_sub = ? WHERE id = ?", (google_sub, row["id"]))
                if not row["name"] and (name or "").strip():
                    conn.execute("UPDATE users SET name = ? WHERE id = ?", (name.strip(), row["id"]))
                conn.commit()
                return conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone(), False
            return self._create_user(conn, email, google_sub, name), True

    def get_or_create_email_user(self, email: str) -> Tuple[sqlite3.Row, bool]:
        email = normalize_email(email)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if row is not None:
                return row, False
            return self._create_user(conn, email, None, None), True

    def update_profile(self, user_id: int, name: str, birthdate: str) -> sqlite3.Row:
        clean_name, born = validate_profile(name, birthdate)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET name = ?, birthdate = ? WHERE id = ?",
                (clean_name, born, user_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise AuthError(404, "Пользователь не найден.")
        return row

    def add_quota_used(self, user_id: int, tokens: int) -> None:
        """Суммарный расход токенов аккаунта (информационно; дневной лимит
        по-прежнему считает quota.py по bucket'у аккаунта)."""
        if tokens <= 0:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET quota_used = quota_used + ? WHERE id = ?",
                (int(tokens), user_id),
            )
            conn.commit()

    # -- сессионные токены (JWT HS256, 30 дней) ----------------------------
    def issue_session_token(self, user: sqlite3.Row) -> str:
        try:
            import jwt
        except ImportError as exc:
            raise AuthError(503, "PyJWT не установлен (см. requirements.txt).") from exc
        now = _utcnow()
        payload = {
            "sub": str(user["id"]),
            "email": user["email"],
            "typ": "session",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=SESSION_TTL_DAYS)).timestamp()),
        }
        return jwt.encode(payload, self._secret, algorithm="HS256")

    def verify_session_token(self, token: Optional[str]) -> Optional[sqlite3.Row]:
        """None — токена нет; AuthError(401) — токен есть, но невалиден."""
        if not token:
            return None
        try:
            import jwt
        except ImportError as exc:
            raise AuthError(503, "PyJWT не установлен (см. requirements.txt).") from exc
        try:
            payload = jwt.decode(
                token, self._secret, algorithms=["HS256"],
                options={"require": ["exp", "iat", "sub"]},
            )
        except Exception as exc:
            raise AuthError(401, "Недействительный или просроченный токен сессии.") from exc
        if payload.get("typ") != "session":
            raise AuthError(401, "Недействительный токен сессии.")
        try:
            user_id = int(payload["sub"])
        except (TypeError, ValueError) as exc:
            raise AuthError(401, "Недействительный токен сессии.") from exc
        user = self.get_user_by_id(user_id)
        if user is None:
            raise AuthError(401, "Пользователь токена не найден.")
        return user

    # -- email-коды ---------------------------------------------------------
    def _code_hash(self, code: str) -> str:
        return hmac.new(self._secret, code.encode("ascii"), hashlib.sha256).hexdigest()

    def issue_email_code(self, email: str) -> str:
        """Генерирует 6-значный код (10 минут) с rate limit.
        Возвращает код (отправка письма — отдельно, в send_verification_email).
        """
        email = normalize_email(email)
        now = _utcnow()
        with self._lock, self._connect() as conn:
            last = conn.execute(
                "SELECT created_at FROM email_codes WHERE email = ? ORDER BY id DESC LIMIT 1",
                (email,),
            ).fetchone()
            if last is not None:
                last_dt = _parse_iso(last["created_at"])
                if last_dt and (now - last_dt).total_seconds() < CODE_RESEND_INTERVAL_SEC:
                    wait = CODE_RESEND_INTERVAL_SEC - int((now - last_dt).total_seconds())
                    raise AuthError(429, f"Код уже отправлен. Повторно можно через {wait} сек.")
            hour_ago = _iso(now - timedelta(hours=1))
            sent_hour = conn.execute(
                "SELECT COUNT(*) AS n FROM email_codes WHERE email = ? AND created_at >= ?",
                (email, hour_ago),
            ).fetchone()["n"]
            if sent_hour >= CODE_SENDS_PER_HOUR:
                raise AuthError(429, "Слишком много запросов кода. Попробуйте через час.")
            code = f"{secrets.randbelow(900_000) + 100_000:06d}"
            conn.execute(
                "INSERT INTO email_codes (email, code_hash, created_at, expires_at)"
                " VALUES (?, ?, ?, ?)",
                (email, self._code_hash(code), _iso(now), _iso(now + timedelta(minutes=CODE_TTL_MINUTES))),
            )
            conn.commit()
        return code

    def verify_email_code(self, email: str, code: str) -> Tuple[sqlite3.Row, bool]:
        """Проверяет код; при успехе ищет/создаёт пользователя по email."""
        email = normalize_email(email)
        code = (code or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            raise AuthError(400, "Код — 6 цифр.")
        now = _utcnow()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM email_codes WHERE email = ? AND consumed = 0"
                " ORDER BY id DESC LIMIT 1",
                (email,),
            ).fetchone()
            if row is None:
                raise AuthError(400, "Код неверный или истёк. Запросите новый.")
            if _parse_iso(row["expires_at"]) is None or _parse_iso(row["expires_at"]) <= now:
                conn.execute("UPDATE email_codes SET consumed = 1 WHERE id = ?", (row["id"],))
                conn.commit()
                raise AuthError(400, "Срок действия кода истёк (10 минут). Запросите новый.")
            if int(row["attempts"]) >= CODE_MAX_VERIFY_ATTEMPTS:
                conn.execute("UPDATE email_codes SET consumed = 1 WHERE id = ?", (row["id"],))
                conn.commit()
                raise AuthError(429, "Слишком много неверных попыток. Запросите новый код.")
            if not hmac.compare_digest(self._code_hash(code), row["code_hash"]):
                conn.execute(
                    "UPDATE email_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],)
                )
                conn.commit()
                raise AuthError(400, "Неверный код.")
            conn.execute("UPDATE email_codes SET consumed = 1 WHERE id = ?", (row["id"],))
            conn.commit()
        return self.get_or_create_email_user(email)


# -- Google ID token ------------------------------------------------------
def verify_google_id_token(id_token: str) -> Dict[str, str]:
    """Проверяет подпись/iss/aud Google ID token через google-auth.
    Возвращает {"sub", "email", "name"}."""
    client_id = google_client_id()
    if not client_id:
        raise AuthError(503, "Google-вход не настроен: задайте UPEX_GOOGLE_CLIENT_ID (см. README).")
    if not id_token:
        raise AuthError(400, "Не передан Google ID token.")
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token
    except ImportError as exc:
        raise AuthError(503, "google-auth не установлен (см. requirements.txt).") from exc
    try:
        info = google_id_token.verify_oauth2_token(
            id_token, google_requests.Request(), client_id
        )
    except Exception as exc:
        raise AuthError(401, f"Недействительный Google ID token: {exc}") from exc
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise AuthError(401, "Недействительный issuer Google ID token.")
    email = (info.get("email") or "").strip().lower()
    if not info.get("sub") or not email:
        raise AuthError(401, "Google ID token не содержит sub/email.")
    if not info.get("email_verified", True):
        raise AuthError(401, "Email в Google-аккаунте не подтверждён.")
    return {"sub": str(info["sub"]), "email": email, "name": (info.get("name") or "").strip()}


# -- отправка писем (SMTP, stdlib) -----------------------------------------
def smtp_configured() -> bool:
    return bool(os.environ.get("SMTP_HOST", "").strip() and os.environ.get("SMTP_FROM", "").strip())


def render_code_email(code: str) -> str:
    """HTML-письмо с кодом в стиле flowex (тёмная тема, логотип fx текстом)."""
    template_path = Path(__file__).resolve().parent / "email_template.html"
    if template_path.exists():
        return template_path.read_text(encoding="utf-8").replace("{{CODE}}", code)
    return (
        "<html><body><p>Ваш код для входа в flowex: <b>"
        + code
        + "</b>. Действует 10 минут.</p></body></html>"
    )


def send_verification_email(to_email: str, code: str) -> None:
    """Отправляет письмо с кодом. 503 — SMTP не настроен; 502 — ошибка отправки."""
    if not smtp_configured():
        raise SmtpNotConfigured()
    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    sender = os.environ["SMTP_FROM"].strip()
    msg = EmailMessage()
    msg["Subject"] = f"Ваш код для входа в flowex: {code}"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(
        f"Ваш код для входа в flowex: {code}\n\n"
        "Код действует 10 минут. Если вы не запрашивали вход, просто проигнорируйте это письмо."
    )
    msg.add_alternative(render_code_email(code), subtype="html")
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls()
        with server:
            if user:
                server.login(user, password)
            server.send_message(msg)
    except (smtplib.SMTPException, OSError, ValueError) as exc:
        raise AuthError(502, f"Не удалось отправить письмо с кодом: {exc}") from exc
