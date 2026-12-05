"""Песочница для кода — НАМЕРЕННО ОТКЛЮЧЕНА в этой версии.

Выполнение произвольного сгенерированного кода (subprocess, контейнеры,
изоляция сети/ФС) — отдельная задача с рисками безопасности, и её нет в
объёме этого шага. Поэтому:
  - run_code() всегда отказывает (NotImplementedError / HTTP 501);
  - check_python_syntax() — ТОЛЬКО статическая проверка через ast.parse,
    код нигде не выполняется. Это безопасно и полезно для Python-ответов.

Не заменяйте заглушку на subprocess.run без ревью: старый 400M-проект
запускал код через IsolatedCodeSandbox, но его изоляция (временный каталог
+ таймаут) недостаточна для публичного веб-сервиса.
"""
from __future__ import annotations

import ast
from typing import List, Tuple


class SandboxDisabledError(RuntimeError):
    """Выполнение кода отключено: песочница ещё не реализована."""


def run_code(code: str, language: str = "python") -> None:
    """Заглушка: выполнение сгенерированного кода запрещено.

    Всегда выбрасывает SandboxDisabledError. Сервер превращает её в HTTP 501.
    """
    raise SandboxDisabledError(
        "Выполнение кода отключено: безопасная песочница для upex 2.5 ещё не "
        "реализована (см. README, раздел «Что ещё не сделано»)."
    )


def check_python_syntax(code: str) -> Tuple[bool, List[str]]:
    """Статическая проверка синтаксиса Python. Код НЕ выполняется."""
    try:
        ast.parse(code)
        return True, []
    except SyntaxError as exc:
        return False, [f"line {exc.lineno}: {exc.msg}"]
