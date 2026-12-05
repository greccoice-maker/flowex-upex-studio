"""flowex / upex 2.5 — веб-студия (FastAPI).

Адаптация web_flowex_upex.py из заброшенного 400M-проекта под HF-модель:
  - модель: Qwen3-4B-Instruct-2507 в 4-bit + опциональный LoRA-адаптер (model.py);
  - квота 50 000 токенов/день (quota.py), память сессий + LTM (memory.py);
  - песочница выполнения кода ОТКЛЮЧЕНА, только статическая проверка (sandbox.py);
  - ответы в формате thought / code / explain.

Запуск (из каталога web/):  python server.py --adapter ../upex-2.5-lora
Модель грузится лениво при старте; если весов/GPU нет, сервер всё равно
поднимается, /health показывает model_loaded=false, а /v1/chat отвечает 503.
Флаг --no-model — для проверки UI/квоты без загрузки модели.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from auth import (
    AuthError,
    AuthStore,
    google_client_id,
    public_profile,
    send_verification_email,
    smtp_configured,
    verify_google_id_token,
)
from memory import ConversationMemoryManager, LongTermMemoryStore
from model import BASE_MODEL, UpexModel
from quota import DailyTokenQuotaManager, QuotaReservation, sanitize_id
from sandbox import SandboxDisabledError, check_python_syntax, run_code

logger = logging.getLogger("upex.web")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

DEVICE_COOKIE_NAME = "upex_qid"
DEFAULT_DAILY_LIMIT = 50_000


class ChatRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=64)
    user_id: str = Field(default="default_user", min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=16_000)
    max_new_tokens: int = Field(default=512, ge=16, le=4096)
    temperature: float = Field(default=0.2, ge=0.0, le=1.5)
    top_p: float = Field(default=0.92, gt=0.0, le=1.0)
    # Сессионный токен (альтернатива заголовку Authorization: Bearer).
    # Если передан — квота и история считаются по аккаунту, а не по устройству.
    auth_token: Optional[str] = Field(default=None, max_length=2048)


class GoogleAuthRequest(BaseModel):
    id_token: str = Field(..., min_length=1, max_length=8192)


class EmailStartRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)


class EmailVerifyRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    code: str = Field(..., min_length=6, max_length=6)


class ProfileRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    birthdate: str = Field(..., min_length=10, max_length=10)  # ГГГГ-ММ-ДД


class SessionActionRequest(BaseModel):
    session_id: str = Field(default="default", min_length=1, max_length=64)


class CodeCheckRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32_000)
    language: str = Field(default="python", max_length=32)


class CodeRunRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32_000)
    language: str = Field(default="python", max_length=32)


class SlidingWindowRateLimiter:
    def __init__(self, max_requests: int = 30, window_sec: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self._hits: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def allow(self, client_key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_sec
        with self._lock:
            timestamps = [t for t in self._hits.get(client_key, []) if t > cutoff]
            if len(timestamps) >= self.max_requests:
                self._hits[client_key] = timestamps
                return False
            timestamps.append(now)
            self._hits[client_key] = timestamps
            return True


class UpexWebService:
    def __init__(
        self,
        model: UpexModel,
        quota_mgr: DailyTokenQuotaManager,
        data_dir: str = "./data",
        max_sessions: int = 128,
        session_ttl_sec: float = 3600.0,
    ) -> None:
        self.model = model
        self.quota_mgr = quota_mgr
        self.max_sessions = max_sessions
        self.session_ttl_sec = session_ttl_sec
        self.sessions: OrderedDict[str, Tuple[ConversationMemoryManager, float]] = OrderedDict()
        self._lock = threading.Lock()
        self.ltm_store = LongTermMemoryStore(storage_dir=str(Path(data_dir) / "memory"))
        self.sessions_dir = str(Path(data_dir) / "sessions")

    def _evict_expired_locked(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, (_, last) in self.sessions.items() if (now - last) > self.session_ttl_sec]
        for sid in expired:
            self.sessions.pop(sid, None)
        while len(self.sessions) > self.max_sessions:
            self.sessions.popitem(last=False)

    def get_session(self, raw_session_id: str, raw_user_id: str = "default_user") -> ConversationMemoryManager:
        sid = sanitize_id(raw_session_id, fallback="default")
        uid = sanitize_id(raw_user_id, fallback="default_user")
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked()
            if sid in self.sessions:
                mgr, _ = self.sessions[sid]
                self.sessions.move_to_end(sid)
                self.sessions[sid] = (mgr, now)
                return mgr
            mgr = ConversationMemoryManager(
                session_id=sid, user_id=uid,
                count_tokens=self.model.count_tokens,
                ltm_store=self.ltm_store, sessions_dir=self.sessions_dir,
            )
            mgr.load_session()
            self.sessions[sid] = (mgr, now)
            self._evict_expired_locked()
            return mgr

    def reset_session(self, raw_session_id: str) -> None:
        self.get_session(raw_session_id).clear()

    def _input_tokens(self, session: ConversationMemoryManager, message: str) -> int:
        history = session.build_messages(message, reserve_tokens=1280)
        text = "\n".join(m["content"] for m in history) + "\n" + message
        return max(1, self.model.count_tokens(text))

    def run_chat(self, req: ChatRequest, bucket_keys: Tuple[str, ...]) -> Dict[str, object]:
        if not self.model.loaded:
            raise HTTPException(status_code=503, detail="Модель не загружена. Проверьте /health и лог запуска.")
        session = self.get_session(req.session_id, req.user_id)
        input_tokens = self._input_tokens(session, req.message)
        reservation, status = self.quota_mgr.reserve(
            bucket_keys=bucket_keys, input_tokens=input_tokens,
            requested_max_new_tokens=req.max_new_tokens, min_output_tokens=8,
        )
        if reservation is None:
            raise HTTPException(status_code=429, detail={
                "error": f"Дневной лимит {status.daily_limit} токенов исчерпан",
                "daily_limit": status.daily_limit, "used_tokens": status.used_tokens,
                "remaining_tokens": status.remaining_tokens, "reset_at_utc": status.reset_at_utc,
            })
        actual_out = 0
        try:
            session.add_user_turn(req.message)
            messages = session.build_messages(req.message, reserve_tokens=req.max_new_tokens + 256)
            messages.append({"role": "user", "content": req.message})
            result = self.model.generate(
                messages, max_new_tokens=reservation.allowed_new_tokens,
                temperature=req.temperature, top_p=req.top_p,
            )
            actual_out = int(result["tokens_generated"])
            session.add_assistant_turn(
                thought=str(result.get("thought", "")),
                code=str(result.get("code", "")),
                explain=str(result.get("explain", "")),
            )
            q_after = self.quota_mgr.commit(reservation, actual_output_tokens=actual_out)
            return {
                "session_id": session.session_id,
                "thought": result.get("thought", ""),
                "code": result.get("code", ""),
                "explain": result.get("explain", ""),
                "tokens_generated": actual_out,
                "identity_blocked": bool(result.get("identity_blocked", False)),
                "quota": {
                    "daily_limit": q_after.daily_limit, "used_tokens": q_after.used_tokens,
                    "remaining_tokens": q_after.remaining_tokens, "reset_at_utc": q_after.reset_at_utc,
                },
            }
        finally:
            if reservation is not None and not reservation.committed:
                self.quota_mgr.commit(reservation, actual_output_tokens=actual_out, aborted_without_output=(actual_out == 0))


HTML_STUDIO_UI = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>flowex / upex 2.5</title>
<style>
:root { --bg:#0b0f19; --panel:#111827; --card:#161f33; --border:#25324b; --accent:#38bdf8; --warn:#f87171; --text:#e5e7eb; --muted:#94a3b8; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text); font-family:system-ui,-apple-system,sans-serif; display:flex; flex-direction:column; height:100vh; }
header { background:var(--panel); border-bottom:1px solid var(--border); padding:12px 16px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }
header h1 { margin:0; font-size:16px; }
.controls { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.quota-badge { font-size:12px; padding:5px 10px; border-radius:8px; background:rgba(56,189,248,.12); color:var(--accent); border:1px solid rgba(56,189,248,.35); font-variant-numeric:tabular-nums; }
.quota-badge.exhausted { background:rgba(248,113,113,.15); color:var(--warn); border-color:rgba(248,113,113,.45); }
button { background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font-size:13px; cursor:pointer; }
button.primary { background:var(--accent); color:#06101d; font-weight:700; border:none; }
button:disabled, textarea:disabled { opacity:.5; cursor:not-allowed; }
main { flex:1; overflow-y:auto; padding:16px; display:flex; flex-direction:column; gap:14px; }
.msg { max-width:880px; width:100%; margin:0 auto; background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px; line-height:1.55; }
.msg.user { background:#172554; border-color:#1d4ed8; }
.msg.error { background:rgba(127,29,29,.35); border-color:var(--warn); color:#fecaca; }
.thought { font-size:12px; color:var(--muted); border-left:2px solid var(--accent); padding-left:10px; margin-bottom:10px; white-space:pre-wrap; }
.code-wrap { background:#070b14; border:1px solid var(--border); border-radius:8px; margin:10px 0; overflow:hidden; }
.code-bar { background:var(--panel); padding:6px 12px; display:flex; justify-content:space-between; align-items:center; font-size:12px; color:var(--muted); }
pre { margin:0; padding:12px; overflow-x:auto; font-size:13px; color:#34d399; }
.explain { white-space:pre-wrap; }
.meta-bar { margin-top:8px; font-size:11px; color:var(--muted); }
footer { background:var(--panel); border-top:1px solid var(--border); padding:12px 16px; }
.composer { max-width:880px; margin:0 auto; display:flex; gap:8px; }
textarea { flex:1; background:var(--card); border:1px solid var(--border); color:var(--text); border-radius:10px; padding:10px 12px; font-size:14px; resize:none; height:48px; outline:none; }
</style>
</head>
<body>
<header>
  <h1>flowex / upex 2.5</h1>
  <div class="controls">
    <span id="quotaBadge" class="quota-badge">Лимит: 50 000 / 50 000 tok</span>
    <button id="resetBtn" type="button">Новый диалог</button>
  </div>
</header>
<main id="chat" role="log" aria-live="polite"></main>
<footer>
  <div class="composer">
    <textarea id="promptInput" placeholder="Задайте вопрос или задачу..."></textarea>
    <button id="sendBtn" class="primary" type="button">Отправить</button>
  </div>
</footer>
<script>
const sessionId = "sess_" + Math.random().toString(36).slice(2, 10);
const chat = document.getElementById("chat");
const promptInput = document.getElementById("promptInput");
const sendBtn = document.getElementById("sendBtn");
const quotaBadge = document.getElementById("quotaBadge");
function updateQuotaUI(q) {
  if (!q || !q.daily_limit) return;
  const rem = Number(q.remaining_tokens || 0), lim = Number(q.daily_limit || 10000);
  quotaBadge.textContent = `Осталось: ${rem.toLocaleString("ru-RU")} / ${lim.toLocaleString("ru-RU")} tok`;
  if (rem < 16) { quotaBadge.classList.add("exhausted"); promptInput.disabled = true; sendBtn.disabled = true; promptInput.placeholder = `Дневной лимит исчерпан. Сброс (UTC): ${q.reset_at_utc}`; }
}
async function refreshQuota() { try { const r = await fetch("/v1/quota"); if (r.ok) updateQuotaUI(await r.json()); } catch (_) {} }
function downloadCode(code) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([code], {type:"text/plain;charset=utf-8"}));
  a.download = "upex_output.txt"; a.click();
}
async function sendMessage() {
  const text = promptInput.value.trim();
  if (!text || sendBtn.disabled) return;
  promptInput.value = "";
  const uDiv = document.createElement("div"); uDiv.className = "msg user"; uDiv.textContent = text; chat.appendChild(uDiv);
  const bDiv = document.createElement("div"); bDiv.className = "msg";
  bDiv.innerHTML = `<div class="thought" style="display:none"></div><div class="code-slot"></div><div class="explain"></div><div class="meta-bar">Генерация...</div>`;
  chat.appendChild(bDiv); chat.scrollTop = chat.scrollHeight;
  try {
    const resp = await fetch("/v1/chat", { method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({session_id: sessionId, message: text}) });
    const data = await resp.json();
    if (!resp.ok) {
      bDiv.classList.add("error");
      const d = data.detail || {};
      bDiv.querySelector(".explain").textContent = typeof d === "string" ? d : (d.error || "Ошибка сервера");
      bDiv.querySelector(".meta-bar").textContent = `HTTP ${resp.status}`;
      if (d.daily_limit) updateQuotaUI(d);
      return;
    }
    const th = bDiv.querySelector(".thought");
    if (data.thought) { th.style.display = "block"; th.textContent = data.thought; }
    if (data.code) {
      bDiv.querySelector(".code-slot").innerHTML = `<div class="code-wrap"><div class="code-bar"><span>code</span><button type="button">Скачать</button></div><pre></pre></div>`;
      const pre = bDiv.querySelector("pre"); pre.textContent = data.code;
      bDiv.querySelector(".code-bar button").onclick = () => downloadCode(data.code);
    }
    bDiv.querySelector(".explain").textContent = data.explain || "";
    bDiv.querySelector(".meta-bar").textContent = `${data.tokens_generated} tok` + (data.identity_blocked ? " · ответ заменён guard-фильтром" : "");
    if (data.quota) updateQuotaUI(data.quota);
  } catch (err) { bDiv.querySelector(".meta-bar").textContent = "Ошибка: " + err.message; refreshQuota(); }
}
sendBtn.onclick = sendMessage;
document.getElementById("resetBtn").onclick = () => { chat.innerHTML = ""; fetch("/v1/session/reset", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({session_id: sessionId})}); refreshQuota(); };
promptInput.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendMessage(); } });
refreshQuota();
</script>
</body>
</html>"""


