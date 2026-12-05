# flowex / upex 2.5 — студия, Docker-образ для постоянного хостинга
# Сборка: docker build -t flowex-upex .
# Запуск (адаптер монтируется снаружи — он лежит на Google Drive,
# MyDrive/flowex/upex-2.5-lora/, 1.6 ГБ, и НЕ входит в образ):
#   docker run --gpus all -p 7860:7860 \
#     -v /path/to/upex-2.5-lora:/adapter:ro \
#     -v upex-data:/app/data \
#     flowex-upex
# Проверка: curl http://localhost:7860/health
#   -> "model_loaded": true, "adapter_loaded": true
#
# Важно: базовый образ — CUDA (модели нужен GPU), порт 7860 — его ждёт
# Hugging Face Spaces для Docker SDK. Если адаптер не смонтирован,
# сервер поднимется на чистой базе с adapter_loaded=false (см. model.py).
FROM nvidia/cuda:12.1.0-runtime-ubuntu22.04

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3.11 python3-pip git curl && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/python3.11 /usr/local/bin/python \
    && ln -sf /usr/bin/pip3 /usr/local/bin/pip

COPY web/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY web/server.py web/model.py web/quota.py web/memory.py web/sandbox.py ./
COPY SYSTEM_PROMPT.md ./

ENV UPEX_DATA_DIR=/app/data
EXPOSE 7860
HEALTHCHECK --interval=60s --timeout=10s --start-period=300s \
  CMD curl -fsS http://127.0.0.1:7860/health || exit 1
CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "7860", "--adapter", "/adapter"]
