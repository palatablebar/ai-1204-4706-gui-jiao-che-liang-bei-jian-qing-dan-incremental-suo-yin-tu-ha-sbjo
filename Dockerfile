FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    SPARE_BOM_DB_PATH=/app/data/spare_bom_index.sqlite3 \
    SPARE_BOM_POLICY_PATH=/app/configs/depot_policy.json \
    SPARE_BOM_HOST=0.0.0.0 \
    SPARE_BOM_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "spare_bom_index.server", "--host", "0.0.0.0", "--port", "8000"]