def create_app(
    base_model: str = BASE_MODEL,
    adapter_dir: Optional[str] = None,
    daily_token_limit: int = DEFAULT_DAILY_LIMIT,
    data_dir: str = "./data",
    rate_limit_per_min: int = 30,
    load_model: bool = True,
) -> FastAPI:
    app = FastAPI(title="flowex / upex 2.5 API", version="2.5.0")
    model = UpexModel(base_model=base_model, adapter_dir=adapter_dir)
    quota_mgr = DailyTokenQuotaManager(daily_limit=daily_token_limit, storage_dir=str(Path(data_dir) / "quotas"))
    service = UpexWebService(model=model, quota_mgr=quota_mgr, data_dir=data_dir)
    auth_store = AuthStore(data_dir=data_dir)
    limiter = SlidingWindowRateLimiter(max_requests=rate_limit_per_min, window_sec=60.0)

    if load_model:
        try:
            model.load()
        except Exception:
            logger.exception("Модель не загружена — сервер продолжит работу в деградированном режиме (см. /health).")

    def _resolve_client_identity(request: Request, user_id: str = "default_user") -> Tuple[Tuple[str, ...], Optional[str]]:
        client_ip = request.client.host if request.client else "unknown_peer"
        user_agent = request.headers.get("user-agent", "")
        raw_cookie = request.cookies.get(DEVICE_COOKIE_NAME)
        device_id, signed_cookie, is_new = quota_mgr.verify_or_issue_device_cookie(raw_cookie)
        keys = quota_mgr.build_identity_keys(client_ip=client_ip, device_id=device_id, user_id=user_id, user_agent=user_agent)
        return keys, (signed_cookie if is_new else None)

    def _attach_cookie(response: Response, new_cookie: Optional[str]) -> None:
        if new_cookie:
            response.set_cookie(key=DEVICE_COOKIE_NAME, value=new_cookie, httponly=True, samesite="strict", max_age=86400 * 365)

    def _check_rate_limit(request: Request) -> None:
        client_ip = request.client.host if request.client else "local"
        if not limiter.allow(client_ip):
            raise HTTPException(status_code=429, detail="Превышен лимит частоты запросов. Повторите позже.")

    def _bearer_token(request: Request) -> Optional[str]:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip() or None
        return None

    def _auth_user(request: Request, body_token: Optional[str] = None):
        """Пользователь по сессионному токену (заголовок Bearer или поле тела).

        Токена нет -> None (анонимный режим, как раньше, по cookie устройства).
        Токен есть, но невалиден -> HTTP 401.
        """
        token = _bearer_token(request) or (body_token.strip() if body_token else None)
        if not token:
            return None
        try:
            return auth_store.verify_session_token(token)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    def _auth_response(user) -> Dict[str, object]:
        return {
            "token": auth_store.issue_session_token(user),
            "token_type": "Bearer",
            "expires_in_days": 30,
            "user": public_profile(user),
        }

    # -- регистрация / вход -------------------------------------------------
    @app.post("/v1/auth/google")
    async def auth_google(req: GoogleAuthRequest) -> Dict[str, object]:
        try:
            info = verify_google_id_token(req.id_token)
            user, is_new = auth_store.get_or_create_google_user(
                google_sub=info["sub"], email=info["email"], name=info["name"]
            )
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        resp = _auth_response(user)
        resp["is_new"] = is_new
        return resp

    @app.post("/v1/auth/email/start")
    async def auth_email_start(req: EmailStartRequest) -> Dict[str, object]:
        # SMTP не настроен — честно 503, а не вид, что код отправлен.
        if not smtp_configured():
            raise HTTPException(
                status_code=503,
                detail="Почта не настроена: задайте SMTP_HOST и SMTP_FROM (см. .env.example).",
            )
        try:
            code = auth_store.issue_email_code(req.email)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        try:
            send_verification_email(req.email.strip().lower(), code)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        return {"status": "code_sent", "email": req.email.strip().lower(), "expires_in_minutes": 10}

    @app.post("/v1/auth/email/verify")
    async def auth_email_verify(req: EmailVerifyRequest) -> Dict[str, object]:
        try:
            user, is_new = auth_store.verify_email_code(req.email, req.code)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        resp = _auth_response(user)
        resp["is_new"] = is_new
        return resp

    @app.post("/v1/auth/profile")
    async def auth_profile(req: ProfileRequest, request: Request) -> Dict[str, object]:
        user = _auth_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Нужен токен сессии (Authorization: Bearer <token>).")
        try:
            updated = auth_store.update_profile(int(user["id"]), req.name, req.birthdate)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)
        return {"user": public_profile(updated)}

    @app.get("/v1/auth/me")
    async def auth_me(request: Request) -> Dict[str, object]:
        user = _auth_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Нужен токен сессии (Authorization: Bearer <token>).")
        return {"user": public_profile(user)}

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        _, new_cookie = _resolve_client_identity(request)
        resp = HTMLResponse(content=HTML_STUDIO_UI)
        _attach_cookie(resp, new_cookie)
        return resp

    @app.get("/health")
    async def health() -> Dict[str, object]:
        return {
            "status": "ok" if model.loaded else "degraded",
            "model": "upex 2.5",
            "base_model": model.base_model,
            "model_loaded": model.loaded,
            "adapter_dir": str(model.adapter_dir) if model.adapter_dir else None,
            "adapter_loaded": model.adapter_loaded,
            "device": model.device,
            "daily_token_limit": quota_mgr.daily_limit,
            "auth": {
                "google_configured": bool(google_client_id()),
                "smtp_configured": smtp_configured(),
            },
        }

    @app.get("/v1/quota")
    async def get_quota(request: Request, response: Response, user_id: str = "default_user") -> Dict[str, object]:
        auth_user = _auth_user(request)
        # С токеном — квота по аккаунту (user_<id>); без токена — как раньше,
        # по cookie устройства + user_id из запроса.
        effective_user_id = f"user_{auth_user['id']}" if auth_user is not None else user_id
        keys, new_cookie = _resolve_client_identity(request, user_id=effective_user_id)
        _attach_cookie(response, new_cookie)
        status = quota_mgr.to_dict(keys)
        if auth_user is not None:
            status["user"] = public_profile(auth_user)
        return status

    @app.post("/v1/chat")
    async def chat_sync(req: ChatRequest, request: Request, response: Response) -> Dict[str, object]:
        _check_rate_limit(request)
        auth_user = _auth_user(request, body_token=req.auth_token)
        if auth_user is not None:
            # Квота, память и история — по аккаунту; префикс исключает
            # пересечение session_id между разными пользователями.
            req.user_id = f"user_{auth_user['id']}"
            req.session_id = f"u{auth_user['id']}_{req.session_id}"
        keys, new_cookie = _resolve_client_identity(request, user_id=req.user_id)
        _attach_cookie(response, new_cookie)
        used_before = quota_mgr.get_status(keys).used_tokens
        result = await asyncio.to_thread(service.run_chat, req, keys)
        if auth_user is not None and isinstance(result, dict):
            quota_after = result.get("quota") or {}
            spent = int(quota_after.get("used_tokens", used_before)) - used_before
            auth_store.add_quota_used(int(auth_user["id"]), max(0, spent))
            result["user"] = public_profile(auth_store.get_user_by_id(int(auth_user["id"])))
        return result

    @app.post("/v1/session/reset")
    async def session_reset(req: SessionActionRequest) -> Dict[str, str]:
        service.reset_session(req.session_id)
        return {"status": "reset", "session_id": req.session_id}

    @app.post("/v1/code/check")
    async def code_check(req: CodeCheckRequest) -> Dict[str, object]:
        """Только статическая проверка синтаксиса Python. Код НЕ выполняется."""
        if req.language.lower() != "python":
            return {"language": req.language, "syntax_valid": None, "errors": ["Статическая проверка пока только для Python."]}
        ok, errors = check_python_syntax(req.code)
        return {"language": "python", "syntax_valid": ok, "errors": errors}

    @app.post("/v1/code/run")
    async def code_run(req: CodeRunRequest) -> Dict[str, object]:
        """ЗАГЛУШКА: выполнение кода отключено. Всегда 501."""
        try:
            run_code(req.code, req.language)
        except SandboxDisabledError as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        raise HTTPException(status_code=501, detail="Выполнение кода отключено.")

    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Веб-студия flowex / upex 2.5 (лимит 50 000 токенов/день)")
    parser.add_argument("--base-model", default=os.environ.get("UPEX_BASE_MODEL", BASE_MODEL))
    parser.add_argument("--adapter", default=os.environ.get("UPEX_ADAPTER_DIR"))
    parser.add_argument("--daily-token-limit", type=int, default=int(os.environ.get("UPEX_DAILY_LIMIT", DEFAULT_DAILY_LIMIT)))
    parser.add_argument("--data-dir", default=os.environ.get("UPEX_DATA_DIR", "./data"))
    parser.add_argument("--no-model", action="store_true", help="Не загружать модель (проверка UI/квоты)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    application = create_app(
        base_model=args.base_model,
        adapter_dir=args.adapter,
        daily_token_limit=args.daily_token_limit,
        data_dir=args.data_dir,
        load_model=not args.no_model,
    )
    uvicorn.run(application, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
