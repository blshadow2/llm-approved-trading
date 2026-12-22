FROM python:3.12-slim AS base
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

FROM base AS test
RUN pip install --no-cache-dir -e '.[dev]'
COPY schemas ./schemas
COPY tests ./tests
CMD ["pytest"]

FROM base AS collector
RUN pip install --no-cache-dir . \
    && useradd --create-home app \
    && install -d -o app /data/quotes
USER app
ENV QUOTES_DIR=/data/quotes PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "llmtrade.quotes"]
CMD ["collect"]
