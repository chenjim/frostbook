FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 LANG=C.UTF-8 PORT=45620

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

COPY app ./app

RUN useradd -r appuser && mkdir -p /app/data \
    && printf '%s\n' \
        '#!/bin/sh' \
        'set -e' \
        'mkdir -p /app/data/favicons' \
        'chown -R appuser:appuser /app/data 2>/dev/null || true' \
        'exec su appuser -c "exec python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-45620}"' \
        > /entrypoint.sh \
    && chmod +x /entrypoint.sh \
    && chown -R appuser:appuser /app

EXPOSE 45620

ENTRYPOINT ["/entrypoint.sh"]
