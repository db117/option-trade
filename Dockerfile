FROM node:22-bookworm-slim AS frontend
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --omit=dev
COPY frontend/ ./
RUN mkdir /assets && cp index.html app.js dashboard.css /assets/ \
    && cp node_modules/vue/dist/vue.esm-browser.prod.js /assets/vue.js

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
COPY requirements-dashboard.txt .
RUN pip install --no-cache-dir -r requirements-dashboard.txt
COPY dashboard/ dashboard/
COPY --from=frontend /assets/ dashboard/static/
ENTRYPOINT ["python", "-m", "uvicorn", "dashboard.app:app", "--host", "0.0.0.0", "--port", "8000"]
CMD []

FROM market-data AS smoke
