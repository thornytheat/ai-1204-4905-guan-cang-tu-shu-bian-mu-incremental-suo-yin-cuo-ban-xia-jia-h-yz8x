FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BOOK_INDEX_DB_PATH=/app/data/book_isbn_index.sqlite3 \
    BOOK_INDEX_MANIFEST_DIR=/app/data/manifests \
    BOOK_INDEX_HOST=0.0.0.0 \
    BOOK_INDEX_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY src ./src
COPY sample_data ./sample_data
COPY docs ./docs
COPY tests ./tests

RUN mkdir -p /app/data/manifests

EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

CMD ["python3", "-m", "book_isbn_index.api", "--host", "0.0.0.0", "--port", "8000"]
