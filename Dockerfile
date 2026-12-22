# Signal Desk — always-on container (Railway / Render / Fly / any VPS)
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8787

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt pyproject.toml README.md ./
COPY odte_scanner ./odte_scanner
COPY scorecard ./scorecard
COPY config.yaml ./config.yaml

RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir -e .

# Prefetch the smaller JPL kernel used by the alert-only retest astro scanner.
# de440.bsp is 115 MB and is not committed.
ENV ASTRO_EPHEMERIS_DIR=/app/odte_scanner/astro/ephe
RUN mkdir -p /app/odte_scanner/astro/ephe \
    && python -c "from skyfield.api import Loader; Loader('/app/odte_scanner/astro/ephe', verbose=True)('de440s.bsp')"

# Stamped by Fly Deploy. Runtime only — does not bust the dependency layer.
ARG GIT_SHA=unknown
ARG DEPLOYED_AT=
ENV GIT_SHA=${GIT_SHA} \
    DEPLOYED_AT=${DEPLOYED_AT}

EXPOSE 8787

# Persist outputs via a volume mount in production
RUN mkdir -p /app/outputs

# Honor $PORT from Railway/Render/Fly (defaults to 8787)
# LIVE_DESK_LOOP=1 (default): background focus scan → Telegram → Webull each cycle
# WEBULL_LIVE=1 does not place production orders (paper stays on the sandbox).
# SNIPER_LIVE_ENABLED=1 + WEBULL_LIVE_APP_KEY/SECRET/ACCOUNT_ID: Sniper LIVE mirror only.
CMD ["sh", "-c", "python -m odte_scanner ui --host 0.0.0.0 --port ${PORT:-8787}"]
