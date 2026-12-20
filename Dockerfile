FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY app ./app
RUN pip install --no-cache-dir .

COPY linkek.md ./

VOLUME ["/app/sources", "/app/data", "/app/public", "/app/reports"]

CMD ["rssgen", "run", "--loop", "--poll", "60"]
