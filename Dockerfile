FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    LCC_DB_PATH=/app/data/lcc_search.db

WORKDIR /app

# Create non-root runtime user
RUN useradd --create-home --shell /usr/sbin/nologin appuser

# Install lean API-only dependencies (retrieval_engine.py uses Python stdlib only)
COPY requirements-api.txt .
RUN pip install --no-cache-dir -r requirements-api.txt

# Copy runtime application, search index, and standalone UI
COPY api/ ./api/
COPY scripts/city_s106_exception.py ./scripts/city_s106_exception.py
COPY scripts/retrieval_engine.py ./scripts/retrieval_engine.py
COPY web/standalone.html ./web/standalone.html
COPY data/lcc_search.db ./data/lcc_search.db
COPY data/daily_changelog.json ./data/daily_changelog.json
RUN python -c "import datetime as d, hashlib, json, pathlib; p=pathlib.Path('data'); m=p/'generation.json'; m.exists() or m.write_text(json.dumps({'generation_id':'container-'+d.datetime.now(d.timezone.utc).strftime('%Y%m%dT%H%M%SZ'),'artifacts':{'db':{'filename':'lcc_search.db','sha256':hashlib.file_digest((p/'lcc_search.db').open('rb'),'sha256').hexdigest()},'changelog':{'filename':'daily_changelog.json','sha256':hashlib.file_digest((p/'daily_changelog.json').open('rb'),'sha256').hexdigest()}}}),encoding='utf-8')"

RUN chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; p = os.environ.get('PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{p}/api/health', timeout=4).read()"

CMD ["sh", "-c", "uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
