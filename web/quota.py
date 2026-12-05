"""Дневная квота токенов для flowex / upex 2.5.

Адаптация quota_flowex_upex.py из заброшенного 400M-проекта: та же логика,
но без зависимости от кастомного токенизатора/модели.
  - Лимит по умолчанию 50 000 токенов/день на пользователя, сброс в 00:00 UTC.
  - Привязка к нескольким ключам: IP + подписанная HttpOnly-cookie устройства
    + user_id + fingerprint (IP + User-Agent), всё через HMAC с секретом на диске.
  - Атомарное резервирование: токены запроса бронируются до генерации и
    списываются по факту (input + реально сгенерированные), перерасход невозможен:
    max_new_tokens урезается до остатка лимита.
  - Хранение — по одному JSON-файлу на bucket в каталоге данных.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]")


def sanitize_id(raw_id: str, fallback: str = "default") -> str:
    cleaned = SAFE_ID_RE.sub("_", (raw_id or "").strip())[:64].strip("._")
    return cleaned if cleaned else fallback


@dataclass(slots=True)
class QuotaStatus:
    date_utc: str
    daily_limit: int
    used_tokens: int
    reserved_tokens: int
    remaining_tokens: int
    allowed: bool
    reset_at_utc: str


@dataclass(slots=True)
class QuotaReservation:
    reservation_id: str
    bucket_keys: Tuple[str, ...]
    reserved_tokens: int
    input_tokens: int
    allowed_new_tokens: int
    created_at_mono: float
    committed: bool = False


class DailyTokenQuotaManager:
    def __init__(
        self,
        daily_limit: int = 50_000,
        storage_dir: str = "./data/quotas",
        reservation_ttl_sec: float = 180.0,
    ) -> None:
        if daily_limit < 0:
            raise ValueError("daily_limit не может быть отрицательным")
        self.daily_limit = daily_limit
        self.reservation_ttl_sec = reservation_ttl_sec
        self.root = Path(storage_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._secret = self._load_or_create_secret()
        self._active_reservations: Dict[str, QuotaReservation] = {}

    def _load_or_create_secret(self) -> bytes:
        secret_file = self.root / ".quota_hmac_secret"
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

    def issue_signed_device_cookie(self) -> str:
        device_id = secrets.token_hex(16)
        sig = hmac.new(self._secret, device_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        return f"{device_id}.{sig}"

    def verify_or_issue_device_cookie(self, raw_cookie: Optional[str]) -> Tuple[str, str, bool]:
        if raw_cookie and "." in raw_cookie:
            parts = raw_cookie.strip().split(".", 1)
            if len(parts) == 2 and len(parts[0]) == 32:
                dev_id, sig = parts
                expected = hmac.new(self._secret, dev_id.encode("ascii"), hashlib.sha256).hexdigest()[:32]
                if hmac.compare_digest(sig, expected):
                    return dev_id, raw_cookie.strip(), False
        fresh_cookie = self.issue_signed_device_cookie()
        return fresh_cookie.split(".", 1)[0], fresh_cookie, True

    def build_identity_keys(
        self,
        client_ip: str,
        device_id: str,
        user_id: str = "default_user",
        user_agent: str = "",
    ) -> Tuple[str, ...]:
        safe_uid = sanitize_id(user_id, fallback="default_user")
        clean_ip = (client_ip or "unknown_peer").strip()
        ua_short = (user_agent or "")[:160].strip()

        def _h(tag: str, value: str) -> str:
            return hmac.new(self._secret, f"{tag}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]

        keys = [f"ip_{_h('ip', clean_ip)}", f"dev_{_h('dev', device_id)}", f"fp_{_h('fp', clean_ip + ':' + ua_short)}"]
        if safe_uid != "default_user":
            keys.append(f"usr_{_h('usr', safe_uid)}")
        return tuple(dict.fromkeys(keys))

    @staticmethod
    def _today_and_reset() -> Tuple[str, str]:
        now = datetime.now(timezone.utc)
        today_str = now.strftime("%Y-%m-%d")
        next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return today_str, next_midnight.isoformat()

    def _bucket_file(self, bucket_key: str) -> Path:
        return self.root / f"q_{sanitize_id(bucket_key, fallback='bucket_default')}.json"

    def _read_bucket_locked(self, bucket_key: str, today_str: str) -> int:
        path = self._bucket_file(bucket_key)
        if not path.exists():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("date_utc") == today_str:
                return max(0, int(data.get("used_tokens", 0)))
        except (json.JSONDecodeError, OSError, ValueError):
            pass
        return 0

    def _write_bucket_locked(self, bucket_key: str, today_str: str, used_tokens: int) -> None:
        path = self._bucket_file(bucket_key)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"bucket": bucket_key, "date_utc": today_str, "used_tokens": max(0, int(used_tokens))},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def _cleanup_stale_reservations_locked(self) -> None:
        now = time.monotonic()
        stale = [
            rid
            for rid, res in self._active_reservations.items()
            if res.committed or (now - res.created_at_mono) > self.reservation_ttl_sec
        ]
        for rid in stale:
            self._active_reservations.pop(rid, None)

    def _active_reserved_for_key_locked(self, bucket_key: str) -> int:
        return sum(
            res.reserved_tokens
            for res in self._active_reservations.values()
            if not res.committed and bucket_key in res.bucket_keys
        )

    def get_status(self, bucket_keys: Sequence[str]) -> QuotaStatus:
        with self._lock:
            self._cleanup_stale_reservations_locked()
            today_str, reset_iso = self._today_and_reset()
            if self.daily_limit == 0:
                return QuotaStatus(today_str, 0, 0, 0, 10**9, True, reset_iso)
            max_used = max((self._read_bucket_locked(k, today_str) for k in bucket_keys), default=0)
            max_reserved = max((self._active_reserved_for_key_locked(k) for k in bucket_keys), default=0)
            max_effective = max(
                (self._read_bucket_locked(k, today_str) + self._active_reserved_for_key_locked(k) for k in bucket_keys),
                default=0,
            )
            remaining = max(0, self.daily_limit - max_effective)
            return QuotaStatus(today_str, self.daily_limit, max_used, max_reserved, remaining, remaining >= 16, reset_iso)

    def reserve(
        self,
        bucket_keys: Sequence[str],
        input_tokens: int,
        requested_max_new_tokens: int,
        min_output_tokens: int = 8,
    ) -> Tuple[Optional[QuotaReservation], QuotaStatus]:
        with self._lock:
            status = self.get_status(bucket_keys)
            if self.daily_limit == 0:
                return QuotaReservation(uuid.uuid4().hex, tuple(bucket_keys), 0, max(0, input_tokens), requested_max_new_tokens, time.monotonic()), status
            in_tok = max(1, int(input_tokens))
            if status.remaining_tokens < (in_tok + min_output_tokens):
                return None, QuotaStatus(
                    status.date_utc, status.daily_limit, status.used_tokens,
                    status.reserved_tokens, status.remaining_tokens, False, status.reset_at_utc,
                )
            allowed_new = min(int(requested_max_new_tokens), status.remaining_tokens - in_tok)
            res = QuotaReservation(
                uuid.uuid4().hex, tuple(bucket_keys), in_tok + allowed_new,
                in_tok, allowed_new, time.monotonic(),
            )
            self._active_reservations[res.reservation_id] = res
            return res, self.get_status(bucket_keys)

    def commit(
        self,
        reservation: Optional[QuotaReservation],
        actual_output_tokens: int,
        aborted_without_output: bool = False,
    ) -> QuotaStatus:
        if reservation is None:
            return self.get_status(())
        with self._lock:
            today_str, _ = self._today_and_reset()
            if reservation.committed:
                return self.get_status(reservation.bucket_keys)
            reservation.committed = True
            self._active_reservations.pop(reservation.reservation_id, None)
            if self.daily_limit > 0:
                if aborted_without_output and actual_output_tokens <= 0:
                    spent = reservation.input_tokens
                else:
                    spent = min(reservation.reserved_tokens, reservation.input_tokens + max(0, int(actual_output_tokens)))
                for key in reservation.bucket_keys:
                    prev = self._read_bucket_locked(key, today_str)
                    self._write_bucket_locked(key, today_str, prev + spent)
            return self.get_status(reservation.bucket_keys)

    def to_dict(self, bucket_keys: Sequence[str]) -> Dict[str, object]:
        return asdict(self.get_status(bucket_keys))
