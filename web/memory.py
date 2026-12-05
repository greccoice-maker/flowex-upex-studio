"""Память диалогов для flowex / upex 2.5.

Адаптация memory_flowex_upex.py из 400M-проекта: та же идея (краткосрочная
история сессий + долговременные факты пользователя), но без кастомного
токенизатора и специальных токенов <|user|>/<|assistant|> — история отдаётся
в модель как обычные сообщения chat template (role/content), а подсчёт
токенов делегируется UpexModel.count_tokens.
  - Сессия: JSON на диске (data/sessions/session_<id>.json), последние 40 ходов.
  - После 12 ходов старые ходы сжимаются в rolling_summary (до 1400 символов).
  - LTM: факты вида «запомни / мой стек / мы используем ...» (ru/en),
    поиск по пересечению ключевых слов, максимум 256 записей на пользователя.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from quota import sanitize_id

TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_]{3,}")
FACT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(запомни|учти|мой\s+стек|мы\s+используем|проект\s+на|пишу\s+на)\b[:\s,-]*(.+)", re.IGNORECASE),
    re.compile(r"\b(remember|note\s+that|my\s+stack\s+is|we\s+use|project\s+uses)\b[:\s,-]*(.+)", re.IGNORECASE),
)


@dataclass(slots=True)
class DialogTurn:
    role: str  # "user" | "assistant"
    content: str = ""  # текст пользователя
    thought: str = ""
    code: str = ""
    explain: str = ""
    timestamp: float = field(default_factory=time.time)


@dataclass(slots=True)
class MemoryRecord:
    fact_id: str
    user_id: str
    category: str
    text: str
    keywords: List[str]
    created_at: float
    updated_at: float


def extract_keywords(text: str) -> List[str]:
    return list(dict.fromkeys(w.lower() for w in TOKEN_RE.findall(text)))[:32]


class LongTermMemoryStore:
    def __init__(self, storage_dir: str = "./data/memory") -> None:
        self.root = Path(storage_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _user_file(self, user_id: str) -> Path:
        return self.root / f"ltm_{sanitize_id(user_id, fallback='default_user')}.json"

    def _load_records(self, user_id: str) -> List[MemoryRecord]:
        path = self._user_file(user_id)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return [MemoryRecord(**item) for item in raw if isinstance(item, dict)]
        except (json.JSONDecodeError, TypeError, OSError):
            return []

    def _save_records(self, user_id: str, records: List[MemoryRecord]) -> None:
        target = self._user_file(user_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in records], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)

    def remember(self, text: str, category: str = "fact", user_id: str = "default") -> MemoryRecord:
        clean_text = " ".join(text.strip().split())
        fact_id = hashlib.sha256(f"{user_id}:{category}:{clean_text}".encode("utf-8")).hexdigest()[:16]
        now = time.time()
        with self._lock:
            records = self._load_records(user_id)
            for rec in records:
                if rec.fact_id == fact_id:
                    rec.updated_at = now
                    self._save_records(user_id, records)
                    return rec
            new_rec = MemoryRecord(fact_id, user_id, category, clean_text, extract_keywords(clean_text), now, now)
            records.append(new_rec)
            records = records[-256:]
            self._save_records(user_id, records)
            return new_rec

    def extract_and_store_from_message(self, message: str, user_id: str = "default") -> Optional[MemoryRecord]:
        for pat in FACT_PATTERNS:
            m = pat.search(message)
            if m and len(m.group(2).strip()) >= 4:
                return self.remember(m.group(2).strip(), category="preference", user_id=user_id)
        return None

    def retrieve(self, query: str, user_id: str = "default", top_k: int = 4) -> List[MemoryRecord]:
        q_keys = set(extract_keywords(query))
        with self._lock:
            records = self._load_records(user_id)
        if not records:
            return []
        scored = []
        for idx, rec in enumerate(records):
            overlap = len(q_keys.intersection(rec.keywords))
            score = float(overlap) + (idx + 1) / max(1, len(records)) * 0.25
            if overlap > 0 or len(records) <= top_k:
                scored.append((score, rec))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [rec for _, rec in scored[:top_k]]


class ConversationMemoryManager:
    """История одной сессии + LTM. Хранит ходы, строит messages для модели."""

    def __init__(
        self,
        session_id: str = "default",
        user_id: str = "default",
        max_context_tokens: int = 8192,
        count_tokens: Optional[Callable[[str], int]] = None,
        ltm_store: Optional[LongTermMemoryStore] = None,
        sessions_dir: str = "./data/sessions",
    ) -> None:
        self.session_id = sanitize_id(session_id, fallback="default")
        self.user_id = sanitize_id(user_id, fallback="default")
        self.max_context_tokens = max_context_tokens
        self.count_tokens = count_tokens or (lambda text: max(1, len(text) // 4))
        self.ltm = ltm_store or LongTermMemoryStore()
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.turns: List[DialogTurn] = []
        self.rolling_summary: str = ""
        self.last_generated_code: str = ""

    def _session_file(self) -> Path:
        return self.sessions_dir / f"session_{self.session_id}.json"

    def save_session(self) -> None:
        target = self._session_file()
        tmp = target.with_suffix(".tmp")
        payload = {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "rolling_summary": self.rolling_summary,
            "last_generated_code": self.last_generated_code,
            "turns": [asdict(t) for t in self.turns[-40:]],
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)

    def load_session(self) -> bool:
        path = self._session_file()
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.rolling_summary = str(data.get("rolling_summary", ""))
            self.last_generated_code = str(data.get("last_generated_code", ""))
            self.turns = [DialogTurn(**t) for t in data.get("turns", [])]
            return True
        except (json.JSONDecodeError, TypeError, OSError):
            return False

    def clear(self) -> None:
        self.turns.clear()
        self.rolling_summary = ""
        self.last_generated_code = ""
        self.save_session()

    def add_user_turn(self, content: str) -> None:
        self.ltm.extract_and_store_from_message(content, user_id=self.user_id)
        self.turns.append(DialogTurn(role="user", content=content))
        self._compress_if_needed()
        self.save_session()

    def add_assistant_turn(self, thought: str = "", code: str = "", explain: str = "") -> None:
        if code.strip():
            self.last_generated_code = code
        self.turns.append(DialogTurn(role="assistant", thought=thought, code=code, explain=explain))
        self._compress_if_needed()
        self.save_session()

    def _compress_if_needed(self) -> None:
        while len(self.turns) > 12:
            evicted = self.turns.pop(0)
            snippet = evicted.content or evicted.explain
            if snippet:
                compact = snippet.replace("\n", " ")[:140]
                prefix = "U: " if evicted.role == "user" else "A: "
                self.rolling_summary = (self.rolling_summary + " | " + prefix + compact).strip(" |")[-1400:]

    @staticmethod
    def _assistant_content(turn: DialogTurn) -> str:
        """Ответ ассистента как текст для истории: explain + code, без thought."""
        parts = []
        if turn.explain:
            parts.append(turn.explain)
        if turn.code:
            parts.append(f"```\n{turn.code}\n```")
        return "\n\n".join(parts) or "(пустой ответ)"

    def build_messages(self, current_query: str, reserve_tokens: int = 1280) -> List[Dict[str, str]]:
        """Сообщения для chat template: LTM/summary как первый user-блок не
        подмешиваем в историю — факты отдаём отдельным system-контекстом через
        поле memory_context в ответе сервера; здесь только ходы диалога."""
        budget = max(512, self.max_context_tokens - reserve_tokens)
        past = self.turns[:-1] if (self.turns and self.turns[-1].role == "user") else self.turns
        selected: List[Dict[str, str]] = []
        used = 0
        for turn in reversed(past):
            content = turn.content if turn.role == "user" else self._assistant_content(turn)
            cost = self.count_tokens(content)
            if used + cost > budget:
                break
            selected.append({"role": turn.role, "content": content})
            used += cost
        selected.reverse()
        return selected

    def memory_context(self, current_query: str) -> str:
        lines: List[str] = []
        if self.rolling_summary:
            lines.append(f"Краткое содержание диалога: {self.rolling_summary}")
        for rec in self.ltm.retrieve(current_query, user_id=self.user_id, top_k=4):
            lines.append(f"[{rec.category}] {rec.text}")
        return "\n".join(lines)
