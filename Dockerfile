FROM python:3.15-slim

# Prevent Python from writing .pyc files and enable unbuffered output
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /app

# Tesseract is required to read image-only schedule PDFs (i9 Sports, scans)
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# The app's own user. /data stays with root, and the entrypoint hands it over. A container
# without any capabilities cannot do that, and still works as root.
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin app \
    && mkdir -p /data/feeds /data/uploads

# Install dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY LICENSE NOTICE main.py manage.py config.py database.py models.py ./
COPY licenses/ licenses/
COPY routes/ routes/
COPY services/ services/
COPY templates/ templates/
COPY static/ static/
COPY docker-entrypoint.sh /usr/local/bin/

# The release number, shown in the menu. Last, so a new number reuses every layer above.
ARG VERSION=dev
ENV APP_VERSION=$VERSION
LABEL org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.licenses=PolyForm-Noncommercial-1.0.0 \
      org.opencontainers.image.source=https://github.com/dodgerbluee/xcalbridge

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=8)"]

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
