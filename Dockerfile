FROM node:22-bookworm-slim AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --omit=dev
COPY frontend/ ./
RUN mkdir /assets && cp index.html app.js dashboard.css /assets/ \
    && cp node_modules/vue/dist/vue.esm-browser.prod.js /assets/vue.js

FROM python:3.11-slim-bookworm AS sqlite-build
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:926ef8d3eab93fbf6e06011901273eec076b25594a4e1cdadd50c987f4f6d64e \
    https://www.sqlite.org/2026/sqlite-autoconf-3540100.tar.gz /tmp/sqlite.tar.gz
WORKDIR /tmp/sqlite
RUN tar -xzf /tmp/sqlite.tar.gz --strip-components=1 \
    && CFLAGS="-O2" ./configure --disable-static --disable-readline --all --column-metadata \
    && make libsqlite3.so

FROM python:3.11-slim-bookworm AS market-data

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends locales-all \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY scripts/ scripts/
ENTRYPOINT ["python", "scripts/ctp_market_data_smoke.py"]
CMD ["--help"]

FROM market-data AS dashboard
COPY --from=sqlite-build /tmp/sqlite/libsqlite3.so /usr/local/lib/libsqlite3.so.0
RUN ldconfig && python -c 'import sqlite3; assert sqlite3.sqlite_version == "3.54.1", sqlite3.sqlite_version'
COPY requirements-dashboard.txt .
RUN pip install --no-cache-dir -r requirements-dashboard.txt
COPY dashboard/ dashboard/
COPY --from=frontend /assets/ dashboard/static/
ENTRYPOINT ["python", "-m", "uvicorn", "dashboard.app:app", "--host", "0.0.0.0", "--port", "8000"]
CMD []

FROM market-data AS smoke
