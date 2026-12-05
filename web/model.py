"""upex 2.5 — загрузка и генерация.

База: Qwen/Qwen3-4B-Instruct-2507, 4-bit BitsAndBytes (NF4, bf16, double quant).
LoRA-адаптер (r16, выход lora_train_upex.py) подключается, только если каталог
существует и содержит adapter_config.json. Если адаптера нет — честно
работаем на чистой базе и пишем об этом в лог, а не падаем.

Импорты torch/transformers/peft — ленивые, внутри load(): модуль можно
импортировать и тестировать без установленных ML-зависимостей и без весов.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional

logger = logging.getLogger("upex.web.model")

BASE_MODEL = "Qwen/Qwen3-4B-Instruct-2507"
# Тот же guard, что в ../inference_upex.py: любое упоминание базовой модели
# (в любом регистре, с пробелами/дефисами) — запрещено в ответе пользователю.
FORBIDDEN = re.compile(r"q\s*w\s*e\s*n", re.IGNORECASE)

# Теги формата ответа, которому учили LoRA (см. sft_dataset.jsonl).
_TAG_RE = re.compile(r"<\|(thought|code|explain)\|>")
IDENTITY_FALLBACK = "upex 2.5, разработан flowex."


def parse_sections(raw_text: str) -> Dict[str, str]:
    """Разбирает сырой ответ модели на thought / code / explain.

    Текст без тегов целиком уходит в explain. Markdown-ограждения ``` внутри
    блока code снимаются.
    """
    sections: Dict[str, str] = {"thought": "", "code": "", "explain": ""}
    parts = _TAG_RE.split(raw_text)
    if len(parts) == 1:
        sections["explain"] = raw_text.strip()
        return sections
    current: Optional[str] = None
    for part in parts:
        if part in sections:
            current = part
        elif current is not None:
            sections[current] += part
        else:
            sections["explain"] += part
    for key in sections:
        sections[key] = sections[key].strip()
    code = sections["code"]
    if code.startswith("```"):
        lines = code.splitlines()
        code = "\n".join(lines[1:])
        if code.rstrip().endswith("```"):
            code = code.rstrip()[: -len("```")].rstrip()
        sections["code"] = code.strip()
    return sections


def check_identity(text: str) -> bool:
    """True, если текст содержит запрещённое упоминание базовой модели."""
    return bool(FORBIDDEN.search(text))


class UpexModel:
    def __init__(
        self,
        base_model: str = BASE_MODEL,
        adapter_dir: Optional[str] = None,
        system_prompt_path: Optional[str] = None,
        load_in_4bit: bool = True,
    ) -> None:
        self.base_model = base_model
        self.adapter_dir = Path(adapter_dir) if adapter_dir else None
        prompt_path = (
            Path(system_prompt_path)
            if system_prompt_path
            else Path(__file__).resolve().parent.parent / "SYSTEM_PROMPT.md"
        )
        self.system_prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else ""
        if not self.system_prompt:
            logger.warning("Системный промпт не найден: %s", prompt_path)
        self.load_in_4bit = load_in_4bit
        self.tokenizer = None
        self.model = None
        self.loaded = False
        self.adapter_loaded = False
        self.device = "cpu"

    # -- загрузка ---------------------------------------------------------
    def adapter_available(self) -> bool:
        """Адаптер считается готовым, только если есть adapter_config.json."""
        return bool(
            self.adapter_dir
            and self.adapter_dir.is_dir()
            and (self.adapter_dir / "adapter_config.json").exists()
        )

    def load(self) -> None:
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

        logger.info("Загрузка базы %s (4-bit=%s)...", self.base_model, self.load_in_4bit)
        self.tokenizer = AutoTokenizer.from_pretrained(self.base_model, trust_remote_code=True)
        quant_config = None
        if self.load_in_4bit:
            quant_config = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_compute_dtype=torch.bfloat16,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_use_double_quant=True,
            )
        self.model = AutoModelForCausalLM.from_pretrained(
            self.base_model,
            quantization_config=quant_config,
            device_map="auto",
            trust_remote_code=True,
        )
        self.device = str(self.model.device)
        if self.adapter_available():
            from peft import PeftModel

            logger.info("Подключаю LoRA-адаптер: %s", self.adapter_dir)
            self.model = PeftModel.from_pretrained(self.model, str(self.adapter_dir))
            self.adapter_loaded = True
        else:
            logger.info(
                "LoRA-адаптер не найден по пути %s — работаю на чистой базе "
                "(адаптер можно положить позже, см. README).",
                self.adapter_dir,
            )
        self.model.eval()
        self.loaded = True
        logger.info("Модель загружена: device=%s, adapter=%s", self.device, self.adapter_loaded)

    # -- токены -----------------------------------------------------------
    def count_tokens(self, text: str) -> int:
        if self.tokenizer is not None:
            return len(self.tokenizer.encode(text, add_special_tokens=False))
        return max(1, len(text) // 4)  # грубая оценка до загрузки токенизатора

    # -- генерация --------------------------------------------------------
    def generate(
        self,
        messages: List[Dict[str, str]],
        max_new_tokens: int = 512,
        temperature: float = 0.2,
        top_p: float = 0.92,
    ) -> Dict[str, object]:
        if not self.loaded or self.model is None or self.tokenizer is None:
            raise RuntimeError("Модель не загружена (см. /health и лог запуска).")
        full_messages = [{"role": "system", "content": self.system_prompt}] + list(messages)
        prompt = self.tokenizer.apply_chat_template(
            full_messages, tokenize=False, add_generation_prompt=True
        )
        inputs = self.tokenizer([prompt], return_tensors="pt").to(self.model.device)
        gen_kwargs: Dict[str, object] = {
            "max_new_tokens": max_new_tokens,
            "top_p": top_p,
            "do_sample": temperature > 0,
        }
        if temperature > 0:
            gen_kwargs["temperature"] = temperature
        output = self.model.generate(**inputs, **gen_kwargs)
        new_tokens = output[0][inputs["input_ids"].shape[1]:]
        raw = self.tokenizer.decode(new_tokens, skip_special_tokens=True)
        tokens_generated = int(new_tokens.shape[0])

        if check_identity(raw):
            # Не отдаём пользователю сырой ответ и не пытаемся его "починить":
            # возвращаем безопасный короткий ответ и помечаем блокировку.
            logger.warning("IDENTITY GUARD: ответ модели заблокирован (упоминание базы).")
            return {
                "raw": "",
                "thought": "",
                "code": "",
                "explain": IDENTITY_FALLBACK,
                "tokens_generated": tokens_generated,
                "identity_blocked": True,
            }
        sections = parse_sections(raw)
        sections.update({"raw": raw, "tokens_generated": tokens_generated, "identity_blocked": False})
        return sections


# Тип колбэка подсчёта токенов для модуля памяти.
TokenCounter = Callable[[str], int]
