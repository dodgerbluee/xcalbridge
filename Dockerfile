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

# Install dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY main.py config.py database.py models.py ./
COPY routes/ routes/
COPY services/ services/
COPY templates/ templates/
COPY static/ static/

# Create data directories
RUN mkdir -p /data/feeds /data/uploads

ARG VERSION=dev
ENV APP_VERSION=$VERSION

EXPOSE 8080

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
