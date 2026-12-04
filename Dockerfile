FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BAKERY_RECALL_HOST=0.0.0.0 \
    BAKERY_RECALL_PORT=8000 \
    BAKERY_RECALL_DB=/app/data/restock_state.db \
    BAKERY_RECALL_DATA_DIR=/app/sample_data \
    BAKERY_RECALL_CONFIG_DIR=/app/configs

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "bakery_ingredient_recall", "serve", "--host", "0.0.0.0", "--port", "8000"]
